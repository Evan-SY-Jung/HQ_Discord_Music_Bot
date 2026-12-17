"""유튜브 뮤직 검색, 앨범, 자동 재생용 라디오.

일반 유튜브 검색 대신 유튜브 뮤직의 '노래' 결과를 쓰면 뮤직비디오가 아닌
음원(앨범 마스터)이 재생되어 인트로·효과음 없이 깨끗하게 들을 수 있다.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from typing import Any

from ytmusicapi import YTMusic

from ..config import Config
from ..models import Track
from . import SourceError

log = logging.getLogger(__name__)

_SUPPORTED_LANGUAGES = {
    "ar", "cs", "de", "en", "es", "fr", "hi", "it", "ja", "ko", "nl", "pt", "ru", "tr", "ur", "zh_CN", "zh_TW",
}
_NOISE = re.compile(
    r"\s*[\(\[][^\)\]]*(official|video|audio|lyrics?|mv|m/v|remaster(ed)?|feat\.?|ft\.?|prod\.?|가사|뮤직비디오)[^\)\]]*[\)\]]",
    re.IGNORECASE,
)


def normalize(text: str | None) -> str:
    """비교용으로 괄호 속 꼬리표, 기호, 대소문자를 정리한다."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text)
    text = _NOISE.sub("", text)
    text = re.sub(r"[^\w\s]", " ", text.lower())
    return re.sub(r"\s+", " ", text).strip()


def _overlap(a: str, b: str) -> float:
    """두 문자열의 단어 겹침 비율(0~1)."""
    words_a, words_b = set(normalize(a).split()), set(normalize(b).split())
    if not words_a or not words_b:
        return 0.0
    return len(words_a & words_b) / max(len(words_a), len(words_b))


def score_candidate(
    candidate: Track,
    *,
    title: str,
    artist: str | None,
    duration: int | None,
) -> float:
    """찾는 곡과 검색 결과가 얼마나 같은 곡인지 점수를 매긴다(높을수록 좋음)."""
    score = 3.0 * _overlap(candidate.title, title)
    if artist and candidate.artist:
        score += 2.0 * _overlap(candidate.artist, artist)
    if duration and candidate.duration:
        diff = abs(candidate.duration - duration)
        if diff <= 2:
            score += 2.0
        elif diff <= 5:
            score += 1.5
        elif diff <= 15:
            score += 0.5
        elif diff > 45:
            score -= 2.0  # 라이브·리믹스·확장판일 가능성이 높다

    wanted = normalize(title)
    got = normalize(candidate.title)
    for marker in ("live", "remix", "cover", "karaoke", "instrumental", "sped up", "slowed", "nightcore", "inst"):
        if marker in got.split() and marker not in wanted.split():
            score -= 1.5
    return score


def _artists(item: dict[str, Any]) -> str | None:
    names = [a.get("name") for a in item.get("artists") or [] if a.get("name")]
    return ", ".join(names) or None


def _thumbnail(item: dict[str, Any]) -> str | None:
    thumbs = item.get("thumbnails") or item.get("thumbnail") or []
    if isinstance(thumbs, dict):
        thumbs = thumbs.get("thumbnails") or []
    return thumbs[-1].get("url") if thumbs else None


def _parse_length(text: str | None) -> int | None:
    if not text:
        return None
    try:
        parts = [int(p) for p in text.split(":")]
    except ValueError:
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds


def track_from_item(item: dict[str, Any], origin: str = "ytmusic") -> Track | None:
    video_id = item.get("videoId")
    title = item.get("title")
    if not video_id or not title:
        return None
    duration = item.get("duration_seconds") or _parse_length(item.get("duration") or item.get("length"))
    return Track(
        title=title,
        artist=_artists(item),
        duration=int(duration) if duration else None,
        video_id=video_id,
        thumbnail=_thumbnail(item),
        origin=origin,
    )


class YouTubeMusic:
    def __init__(self, config: Config) -> None:
        self._config = config
        self._client: YTMusic | None = None

    @property
    def client(self) -> YTMusic:
        if self._client is None:
            language = self._config.ytmusic_language
            if language not in _SUPPORTED_LANGUAGES:
                language = "en"
            proxies = None
            if self._config.ytdlp_proxy:
                proxies = {"http": self._config.ytdlp_proxy, "https": self._config.ytdlp_proxy}
            self._client = YTMusic(language=language, proxies=proxies)
        return self._client

    # ----------------------------------------------------------------- search

    def search_songs(self, query: str, limit: int = 5) -> list[Track]:
        """'노래' 결과를 먼저, 없으면 '동영상' 결과를 돌려준다(블로킹)."""
        for kind in ("songs", "videos"):
            try:
                items = self.client.search(query, filter=kind, limit=limit)
            except Exception as exc:  # ytmusicapi 는 여러 종류의 예외를 던진다
                log.warning("유튜브 뮤직 검색 실패 (%s, %s): %s", kind, query, exc)
                continue
            tracks = [t for t in (track_from_item(i) for i in items[:limit]) if t]
            if tracks:
                return tracks
        return []

    def find_match(self, title: str, artist: str | None, duration: int | None) -> Track | None:
        """스포티파이 곡처럼 제목·아티스트만 아는 곡을 유튜브 뮤직에서 찾는다(블로킹)."""
        query = f"{artist} {title}".strip() if artist else title
        candidates = self.search_songs(query, limit=5)
        if not candidates:
            return None
        return max(
            candidates,
            key=lambda c: score_candidate(c, title=title, artist=artist, duration=duration),
        )

    # ------------------------------------------------------------------ album

    def album_tracks(self, browse_id: str, limit: int) -> tuple[str, list[Track]]:
        """music.youtube.com/browse/MPREb_... 형태의 앨범 링크(블로킹)."""
        try:
            album = self.client.get_album(browse_id)
        except Exception as exc:
            raise SourceError("유튜브 뮤직 앨범을 읽지 못했습니다.") from exc
        album_thumb = _thumbnail(album)
        album_artist = _artists(album)
        tracks: list[Track] = []
        for item in (album.get("tracks") or [])[:limit]:
            track = track_from_item(item)
            if track:
                track.thumbnail = track.thumbnail or album_thumb
                track.artist = track.artist or album_artist
                tracks.append(track)
        return (album.get("title") or "앨범", tracks)

    # --------------------------------------------------------------- autoplay

    def radio(self, video_id: str, limit: int = 25) -> list[Track]:
        """주어진 곡과 비슷한 곡 목록. 자동 재생에 쓴다(블로킹)."""
        try:
            result = self.client.get_watch_playlist(videoId=video_id, radio=True, limit=limit)
        except Exception as exc:
            log.warning("자동 재생 목록을 가져오지 못했습니다 (%s): %s", video_id, exc)
            return []
        tracks = []
        for item in result.get("tracks") or []:
            track = track_from_item(item, origin="autoplay")
            if track and track.video_id != video_id:
                tracks.append(track)
        return tracks
