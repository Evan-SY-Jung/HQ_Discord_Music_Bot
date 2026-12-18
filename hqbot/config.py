"""환경 변수(.env)에서 읽어오는 봇 설정."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# 디스코드 음성 채널 비트레이트의 최대치(부스트 레벨 3).
DISCORD_MAX_KBPS = 384


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"환경 변수 {name} 값은 정수여야 합니다: {raw!r}") from exc


def _str(name: str) -> str | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    raw = raw.strip()
    return raw or None


def _dashboard_url() -> str | None:
    """DASHBOARD_URL(직접 지정) 또는 DASHBOARD_DOMAIN(https 로 만든다)."""
    url = _str("DASHBOARD_URL")
    if url:
        url = url.rstrip("/")
        if not (url.startswith("https://") or url.startswith("http://localhost") or url.startswith("http://127.0.0.1")):
            raise RuntimeError("DASHBOARD_URL 은 https:// 주소여야 합니다(로컬 테스트용 http://localhost 만 예외).")
        return url
    domain = _str("DASHBOARD_DOMAIN")
    if not domain:
        return None
    domain = domain.removeprefix("https://").removeprefix("http://").strip("/")
    if "/" in domain or not domain:
        raise RuntimeError("DASHBOARD_DOMAIN 에는 music.example.com 처럼 주소만 넣어 주세요.")
    return f"https://{domain}"


@dataclass(frozen=True)
class Config:
    token: str
    dev_guild_id: int | None
    max_bitrate_kbps: int
    auto_raise_channel_bitrate: bool
    message_content_intent: bool
    idle_timeout: int
    max_playlist_tracks: int
    max_queue_size: int
    data_dir: Path
    log_level: str
    ytdlp_format: str
    ytdlp_cookies_file: str | None
    ytdlp_proxy: str | None
    warp_proxy: str | None
    route_order: tuple[str, ...]
    route_cooldown: int
    fallback_clients: tuple[str, ...]
    cache_max_mb: int
    ytmusic_premium: bool
    max_download_minutes: int
    ytmusic_language: str
    # 웹 대시보드. dashboard_url 이 있으면 켜진다.
    dashboard_url: str | None = None
    dashboard_guild_id: int | None = None
    discord_client_id: int | None = None  # 비워 두면 봇의 애플리케이션 ID
    discord_client_secret: str | None = None
    web_host: str = "127.0.0.1"
    web_port: int = 8080
    youtube_session_guard: bool = False
    youtube_recovery_seconds: int = 0
    youtube_standard_auth: bool = False

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def dashboard_enabled(self) -> bool:
        return bool(self.dashboard_url)

    def dashboard_problems(self) -> list[str]:
        """대시보드를 켜는 데 빠진 설정."""
        problems = []
        if not self.discord_client_secret:
            problems.append("DISCORD_CLIENT_SECRET 이 비어 있습니다")
        if not self.dashboard_guild_id:
            problems.append("DASHBOARD_GUILD_ID(또는 DEV_GUILD_ID)가 비어 있습니다")
        return problems

    @classmethod
    def from_env(cls, *, require_token: bool = True) -> "Config":
        load_dotenv()
        token = _str("DISCORD_TOKEN") or ""
        if require_token and not token:
            raise RuntimeError(
                "DISCORD_TOKEN 이 설정되지 않았습니다. .env.example 을 .env 로 복사한 뒤 봇 토큰을 넣어주세요."
            )

        max_kbps = _int("MAX_BITRATE_KBPS", DISCORD_MAX_KBPS)
        max_kbps = max(8, min(max_kbps, DISCORD_MAX_KBPS))

        cookies = _str("YTDLP_COOKIES_FILE")
        if cookies and not Path(cookies).is_file():
            raise RuntimeError(f"YTDLP_COOKIES_FILE 경로에 파일이 없습니다: {cookies}")

        # 유튜브 스트림 주소는 추출한 IP에 묶여 있어 ffmpeg 도 같은 프록시를 거쳐야 하는데,
        # ffmpeg 는 http:// 프록시만 쓸 수 있다.
        proxy = _str("YTDLP_PROXY")
        if proxy and not proxy.lower().startswith("http://"):
            raise RuntimeError("YTDLP_PROXY 는 http://사용자:비밀번호@주소:포트 형식의 HTTP 프록시만 지원합니다.")
        warp_proxy = _str("WARP_PROXY")
        if warp_proxy and not warp_proxy.lower().startswith("http://"):
            raise RuntimeError("WARP_PROXY 는 http://주소:포트 형식의 HTTP 프록시만 지원합니다.")

        order = tuple(
            name.strip().lower()
            for name in (_str("YOUTUBE_ROUTE_ORDER") or "proxy,direct,warp").split(",")
            if name.strip()
        )
        raw_clients = (_str("YTDLP_FALLBACK_CLIENTS") or "web_music,web_embedded,mweb").lower()
        fallback_clients = (
            ()
            if raw_clients in ("off", "none", "false", "0")
            else tuple(c.strip() for c in raw_clients.split(",") if c.strip())
        )
        unknown = [name for name in order if name not in ("proxy", "warp", "direct")]
        if unknown or not order:
            raise RuntimeError(
                "YOUTUBE_ROUTE_ORDER 에는 proxy, warp, direct 만 쉼표로 구분해 넣을 수 있습니다."
            )
        guard = _bool("YOUTUBE_SESSION_GUARD", False)
        standard_auth = _bool("YOUTUBE_STANDARD_AUTH", False)
        if standard_auth and not guard:
            raise RuntimeError("YOUTUBE_STANDARD_AUTH에는 YOUTUBE_SESSION_GUARD가 필요합니다.")
        recovery = _int("YOUTUBE_RECOVERY_SECONDS", 0)
        if recovery and (not guard or not 30 <= recovery <= 86400):
            raise RuntimeError("YOUTUBE_RECOVERY_SECONDS는 보호 모드에서 30~86400초 또는 0(끔)입니다.")
        if guard:
            if not cookies or not _bool("YTMUSIC_PREMIUM", False):
                raise RuntimeError("YOUTUBE_SESSION_GUARD에는 YTMUSIC_PREMIUM과 YTDLP_COOKIES_FILE이 필요합니다.")
            if len(order) != 1 or not {"proxy": proxy, "warp": warp_proxy, "direct": True}[order[0]]:
                raise RuntimeError("YOUTUBE_ROUTE_ORDER에 실제로 설정된 경로 하나만 지정하세요.")
            fallback_clients = ()

        dev_guild = _str("DEV_GUILD_ID")
        dashboard_url = _dashboard_url()
        dashboard_guild = _str("DASHBOARD_GUILD_ID") or dev_guild
        client_id = _str("DISCORD_CLIENT_ID")
        return cls(
            token=token,
            dev_guild_id=int(dev_guild) if dev_guild else None,
            max_bitrate_kbps=max_kbps,
            auto_raise_channel_bitrate=_bool("AUTO_RAISE_CHANNEL_BITRATE", False),
            message_content_intent=_bool("MESSAGE_CONTENT_INTENT", True),
            idle_timeout=max(30, _int("IDLE_TIMEOUT_SECONDS", 300)),
            max_playlist_tracks=max(1, _int("MAX_PLAYLIST_TRACKS", 500)),
            max_queue_size=max(1, _int("MAX_QUEUE_SIZE", 1000)),
            data_dir=Path(_str("DATA_DIR") or "data"),
            log_level=(_str("LOG_LEVEL") or "INFO").upper(),
            # Opus 원본이 있으면 그것을 우선(무변환 전달 가능), 없으면 가장 좋은 오디오.
            ytdlp_format=_str("YTDLP_FORMAT") or "bestaudio[acodec=opus]/bestaudio/best",
            ytdlp_cookies_file=cookies,
            ytdlp_proxy=proxy,
            warp_proxy=warp_proxy,
            route_order=order,
            youtube_session_guard=guard,
            youtube_standard_auth=standard_auth,
            youtube_recovery_seconds=recovery,
            route_cooldown=max(60, _int("ROUTE_COOLDOWN_SECONDS", 1800)),
            fallback_clients=fallback_clients,
            cache_max_mb=max(0, _int("CACHE_MAX_MB", 1024)),
            ytmusic_premium=_bool("YTMUSIC_PREMIUM", False),
            max_download_minutes=max(1, _int("MAX_DOWNLOAD_MINUTES", 30)),
            ytmusic_language=_str("YTMUSIC_LANGUAGE") or "ko",
            dashboard_url=dashboard_url,
            dashboard_guild_id=int(dashboard_guild) if dashboard_guild else None,
            discord_client_id=int(client_id) if client_id else None,
            discord_client_secret=_str("DISCORD_CLIENT_SECRET"),
            web_host=_str("WEB_HOST") or "127.0.0.1",
            web_port=_int("WEB_PORT", 8080),
        )
