"""봇 본체: 구성 요소를 묶고 명령어를 등록한다."""

from __future__ import annotations

import logging
import shutil
from importlib import metadata

import aiohttp
import discord
from aiohttp import web
from discord.ext import commands

from . import __version__
from .config import Config
from .player import PlayerManager
from .sources.resolver import Resolver
from .sources.spotify import Spotify
from .sources.youtube import YouTube
from .sources.ytmusic import YouTubeMusic
from .store import Store

log = logging.getLogger(__name__)

# 봇 초대에 필요한 권한. 채널 관리는 /셋업 의 채널 생성과 비트레이트 올리기에만 쓰인다.
INVITE_PERMISSIONS = discord.Permissions(
    view_channel=True,
    send_messages=True,
    embed_links=True,
    read_message_history=True,
    manage_messages=True,
    connect=True,
    speak=True,
    manage_channels=True,
)


def startup_checks() -> list[str]:
    """실행 환경에서 빠진 것을 찾아 경고 문구로 돌려준다."""
    warnings: list[str] = []
    if shutil.which("ffmpeg") is None:
        warnings.append("ffmpeg 를 찾을 수 없습니다. 설치하지 않으면 소리가 나지 않습니다.")
    if shutil.which("deno") is None and shutil.which("node") is None:
        warnings.append(
            "Deno(또는 Node 22+)를 찾을 수 없습니다. yt-dlp 가 유튜브 음원을 가져오려면 JavaScript 런타임이 필요합니다."
        )
    try:
        davey_version = metadata.version("davey")
    except metadata.PackageNotFoundError:
        warnings.append("davey 가 설치되어 있지 않습니다. 디스코드 음성 암호화(DAVE)에 필요합니다.")
    else:
        if discord.__version__ == "2.7.1" and not davey_version.startswith("0.1."):
            warnings.append(
                f"davey {davey_version} 이 설치되어 있습니다. discord.py 2.7.1 은 davey 0.2 와 맞지 않아 "
                "나중에 들어온 사람에게 소리가 안 들릴 수 있습니다. requirements.txt 의 버전으로 설치해 주세요."
            )
    return warnings


class HQBot(commands.Bot):
    def __init__(self, config: Config) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True
        intents.guild_messages = True
        intents.message_content = config.message_content_intent
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            help_command=None,
            allowed_mentions=discord.AllowedMentions.none(),
            activity=discord.Activity(type=discord.ActivityType.listening, name="/재생"),
        )
        self.config = config
        self.store = Store(config.data_dir / "bot.sqlite3")
        self.youtube = YouTube(config)
        self.ytmusic = YouTubeMusic(config)
        self.players = PlayerManager(self)
        self.session: aiohttp.ClientSession | None = None
        self.spotify: Spotify | None = None
        self.resolver: Resolver | None = None
        self.dashboard: web.AppRunner | None = None

    async def setup_hook(self) -> None:
        # trust_env: 시스템에 HTTPS_PROXY 가 설정되어 있으면 yt-dlp 와 똑같이 따른다.
        self.session = aiohttp.ClientSession(trust_env=True)
        self.spotify = Spotify(self.session, proxy=self.config.ytdlp_proxy)
        self.resolver = Resolver(self.config, self.youtube, self.ytmusic, self.spotify)

        from .cogs.music import Music
        from .cogs.panel import Panel

        await self.add_cog(Music(self))
        await self.add_cog(Panel(self))

        from .web import start_dashboard

        try:
            self.dashboard = await start_dashboard(self)
        except Exception:
            log.exception("웹 대시보드를 시작하지 못했습니다. 봇은 그대로 동작합니다.")

        if self.config.dev_guild_id:
            guild = discord.Object(id=self.config.dev_guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("명령어 %d개를 서버 %s 에 등록했습니다(즉시 반영)", len(synced), guild.id)
        else:
            synced = await self.tree.sync()
            log.info("명령어 %d개를 전체 등록했습니다(반영까지 시간이 걸릴 수 있습니다)", len(synced))

    async def on_ready(self) -> None:
        log.info("로그인: %s (서버 %d곳) · HQ Music Bot v%s", self.user, len(self.guilds), __version__)
        if self.user is not None:
            log.info("초대 링크: %s", discord.utils.oauth_url(self.user.id, permissions=INVITE_PERMISSIONS))
        log.info("유튜브 경로: %s", self.youtube.routes.describe())
        for warning in startup_checks():
            log.warning(warning)

    async def close(self) -> None:
        if self.dashboard is not None:
            await self.dashboard.cleanup()
        await self.players.close_all()
        if self.session is not None:
            await self.session.close()
        await super().close()
        self.store.close()
