import pytest

from hqbot.config import Config

ENV_KEYS = [
    "DISCORD_TOKEN", "DEV_GUILD_ID", "MAX_BITRATE_KBPS", "AUTO_RAISE_CHANNEL_BITRATE", "MESSAGE_CONTENT_INTENT",
    "IDLE_TIMEOUT_SECONDS", "MAX_PLAYLIST_TRACKS", "MAX_QUEUE_SIZE", "DATA_DIR", "LOG_LEVEL", "YTDLP_FORMAT",
    "YTDLP_COOKIES_FILE", "YTDLP_PROXY", "YTMUSIC_LANGUAGE",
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
