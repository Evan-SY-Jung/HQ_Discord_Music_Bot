"""노래 전용 채널과 패널.

``/셋업`` 으로 채널을 만들면 패널 메시지 하나가 고정된다. 채널에 제목이나 링크를 입력하면
바로 재생되고, 패널의 버튼으로 재생을 조작한다. 패널은 재생 위치에 맞춰 주기적으로 갱신된다.

버튼을 누른 결과로 열리는 화면(검색 결과, 대기열, 플레이리스트 등)은 누른 사람에게만 보인다.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from typing import TYPE_CHECKING, Awaitable, Callable

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .. import ui
from ..models import LoopMode, Track, format_duration
from ..player import GuildPlayer, humans_in
from ..sources import SourceError
from ..sources.resolver import Resolved, classify
from ..store import Playlist, PlaylistError

if TYPE_CHECKING:
    from ..bot import HQBot
    from .music import Music

log = logging.getLogger(__name__)

CHANNEL_NAME = "🎵노래-신청"
CHANNEL_TOPIC = "노래 제목이나 유튜브·유튜브 뮤직·스포티파이 링크를 입력하면 재생됩니다."
REFRESH_DELAY = 1.0  # 패널 갱신을 모아서 처리하는 간격(초)
# 디스코드는 오래된 메시지를 자주 고치는 것을 더 엄격하게 제한한다. 진행 바를 계속 갱신할 수 있도록
# 재생 중에는 패널이 이 시간보다 오래되면 새 메시지로 바꾼다(노래 채널에는 패널뿐이라 티가 나지 않는다).
PANEL_MAX_AGE = 50 * 60
NOTICE_SECONDS = 8
SUBVIEW_TIMEOUT = 180
SELECT_LIMIT = 25  # 디스코드 선택 메뉴의 최대 항목 수
QUEUE_LIST_LINES = 15
SEARCH_RESULTS = 5

Secondary = discord.ButtonStyle.secondary
Primary = discord.ButtonStyle.primary
Success = discord.ButtonStyle.success
Danger = discord.ButtonStyle.danger


def _trim(text: str | None, limit: int = 100) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def track_option(track: Track, value: str, index: int | None = None) -> discord.SelectOption:
    label = f"{index}. {track.title}" if index is not None else track.title
    description = " · ".join(part for part in (track.artist, format_duration(track.duration)) if part)
    return discord.SelectOption(label=_trim(label), description=_trim(description) or None, value=value)


async def notice(interaction: discord.Interaction, text: str, *, error: bool = False) -> None:
    """누른 사람에게만 잠깐 보이는 안내."""
    embed = ui.error_embed(text) if error else ui.info_embed(text)
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True, delete_after=NOTICE_SECONDS)


# ============================================================================
# 패널 (노래 채널에 고정되는 메시지)
# ============================================================================


class PanelLayout(discord.ui.LayoutView):
    """패널 본체. 버튼의 custom_id 가 고정이라 봇을 재시작해도 계속 동작한다."""

    def __init__(
        self,
        cog: "Panel",
        player: GuildPlayer | None = None,
        *,
        autoplay: bool = False,
        everything: bool = False,
    ) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        track = player.current if player else None
        if everything:
            # 재시작 직후 등록용: 모든 버튼을 한 번씩 담는다.
            children: list[discord.ui.Item] = [discord.ui.TextDisplay("패널"), *self._playing_rows(None, autoplay)]
        elif player is None or track is None:
            children = self._idle(player, autoplay)
        else:
            children = self._playing(player, track)
        self.add_item(discord.ui.Container(*children, accent_colour=ui.ACCENT if track else ui.MUTED))

    # ------------------------------------------------------------- building

    def _button(
        self, key: str, label: str, emoji: str, style: discord.ButtonStyle = Secondary, disabled: bool = False
    ) -> discord.ui.Button:
        button: discord.ui.Button = discord.ui.Button(
            label=label, emoji=emoji, style=style, custom_id=f"hq:{key}", disabled=disabled
        )
        button.callback = functools.partial(self.cog.on_panel_button, key)  # type: ignore[method-assign]
        return button

    def _idle(self, player: GuildPlayer | None, autoplay: bool) -> list[discord.ui.Item]:
        autoplay = player.autoplay if player else autoplay
        return [
            discord.ui.TextDisplay("### 🎵 음악 채널"),
            discord.ui.TextDisplay("노래 제목이나 링크를 이 채널에 입력하면 바로 재생돼요."),
            discord.ui.Separator(),
            discord.ui.ActionRow(
                self._button("search", "음악 검색하기", "🔍", Success),
                self._button("plload", "플리 불러오기", "📂"),
                self._button("recent", "최근", "🕘"),
                self._button(
                    "autoplay", f"자동 재생: {'켬' if autoplay else '끔'}", "♾️", Success if autoplay else Secondary
                ),
            ),
        ]

    def _playing(self, player: GuildPlayer, track: Track) -> list[discord.ui.Item]:
        loading = player.current_plan is None
        heading = "불러오는 중…" if loading else ("일시정지됨" if player.is_paused else "음악 재생 중")
        title = discord.utils.escape_markdown(track.title)
        title = f"[{title}]({track.url})" if track.url else title

        lines = [f"**{title}**"]
        if track.artist:
            lines.append(discord.utils.escape_markdown(track.artist))
        position = player.position
        lines.append(ui.progress_bar(position, track.duration))

        details = []
        if not loading and not player.is_paused and track.duration and position is not None:
            # 디스코드가 알아서 줄여 가는 남은 시간 표시(패널을 고치지 않아도 갱신된다).
            details.append(f"<t:{int(time.time() + track.duration - position)}:R> 끝")
        if player.channel is not None:
            details.append(f"🔊 {player.channel.mention}")
        if track.requester_id:
            details.append(f"신청자 <@{track.requester_id}>")
        elif track.requester_name:
            details.append(track.requester_name)
        if player.current_plan is not None:
            details.append(player.current_plan.describe())
        small = [f"-# {' · '.join(details)}"] if details else []
        if player.queue:
            upcoming = _trim(discord.utils.escape_markdown(player.queue[0].display), 80)
            rest = f" · 외 {len(player.queue) - 1}곡" if len(player.queue) > 1 else ""
            small.append(f"-# 다음 곡: {upcoming}{rest}")
        if player.current_info is not None and player.current_info.degraded:
            small.append("-# ⚠️ 유튜브 차단으로 음질이 낮은 우회 소스를 쓰고 있어요. `/음질` 을 확인해 주세요.")
        hint = ui.quality_hint(player)
        if hint:
            small.append(f"-# 💡 {hint}")

        children: list[discord.ui.Item] = [
            discord.ui.TextDisplay(f"### {heading}"),
            discord.ui.TextDisplay("\n".join(lines)),
        ]
        if small:
            children.append(discord.ui.TextDisplay("\n".join(small)))
        image = ui.large_thumbnail(track.thumbnail)
        if image:
            children.append(discord.ui.MediaGallery(discord.MediaGalleryItem(image)))
        children.append(discord.ui.Separator())
        children.extend(self._playing_rows(player, player.autoplay))
        return children

    def _playing_rows(self, player: GuildPlayer | None, autoplay: bool) -> list[discord.ui.Item]:
        paused = bool(player and player.is_paused)
        loop_mode = player.loop_mode if player else LoopMode.OFF
        has_previous = bool(player and player.history)
        return [
            discord.ui.ActionRow(
                self._button("prev", "이전", "⏮️", disabled=player is not None and not has_previous),
                self._button(
                    "pause", "재개" if paused else "일시정지", "▶️" if paused else "⏸️", Success if paused else Primary
                ),
                self._button("skip", "스킵", "⏭️", Primary),
                self._button(
                    "loop", f"반복: {loop_mode.label}", "🔁", Secondary if loop_mode is LoopMode.OFF else Success
                ),
                self._button("stop", "정지", "⏹️", Danger),
            ),
            discord.ui.ActionRow(
                self._button("queue", "대기열", "📋", Primary),
                self._button("seek", "구간 이동", "↔️"),
                self._button("shuffle", "셔플", "🔀"),
                self._button(
                    "autoplay", f"자동 재생: {'켬' if autoplay else '끔'}", "♾️", Success if autoplay else Secondary
                ),
                self._button("search", "음악 검색하기", "🔍", Success),
            ),
            discord.ui.ActionRow(
                self._button("plsave", "플리 저장", "💾"),
                self._button("plload", "플리 불러오기", "📂"),
                self._button("recent", "최근", "🕘"),
                self._button("leave", "나가기", "👋"),
            ),
        ]


# ============================================================================
# 입력 창
# ============================================================================


class SearchModal(discord.ui.Modal, title="음악 검색하기"):
    query: discord.ui.TextInput = discord.ui.TextInput(
        label="음악의 제목이나 링크를 입력하세요", placeholder="예: 아이유 좋은 날", max_length=300
    )

    def __init__(self, cog: "Panel") -> None:
        super().__init__(timeout=300)
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_search(interaction, str(self.query.value))


class SeekModal(discord.ui.Modal, title="구간 이동"):
    when: discord.ui.TextInput = discord.ui.TextInput(
        label="이동할 위치", placeholder="예: 1:30 또는 90(초)", max_length=10
    )

    def __init__(self, cog: "Panel") -> None:
        super().__init__(timeout=300)
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            player = self.cog.music.controllable_player(interaction.guild, interaction.user)  # type: ignore[arg-type]
        except SourceError as exc:
            await notice(interaction, str(exc), error=True)
            return
        seconds = ui.parse_time(str(self.when.value))
        if seconds is None:
            await notice(interaction, "시간은 `1:30` 이나 `90` 처럼 입력해 주세요.", error=True)
        elif not player.seek(seconds):
            await notice(interaction, "지금은 구간을 옮길 수 없습니다.", error=True)
        else:
            await notice(interaction, f"⏩ **{format_duration(seconds)}** 위치로 옮겼어요.")


class PlaylistSaveModal(discord.ui.Modal, title="플레이리스트 저장"):
    name: discord.ui.TextInput = discord.ui.TextInput(
        label="플레이리스트 이름", placeholder="내가 만든 같은 이름이 있으면 덮어써요", max_length=40
    )

    def __init__(self, cog: "Panel") -> None:
        super().__init__(timeout=300)
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            playlist, replaced = self.cog.music.save_playlist(
                interaction.guild, interaction.user, str(self.name.value)  # type: ignore[arg-type]
            )
        except PlaylistError as exc:
            await notice(interaction, str(exc), error=True)
            return
        await interaction.response.send_message(embed=ui.playlist_saved_embed(playlist, replaced), ephemeral=True)


# ============================================================================
# 누른 사람에게만 보이는 화면들
# ============================================================================


class SubView(discord.ui.View):
    """버튼을 누른 사람에게만 보이는 임시 화면의 공통 부분."""

    def __init__(self, cog: "Panel") -> None:
        super().__init__(timeout=SUBVIEW_TIMEOUT)
        self.cog = cog

    def add_button(
        self,
        label: str,
        handler: Callable[[discord.Interaction], Awaitable[None]],
        *,
        emoji: str | None = None,
        style: discord.ButtonStyle = Secondary,
        row: int | None = None,
        disabled: bool = False,
    ) -> None:
        button: discord.ui.Button = discord.ui.Button(label=label, emoji=emoji, style=style, row=row, disabled=disabled)
        button.callback = handler  # type: ignore[method-assign]
        self.add_item(button)

    def add_select(
        self,
        placeholder: str,
        options: list[discord.SelectOption],
        handler: Callable[[discord.Interaction, str], Awaitable[None]],
        row: int | None = None,
    ) -> None:
        select: discord.ui.Select = discord.ui.Select(placeholder=placeholder, options=options[:SELECT_LIMIT], row=row)

        async def callback(interaction: discord.Interaction) -> None:
            await handler(interaction, select.values[0])

        select.callback = callback  # type: ignore[method-assign]
        self.add_item(select)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        if isinstance(error, (SourceError, PlaylistError)):
            await notice(interaction, str(error), error=True)
            return
        log.exception("패널 화면 처리 중 오류", exc_info=error)
        try:
            await notice(interaction, "요청을 처리하는 중 오류가 발생했습니다.", error=True)
        except discord.HTTPException:
            pass


class TrackPicker(SubView):
    """곡 목록에서 하나를 골라 대기열에 넣는 화면(검색 결과, 최근 곡)."""

    def __init__(self, cog: "Panel", tracks: list[Track], placeholder: str) -> None:
        super().__init__(cog)
        self.tracks = tracks[:SELECT_LIMIT]
        options = [track_option(track, str(index)) for index, track in enumerate(self.tracks)]
        self.add_select(placeholder, options, self.chosen)

    async def chosen(self, interaction: discord.Interaction, value: str) -> None:
        source = self.tracks[int(value)]
        # 같은 화면에서 같은 곡을 여러 번 고를 수 있으므로 매번 새 Track 을 만든다.
        track = Track(
            title=source.title, artist=source.artist, duration=source.duration, video_id=source.video_id,
            page_url=source.page_url, thumbnail=source.thumbnail, origin=source.origin,
        )
        await interaction.response.defer(ephemeral=True, thinking=True)
        embed = await self.cog.music.enqueue(
            interaction.guild, interaction.user, Resolved([track]), interaction.channel_id  # type: ignore[arg-type]
        )
        await interaction.followup.send(embed=embed, ephemeral=True)


class QueueView(SubView):
    """대기열: 곡을 골라 바로 재생하거나 뺀다."""

    def __init__(self, cog: "Panel", guild_id: int) -> None:
        super().__init__(cog)
        self.guild_id = guild_id
        self.selected: Track | None = None
        self.build()

    @property
    def player(self) -> GuildPlayer | None:
        return self.cog.bot.players.get(self.guild_id)

    def embed(self, note: str | None = None) -> discord.Embed:
        player = self.player
        lines: list[str] = []
        if note:
            lines += [note, ""]
        if player is None or player.current is None:
            lines.append("재생 중인 곡이 없어요")
        else:
            state = "⏸ 일시정지됨" if player.is_paused else "▶ 재생 중"
            waiting = f" · {len(player.queue)}곡 기다리는 중" if player.queue else ""
            lines += [ui.track_line(player.current), f"-# {state}{waiting}"]
        embed = discord.Embed(title="대기열", description="\n".join(lines), color=ui.ACCENT)
        if player and player.current and player.current.thumbnail:
            embed.set_thumbnail(url=player.current.thumbnail)

        queue = player.queue if player else []
        if queue:
            listing = [
                f"`{i}.` {ui.track_line(track, link=False)}"
                for i, track in enumerate(queue[:QUEUE_LIST_LINES], start=1)
            ]
            if len(queue) > QUEUE_LIST_LINES:
                listing.append(f"… 외 {len(queue) - QUEUE_LIST_LINES}곡")
            embed.add_field(name="\u200b", value="\n".join(listing)[:1024], inline=False)
        else:
            embed.add_field(name="\u200b", value="기다리는 곡이 없어요", inline=False)
        return embed

    def build(self) -> None:
        self.clear_items()
        self.selected = None
        queue = self.player.queue if self.player else []
        if queue:
            options = [
                track_option(track, str(id(track)), index)
                for index, track in enumerate(queue[:SELECT_LIMIT], start=1)
            ]
            self.add_select("곡을 골라 바로 재생·빼기", options, self.chosen, row=0)
            self.add_button("비우기", self.clear, style=Danger, row=1)
        self.add_button("새로고침", self.refresh, row=1)

    def _find(self, key: str) -> tuple[int, Track] | None:
        """고른 곡이 지금 대기열의 몇 번째인지 찾는다(그 사이 순서가 바뀌었을 수 있다)."""
        for position, track in enumerate(self.player.queue if self.player else [], start=1):
            if str(id(track)) == key:
                return position, track
        return None

    def _controllable(self, interaction: discord.Interaction) -> GuildPlayer:
        return self.cog.music.controllable_player(interaction.guild, interaction.user)  # type: ignore[arg-type]

    async def chosen(self, interaction: discord.Interaction, value: str) -> None:
        found = self._find(value)
        if found is None:
            self.build()
            await interaction.response.edit_message(embed=self.embed("그 곡은 이미 대기열에 없어요."), view=self)
            return
        position, track = found
        self.selected = track
        self.clear_items()
        self.add_button("바로 재생", self.play_now, emoji="⏭️", style=Primary)
        self.add_button("빼기", self.remove, emoji="🗑️")
        self.add_button("돌아가기", self.refresh, emoji="◀️")
        embed = discord.Embed(
            title="고른 곡", description=f"`{position}.` {ui.track_line(track)}", color=ui.ACCENT
        )
        await interaction.response.edit_message(embed=embed, view=self)

    async def play_now(self, interaction: discord.Interaction) -> None:
        player = self._controllable(interaction)
        found = self._find(str(id(self.selected)))
        note = "그 곡은 이미 대기열에 없어요."
        if found is not None:
            player.play_now(found[0])
            note = f"⏭ **{discord.utils.escape_markdown(found[1].title)}** 곡을 바로 재생해요"
        self.build()
        await interaction.response.edit_message(embed=self.embed(note), view=self)

    async def remove(self, interaction: discord.Interaction) -> None:
        player = self._controllable(interaction)
        found = self._find(str(id(self.selected)))
        note = "그 곡은 이미 대기열에 없어요."
        if found is not None:
            player.remove(found[0])
            note = f"✅ **{discord.utils.escape_markdown(found[1].title)}** 곡을 뺐어요"
        self.build()
        await interaction.response.edit_message(embed=self.embed(note), view=self)

    async def clear(self, interaction: discord.Interaction) -> None:
        count = self._controllable(interaction).clear_queue()
        self.build()
        await interaction.response.edit_message(embed=self.embed(f"✅ 기다리던 {count}곡을 모두 뺐어요"), view=self)

    async def refresh(self, interaction: discord.Interaction) -> None:
        self.build()
        await interaction.response.edit_message(embed=self.embed(), view=self)


class PlaylistView(SubView):
    """저장한 플레이리스트를 골라 불러오거나 지운다."""

    def __init__(self, cog: "Panel", guild_id: int) -> None:
        super().__init__(cog)
        self.guild_id = guild_id
        self.selected: Playlist | None = None
        self.build()

    def playlists(self) -> list[Playlist]:
        return self.cog.bot.store.list_playlists(self.guild_id)

    def embed(self, note: str | None = None) -> discord.Embed:
        embed = ui.playlist_list_embed(self.playlists())
        if note:
            embed.description = f"{note}\n\n{embed.description}"
        return embed

    def build(self) -> None:
        self.clear_items()
        self.selected = None
        playlists = self.playlists()
        if playlists:
            options = [
                discord.SelectOption(
                    label=_trim(playlist.name),
                    description=_trim(
                        " · ".join(part for part in (f"{playlist.track_count}곡", playlist.owner_name) if part)
                    ),
                    value=str(playlist.id),
                )
                for playlist in playlists[:SELECT_LIMIT]
            ]
            self.add_select("불러올 플레이리스트를 골라 주세요", options, self.chosen, row=0)
        self.add_button("새로고침", self.back, row=1)

    async def chosen(self, interaction: discord.Interaction, value: str) -> None:
        playlist = self.cog.bot.store.get_playlist_by_id(self.guild_id, int(value))
        if playlist is None:
            self.build()
            await interaction.response.edit_message(embed=self.embed("그 플레이리스트는 이미 지워졌어요."), view=self)
            return
        self.selected = playlist
        tracks = self.cog.bot.store.playlist_tracks(playlist.id)
        member: discord.Member = interaction.user  # type: ignore[assignment]
        may_delete = playlist.owner_id == member.id or self.cog.music.can_manage(member)
        self.clear_items()
        self.add_button("대기열에 추가", functools.partial(self.load, shuffle=False), emoji="▶️", style=Primary)
        self.add_button("섞어서 추가", functools.partial(self.load, shuffle=True), emoji="🔀")
        self.add_button("삭제", self.delete, emoji="🗑️", style=Danger, disabled=not may_delete)
        self.add_button("돌아가기", self.back, emoji="◀️")
        await interaction.response.edit_message(embed=ui.playlist_detail_embed(playlist, tracks), view=self)

    async def load(self, interaction: discord.Interaction, *, shuffle: bool) -> None:
        assert self.selected is not None
        playlist = self.cog.bot.store.get_playlist_by_id(self.guild_id, self.selected.id)
        if playlist is None:
            raise PlaylistError("그 플레이리스트는 이미 지워졌어요.")
        self.cog.music.check_voice(interaction.guild, interaction.user)  # type: ignore[arg-type]
        await interaction.response.defer(ephemeral=True, thinking=True)
        embed = await self.cog.music.load_playlist(
            interaction.guild, interaction.user, playlist, interaction.channel_id, shuffle=shuffle  # type: ignore[arg-type]
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def delete(self, interaction: discord.Interaction) -> None:
        assert self.selected is not None
        member: discord.Member = interaction.user  # type: ignore[assignment]
        playlist = self.cog.bot.store.delete_playlist(
            self.guild_id, self.selected.id, member.id, can_manage=self.cog.music.can_manage(member)
        )
        self.build()
        note = f"🗑 **{discord.utils.escape_markdown(playlist.name)}** 플레이리스트를 지웠어요"
        await interaction.response.edit_message(embed=self.embed(note), view=self)

    async def back(self, interaction: discord.Interaction) -> None:
        self.build()
        await interaction.response.edit_message(embed=self.embed(), view=self)


# ============================================================================
# Cog
# ============================================================================


class Panel(commands.Cog):
    def __init__(self, bot: "HQBot") -> None:
        self.bot = bot
        self._dirty: set[int] = set()
        self._tasks: dict[int, asyncio.Task] = {}
        self._channel_ids: set[int] = bot.store.panel_channel_ids()

    @property
    def music(self) -> "Music":
        return self.bot.get_cog("Music")  # type: ignore[return-value]

    async def cog_load(self) -> None:
        # 재시작 후에도 기존 패널의 버튼이 동작하도록 등록한다.
        self.bot.add_view(PanelLayout(self, everything=True))
        interval = self.bot.config.progress_update_seconds
        if interval > 0:
            self.progress_tick.change_interval(seconds=interval)
            self.progress_tick.start()

    async def cog_unload(self) -> None:
        self.progress_tick.cancel()
        for task in self._tasks.values():
            task.cancel()

    # -------------------------------------------------------------- refresh

    @tasks.loop(seconds=5)
    async def progress_tick(self) -> None:
        """재생 중인 서버의 패널을 주기적으로 갱신해 진행 바가 차오르게 한다."""
        for guild in self.bot.guilds:
            player = self.bot.players.get(guild.id)
            if player is None or player.current_plan is None or player.is_paused:
                continue
            if not player.is_playing or humans_in(player.channel) == 0:
                continue
            self.schedule_refresh(guild.id)

    @progress_tick.before_loop
    async def _wait_until_ready(self) -> None:
        await self.bot.wait_until_ready()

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

    def render(self, guild_id: int) -> PanelLayout:
        player = self.bot.players.get(guild_id)
        return PanelLayout(self, player, autoplay=self.bot.store.get_autoplay(guild_id))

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

        layout = self.render(guild_id)
        if location.message_id is not None:
            old = channel.get_partial_message(location.message_id)
            player = self.bot.players.get(guild_id)
            age = (discord.utils.utcnow() - discord.utils.snowflake_time(location.message_id)).total_seconds()
            stale = age > PANEL_MAX_AGE and player is not None and player.current is not None
            try:
                if not stale:
                    await old.edit(view=layout)
                    return
            except discord.NotFound:
                old = None  # 패널 메시지가 지워졌으면 새로 만든다
            except discord.Forbidden:
                log.warning("패널을 수정할 권한이 없습니다 (서버 %s)", guild_id)
                return
            except discord.HTTPException as exc:
                if exc.status != 400:
                    raise
                # 예전 형식(임베드)의 패널은 새 형식으로 고칠 수 없어 지우고 새로 보낸다.
                log.info("패널을 새로 보냅니다 (서버 %s): %s", guild_id, exc)
            if old is not None:
                try:
                    await old.delete()
                except discord.HTTPException:
                    pass
        try:
            message = await channel.send(view=layout, silent=True)
        except discord.Forbidden:
            log.warning("노래 채널에 메시지를 보낼 권한이 없습니다 (서버 %s)", guild_id)
            return
        self.bot.store.set_panel(guild_id, channel.id, message.id)

    # -------------------------------------------------------- panel buttons

    async def on_panel_button(self, key: str, interaction: discord.Interaction) -> None:
        """패널 버튼 처리. 조작 결과는 패널을 그 자리에서 고쳐 보여준다."""
        guild: discord.Guild = interaction.guild  # type: ignore[assignment]
        try:
            await self._handle_button(key, interaction, guild)
        except (SourceError, PlaylistError) as exc:
            await notice(interaction, str(exc), error=True)
        except discord.HTTPException:
            log.warning("패널 버튼 응답 실패 (%s)", key, exc_info=True)
        except Exception:
            log.exception("패널 버튼 처리 중 오류 (%s)", key)
            try:
                await notice(interaction, "요청을 처리하는 중 오류가 발생했습니다.", error=True)
            except discord.HTTPException:
                pass

    async def _handle_button(self, key: str, interaction: discord.Interaction, guild: discord.Guild) -> None:
        member: discord.Member = interaction.user  # type: ignore[assignment]

        # --- 조작 없이 화면을 여는 버튼들
        if key == "search":
            await interaction.response.send_modal(SearchModal(self))
            return
        if key == "queue":
            queue_view = QueueView(self, guild.id)
            await interaction.response.send_message(embed=queue_view.embed(), view=queue_view, ephemeral=True)
            return
        if key == "plload":
            playlist_view = PlaylistView(self, guild.id)
            await interaction.response.send_message(embed=playlist_view.embed(), view=playlist_view, ephemeral=True)
            return
        if key == "recent":
            tracks = self.bot.store.recent(guild.id)
            if not tracks:
                await notice(interaction, "아직 재생한 곡이 없어요.")
                return
            picker = TrackPicker(self, tracks, "다시 들을 곡을 골라 주세요")
            await interaction.response.send_message(
                embed=ui.info_embed("🕘 최근에 재생한 곡이에요"), view=picker, ephemeral=True
            )
            return
        if key == "autoplay":
            player = self.bot.players.get(guild.id)
            enabled = not self.bot.store.get_autoplay(guild.id)
            if player is not None:
                self.music.controllable_player(guild, member)
                player.set_autoplay(enabled)
            else:
                self.bot.store.set_autoplay(guild.id, enabled)
            await self._update_panel(interaction)
            return

        # --- 재생을 조작하는 버튼들: 봇과 같은 음성 채널에 있어야 한다
        player = self.music.controllable_player(guild, member)
        if key == "seek":
            if player.current is None or player.current_plan is None:
                raise SourceError("재생 중인 곡이 없습니다.")
            await interaction.response.send_modal(SeekModal(self))
            return
        if key == "plsave":
            if player.current is None and not player.queue:
                raise PlaylistError("저장할 곡이 없습니다.")
            await interaction.response.send_modal(PlaylistSaveModal(self))
            return
        if key == "leave":
            await interaction.response.defer()
            await self.bot.players.destroy(guild.id, reason="manual")
            return

        if key == "prev":
            if not player.previous():
                raise SourceError("이전에 재생한 곡이 없습니다.")
        elif key == "pause":
            if player.toggle_pause() is None:
                raise SourceError("재생 중인 곡이 없습니다.")
        elif key == "skip":
            if not player.skip():
                raise SourceError("넘길 곡이 없습니다.")
        elif key == "loop":
            player.set_loop(player.loop_mode.next())
        elif key == "stop":
            player.stop()
        elif key == "shuffle":
            if len(player.queue) < 2:
                raise SourceError("섞을 곡이 2곡 이상 있어야 합니다.")
            player.shuffle()
        else:
            raise SourceError("알 수 없는 버튼입니다.")
        await self._update_panel(interaction)

    async def _update_panel(self, interaction: discord.Interaction) -> None:
        """버튼을 누른 그 메시지를 바로 고친다(따로 안내 메시지를 띄우지 않는다)."""
        await interaction.response.edit_message(view=self.render(interaction.guild_id))  # type: ignore[arg-type]

    async def handle_search(self, interaction: discord.Interaction, query: str) -> None:
        """검색 창 입력 처리: 링크는 바로 넣고, 검색어는 결과를 보여 고르게 한다."""
        query = query.strip()
        guild: discord.Guild = interaction.guild  # type: ignore[assignment]
        member: discord.Member = interaction.user  # type: ignore[assignment]
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            self.music.check_voice(guild, member)
            if classify(query).kind != "search":
                embed = await self.music.request_play(guild, member, query, interaction.channel_id)
                await interaction.followup.send(embed=embed, ephemeral=True)
                return
            tracks = await asyncio.to_thread(self.bot.ytmusic.search_songs, query, SEARCH_RESULTS)
            if not tracks:
                embed = await self.music.request_play(guild, member, query, interaction.channel_id)
                await interaction.followup.send(embed=embed, ephemeral=True)
                return
        except (SourceError, PlaylistError) as exc:
            await interaction.followup.send(embed=ui.error_embed(str(exc)), ephemeral=True)
            return
        except Exception:
            log.exception("검색 처리 중 오류")
            await interaction.followup.send(embed=ui.error_embed("검색하는 중 오류가 발생했습니다."), ephemeral=True)
            return
        picker = TrackPicker(self, tracks, "재생할 곡을 골라 주세요")
        await interaction.followup.send(
            embed=ui.info_embed(f"🔍 **{discord.utils.escape_markdown(_trim(query, 80))}** 검색 결과예요"),
            view=picker,
            ephemeral=True,
        )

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

        try:
            async with message.channel.typing():
                embed = await self.music.request_play(message.guild, message.author, query, message.channel.id)
        except (SourceError, PlaylistError) as exc:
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

        message = await channel.send(view=self.render(guild.id), silent=True)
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
        await self.music.cog_app_command_error(interaction, error)
