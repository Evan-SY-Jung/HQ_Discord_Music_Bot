"""yt-dlp 로 유튜브(및 일반 링크)의 오디오 스트림과 플레이리스트를 읽는다.

yt-dlp 호출은 블로킹이므로 봇에서는 ``asyncio.to_thread`` 로 감싸서 부른다.
"""

from __future__ import annotations

import logging
from typing import Any

import yt_dlp

from ..config import Config
from ..models import StreamInfo, Track
from . import SourceError

log = logging.getLogger(__name__)

_UNAVAILABLE_TITLES = {"[private video]", "[deleted video]", "[unavailable video]"}


class _QuietLogger:
    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        log.debug("yt-dlp: %s", msg)

    def error(self, msg: str) -> None:
        log.debug("yt-dlp error: %s", msg)


def clean_artist(name: str | None) -> str | None:
    """유튜브 자동 생성 채널 이름의 ' - Topic' 꼬리표를 뗀다."""
    if not name:
        return None
    for suffix in (" - Topic", " - 주제"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return name.strip() or None


def friendly_error(exc: Exception) -> str:
    """yt-dlp 오류를 한국어 안내로 바꾼다."""
    text = str(exc)
    lowered = text.lower()
    if "sign in to confirm" in lowered or "not a bot" in lowered:
        return (
            "유튜브가 이 서버의 IP를 봇으로 의심해 차단했습니다. "
            "README 의 '유튜브 차단 대응' 항목(쿠키 또는 프록시 설정)을 확인해 주세요."
        )
    if "private video" in lowered:
        return "비공개 영상이라 재생할 수 없습니다."
    if "video unavailable" in lowered or "has been removed" in lowered:
        return "삭제되었거나 볼 수 없는 영상입니다."
    if "age" in lowered and ("restricted" in lowered or "confirm your age" in lowered):
        return "연령 제한 영상입니다. 쿠키를 설정해야 재생할 수 있습니다."
    if "not available in your country" in lowered or "geo-restricted" in lowered or "geo restricted" in lowered:
        return "봇 서버가 있는 국가에서는 볼 수 없는 영상입니다."
    if "javascript runtime" in lowered or "js runtime" in lowered:
        return "서버에 JavaScript 런타임(Deno)이 없어 유튜브 음원을 가져올 수 없습니다. README 를 확인해 주세요."
    if "http error 429" in lowered:
        return "유튜브가 요청이 너무 많다며 차단했습니다(429). 잠시 후 다시 시도해 주세요."
    return "음원을 가져오지 못했습니다: " + text.replace("ERROR: ", "")[:200]


class YouTube:
    def __init__(self, config: Config) -> None:
        self._config = config

    def _options(self, **overrides: Any) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "logger": _QuietLogger(),
            "noplaylist": True,
            "skip_download": True,
            "socket_timeout": 15,
            "retries": 2,
            "extractor_retries": 2,
            "format": self._config.ytdlp_format,
            # 유튜브 서명 풀이에 필요한 스크립트는 설치된 yt-dlp-ejs 를 쓴다.
            "js_runtimes": {"deno": {}, "node": {}},
        }
        if self._config.ytdlp_cookies_file:
            opts["cookiefile"] = self._config.ytdlp_cookies_file
        if self._config.ytdlp_proxy:
            opts["proxy"] = self._config.ytdlp_proxy
        opts.update(overrides)
        return opts

    # ---------------------------------------------------------------- stream

    def extract_stream(self, url: str) -> StreamInfo:
        """재생 직전에 실제 오디오 스트림 주소와 코덱 정보를 얻는다(블로킹)."""
        try:
            with yt_dlp.YoutubeDL(self._options()) as ydl:
                info = ydl.extract_info(url, download=False)
        except yt_dlp.utils.DownloadError as exc:
            raise SourceError(friendly_error(exc)) from exc

        if info is None:
            raise SourceError("음원 정보를 가져오지 못했습니다.")
        if info.get("_type") == "playlist":
            entries = [e for e in info.get("entries") or [] if e]
            if not entries:
                raise SourceError("재생할 수 있는 항목이 없습니다.")
            info = entries[0]
        return stream_info_from(info)

    def search_first(self, query: str) -> Track | None:
        """유튜브 일반 검색의 첫 결과(유튜브 뮤직 검색이 실패했을 때의 대비책)."""
        opts = self._options(extract_flat=True, noplaylist=False)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"ytsearch1:{query}", download=False)
        except yt_dlp.utils.DownloadError as exc:
            raise SourceError(friendly_error(exc)) from exc
        for entry in (info or {}).get("entries") or []:
            track = track_from_flat_entry(entry)
            if track:
                return track
        return None

    # -------------------------------------------------------------- playlist

    def extract_playlist(self, url: str, limit: int) -> tuple[str, list[Track]]:
        """플레이리스트의 곡 목록만 빠르게 읽는다(각 곡의 스트림은 재생 직전에 얻는다)."""
        opts = self._options(
            extract_flat="in_playlist",
            noplaylist=False,
            playlist_items=f"1:{limit}",
        )
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except yt_dlp.utils.DownloadError as exc:
            raise SourceError(friendly_error(exc)) from exc

        if info is None:
            raise SourceError("플레이리스트를 읽지 못했습니다.")
        if info.get("_type") != "playlist":
            track = track_from_flat_entry(info)
            return (info.get("title") or "링크", [track] if track else [])

        tracks = [t for t in (track_from_flat_entry(e) for e in info.get("entries") or []) if t]
        return (info.get("title") or "플레이리스트", tracks)


def stream_info_from(info: dict[str, Any]) -> StreamInfo:
    """yt-dlp 결과에서 선택된 오디오 포맷을 꺼낸다."""
    selected = info
    requested = info.get("requested_formats")
    if requested:
        audio = [f for f in requested if (f.get("acodec") or "none") != "none"]
        selected = audio[0] if audio else requested[0]

    url = selected.get("url") or info.get("url")
    if not url:
        raise SourceError("재생할 수 있는 오디오 스트림을 찾지 못했습니다.")

    acodec = selected.get("acodec")
    if acodec in (None, "none"):
        acodec = None
    elif acodec.startswith("mp4a"):
        acodec = "aac"

    abr = selected.get("abr") or selected.get("tbr")
    asr = selected.get("asr")
    headers = selected.get("http_headers") or info.get("http_headers") or {}
    return StreamInfo(
        url=url,
        acodec=acodec,
        abr=float(abr) if abr else None,
        asr=int(asr) if asr else None,
        extractor=(info.get("extractor_key") or info.get("extractor") or "generic"),
        format_id=selected.get("format_id"),
        http_headers={str(k): str(v) for k, v in headers.items()},
        is_live=bool(info.get("is_live")),
        title=info.get("title"),
        uploader=clean_artist(info.get("artist") or info.get("channel") or info.get("uploader")),
        duration=int(info["duration"]) if info.get("duration") else None,
        thumbnail=info.get("thumbnail"),
        video_id=info.get("id") if (info.get("extractor_key") or "").lower() == "youtube" else None,
    )


def track_from_flat_entry(entry: dict[str, Any] | None) -> Track | None:
    """플레이리스트/검색의 항목 하나를 Track 으로 바꾼다. 재생 불가 항목은 None."""
    if not entry:
        return None
    title = (entry.get("title") or "").strip()
    if not title or title.lower() in _UNAVAILABLE_TITLES:
        return None

    ie_key = (entry.get("ie_key") or entry.get("extractor_key") or "").lower()
    video_id = entry.get("id")
    page_url = entry.get("webpage_url") or entry.get("url")
    is_youtube = ie_key == "youtube" or (
        isinstance(page_url, str) and ("youtube.com/watch" in page_url or "youtu.be/" in page_url)
    )

    thumbnails = entry.get("thumbnails") or []
    thumbnail = entry.get("thumbnail") or (thumbnails[-1].get("url") if thumbnails else None)
    duration = entry.get("duration")
    return Track(
        title=title,
        artist=clean_artist(entry.get("artist") or entry.get("channel") or entry.get("uploader")),
        duration=int(duration) if duration else None,
        video_id=video_id if is_youtube and video_id else None,
        page_url=None if is_youtube and video_id else page_url,
        thumbnail=thumbnail,
        origin="youtube" if is_youtube else "url",
    )
