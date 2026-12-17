"""노래 전용 채널과 버튼 패널.

``/셋업`` 으로 채널을 만들면 그 채널에 패널 메시지 하나가 고정되고,
채널에 제목이나 링크를 입력하는 것만으로 재생된다. 패널의 버튼으로 재생을 조작한다.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from .. import ui
from ..models import LoopMode
from ..player import GuildPlayer
from ..sources import SourceError

if TYPE_CHECKING:
    from ..bot import HQBot
    from .music import Music

log = logging.getLogger(__name__)

CHANNEL_NAME = "🎵노래-신청"
CHANNEL_TOPIC = "노래 제목이나 유튜브·유튜브 뮤직·스포티파이 링크를 입력하면 재생됩니다."
REFRESH_DELAY = 1.0  # 패널 갱신을 모아서 처리하는 간격(초)
NOTICE_SECONDS = 8


class PanelView(discord.ui.View):
    """패널 버튼. custom_id 가 고정이라 봇을 재시작해도 계속 동작한다."""

    def __init__(self, cog: "Panel", player: GuildPlayer | None = None, autoplay: bool = False) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        paused = bool(player and player.is_paused)
        loop_mode = player.loop_mode if player else LoopMode.OFF
        autoplay = player.autoplay if player else autoplay

        self.pause_button.label = "재생" if paused else "일시정지"
        self.pause_button.emoji = "▶️" if paused else "⏸️"
        self.loop_button.label = f"반복: {loop_mode.label}"
        self.loop_button.style = (
            discord.ButtonStyle.secondary if loop_mode is LoopMode.OFF else discord.ButtonStyle.success
        )
        self.autoplay_button.label = f"자동 재생: {'켬' if autoplay else '끔'}"
        self.autoplay_button.style = discord.ButtonStyle.success if autoplay else discord.ButtonStyle.secondary

    async def _player(self, interaction: discord.Interaction) -> GuildPlayer | None:
        music: "Music" = self.cog.bot.get_cog("Music")  # type: ignore[assignment]
        try:
            return music.controllable_player(interaction.guild, interaction.user)  # type: ignore[arg-type]
        except SourceError as exc:
            await interaction.response.send_message(
                embed=ui.error_embed(str(exc)), ephemeral=True, delete_after=NOTICE_SECONDS
            )
            return None

    @staticmethod
    async def _done(interaction: discord.Interaction, text: str) -> None:
        await interaction.response.send_message(
            embed=ui.info_embed(text), ephemeral=True, delete_after=NOTICE_SECONDS
        )

    @discord.ui.button(label="일시정지", emoji="⏸️", style=discord.ButtonStyle.primary, custom_id="hq:pause", row=0)
    async def pause_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player = await self._player(interaction)
        if player is None:
            return
        state = player.toggle_pause()
        if state is None:
            await self._done(interaction, "재생 중인 곡이 없습니다.")
        else:
            await self._done(interaction, "일시정지했습니다." if state else "다시 재생합니다.")

    @discord.ui.button(label="스킵", emoji="⏭️", style=discord.ButtonStyle.secondary, custom_id="hq:skip", row=0)
    async def skip_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player = await self._player(interaction)
        if player is None:
            return
        await self._done(interaction, "다음 곡으로 넘겼습니다." if player.skip() else "넘길 곡이 없습니다.")

    @discord.ui.button(label="정지", emoji="⏹️", style=discord.ButtonStyle.danger, custom_id="hq:stop", row=0)
    async def stop_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player = await self._player(interaction)
        if player is None:
            return
        player.stop()
        await self._done(interaction, "재생을 멈추고 대기열을 비웠습니다.")

    @discord.ui.button(label="셔플", emoji="🔀", style=discord.ButtonStyle.secondary, custom_id="hq:shuffle", row=0)
    async def shuffle_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player = await self._player(interaction)
        if player is None:
            return
        if len(player.queue) < 2:
            await self._done(interaction, "섞을 곡이 2곡 이상 있어야 합니다.")
            return
        await self._done(interaction, f"대기열 {player.shuffle()}곡을 섞었습니다.")

    @discord.ui.button(label="반복: 끔", emoji="🔁", style=discord.ButtonStyle.secondary, custom_id="hq:loop", row=1)
    async def loop_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player = await self._player(interaction)
        if player is None:
            return
        player.set_loop(player.loop_mode.next())
        await self._done(interaction, f"반복: {player.loop_mode.label}")

    @discord.ui.button(
        label="자동 재생: 끔", emoji="♾️", style=discord.ButtonStyle.secondary, custom_id="hq:autoplay", row=1
    )
    async def autoplay_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        guild_id: int = interaction.guild_id  # type: ignore[assignment]
        bot = self.cog.bot
        player = bot.players.get(guild_id)
        enabled = not bot.store.get_autoplay(guild_id)
        if player is not None:
            player.set_autoplay(enabled)
        else:
            bot.store.set_autoplay(guild_id, enabled)
            self.cog.schedule_refresh(guild_id)
        await self._done(interaction, f"자동 재생: {'켬' if enabled else '끔'}")

    @discord.ui.button(label="대기열", emoji="📜", style=discord.ButtonStyle.secondary, custom_id="hq:queue", row=1)
    async def queue_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player = self.cog.bot.players.get(interaction.guild_id)  # type: ignore[arg-type]
        if player is None:
            await self._done(interaction, "지금 재생 중인 곡이 없습니다.")
            return
        await interaction.response.send_message(embed=ui.queue_embed(player), ephemeral=True)

    @discord.ui.button(label="나가기", emoji="👋", style=discord.ButtonStyle.secondary, custom_id="hq:leave", row=1)
    async def leave_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player = await self._player(interaction)
        if player is None:
            return
        await self.cog.bot.players.destroy(player.guild.id, reason="manual")
        await self._done(interaction, "음성 채널에서 나갔습니다.")


class Panel(commands.Cog):
    def __init__(self, bot: "HQBot") -> None:
        self.bot = bot
        self._dirty: set[int] = set()
        self._tasks: dict[int, asyncio.Task] = {}
        self._channel_ids: set[int] = bot.store.panel_channel_ids()

    async def cog_load(self) -> None:
        # 재시작 후에도 기존 패널의 버튼이 동작하도록 등록한다.
        self.bot.add_view(PanelView(self))

    async def cog_unload(self) -> None:
        for task in self._tasks.values():
            task.cancel()

    # -------------------------------------------------------------- refresh

    def schedule_refresh(self, guild_id: int) -> None:
        """패널 갱신을 예약한다. 짧은 시간에 여러 번 불려도 한 번만 수정한다."""
        if self.bot.store.get_panel(guild_id) is None:
            return
        self._dirty.add(guild_id)
        task = self._tasks.get(guild_id)
        if task is None or task.done():
            self._tasks[guild_id] = asyncio.create_task(self._refresh_loop(guild_id))

    async def _refresh_loop(self, guild_id: int) -> None:
        while guild_id in self._dirty:
            await asyncio.sleep(REFRESH_DELAY)
            self._dirty.discard(guild_id)
            try:
                await self._refresh(guild_id)
            except discord.HTTPException:
                log.warning("패널 갱신 실패 (서버 %s)", guild_id, exc_info=True)

    def _render(self, guild_id: int) -> tuple[discord.Embed, PanelView]:
        player = self.bot.players.get(guild_id)
        autoplay = self.bot.store.get_autoplay(guild_id)
        embed = ui.now_playing_embed(player, autoplay=autoplay, panel=True)
        return embed, PanelView(self, player, autoplay)

    async def _refresh(self, guild_id: int) -> None:
        location = self.bot.store.get_panel(guild_id)
        if location is None:
            return
        guild = self.bot.get_guild(guild_id)
        if guild is None or guild.unavailable:
            return  # 서버 정보를 아직 못 받았거나 일시 장애 중이면 설정을 건드리지 않는다
        channel = guild.get_channel(location.channel_id)
        if not isinstance(channel, discord.TextChannel):
            # 채널이 삭제되었다.
            self.bot.store.clear_panel(guild_id)
            self._channel_ids.discard(location.channel_id)
            return

        embed, view = self._render(guild_id)
        if location.message_id is not None:
            try:
                await channel.get_partial_message(location.message_id).edit(embed=embed, view=view)
                return
            except discord.NotFound:
                pass  # 패널 메시지가 지워졌으면 새로 만든다
            except discord.Forbidden:
                log.warning("패널을 수정할 권한이 없습니다 (서버 %s)", guild_id)
                return
        try:
            message = await channel.send(embed=embed, view=view)
        except discord.Forbidden:
            log.warning("노래 채널에 메시지를 보낼 권한이 없습니다 (서버 %s)", guild_id)
            return
        self.bot.store.set_panel(guild_id, channel.id, message.id)

    # --------------------------------------------------------------- events

    @commands.Cog.listener()
    async def on_hq_player_update(self, player: GuildPlayer) -> None:
        self.schedule_refresh(player.guild.id)

    @commands.Cog.listener()
    async def on_hq_player_closed(self, player: GuildPlayer, reason: str) -> None:
        self.schedule_refresh(player.guild.id)

    @commands.Cog.listener()
    async def on_hq_settings_changed(self, guild_id: int) -> None:
        self.schedule_refresh(guild_id)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            self.schedule_refresh(guild.id)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.channel.id not in self._channel_ids:
            return
        if message.author.bot or not isinstance(message.author, discord.Member):
            return
        if not self.bot.config.message_content_intent:
            return  # 내용을 읽을 수 없으니 메시지를 지우지도 않는다
        query = message.content.strip()

        try:
            await message.delete()
        except discord.HTTPException:
            pass  # 메시지 관리 권한이 없으면 그대로 둔다

        if not query:
            return  # 첨부 파일만 보낸 경우

        music: "Music" = self.bot.get_cog("Music")  # type: ignore[assignment]
        try:
            async with message.channel.typing():
                embed = await music.request_play(message.guild, message.author, query, message.channel.id)
        except SourceError as exc:
            embed = ui.error_embed(str(exc))
        except Exception:
            log.exception("노래 채널 요청 처리 중 오류")
            embed = ui.error_embed("요청을 처리하는 중 오류가 발생했습니다.")
        try:
            # 봇 기본값이 멘션 알림을 끄고 있어서 이름만 표시되고 알림은 가지 않는다.
            await message.channel.send(
                content=message.author.mention, embed=embed, delete_after=NOTICE_SECONDS
            )
        except discord.HTTPException:
            log.debug("노래 채널 응답 전송 실패", exc_info=True)

    # ------------------------------------------------------------- commands

    @app_commands.command(name="셋업", description="노래 전용 채널과 버튼 패널을 만듭니다.")
    @app_commands.rename(channel="채널")
    @app_commands.describe(channel="기존 채널을 노래 채널로 쓰려면 선택하세요. 비워두면 새 채널을 만듭니다.")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def setup(self, interaction: discord.Interaction, channel: discord.TextChannel | None = None) -> None:
        guild: discord.Guild = interaction.guild  # type: ignore[assignment]
        await interaction.response.defer(ephemeral=True)

        if channel is None:
            if not guild.me.guild_permissions.manage_channels:
                raise SourceError(
                    "봇에 채널 관리 권한이 없어 새 채널을 만들 수 없습니다. "
                    "권한을 주거나 `/셋업 채널:#채널` 로 기존 채널을 지정해 주세요."
                )
            overwrites = {
                guild.me: discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, embed_links=True,
                    manage_messages=True, read_message_history=True,
                )
            }
            category = interaction.channel.category if isinstance(interaction.channel, discord.TextChannel) else None
            channel = await guild.create_text_channel(
                CHANNEL_NAME, topic=CHANNEL_TOPIC, overwrites=overwrites, category=category,
                reason=f"HQ 뮤직봇: {interaction.user} 의 /셋업",
            )
        else:
            permissions = channel.permissions_for(guild.me)
            if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
                raise SourceError(f"{channel.mention} 에 메시지를 보낼 권한이 봇에 없습니다.")

        previous = self.bot.store.get_panel(guild.id)
        if previous is not None:
            self._channel_ids.discard(previous.channel_id)
            old_channel = self.bot.get_channel(previous.channel_id)
            if isinstance(old_channel, discord.TextChannel) and previous.message_id:
                try:
                    await old_channel.get_partial_message(previous.message_id).delete()
                except discord.HTTPException:
                    pass

        embed, view = self._render(guild.id)
        message = await channel.send(embed=embed, view=view)
        self.bot.store.set_panel(guild.id, channel.id, message.id)
        self._channel_ids.add(channel.id)

        notes = [f"{channel.mention} 채널을 노래 채널로 설정했습니다. 제목이나 링크를 입력하면 바로 재생됩니다."]
        if not self.bot.config.message_content_intent:
            notes.append("⚠️ 메시지 내용 인텐트가 꺼져 있어 채널 입력은 동작하지 않습니다. `/재생` 과 버튼은 쓸 수 있습니다.")
        if not channel.permissions_for(guild.me).manage_messages:
            notes.append("봇에 메시지 관리 권한을 주면 입력한 메시지를 자동으로 지워 채널을 깨끗하게 유지합니다.")
        await interaction.followup.send(embed=ui.info_embed("\n".join(notes)), ephemeral=True)

    @app_commands.command(name="셋업해제", description="노래 전용 채널 설정을 해제합니다. (채널은 지우지 않습니다)")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def teardown(self, interaction: discord.Interaction) -> None:
        guild_id: int = interaction.guild_id  # type: ignore[assignment]
        location = self.bot.store.get_panel(guild_id)
        if location is None:
            raise SourceError("설정된 노래 채널이 없습니다.")
        self.bot.store.clear_panel(guild_id)
        self._channel_ids.discard(location.channel_id)
        channel = self.bot.get_channel(location.channel_id)
        if isinstance(channel, discord.TextChannel) and location.message_id:
            try:
                await channel.get_partial_message(location.message_id).delete()
            except discord.HTTPException:
                pass
        await interaction.response.send_message(
            embed=ui.info_embed("노래 채널 설정을 해제했습니다. 채널 자체는 그대로 두었습니다."), ephemeral=True
        )

    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        music: "Music" = self.bot.get_cog("Music")  # type: ignore[assignment]
        await music.cog_app_command_error(interaction, error)
