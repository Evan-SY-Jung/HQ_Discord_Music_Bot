import pytest

from hqbot.config import Config

ENV_KEYS = [
    "YOUTUBE_STANDARD_AUTH", "YOUTUBE_RECOVERY_SECONDS",
    "DISCORD_TOKEN", "DEV_GUILD_ID", "MAX_BITRATE_KBPS", "AUTO_RAISE_CHANNEL_BITRATE", "MESSAGE_CONTENT_INTENT",
    "IDLE_TIMEOUT_SECONDS", "MAX_PLAYLIST_TRACKS", "MAX_QUEUE_SIZE", "DATA_DIR", "LOG_LEVEL", "YTDLP_FORMAT",
    "YTDLP_COOKIES_FILE", "YTDLP_PROXY", "YTMUSIC_LANGUAGE", "WARP_PROXY", "YOUTUBE_ROUTE_ORDER",
    "ROUTE_COOLDOWN_SECONDS", "YTDLP_FALLBACK_CLIENTS", "YOUTUBE_SESSION_GUARD", "YTMUSIC_PREMIUM",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)  # 실제 .env 를 읽지 않도록


def test_defaults(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "t")
    config = Config.from_env()
    assert config.max_bitrate_kbps == 384
    assert config.auto_raise_channel_bitrate is False
    assert config.message_content_intent is True
    assert config.ytdlp_format.startswith("bestaudio[acodec=opus]")
    assert config.dev_guild_id is None
    assert not config.youtube_session_guard
    assert not config.youtube_standard_auth


def test_session_guard_requires_a_single_configured_route(monkeypatch, tmp_path):
    monkeypatch.setenv("YOUTUBE_STANDARD_AUTH", "true")
    with pytest.raises(RuntimeError, match="YOUTUBE_SESSION_GUARD"):
        Config.from_env(require_token=False)
    monkeypatch.setenv("YOUTUBE_SESSION_GUARD", "true")
    with pytest.raises(RuntimeError, match="YTMUSIC_PREMIUM"):
        Config.from_env(require_token=False)
    path = tmp_path / "cookies.txt"
    path.touch()
    monkeypatch.setenv("YTDLP_COOKIES_FILE", str(path))
    monkeypatch.setenv("YTMUSIC_PREMIUM", "true")
    for invalid in ("proxy,direct", "proxy", "warp"):
        monkeypatch.setenv("YOUTUBE_ROUTE_ORDER", invalid)
        with pytest.raises(RuntimeError, match="YOUTUBE_ROUTE_ORDER"):
            Config.from_env(require_token=False)
    monkeypatch.setenv("YOUTUBE_ROUTE_ORDER", "proxy")
    monkeypatch.setenv("YTDLP_PROXY", "http://example.invalid")
    cfg = Config.from_env(require_token=False)
    assert cfg.youtube_session_guard and not cfg.fallback_clients
    assert cfg.youtube_standard_auth
    assert cfg.route_order == ("proxy",)


def test_token_is_required():
    with pytest.raises(RuntimeError, match="DISCORD_TOKEN"):
        Config.from_env()


def test_bitrate_is_clamped_to_discord_maximum(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "t")
    monkeypatch.setenv("MAX_BITRATE_KBPS", "512")
    assert Config.from_env().max_bitrate_kbps == 384
    monkeypatch.setenv("MAX_BITRATE_KBPS", "abc")
    with pytest.raises(ValueError):
        Config.from_env()


def test_only_http_proxy_is_accepted(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "t")
    monkeypatch.setenv("YTDLP_PROXY", "socks5://127.0.0.1:1080")
    with pytest.raises(RuntimeError, match="HTTP 프록시"):
        Config.from_env()
    monkeypatch.setenv("YTDLP_PROXY", "http://127.0.0.1:8080")
    assert Config.from_env().ytdlp_proxy == "http://127.0.0.1:8080"


def test_missing_cookie_file_is_reported(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "t")
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "nope/cookies.txt")
    with pytest.raises(RuntimeError, match="YTDLP_COOKIES_FILE"):
        Config.from_env()


def test_route_settings(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "t")
    config = Config.from_env()
    assert config.route_order == ("proxy", "direct", "warp")
    assert config.warp_proxy is None
    assert config.fallback_clients == ("web_music", "web_embedded", "mweb")

    monkeypatch.setenv("WARP_PROXY", "http://warp:1080")
    monkeypatch.setenv("YOUTUBE_ROUTE_ORDER", "direct, warp")
    monkeypatch.setenv("YTDLP_FALLBACK_CLIENTS", "off")
    config = Config.from_env()
    assert (config.warp_proxy, config.route_order, config.fallback_clients) == (
        "http://warp:1080", ("direct", "warp"), (),
    )

    monkeypatch.setenv("YOUTUBE_ROUTE_ORDER", "direct,vpn")
    with pytest.raises(RuntimeError, match="YOUTUBE_ROUTE_ORDER"):
        Config.from_env()
    monkeypatch.setenv("YOUTUBE_ROUTE_ORDER", "direct")
    monkeypatch.setenv("WARP_PROXY", "socks5://warp:1080")
    with pytest.raises(RuntimeError, match="WARP_PROXY"):
        Config.from_env()
