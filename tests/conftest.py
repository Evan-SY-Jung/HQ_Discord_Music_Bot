from pathlib import Path

import pytest

from hqbot.config import Config


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(
        token="",
        dev_guild_id=None,
        max_bitrate_kbps=384,
        auto_raise_channel_bitrate=False,
        message_content_intent=True,
        idle_timeout=30,
        max_playlist_tracks=500,
        max_queue_size=1000,
        data_dir=tmp_path,
        log_level="INFO",
        ytdlp_format="bestaudio[acodec=opus]/bestaudio/best",
        ytdlp_cookies_file=None,
        ytdlp_proxy=None,
        warp_proxy=None,
        route_order=("proxy", "warp", "direct"),
        route_cooldown=1800,
        fallback_clients=(),
        cache_max_mb=1024,
        ytmusic_premium=False,
        max_download_minutes=30,
        ytmusic_language="ko",
    )
