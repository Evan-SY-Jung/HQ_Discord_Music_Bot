"""음악 명령어(슬래시 명령어)와 재생 알림."""

from __future__ import annotations

import asyncio
import logging
import random
import sqlite3
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from .. import ui
from ..incident import Reporter, report
from ..models import LoopMode, Track, format_duration
from ..player import GuildPlayer, humans_in
from ..quality import PlaybackPlan
from ..sources import SourceError
from ..sources.resolver import Resolved
from ..sources.routes import ROUTE_LABELS
from ..store import Playlist, PlaylistError

if TYPE_CHECKING:
    from ..bot import HQBot

log = logging.getLogger(__name__)


class RaiseBitrateView(discord.ui.View):
    """/음질 에 붙는 '채널 비트레이트 올리기' 버튼."""

    def __init__(self, channel: discord.VoiceChannel | discord.StageChannel, limit: int) -> None:
        super().__init__(timeout=180)
        self.channel = channel
        self.limit = limit

    @discord.ui.button(label="채널 비트레이트를 서버 최대로 올리기", style=discord.ButtonStyle.primary)
    async def raise_bitrate(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        member = interaction.user
        if not isinstance(member, discord.Member) or not self.channel.permissions_for(member).manage_channels:
            await interaction.response.send_message(
                embed=ui.error_embed("채널 관리 권한이 있는 사람만 바꿀 수 있습니다."), ephemeral=True
            )
            return
        if not self.channel.permissions_for(self.channel.guild.me).manage_channels:
            await interaction.response.send_message(
                embed=ui.error_embed(
                    "봇에 채널 관리 권한이 없습니다. 채널 편집 → 비트레이트 슬라이더에서 직접 올려주세요."
                ),
                ephemeral=True,
            )
            return
        try:
            await self.channel.edit(
                bitrate=self.limit, reason=f"HQ 뮤직봇: {member} 요청으로 비트레이트를 최대로 설정"
            )
        except discord.HTTPException as exc:
            await interaction.response.send_message(
                embed=ui.error_embed(f"비트레이트를 바꾸지 못했습니다: {exc}"), ephemeral=True
            )
            return
        button.disabled = True
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(
            embed=ui.info_embed(
                f"{self.channel.mention} 비트레이트를 **{self.limit // 1000}kbps** 로 올렸습니다. 다음 곡부터 적용됩니다."
            )
        )


class Music(commands.Cog):
    def __init__(self, bot: "HQBot") -> None:
        self.bot = bot
        self._now_playing: dict[int, discord.Message] = {}
        self._background: set[asyncio.Task] = set()

    async def cog_load(self):
        if getattr(self.bot.config, "youtube_chrome_audio", False):
            try:
                self.bot.hq_incidents = Reporter(self.bot)
            except (OSError, sqlite3.Error):
                log.warning("HQ_RECOVERY event=outbox_offline")

    async def cog_unload(self):
        reporter = getattr(self.bot, "hq_incidents", None)
        if reporter:
            self.bot.hq_incidents = None
            await reporter.close()

    def _gateway(self, event):
        for p in tuple(self.bot.players._players.values()):
            if p.link.enabled and (p.current or p.queue):
                if event == "gateway_down":
                    if getattr(p, "gateway_lost", False):
                        continue
                    p.gateway_lost = True
                elif getattr(p, "gateway_lost", False):
                    p.gateway_lost = False
                    if p.voice and not p.voice.is_connected():
                        p.link.loss("gateway")
                else:
                    continue
                report(p, event, "gateway")

    @commands.Cog.listener()
    async def on_disconnect(self):
        self._gateway("gateway_down")

    @commands.Cog.listener()
    async def on_resumed(self):
        self._gateway("gateway_up")

    @commands.Cog.listener()
    async def on_ready(self):
        self._gateway("gateway_up")

    # ------------------------------------------------------------- helpers

    def _in_panel_channel(self, guild_id: int | None, channel_id: int | None) -> bool:
        if guild_id is None or channel_id is None:
            return False
        location = self.bot.store.get_panel(guild_id)
        return bool(location and location.channel_id == channel_id)

    def controllable_player(self, guild: discord.Guild, member: discord.Member) -> GuildPlayer:
        """조작할 수 있는 플레이어를 돌려준다. 조건이 안 맞으면 안내 문구와 함께 SourceError."""
        player = self.bot.players.get(guild.id)
        if player is None or player.channel is None:
            raise SourceError("지금 재생 중인 곡이 없습니다.")
        if member.voice is None or member.voice.channel != player.channel:
            raise SourceError(f"{player.channel.mention} 채널에 들어와 있어야 조작할 수 있습니다.")
        return player

    def check_voice(
        self, guild: discord.Guild, member: discord.Member
    ) -> tuple[discord.VoiceChannel | discord.StageChannel, bool]:
        """신청한 사람이 재생을 요청할 수 있는 상태인지 확인하고 (들어갈 채널, 봇을 옮겨야 하는지)를 돌려준다."""
        if member.voice is None or member.voice.channel is None:
            raise SourceError("먼저 음성 채널에 들어가 주세요.")
        channel = member.voice.channel
        permissions = channel.permissions_for(guild.me)
        if not (permissions.view_channel and permissions.connect and permissions.speak):
            raise SourceError(f"{channel.mention} 채널에 들어가거나 말할 권한이 봇에 없습니다.")

        player = self.bot.players.get(guild.id)
        if player and player.link.pending and player.channel != channel:
            raise SourceError("기존 음성 채널을 복구하고 있어요. 잠시 후 다시 시도해 주세요.")
        needs_move = bool(player and player.channel and player.channel != channel)
        if needs_move and player.is_playing and humans_in(player.channel) > 0:  # type: ignore[union-attr]
            raise SourceError(f"지금 {player.channel.mention} 채널에서 사용 중입니다.")  # type: ignore[union-attr]
        return channel, needs_move  # type: ignore[return-value]

    async def enqueue(
        self,
        guild: discord.Guild,
        member: discord.Member,
        resolved: Resolved,
        text_channel_id: int | None,
        *,
        shuffle: bool = False,
    ) -> discord.Embed:
        """이미 정해진 곡 목록을 대기열에 넣는다(검색 결과 선택, 플레이리스트 불러오기, 최근 곡)."""
        channel, needs_move = self.check_voice(guild, member)
        tracks = list(resolved.tracks)
        if shuffle:
            random.shuffle(tracks)
        for track in tracks:
            track.requester_id = member.id
            track.requester_name = member.display_name

        player = self.bot.players.get(guild.id)
        if needs_move and player and player.voice and player.voice.is_connected():
            await player.voice.move_to(channel)
        player = await self.bot.players.ensure(guild, channel, text_channel_id)

        starts_now = player.current is None and not player.queue
        added = player.add(tracks)
        if added == 0:
            raise SourceError("대기열이 가득 찼습니다.")
        return ui.added_embed(resolved, added, len(player.queue), starts_now)

    async def request_play(
        self,
        guild: discord.Guild,
        member: discord.Member,
        query: str,
        text_channel_id: int | None,
    ) -> discord.Embed:
        """검색어/링크를 대기열에 넣고 결과 카드를 돌려준다. 슬래시 명령어와 노래 채널이 함께 쓴다."""
        self.check_voice(guild, member)  # 검색하기 전에 먼저 확인해 헛수고를 줄인다
        assert self.bot.resolver is not None
        resolved = await self.bot.resolver.resolve(query)
        return await self.enqueue(guild, member, resolved, text_channel_id)

    # ------------------------------------------------------------ playlists

    @staticmethod
    def can_manage(member: discord.Member) -> bool:
        return member.guild_permissions.manage_guild

    def playlist_candidates(self, guild: discord.Guild) -> list[Track]:
        """플리로 저장할 곡: 재생 중이면 지금 곡과 대기열, 아니면 방금까지 들은 곡."""
        player = self.bot.players.get(guild.id)
        if player is not None and (player.current is not None or player.queue):
            return ([player.current] if player.current else []) + list(player.queue)
        return self.bot.players.played_tracks(guild.id)

    def save_playlist(self, guild: discord.Guild, member: discord.Member, name: str) -> tuple[Playlist, bool]:
        """지금 곡과 대기열(재생 중이 아니면 방금 들은 곡)을 플레이리스트로 저장한다."""
        tracks = self.playlist_candidates(guild)
        if not tracks:
            raise PlaylistError("저장할 곡이 없습니다. 노래를 들은 뒤에 저장해 주세요.")
        return self.bot.store.save_playlist(
            guild.id, member.id, member.display_name, name, tracks, can_manage=self.can_manage(member)
        )

    async def load_playlist(
        self,
        guild: discord.Guild,
        member: discord.Member,
        playlist: Playlist,
        text_channel_id: int | None,
        *,
        shuffle: bool = False,
    ) -> discord.Embed:
        tracks = self.bot.store.playlist_tracks(playlist.id)
        if not tracks:
            raise PlaylistError("플레이리스트가 비어 있습니다.")
        return await self.enqueue(
            guild, member, Resolved(tracks, title=playlist.name), text_channel_id, shuffle=shuffle
        )

    async def _playlist_names(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        playlists = self.bot.store.list_playlists(interaction.guild_id)  # type: ignore[arg-type]
        needle = current.strip().lower()
        return [
            app_commands.Choice(name=f"{p.name} ({p.track_count}곡)"[:100], value=p.name)
            for p in playlists
            if needle in p.name.lower()
        ][:25]

    async def _reply(self, interaction: discord.Interaction, embed: discord.Embed, *, ephemeral: bool = False) -> None:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=ephemeral)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=ephemeral)

    def _quiet(self, interaction: discord.Interaction) -> bool:
        """노래 채널 안에서는 응답을 본인에게만 보여 채널을 깨끗하게 유지한다."""
        return self._in_panel_channel(interaction.guild_id, interaction.channel_id)

    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        original = getattr(error, "original", error)
        if isinstance(original, (SourceError, PlaylistError)):
            message = str(original)
        elif isinstance(error, app_commands.MissingPermissions):
            message = "이 명령어를 쓸 권한이 없습니다."
        elif isinstance(error, app_commands.NoPrivateMessage):
            message = "서버 안에서만 쓸 수 있는 명령어입니다."
        else:
            log.exception("명령어 처리 중 오류", exc_info=original)
            message = "명령어를 처리하는 중 오류가 발생했습니다. 봇 로그를 확인해 주세요."
        try:
            await self._reply(interaction, ui.error_embed(message), ephemeral=True)
        except discord.HTTPException:
            log.debug("오류 응답 전송 실패", exc_info=True)

    # ------------------------------------------------------------ commands

    @app_commands.command(name="재생", description="노래 제목이나 유튜브·유튜브 뮤직·스포티파이 링크를 재생합니다.")
    @app_commands.rename(query="검색어")
    @app_commands.describe(query="노래 제목, 또는 곡/앨범/플레이리스트 링크")
    @app_commands.guild_only()
    async def play(self, interaction: discord.Interaction, query: str) -> None:
        await interaction.response.defer(ephemeral=self._quiet(interaction))
        embed = await self.request_play(
            interaction.guild, interaction.user, query, interaction.channel_id  # type: ignore[arg-type]
        )
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="스킵", description="지금 곡을 넘기고 다음 곡을 재생합니다.")
    @app_commands.guild_only()
    async def skip(self, interaction: discord.Interaction) -> None:
        player = self.controllable_player(interaction.guild, interaction.user)  # type: ignore[arg-type]
        current = player.current
        if not player.skip() or current is None:
            raise SourceError("넘길 곡이 없습니다.")
        await self._reply(
            interaction, ui.info_embed(f"⏭ **{discord.utils.escape_markdown(current.title)}** 을(를) 넘겼습니다."),
            ephemeral=self._quiet(interaction),
        )

    @app_commands.command(name="일시정지", description="재생을 잠시 멈추거나 다시 재생합니다.")
    @app_commands.guild_only()
    async def pause(self, interaction: discord.Interaction) -> None:
        player = self.controllable_player(interaction.guild, interaction.user)  # type: ignore[arg-type]
        state = player.toggle_pause()
        if state is None:
            raise SourceError("재생 중인 곡이 없습니다.")
        await self._reply(
            interaction, ui.info_embed("⏸ 일시정지했습니다." if state else "▶️ 다시 재생합니다."),
            ephemeral=self._quiet(interaction),
        )

    @app_commands.command(name="정지", description="재생을 멈추고 대기열을 비웁니다.")
    @app_commands.guild_only()
    async def stop(self, interaction: discord.Interaction) -> None:
        player = self.controllable_player(interaction.guild, interaction.user)  # type: ignore[arg-type]
        player.stop()
        await self._reply(
            interaction, ui.info_embed("⏹ 재생을 멈추고 대기열을 비웠습니다."), ephemeral=self._quiet(interaction)
        )

    @app_commands.command(name="나가기", description="봇을 음성 채널에서 내보냅니다.")
    @app_commands.guild_only()
    async def leave(self, interaction: discord.Interaction) -> None:
        self.controllable_player(interaction.guild, interaction.user)  # type: ignore[arg-type]
        await self.bot.players.destroy(interaction.guild_id, reason="manual")  # type: ignore[arg-type]
        await self._reply(interaction, ui.info_embed("👋 음성 채널에서 나갔습니다."), ephemeral=self._quiet(interaction))

    @app_commands.command(name="대기열", description="대기 중인 곡 목록을 보여줍니다.")
    @app_commands.rename(page="쪽")
    @app_commands.describe(page="볼 쪽 번호 (한 쪽에 10곡)")
    @app_commands.guild_only()
    async def queue(self, interaction: discord.Interaction, page: app_commands.Range[int, 1, 1000] = 1) -> None:
        player = self.bot.players.get(interaction.guild_id)  # type: ignore[arg-type]
        if player is None:
            raise SourceError("지금 재생 중인 곡이 없습니다.")
        await self._reply(interaction, ui.queue_embed(player, page), ephemeral=self._quiet(interaction))

    @app_commands.command(name="지금곡", description="지금 재생 중인 곡과 음질 정보를 보여줍니다.")
    @app_commands.guild_only()
    async def now_playing(self, interaction: discord.Interaction) -> None:
        player = self.bot.players.get(interaction.guild_id)  # type: ignore[arg-type]
        autoplay = self.bot.store.get_autoplay(interaction.guild_id)  # type: ignore[arg-type]
        await self._reply(
            interaction, ui.now_playing_embed(player, autoplay=autoplay), ephemeral=self._quiet(interaction)
        )

    @app_commands.command(name="반복", description="반복 재생 방식을 정합니다.")
    @app_commands.rename(mode="방식")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="끔", value="off"),
            app_commands.Choice(name="한 곡 반복", value="one"),
            app_commands.Choice(name="전체 반복", value="all"),
        ]
    )
    @app_commands.guild_only()
    async def loop(self, interaction: discord.Interaction, mode: app_commands.Choice[str]) -> None:
        player = self.controllable_player(interaction.guild, interaction.user)  # type: ignore[arg-type]
        player.set_loop(LoopMode(mode.value))
        await self._reply(
            interaction, ui.info_embed(f"🔁 반복: **{player.loop_mode.label}**"), ephemeral=self._quiet(interaction)
        )

    @app_commands.command(name="셔플", description="대기열 순서를 무작위로 섞습니다.")
    @app_commands.guild_only()
    async def shuffle(self, interaction: discord.Interaction) -> None:
        player = self.controllable_player(interaction.guild, interaction.user)  # type: ignore[arg-type]
        if len(player.queue) < 2:
            raise SourceError("섞을 곡이 2곡 이상 있어야 합니다.")
        count = player.shuffle()
        await self._reply(
            interaction, ui.info_embed(f"🔀 대기열 {count}곡을 섞었습니다."), ephemeral=self._quiet(interaction)
        )

    @app_commands.command(name="자동재생", description="대기열이 끝나면 비슷한 곡을 이어서 재생할지 정합니다.")
    @app_commands.guild_only()
    async def autoplay(self, interaction: discord.Interaction) -> None:
        guild_id: int = interaction.guild_id  # type: ignore[assignment]
        player = self.bot.players.get(guild_id)
        enabled = not self.bot.store.get_autoplay(guild_id)
        if player is not None:
            player.set_autoplay(enabled)
        else:
            self.bot.store.set_autoplay(guild_id, enabled)
            self.bot.dispatch("hq_settings_changed", guild_id)
        await self._reply(
            interaction,
            ui.info_embed(f"♾️ 자동 재생: **{'켬' if enabled else '끔'}**"),
            ephemeral=self._quiet(interaction),
        )

    @app_commands.command(name="삭제", description="대기열에서 곡 하나를 뺍니다.")
    @app_commands.rename(position="번호")
    @app_commands.describe(position="/대기열 에 표시된 번호")
    @app_commands.guild_only()
    async def remove(self, interaction: discord.Interaction, position: app_commands.Range[int, 1, 10000]) -> None:
        player = self.controllable_player(interaction.guild, interaction.user)  # type: ignore[arg-type]
        track = player.remove(position)
        if track is None:
            raise SourceError(f"대기열에 {position}번 곡이 없습니다.")
        await self._reply(
            interaction,
            ui.info_embed(f"🗑 **{discord.utils.escape_markdown(track.title)}** 을(를) 대기열에서 뺐습니다."),
            ephemeral=self._quiet(interaction),
        )

    @app_commands.command(name="이전", description="바로 전에 재생한 곡으로 돌아갑니다.")
    @app_commands.guild_only()
    async def previous(self, interaction: discord.Interaction) -> None:
        player = self.controllable_player(interaction.guild, interaction.user)  # type: ignore[arg-type]
        if not player.previous():
            raise SourceError("이전에 재생한 곡이 없습니다.")
        await self._reply(interaction, ui.info_embed("⏮ 이전 곡으로 돌아갑니다."), ephemeral=self._quiet(interaction))

    @app_commands.command(name="구간이동", description="지금 곡의 재생 위치를 옮깁니다.")
    @app_commands.rename(when="시간")
    @app_commands.describe(when="옮길 위치. 예: 1:30 또는 90(초)")
    @app_commands.guild_only()
    async def seek(self, interaction: discord.Interaction, when: str) -> None:
        player = self.controllable_player(interaction.guild, interaction.user)  # type: ignore[arg-type]
        seconds = ui.parse_time(when)
        if seconds is None:
            raise SourceError("시간은 `1:30` 이나 `90` 처럼 입력해 주세요.")
        if not player.seek(seconds):
            raise SourceError("지금은 구간을 옮길 수 없습니다.")
        await self._reply(
            interaction, ui.info_embed(f"⏩ **{format_duration(seconds)}** 위치로 옮겼습니다."),
            ephemeral=self._quiet(interaction),
        )

    async def restore_interrupted(self, guild: discord.Guild, member: discord.Member, text_id: int | None) -> int:
        if not self.can_manage(member) or not self.bot.config.youtube_recovery_seconds:
            raise SourceError("복구 기능이 켜진 서버에서 서버 관리 권한이 필요합니다.")
        manager = self.bot.players

        def available() -> None:
            current = manager.get(guild.id)
            if current and (current.current or current.queue):
                raise SourceError("현재 재생 중이거나 대기 중인 곡이 있습니다. 중복 복구하지 않았습니다.")

        available()
        if not self.bot.store.interrupted(guild.id):
            raise SourceError("24시간 이내에 저장된 복구 목록이 없습니다.")
        if not await asyncio.to_thread(self.bot.youtube.session_ready):
            raise SourceError("아직 인증 확인 또는 요청 제한 대기 중입니다. 저장 목록을 유지합니다.")
        channel, move = self.check_voice(guild, member)
        if move:
            raise SourceError("봇이 있는 음성 채널에서 다시 시도해 주세요.")
        available()
        player = await manager.ensure(guild, channel, text_id)
        # await 사이에 새 요청이 왔거나 다른 관리자가 이미 복구했을 수 있다.
        available()
        if manager.get(guild.id) is not player or player.channel != channel:
            raise SourceError("음성 연결이 변경됐습니다. 다시 시도해 주세요.")
        tracks = self.bot.store.interrupted(guild.id)
        if not tracks:
            raise SourceError("복구 목록이 이미 처리됐거나 만료됐습니다.")
        player.restore_queue(tracks)
        return len(tracks)

    @app_commands.command(name="대기열복구", description="인증 문제로 중단된 대기열을 24시간 이내에 복구합니다.")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def recover_queue(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            count = await self.restore_interrupted(interaction.guild, interaction.user, interaction.channel_id)
        except sqlite3.Error:
            raise SourceError("복구 목록을 확인할 수 없습니다. 저장소 상태를 확인해 주세요.") from None
        await interaction.followup.send(f"{count}곡을 순서대로 대기열에 넣었습니다.", ephemeral=True)

    @app_commands.command(name="플리저장", description="지금 곡과 대기열을 플레이리스트로 저장합니다.")
    @app_commands.rename(name="이름")
    @app_commands.describe(name="플레이리스트 이름. 내가 만든 같은 이름이 있으면 덮어씁니다.")
    @app_commands.guild_only()
    async def playlist_save(self, interaction: discord.Interaction, name: app_commands.Range[str, 1, 40]) -> None:
        playlist, replaced = self.save_playlist(interaction.guild, interaction.user, name)  # type: ignore[arg-type]
        await self._reply(interaction, ui.playlist_saved_embed(playlist, replaced), ephemeral=self._quiet(interaction))

    @app_commands.command(name="플리불러오기", description="저장한 플레이리스트를 대기열에 넣습니다.")
    @app_commands.rename(name="이름", shuffle="섞기")
    @app_commands.describe(name="불러올 플레이리스트", shuffle="순서를 섞어서 넣을지")
    @app_commands.autocomplete(name=_playlist_names)
    @app_commands.guild_only()
    async def playlist_load(self, interaction: discord.Interaction, name: str, shuffle: bool = False) -> None:
        playlist = self.bot.store.get_playlist(interaction.guild_id, name)  # type: ignore[arg-type]
        if playlist is None:
            raise PlaylistError(f"'{name}' 플레이리스트를 찾을 수 없습니다. `/플리목록` 으로 확인해 주세요.")
        await interaction.response.defer(ephemeral=self._quiet(interaction))
        embed = await self.load_playlist(
            interaction.guild, interaction.user, playlist, interaction.channel_id, shuffle=shuffle  # type: ignore[arg-type]
        )
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="플리목록", description="이 서버에 저장된 플레이리스트를 보여줍니다.")
    @app_commands.guild_only()
    async def playlist_list(self, interaction: discord.Interaction) -> None:
        playlists = self.bot.store.list_playlists(interaction.guild_id)  # type: ignore[arg-type]
        await self._reply(interaction, ui.playlist_list_embed(playlists), ephemeral=self._quiet(interaction))

    @app_commands.command(name="플리삭제", description="저장한 플레이리스트를 지웁니다. (만든 사람이나 서버 관리자)")
    @app_commands.rename(name="이름")
    @app_commands.autocomplete(name=_playlist_names)
    @app_commands.guild_only()
    async def playlist_delete(self, interaction: discord.Interaction, name: str) -> None:
        guild_id: int = interaction.guild_id  # type: ignore[assignment]
        member: discord.Member = interaction.user  # type: ignore[assignment]
        playlist = self.bot.store.get_playlist(guild_id, name)
        if playlist is None:
            raise PlaylistError(f"'{name}' 플레이리스트를 찾을 수 없습니다.")
        self.bot.store.delete_playlist(guild_id, playlist.id, member.id, can_manage=self.can_manage(member))
        await self._reply(
            interaction,
            ui.info_embed(f"🗑 **{discord.utils.escape_markdown(playlist.name)}** 플레이리스트를 지웠습니다."),
            ephemeral=self._quiet(interaction),
        )

    @app_commands.command(name="음질", description="채널 비트레이트와 지금 곡의 음질 처리 방식을 보여줍니다.")
    @app_commands.guild_only()
    async def quality(self, interaction: discord.Interaction) -> None:
        guild: discord.Guild = interaction.guild  # type: ignore[assignment]
        member: discord.Member = interaction.user  # type: ignore[assignment]
        player = self.bot.players.get(guild.id)
        channel = player.channel if player and player.channel else (member.voice.channel if member.voice else None)
        limit = int(guild.bitrate_limit)

        embed = discord.Embed(title="음질 상태", color=ui.ACCENT)
        embed.add_field(name="서버 한도", value=f"{limit // 1000}kbps", inline=True)
        embed.add_field(name="봇 상한 설정", value=f"{self.bot.config.max_bitrate_kbps}kbps", inline=True)

        view: discord.ui.View | None = None
        if channel is None:
            embed.description = "음성 채널에 들어가서 다시 실행하면 그 채널의 비트레이트를 확인합니다."
        else:
            embed.add_field(name="음성 채널", value=f"{channel.mention} · {channel.bitrate // 1000}kbps", inline=True)
            if channel.bitrate < limit:
                embed.add_field(
                    name="개선할 수 있습니다",
                    value=(
                        f"이 채널은 서버 한도({limit // 1000}kbps)보다 낮게 설정되어 있습니다. "
                        "비트레이트를 올리면 더 높은 음질로 보낼 수 있습니다."
                    ),
                    inline=False,
                )
                view = RaiseBitrateView(channel, limit)

        plan: PlaybackPlan | None = player.current_plan if player else None
        info = player.current_info if player else None
        if plan and info:
            source_bits = [(info.acodec or "알 수 없음").upper()]
            if info.abr:
                source_bits.append(f"{int(round(info.abr))}kbps")
            if info.asr:
                source_bits.append(f"{info.asr / 1000:g}kHz")
            embed.add_field(name="지금 곡 원본", value=" · ".join(source_bits), inline=True)
            embed.add_field(name="처리 방식", value=plan.describe(), inline=True)
            embed.add_field(name="유튜브 경로", value=ROUTE_LABELS.get(info.route, info.route), inline=True)
            if info.degraded:
                embed.add_field(
                    name="⚠️ 우회 소스 사용 중",
                    value=(
                        "모든 접속 경로에서 유튜브가 고음질 소스를 막아, 음질이 낮은 우회 소스로 재생하고 있습니다. "
                        "서버에서 `python -m hqbot.doctor` 로 경로 상태를 점검해 주세요."
                    ),
                    inline=False,
                )
            embed.add_field(name="이유", value=plan.reason, inline=False)

        embed.set_footer(
            text="원본이 Opus 면 재인코딩 없이 그대로 보내고, 그 외에는 채널 비트레이트에 맞춰 한 번만 인코딩합니다."
        )
        if view is not None:
            await interaction.response.send_message(embed=embed, view=view, ephemeral=self._quiet(interaction))
        else:
            await interaction.response.send_message(embed=embed, ephemeral=self._quiet(interaction))

    # -------------------------------------------------------------- events

    def _announce_channel(self, player: GuildPlayer) -> discord.abc.Messageable | None:
        location = self.bot.store.get_panel(player.guild.id)
        channel_id = location.channel_id if location else player.text_channel_id
        channel = self.bot.get_channel(channel_id) if channel_id else None
        return channel if isinstance(channel, discord.abc.Messageable) else None

    async def _delete_now_playing(self, guild_id: int) -> None:
        old = self._now_playing.pop(guild_id, None)
        if old is not None:
            try:
                await old.delete()
            except discord.HTTPException:
                pass

    @commands.Cog.listener()
    async def on_hq_track_start(self, player: GuildPlayer, track: Track, plan: PlaybackPlan) -> None:
        self.bot.store.add_recent(player.guild.id, track)
        if self.bot.store.get_panel(player.guild.id) is not None:
            return  # 노래 채널의 패널이 대신 보여준다
        channel = self._announce_channel(player)
        if channel is None:
            return
        await self._delete_now_playing(player.guild.id)
        try:
            self._now_playing[player.guild.id] = await channel.send(embed=ui.now_playing_embed(player))
        except discord.HTTPException:
            log.debug("재생 알림 전송 실패", exc_info=True)

    @commands.Cog.listener()
    async def on_hq_track_error(self, player: GuildPlayer, track: Track, message: str) -> None:
        channel = self._announce_channel(player)
        if channel is None:
            return
        text = f"**{discord.utils.escape_markdown(track.display)}**\n{message}"
        try:
            await channel.send(embed=ui.error_embed(text), delete_after=30)
        except discord.HTTPException:
            log.debug("오류 알림 전송 실패", exc_info=True)

    @commands.Cog.listener()
    async def on_hq_player_closed(self, player: GuildPlayer, reason: str) -> None:
        await self._delete_now_playing(player.guild.id)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        player = self.bot.players.get(member.guild.id)
        if player is None:
            return
        if self.bot.user and member.id == self.bot.user.id:
            if player.link.enabled:
                if after.channel is None:
                    vc = member.guild.voice_client or player.voice
                    local = (getattr(vc, "local_leave", False) or getattr(vc, "leave_expected", False)
                             or getattr(getattr(vc, "_connection", None), "_expecting_disconnect", False))
                    player.link.loss("voice_none", external=not local)
                else:
                    player.link.moved(after.channel)
                    player.on_listeners_changed()
                return
            if after.channel is None:
                task = asyncio.create_task(self._confirm_disconnect(player))
                self._background.add(task)
                task.add_done_callback(self._background.discard)
            else:
                player.on_listeners_changed()
            return
        if player.channel and (before.channel == player.channel or after.channel == player.channel):
            player.on_listeners_changed()

    async def _confirm_disconnect(self, player: GuildPlayer) -> None:
        """봇이 채널에서 빠졌을 때, 잠깐의 재연결이 아니라 정말 끊긴 것인지 확인한 뒤 정리한다."""
        await asyncio.sleep(5)
        if self.bot.players.get(player.guild.id) is not player:
            return
        if player.voice is None or not player.voice.is_connected():
            log.info("[%s] 음성 채널에서 연결이 끊겨 정리합니다", player.guild.name)
            await self.bot.players.destroy(player.guild.id, reason="disconnected")
