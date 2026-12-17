"""스포티파이 링크에서 곡 목록(제목·아티스트·길이)만 읽는다.

스포티파이는 음원 자체를 외부에 제공하지 않는다. 그래서 여기서는 곡 정보만 가져오고,
실제 소리는 재생 직전에 유튜브 뮤직에서 같은 곡을 찾아 재생한다.

공식 Web API 는 2026년 2월 개편 이후 '내가 만든 플레이리스트'의 곡만 돌려주고
프리미엄 계정이 있어야 해서, 로그인 없이 볼 수 있는 공개 임베드 페이지
(open.spotify.com/embed/...)에 들어 있는 곡 목록을 읽는다.
비공식 방식이라 스포티파이가 페이지 구조를 바꾸면 동작하지 않을 수 있고,
긴 플레이리스트는 앞부분(보통 100곡 이내)만 들어 있다.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

import aiohttp

from ..models import Track
from . import SourceError

log = logging.getLogger(__name__)

SUPPORTED_KINDS = ("track", "album", "playlist")
_URL = re.compile(
    r"open\.spotify\.com/(?:intl-[a-zA-Z-]+/)?(?:embed/)?(track|album|playlist)/([A-Za-z0-9]{10,40})"
)
_URI = re.compile(r"^spotify:(track|album|playlist):([A-Za-z0-9]{10,40})$")
_SHORT = re.compile(r"^https?://(spotify\.link|spotify\.app\.link)/", re.IGNORECASE)
_NEXT_DATA = re.compile(
    r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL | re.IGNORECASE
)
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


@dataclass(frozen=True)
class SpotifyRef:
    kind: str
    id: str

    @property
    def embed_url(self) -> str:
        return f"https://open.spotify.com/embed/{self.kind}/{self.id}"


def parse_ref(text: str) -> SpotifyRef | None:
    text = text.strip()
    match = _URI.match(text) or _URL.search(text)
    if not match:
        return None
    return SpotifyRef(match.group(1), match.group(2))


def is_short_link(text: str) -> bool:
    return bool(_SHORT.match(text.strip()))


def _clean(text: Any) -> str:
    return str(text).replace("\u00a0", " ").strip() if text else ""


def _artist_names(node: dict[str, Any]) -> str | None:
    artists = node.get("artists")
    if isinstance(artists, list):
        names = [_clean(a.get("name")) for a in artists if isinstance(a, dict) and a.get("name")]
        if names:
            return ", ".join(names)
    subtitle = _clean(node.get("subtitle"))
    return subtitle or None


def _duration_seconds(node: dict[str, Any]) -> int | None:
    for key in ("duration", "duration_ms", "durationMs"):
        value = node.get(key)
        if isinstance(value, dict):
            value = value.get("totalMilliseconds")
        if isinstance(value, (int, float)) and value > 0:
            return int(round(value / 1000))
    return None


def _track_from_node(node: dict[str, Any]) -> Track | None:
    title = _clean(node.get("title") or node.get("name"))
    if not title:
        return None
    uri = node.get("uri") or ""
    if isinstance(uri, str) and uri and not uri.startswith("spotify:track:"):
        return None  # 팟캐스트 에피소드 등은 건너뛴다
    return Track(
        title=title,
        artist=_artist_names(node),
        duration=_duration_seconds(node),
        origin="spotify",
    )


def _find_entity(node: Any) -> dict[str, Any] | None:
    """JSON 어디에 있든 곡 목록(trackList)이나 단일 곡 정보를 가진 객체를 찾는다."""
    if isinstance(node, dict):
        if isinstance(node.get("trackList"), list):
            return node
        if node.get("type") == "track" and (node.get("title") or node.get("name")):
            return node
        for value in node.values():
            found = _find_entity(value)
            if found:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_entity(value)
            if found:
                return found
    return None


def parse_embed_html(html: str, limit: int) -> tuple[str, list[Track]]:
    """임베드 페이지 HTML 에서 (이름, 곡 목록)을 꺼낸다."""
    match = _NEXT_DATA.search(html)
    if not match:
        raise SourceError("스포티파이 페이지에서 곡 정보를 찾지 못했습니다. (페이지 구조가 바뀌었을 수 있습니다)")
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise SourceError("스포티파이 곡 정보를 해석하지 못했습니다.") from exc

    entity = _find_entity(data)
    if entity is None:
        raise SourceError("스포티파이 링크에서 곡을 찾지 못했습니다. 비공개이거나 삭제된 링크일 수 있습니다.")

    name = _clean(entity.get("name") or entity.get("title")) or "스포티파이"
    track_list = entity.get("trackList")
    if isinstance(track_list, list):
        tracks = [t for t in (_track_from_node(n) for n in track_list if isinstance(n, dict)) if t]
        # 앨범은 곡마다 아티스트가 비어 있을 수 있어 앨범 아티스트로 채운다.
        fallback_artist = _clean(entity.get("subtitle")) or None
        if entity.get("type") == "album" and fallback_artist:
            for track in tracks:
                track.artist = track.artist or fallback_artist
        return name, tracks[:limit]

    track = _track_from_node(entity)
    return name, [track] if track else []


class Spotify:
    def __init__(self, session: aiohttp.ClientSession, proxy: str | None = None) -> None:
        self._session = session
        self._proxy = proxy

    async def resolve_short_link(self, url: str) -> SpotifyRef | None:
        """spotify.link 단축 주소를 따라가 실제 링크를 얻는다."""
        try:
            async with self._session.get(
                url,
                headers={"User-Agent": _USER_AGENT},
                allow_redirects=True,
                proxy=self._proxy,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                final = str(resp.url)
                ref = parse_ref(final)
                if ref:
                    return ref
                return parse_ref(await resp.text())
        except aiohttp.ClientError as exc:
            log.warning("스포티파이 단축 링크 확인 실패: %s", exc)
            return None

    async def fetch(self, ref: SpotifyRef, limit: int) -> tuple[str, list[Track]]:
        try:
            async with self._session.get(
                ref.embed_url,
                headers={"User-Agent": _USER_AGENT, "Accept-Language": "ko,en;q=0.8"},
                proxy=self._proxy,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status == 404:
                    raise SourceError("스포티파이 링크를 찾을 수 없습니다. 비공개 플레이리스트는 읽을 수 없습니다.")
                if resp.status != 200:
                    raise SourceError(f"스포티파이가 요청을 거부했습니다. (HTTP {resp.status})")
                html = await resp.text()
        except aiohttp.ClientError as exc:
            raise SourceError("스포티파이에 연결하지 못했습니다.") from exc
        return parse_embed_html(html, limit)
