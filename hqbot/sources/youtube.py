"""yt-dlp 로 유튜브(및 일반 링크)의 오디오 스트림과 플레이리스트를 읽는다.

yt-dlp 호출은 블로킹이므로 봇에서는 ``asyncio.to_thread`` 로 감싸서 부른다.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass, replace
from typing import Any, Iterable
from urllib.parse import parse_qs, urlsplit

import yt_dlp

from ..cache import AudioCache
from ..config import Config
from ..models import StreamInfo, Track
from . import RouteBlockedError, SessionUnavailableError, SourceError
from .cookies import CookieStore
from .routes import Route, RouteBook, build_routes, classify_error

log = logging.getLogger(__name__)

_UNAVAILABLE_TITLES = {"[private video]", "[deleted video]", "[unavailable video]"}
# 우회 클라이언트용 포맷: ffmpeg 가 바로 열 수 있는 일반 https 스트림을 우선한다.
FALLBACK_FORMAT = "bestaudio[protocol=https]/best[protocol=https]/bestaudio/best"
# 유튜브 뮤직 프리미엄 전용 256kbps 음원: 774(Opus), 141(AAC)
PREMIUM_FORMAT = "774/141"
# 같은 영상의 첫 응답에서 프리미엄 → 일반 오디오 → 오디오가 포함된 영상 순으로 고른다.
PLAYBACK_FORMAT = f"{PREMIUM_FORMAT}/251/140/bestaudio/best"
PREMIUM_FORMAT_IDS = ("774", "141")
PREMIUM_MISSES_BEFORE_PAUSE = 5
PREMIUM_PAUSE_SECONDS = 6 * 3600


@dataclass(frozen=True)
class _PremiumCheck:
    """확인하지 못한 경우와 해당 영상에 포맷이 없는 경우를 구별한다."""

    stream: tuple[dict[str, Any], Route] | None = None
    format_missing: bool = False


class _QuietLogger:
    def __init__(self, owner: "YouTube | None" = None) -> None:
        self._owner = owner
        self.jar = owner.cookies.jar if owner and owner.cookies else None

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        if self._owner is not None and "cookies are no longer valid" in msg:
            self._owner._lost_login(self.jar)

    def error(self, msg: str) -> None:
        pass  # 원문에는 서명된 주소나 로그인 정보가 포함될 수 있다.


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
            "유튜브가 로그인 또는 봇 확인을 요구했습니다. "
            "README 의 '유튜브 차단 대응' 항목을 확인해 주세요."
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
    def __init__(self, config: Config, *, persist_cookies: bool = True) -> None:
        self._config = config
        self._guard = config.youtube_session_guard
        self._lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._session = 1
        self._attempts = 0
        self._cooldown_until = 0.0
        self._loaded_at = time.monotonic()
        self._last_hq: float | None = None
        self.routes: RouteBook = build_routes(
            list(config.route_order), config.ytdlp_proxy, config.warp_proxy, config.route_cooldown
        )
        self.cookies_expired = False
        self._lost_response: tuple[int, int] | None = None
        self._response_retry_used = False
        # 여러 yt-dlp 실행이 쿠키 하나를 같이 쓰게 한다(동시에 저장하다 서로 덮어쓰지 않도록).
        self.cookies = (
            CookieStore(config.ytdlp_cookies_file, persist=persist_cookies)
            if config.ytdlp_cookies_file else None
        )
        self.cache = AudioCache(config.cache_dir, config.cache_max_mb * 1024 * 1024)
        self._premium_misses = 0
        self._premium_paused_until = 0.0
        # 프리미엄 음원을 한 번이라도 받았으면 계정은 프리미엄이다. 그 뒤의 실패는 그 영상에
        # 프리미엄 음원이 없는 것(일반 업로드, 커버 등)이므로 시도를 멈출 이유가 아니다.
        self._premium_confirmed = False
        if self._guard and self.cookies and not self.cookies.has_login():
            self._lost_login(self.cookies.jar, "load")

    def _lost_login(self, jar: object, reason: str = "warning") -> None:
        with self._state_lock:
            if self.cookies and jar is not self.cookies.jar:
                return  # 이전 로그인에 대한 뒤늦은 경고
            loss = getattr(jar, "response_loss", None)
            if self._config.youtube_recovery_seconds:
                self._lost_response = (id(jar), getattr(jar, "response_restores", 0)) if loss else None
            if not self.cookies_expired:
                self.cookies_expired = True
                now = time.monotonic()
                log.warning(
                    "유튜브 인증 쿠키 확인 불가 session=%d reason=%s loaded_s=%d attempts=%d last_hq_s=%s%s",
                    self._session, "response" if loss else reason,
                    now - self._loaded_at, self._attempts,
                    int(now - self._last_hq) if self._last_hq is not None else "none",
                    f" LOGIN_INFO={loss[0]} SID={loss[1]}" if loss else "",
                )

    def _ensure_login(self) -> None:
        if not self._guard:
            return
        with self._state_lock:
            if self.cookies and not self.cookies.has_login():
                self._lost_login(self.cookies.jar, "local_check")
            elif self.cookies and self.cookies_expired and self._lost_response and not self._response_retry_used:
                jar = self.cookies.jar
                lost_jar, before = self._lost_response
                if (id(jar) == lost_jar and getattr(jar, "response_restores", 0) > before
                        and getattr(jar, "response_loss", None) is None):
                    # 고음질 다운로드 성공 전까지 한 번만 대기를 해제한다. 계정 승인이나 음질 성공은 별도로 확인한다.
                    self._response_retry_used = True
                    self.cookies_expired = False
                    self._lost_response = None
                    log.info("유튜브 응답에서 인증 항목 복원 session=%d 확인 대기", self._session)
            if not self.cookies or self.cookies_expired:
                raise SessionUnavailableError("유튜브 로그인 세션을 확인할 수 없습니다. 쿠키 파일을 확인해 주세요.")
        if time.monotonic() < self._cooldown_until:
            raise SessionUnavailableError("유튜브의 확인 요청 또는 요청 제한으로 재생을 잠시 보류합니다.")

    def session_ready(self) -> bool:
        """대기 중에는 로컬 파일과 시간만 확인한다. 네트워크로 로그인 시험을 하지 않는다."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            self._refresh_cookies()
            self._ensure_login()
            return True
        except SourceError:
            return False
        finally:
            self._lock.release()

    @property
    def premium_enabled(self) -> bool:
        """프리미엄 음원을 먼저 시도할지. 프리미엄 계정의 쿠키가 있어야 의미가 있다."""
        return bool(self._config.ytmusic_premium and self._config.ytdlp_cookies_file)

    @property
    def _premium_ready(self) -> bool:
        return (
            self.premium_enabled
            and not self.cookies_expired
            and time.monotonic() >= self._premium_paused_until
        )

    def _check_login_error(self, exc: Exception) -> None:
        text = str(exc).lower()
        if self.cookies_expired and ("not a bot" in text or "sign in to confirm" in text):
            # 계정 오류에서는 같은 쿠키를 다른 경로와 클라이언트로 반복 전송하지 않는다.
            raise SourceError("유튜브 로그인 세션의 쿠키가 만료되었거나 무효화됐습니다. 새 쿠키로 교체해 주세요.") from exc

    def _check_playback_error(self, exc: Exception, route: Route, source: str) -> None:
        """일반 영상 재생 중 발생한 확인 요청도 곡별 실패로 소모하지 않는다."""
        self._ensure_login()
        text = str(exc).lower()
        limited = "http error 429" in text or "too many requests" in text
        if "not a bot" in text or limited or (
            "sign in to confirm" in text and "confirm your age" not in text
        ):
            self._cooldown_until = time.monotonic() + self._config.route_cooldown
            log.warning("유튜브 인증 요청 보류 session=%d reason=%s route=%s source=%s",
                        self._session, "429" if limited else "challenge", route.name, source)
            raise SessionUnavailableError("유튜브가 추가 확인을 요구하거나 요청을 제한했습니다.") from None
        if "confirm your age" in text or "age-restricted" in text:
            raise SourceError("연령 제한으로 이 영상을 재생할 수 없습니다.") from None
        if classify_error(text) == "video":
            message = friendly_error(exc)
            if message.startswith("음원을 가져오지 못했습니다"):
                message = "이 영상은 현재 재생할 수 없습니다."
            raise SourceError(message) from None

    def _try_premium(
        self, url: str, avoid: Iterable[str], download: bool, *, upgrade_only: bool = False
    ) -> _PremiumCheck:
        """보호 모드에서는 같은 응답에 있는 일반 음원도 쓴다. 기존 파일의 승급은 고음질만 확인한다."""
        video_id = video_id_from_url(url)
        if video_id:
            self._ensure_login()
        if not self._premium_ready or not video_id:
            return _PremiumCheck()
        route = self.routes.ordered(avoid)[0]
        self._attempts += 1
        try:
            info = self._run(
                route,
                f"https://music.youtube.com/watch?v={video_id}",
                download,
                account=True,
                format=PLAYBACK_FORMAT if self._guard and not upgrade_only else PREMIUM_FORMAT,
                extractor_args={"youtube": {"player_client": ["web_music"], "formats": ["missing_pot"]}},
                retries=1,
                extractor_retries=0,
            )
        except yt_dlp.utils.DownloadError as exc:
            if self._guard:
                self._check_playback_error(exc, route, "music")
                text = str(exc).lower()
                if "http error 403" in text:
                    log.warning("유튜브 음원 접근 거부 session=%d route=%s http=403", self._session, route.name)
                    return _PremiumCheck()
                if any(marker in text for marker in (
                    "requested format is not available", "no video formats found", "no formats found",
                    "not available on music", "not available on youtube music", "video unavailable",
                )):
                    return _PremiumCheck(format_missing=True)
            self._check_login_error(exc)
            if "requested format is not available" not in str(exc).lower():
                # 일시적인 오류는 포맷 부재로 기록하거나 계정 실패 횟수에 넣지 않는다.
                log.debug("프리미엄 음원 확인 실패 (%s)", video_id)
                return _PremiumCheck()
            if self._premium_confirmed:
                return _PremiumCheck(format_missing=True)
            self._premium_misses += 1
            if self._premium_misses >= PREMIUM_MISSES_BEFORE_PAUSE:
                self._premium_paused_until = time.monotonic() + PREMIUM_PAUSE_SECONDS
                self._premium_misses = 0
                log.warning(
                    "프리미엄 음원을 연달아 받지 못해 6시간 동안 일반 음원만 사용합니다. "
                    "쿠키의 계정이 유튜브 프리미엄인지, 쿠키가 만료되지 않았는지 확인해 주세요."
                )
            return _PremiumCheck(format_missing=True)
        if self._guard and info:
            _require_video(info, video_id)
        if not info or str(info.get("format_id")) not in PREMIUM_FORMAT_IDS:
            self._ensure_login()
            if self._guard and not upgrade_only:
                if info and info.get("format_id") and info.get("acodec") not in (None, "none"):
                    return _PremiumCheck(stream=(info, route), format_missing=True)
                return _PremiumCheck(format_missing=True)
            return _PremiumCheck()
        return _PremiumCheck(stream=(info, route))

    def _record_playback(self, stream: StreamInfo, route: Route, source: str) -> None:
        hq = str(stream.format_id) in PREMIUM_FORMAT_IDS
        if hq:
            self._premium_misses = 0
            self._premium_confirmed = True
        if not self._guard:
            return
        now = time.monotonic()
        if hq and stream.local:
            self._last_hq = now
            if not self.cookies_expired:
                self._response_retry_used = False
        fmt = str(stream.format_id)
        log.info("유튜브 %s session=%d loaded_s=%d attempt=%d route=%s format=%s download=%s source=%s",
                 "프리미엄" if hq else "일반 음원", self._session, now - self._loaded_at,
                 self._attempts, route.name, fmt if re.fullmatch(r"[\w-]{1,24}", fmt) else "other",
                 stream.local, source)

    def _options(self, route: Route | None = None, *, account: bool = False, **overrides: Any) -> dict[str, Any]:
        use_session = not self._guard or account
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "logger": _QuietLogger(self if use_session else None),
            "noplaylist": True,
            "skip_download": True,
            "socket_timeout": 15,
            "retries": 2,
            "extractor_retries": 2,
            "format": self._config.ytdlp_format,
            # 유튜브 서명 풀이에 필요한 스크립트는 설치된 yt-dlp-ejs 를 쓴다.
            "js_runtimes": {"deno": {}, "node": {}},
        }
        if route is not None and route.proxy:
            opts["proxy"] = route.proxy
        if use_session and self._config.ytdlp_cookies_file:
            opts["cookiefile"] = self._config.ytdlp_cookies_file
        opts.update(overrides)
        if self._guard:
            opts.update(retries=0, extractor_retries=0)
        return opts

    def _open(self, opts: dict[str, Any]) -> Any:
        """yt-dlp 실행을 만들고, 쿠키가 있으면 공용 쿠키 저장소를 쓰게 한다."""
        ydl = yt_dlp.YoutubeDL(opts)
        if self.cookies is not None and opts.get("cookiefile"):
            opts["logger"].jar = self.cookies.attach(ydl)
        return ydl

    def _refresh_cookies(self) -> None:
        """쿠키 파일이 새것으로 바뀌었으면 다시 읽고, 만료 표시와 프리미엄 쉬기를 풀어 준다."""
        if self.cookies is None:
            return
        with self._state_lock:
            try:
                if not self.cookies.refresh():
                    return
            except (OSError, UnicodeError):
                error = SessionUnavailableError if self._guard else SourceError
                raise error("유튜브 쿠키 파일을 읽지 못했습니다. 파일 교체가 끝난 뒤 다시 시도해 주세요.") from None
            self._session += 1
            self._attempts = 0
            self._loaded_at = time.monotonic()
            self._last_hq = None
            # 파일 교체는 서비스의 추가 확인 및 요청 제한 대기 시간을 줄이지 않는다.
            self.cookies_expired = False
            self._lost_response = None
            self._response_retry_used = False
            self._premium_confirmed = False
            self._premium_misses = 0
            self._premium_paused_until = 0.0
            self.cache.reset_premium_checks()

    def _should_stream(self, raw: dict[str, Any]) -> bool:
        """내려받지 않고 바로 스트리밍해야 하는 경우(실시간 방송, 아주 긴 영상)."""
        if raw.get("is_live") or raw.get("live_status") in ("is_live", "is_upcoming"):
            return True
        duration = raw.get("duration")
        return bool(duration and duration > self._config.max_download_minutes * 60)

    def _run(self, route: Route, target: str, download: bool, **overrides: Any) -> dict[str, Any] | None:
        """yt-dlp 를 한 번 실행한다. download=True 면 같은 세션에서 파일까지 내려받는다.

        추출과 내려받기를 한 세션에서 하면 yt-dlp 가 유튜브에 맞는 방식(범위 요청 등)으로
        받아 주므로, 스트림 주소를 ffmpeg 로 직접 열 때 나던 403 을 피할 수 있다.
        """
        # 보호 모드에서 일반 조회는 로그인 저장소에 접근하지 않는다.
        if not self._guard:
            self._refresh_cookies()
        if not download:
            with self._open(self._options(route, **overrides)) as ydl:
                return ydl.extract_info(target, download=False)

        opts = self._options(
            route,
            skip_download=False,
            outtmpl={"default": str(self.cache.directory / "%(id)s.%(format_id)s.%(ext)s")},
            noprogress=True,
            overwrites=True,
            **overrides,
        )
        with self._open(opts) as ydl:
            raw = ydl.extract_info(target, download=False, process=False)
            if raw is None:
                return None
            if self._guard and (expected := video_id_from_url(target)):
                _require_video(raw, expected)
            try:
                return ydl.process_ie_result(raw, download=not self._should_stream(raw))
            except yt_dlp.utils.DownloadError:
                raise
            except yt_dlp.utils.YoutubeDLError as exc:
                # extract_info 와 달리 처리 단계의 오류(예: 요청한 포맷이 없음)는 DownloadError 로
                # 감싸지지 않고 그대로 올라온다. 호출하는 쪽이 한 가지로 처리할 수 있게 맞춘다.
                raise yt_dlp.utils.DownloadError(f"ERROR: {exc}") from exc

    def _extract(
        self, target: str, avoid: Iterable[str] = (), download: bool = False,
        *, playback: bool = False, **overrides: Any
    ) -> tuple[dict[str, Any], Route]:
        """경로를 차례로 바꿔가며 yt-dlp 를 실행한다. 영상 자체의 문제면 바로 멈춘다."""
        first_route_error: Exception | None = None
        last_error: Exception | None = None
        for route in self.routes.ordered(avoid):
            try:
                info = self._run(route, target, download, **overrides)
            except yt_dlp.utils.DownloadError as exc:
                if playback and self._guard:
                    self._check_playback_error(exc, route, "watch")
                    # 인증 요청의 원문에는 서명된 URL이 들어갈 수 있다.
                    if overrides.get("account"):
                        log.warning("유튜브 일반 영상 요청 실패 session=%d route=%s", self._session, route.name)
                        raise SourceError("이 영상의 재생 가능한 오디오를 가져오지 못했습니다.") from None
                self._check_login_error(exc)
                kind = classify_error(str(exc))
                if kind == "video":
                    raise SourceError(friendly_error(exc)) from exc
                last_error = exc
                if kind == "route":
                    first_route_error = first_route_error or exc
                    self.routes.mark_blocked(route.name, str(exc)[:200])
                    log.warning("유튜브 경로 '%s' 차단됨: %s", route.label, str(exc)[:120])
                else:
                    log.warning("유튜브 경로 '%s' 에서 오류: %s", route.label, str(exc)[:160])
                continue
            if info is None:
                last_error = SourceError("음원 정보를 가져오지 못했습니다.")
                continue
            self.routes.mark_ok(route.name)
            return info, route

        error = first_route_error or last_error or SourceError("음원 정보를 가져오지 못했습니다.")
        if isinstance(error, SourceError):
            raise error
        message = friendly_error(error)
        if first_route_error is None:
            raise SourceError(message) from error
        if len(self.routes) > 1:
            message += f" (시도한 경로: {', '.join(r.label for r in self.routes.ordered(avoid))})"
        if self.cookies_expired:
            message += " 설정한 쿠키가 만료되었습니다. 새로 내보내서 교체해 주세요."
        raise RouteBlockedError(message) from error

    def _extract_with_fallback_clients(
        self, url: str, avoid: Iterable[str] = (), download: bool = False
    ) -> tuple[dict[str, Any], Route] | None:
        """마지막 수단: 차단이 덜한 다른 유튜브 클라이언트로 시도한다.

        이 클라이언트들은 고음질 오디오 전용 포맷을 주지 않아 음질이 낮다(보통 AAC 96kbps 안팎).
        재생이 아예 안 되는 것보다는 낫기 때문에 모든 경로가 막혔을 때만 쓴다.
        """
        for route in self.routes.ordered(avoid):
            for client in self._config.fallback_clients:
                try:
                    info = self._run(
                        route,
                        url,
                        download,
                        format=FALLBACK_FORMAT,
                        extractor_args={"youtube": {"player_client": [client]}},
                        retries=1,
                        extractor_retries=0,
                    )
                except yt_dlp.utils.DownloadError as exc:
                    self._check_login_error(exc)
                    log.debug("우회 클라이언트 %s (%s) 실패: %s", client, route.label, str(exc)[:120])
                    continue
                if info and (info.get("url") or info.get("requested_formats") or info.get("requested_downloads")):
                    log.warning("모든 경로가 막혀 우회 클라이언트 '%s' (%s) 로 재생합니다(음질 낮음)", client, route.label)
                    return info, route
        return None

    # ---------------------------------------------------------------- stream

    def fetch(self, url: str, avoid: Iterable[str] = ()) -> StreamInfo:
        """재생할 음원을 준비한다(블로킹). 보관된 파일 → 내려받기 → (방송·긴 영상은) 스트리밍 순."""
        # 미리 받기와 다른 서버에서 같은 곡을 동시에 요청해도 두 번째 요청은 캐시를 다시 본다.
        with self._lock if self._guard else nullcontext():
            return self._fetch(url, avoid)

    def _fetch(self, url: str, avoid: Iterable[str]) -> StreamInfo:
        video_id = video_id_from_url(url)
        try:
            self._refresh_cookies()
        except SourceError:
            cached = self.cache.lookup(video_id)
            if cached is not None:
                return cached
            raise
        cached = self.cache.lookup(video_id)
        if cached and (
            not self._premium_ready or str(cached.format_id) in PREMIUM_FORMAT_IDS or cached.premium_tried
        ):
            return cached
        try:
            info = self.extract_stream(url, avoid, download=True, cached=cached)
        except SourceError:
            if cached and os.path.isfile(cached.url):
                return cached
            raise
        if info.local and info is not cached:
            self.cache.store(info)
            self.cache.evict()
        return info

    def extract_stream(
        self, url: str, avoid: Iterable[str] = (), download: bool = False, *, cached: StreamInfo | None = None
    ) -> StreamInfo:
        """오디오 스트림 정보를 얻는다(블로킹). download=True 면 파일로 내려받아 그 경로를 돌려준다."""
        with self._lock if self._guard else nullcontext():
            self._refresh_cookies()
            return self._select_stream(url, avoid, download, cached)

    def _select_stream(
        self, url: str, avoid: Iterable[str], download: bool, cached: StreamInfo | None
    ) -> StreamInfo:
        video_id = video_id_from_url(url)
        upgrade = cached is not None and os.path.isfile(cached.url)
        premium = self._try_premium(url, avoid, download, upgrade_only=upgrade)
        degraded = False
        if premium.stream is not None:
            info, route = premium.stream
        elif cached and upgrade:
            # 재확인에 실패해도 이미 보유한 일반 음원을 다시 내려받지 않는다.
            if premium.format_missing and not self.cookies_expired and not cached.degraded:
                return replace(cached, premium_tried=True)
            return cached
        else:
            try:
                account = bool(self._guard and video_id and self._config.youtube_standard_auth and premium.format_missing)
                if self._guard and video_id:
                    log.info("유튜브 일반 영상 조회 session=%d reason=%s account=%s", self._session,
                             "music_missing" if premium.format_missing else "music_error", account)
                if account:
                    # 고정된 호스트와 검증된 ID만 사용한다. 사용자 링크의 쿼리 등은 전달하지 않는다.
                    self._ensure_login()
                    info, route = self._extract(
                        f"https://www.youtube.com/watch?v={video_id}", avoid, download,
                        playback=True, account=True, format=PLAYBACK_FORMAT,
                    )
                else:
                    info, route = self._extract(url, avoid, download, playback=bool(video_id))
            except RouteBlockedError:
                found = (
                    self._extract_with_fallback_clients(url, avoid, download)
                    if self._config.fallback_clients
                    else None
                )
                if found is None:
                    raise
                info, route = found
                degraded = True
        if self._guard and video_id:
            _require_video(info, video_id)
        if info.get("_type") == "playlist":
            entries = [e for e in info.get("entries") or [] if e]
            if not entries:
                raise SourceError("재생할 수 있는 항목이 없습니다.")
            info = entries[0]
        stream = stream_info_from(info)
        if premium.stream is not None or (self._guard and video_id):
            self._record_playback(stream, route, "music" if premium.stream is not None else "watch")
        return replace(
            stream,
            route=route.name,
            proxy=route.proxy,
            degraded=degraded,
            premium_tried=(premium.stream is not None or premium.format_missing) and not self.cookies_expired,
        )

    def search_first(self, query: str) -> Track | None:
        """유튜브 일반 검색의 첫 결과(유튜브 뮤직 검색이 실패했을 때의 대비책)."""
        info, _ = self._extract(f"ytsearch1:{query}", extract_flat=True, noplaylist=False)
        for entry in info.get("entries") or []:
            track = track_from_flat_entry(entry)
            if track:
                return track
        return None

    # -------------------------------------------------------------- playlist

    def extract_playlist(self, url: str, limit: int) -> tuple[str, list[Track]]:
        """플레이리스트의 곡 목록만 빠르게 읽는다(각 곡의 스트림은 재생 직전에 얻는다)."""
        info, _ = self._extract(
            url, extract_flat="in_playlist", noplaylist=False, playlist_items=f"1:{limit}"
        )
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

    # 내려받은 경우에는 주소 대신 파일 경로를 쓴다.
    filepath = None
    size = None
    for item in info.get("requested_downloads") or []:
        candidate = item.get("filepath")
        if candidate and os.path.isfile(candidate):
            filepath, size = candidate, os.path.getsize(candidate)
            break

    url = filepath or selected.get("url") or info.get("url")
    if not url:
        raise SourceError("재생할 수 있는 오디오 스트림을 찾지 못했습니다.")

    acodec = selected.get("acodec")
    if acodec in (None, "none"):
        acodec = None
    elif acodec.startswith("mp4a"):
        acodec = "aac"

    # 영상이 함께 든 포맷의 tbr 은 영상까지 합친 값이라 오디오 비트레이트로 쓸 수 없다.
    audio_only = (selected.get("vcodec") or "none") == "none"
    abr = selected.get("abr") or (selected.get("tbr") if audio_only else None)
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
        local=filepath is not None,
        size=size,
    )


_WATCH_ID = re.compile(r"[A-Za-z0-9_-]{11}")


def video_id_from_url(url: str | None) -> str | None:
    try:
        parsed = urlsplit(url or "")
        if parsed.scheme not in ("http", "https") or parsed.username is not None:
            return None
        host = parsed.hostname
    except ValueError:
        return None
    if host in ("youtu.be", "www.youtu.be"):
        candidate = parsed.path.strip("/")
    elif host in ("youtube.com", "www.youtube.com", "music.youtube.com", "m.youtube.com") and (
        parsed.path.rstrip("/") == "/watch"
    ):
        ids = parse_qs(parsed.query, keep_blank_values=True).get("v", [])
        candidate = ids[0] if len(ids) == 1 else ""
    else:
        return None
    return candidate if _WATCH_ID.fullmatch(candidate) else None


def _require_video(info: dict[str, Any], expected: str) -> None:
    if info.get("_type", "video") != "video" or info.get("id") != expected:
        raise SourceError("요청한 영상과 응답의 영상이 달라 재생을 중단했습니다.")
    if info.get("availability") in {"private", "subscriber_only", "needs_auth"}:
        raise SourceError("비공개 영상 또는 시청 권한이 제한된 영상입니다.")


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
