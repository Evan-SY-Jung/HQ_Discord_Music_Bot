"""사용자가 입력한 검색어·링크를 재생할 곡 목록으로 바꾼다."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

from ..config import Config
from ..models import Track
from . import SessionUnavailableError, SourceError
from .spotify import Spotify, is_short_link, parse_ref
from .youtube import YouTube
from .ytmusic import YouTubeMusic

_YOUTUBE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be",
    "youtube-nocookie.com", "www.youtube-nocookie.com",
}
_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


@dataclass(frozen=True)
class Classified:
    kind: str  # search | yt_video | yt_playlist | ytm_album | spotify | spotify_short | url
    value: str


@dataclass
class Resolved:
    tracks: list[Track]
    title: str | None = None  # 플레이리스트·앨범 이름(단일 곡이면 None)
    truncated: bool = False

    @property
    def is_collection(self) -> bool:
        return self.title is not None


def classify(text: str) -> Classified:
    text = text.strip().strip("<>")
    if text.startswith("spotify:") and parse_ref(text):
        return Classified("spotify", text)
    if not re.match(r"^https?://", text, re.IGNORECASE):
        return Classified("search", text)

    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()

    if is_short_link(text):
        return Classified("spotify_short", text)
    if host.endswith("spotify.com"):
        if parse_ref(text):
            return Classified("spotify", text)
        raise SourceError("스포티파이는 곡, 앨범, 플레이리스트 링크만 지원합니다.")

    if host in _YOUTUBE_HOSTS:
        query = parse_qs(parsed.query)
        path = parsed.path.rstrip("/")
        video_id: str | None = None
        if host.endswith("youtu.be"):
            video_id = path.lstrip("/").split("/")[0]
        elif path == "/watch":
            video_id = (query.get("v") or [None])[0]
        elif path.startswith(("/shorts/", "/embed/", "/live/")):
            video_id = path.split("/")[2]

        if video_id and _VIDEO_ID.match(video_id):
            # 영상과 재생목록이 함께 있는 링크는 그 영상 한 곡만 재생한다.
            return Classified("yt_video", video_id)
        if path == "/playlist" and query.get("list"):
            return Classified("yt_playlist", f"https://www.youtube.com/playlist?list={query['list'][0]}")
        if path.startswith("/browse/MPREb"):
            return Classified("ytm_album", path.split("/")[2])
        if path.startswith(("/channel/", "/@", "/c/", "/user/")):
            raise SourceError("채널 링크는 지원하지 않습니다. 곡이나 플레이리스트 링크를 넣어주세요.")
        return Classified("url", text)

    # 임의의 주소를 봇 서버가 대신 열게 되는 것을 막기 위해 지원하는 사이트만 받는다.
    raise SourceError("유튜브, 유튜브 뮤직, 스포티파이 링크만 지원합니다.")


class Resolver:
    def __init__(self, config: Config, youtube: YouTube, ytmusic: YouTubeMusic, spotify: Spotify) -> None:
        self._config = config
        self._youtube = youtube
        self._ytmusic = ytmusic
        self._spotify = spotify

    async def resolve(self, text: str) -> Resolved:
        item = classify(text)
        limit = self._config.max_playlist_tracks

        if item.kind == "search":
            return await self._search(item.value)

        if item.kind == "yt_video":
            # 제목을 알기 위해 지금 음원을 준비하고, 재생할 때 다시 받지 않도록 넣어 둔다.
            url = f"https://www.youtube.com/watch?v={item.value}"
            try:
                before = getattr(self._youtube, "hq_hold", None)
                info = await asyncio.to_thread(self._youtube.fetch, url)
            except SessionUnavailableError:
                if not self._config.youtube_recovery_seconds:
                    raise
                # 로그인 대기 중에도 검증된 영상 ID만 대기열에 남긴다.
                failed = Track(title=item.value, video_id=item.value)
                hold = getattr(self._youtube, "hq_hold", None)
                if isinstance(hold, tuple) and len(hold) == 3 and hold[0] == "network" and hold != before:
                    failed.extra["network_origin"] = (hold[1], "audio")
                return Resolved([failed])
            track = Track(
                title=info.title or "제목 없음",
                artist=info.uploader,
                duration=info.duration,
                video_id=item.value,
                thumbnail=info.thumbnail,
                origin="youtube",
            )
            track.extra["stream"] = (info, time.monotonic())
            return Resolved([track])

        if item.kind == "yt_playlist":
            title, tracks = await asyncio.to_thread(self._youtube.extract_playlist, item.value, limit)
            return self._collection(title, tracks, limit)

        if item.kind == "ytm_album":
            title, tracks = await asyncio.to_thread(self._ytmusic.album_tracks, item.value, limit)
            return self._collection(title, tracks, limit)

        if item.kind in ("spotify", "spotify_short"):
            ref = parse_ref(item.value)
            if item.kind == "spotify_short":
                ref = await self._spotify.resolve_short_link(item.value)
            if ref is None:
                raise SourceError("스포티파이 링크를 해석하지 못했습니다.")
            title, tracks = await self._spotify.fetch(ref, limit)
            if not tracks:
                raise SourceError("스포티파이 링크에서 재생할 곡을 찾지 못했습니다.")
            if ref.kind == "track":
                return Resolved(tracks[:1])
            return self._collection(title, tracks, limit)

        # 유튜브의 그 밖의 주소(클립 등)는 yt-dlp 에 맡긴다.
        title, tracks = await asyncio.to_thread(self._youtube.extract_playlist, item.value, limit)
        if not tracks:
            raise SourceError("이 링크에서 재생할 수 있는 음원을 찾지 못했습니다.")
        if len(tracks) == 1:
            return Resolved(tracks)
        return self._collection(title, tracks, limit)

    async def _search(self, query: str) -> Resolved:
        if not query:
            raise SourceError("검색어를 입력해 주세요.")
        tracks = await asyncio.to_thread(self._ytmusic.search_songs, query, 1)
        if not tracks:
            fallback = await asyncio.to_thread(self._youtube.search_first, query)
            tracks = [fallback] if fallback else []
        if not tracks:
            raise SourceError(f"'{query}' 검색 결과가 없습니다.")
        return Resolved(tracks[:1])

    @staticmethod
    def _collection(title: str, tracks: list[Track], limit: int) -> Resolved:
        if not tracks:
            raise SourceError("플레이리스트에 재생할 수 있는 곡이 없습니다.")
        return Resolved(tracks[:limit], title=title, truncated=len(tracks) >= limit)
