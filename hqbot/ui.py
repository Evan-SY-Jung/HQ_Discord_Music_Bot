"""임베드(메시지 카드) 만들기."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import discord

from .models import LoopMode, Track, format_duration
from .sources.resolver import Resolved

if TYPE_CHECKING:
    from .player import GuildPlayer
    from .store import Playlist

ACCENT = 0x7C5CFF
ERROR = 0xED4245
MUTED = 0x2B2D31
QUEUE_PAGE_SIZE = 10
PANEL_QUEUE_PREVIEW = 5
PROGRESS_SEGMENTS = 20
_SIZED_IMAGE = re.compile(r"=w\d+-h\d+")


def progress_bar(position: float | None, duration: int | float | None, segments: int = PROGRESS_SEGMENTS) -> str:
    """재생 위치만큼 채워진 막대. 예: ``1:23 ▰▰▰▰▰▰▰▰▱▱▱▱▱▱▱▱▱▱▱▱ 3:00``"""
    if position is None:
        return f"`--:--` {'▱' * segments} `{format_duration(duration)}`"
    if not duration:
        return f"`{format_duration(position)}` 재생 중"
    ratio = max(0.0, min(1.0, position / duration))
    filled = min(segments, int(ratio * segments + 1e-9))
    return f"`{format_duration(position)}` {'▰' * filled}{'▱' * (segments - filled)} `{format_duration(duration)}`"


def parse_time(text: str) -> int | None:
    """'90', '1:30', '1:02:03' 같은 입력을 초로 바꾼다. 알 수 없으면 None."""
    text = text.strip().replace("：", ":")
    if not text:
        return None
    try:
        parts = [int(part) for part in text.split(":")]
    except ValueError:
        return None
    if len(parts) > 3 or any(part < 0 for part in parts) or any(part >= 60 for part in parts[1:]):
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds


def large_thumbnail(url: str | None) -> str | None:
    """유튜브 뮤직 앨범 표지는 작은 크기로 오므로 큰 크기의 주소로 바꾼다."""
    if not url:
        return None
    if "googleusercontent.com" in url or "ggpht.com" in url:
        return _SIZED_IMAGE.sub("=w544-h544", url)
    return url


def _escape(text: str | None) -> str:
    return discord.utils.escape_markdown(text or "")


def track_line(track: Track, *, link: bool = True) -> str:
    title = _escape(track.title)
    if link and track.url:
        title = f"[{title}]({track.url})"
    parts = [title]
    if track.artist:
        parts.append(_escape(track.artist))
    parts.append(format_duration(track.duration))
    return " · ".join(parts)


def _requester(track: Track) -> str | None:
    if track.requester_id:
        return f"<@{track.requester_id}>"
    return track.requester_name


def error_embed(message: str) -> discord.Embed:
    return discord.Embed(description=f"⚠️ {message}", color=ERROR)


def info_embed(message: str) -> discord.Embed:
    return discord.Embed(description=message, color=ACCENT)


def added_embed(resolved: Resolved, added: int, queue_length: int, starts_now: bool) -> discord.Embed:
    if resolved.is_collection:
        embed = discord.Embed(
            title="플레이리스트 추가",
            description=f"**{_escape(resolved.title)}** 에서 **{added}곡**을 대기열에 넣었습니다.",
            color=ACCENT,
        )
        notes = []
        if added < len(resolved.tracks):
            notes.append("대기열이 가득 차 일부만 추가했습니다.")
        elif resolved.truncated:
            notes.append(f"한 번에 최대 {len(resolved.tracks)}곡까지 추가합니다.")
        if resolved.tracks and resolved.tracks[0].origin == "spotify":
            notes.append("스포티파이 곡은 유튜브 뮤직에서 같은 곡을 찾아 재생합니다.")
        if notes:
            embed.set_footer(text=" ".join(notes))
        return embed

    track = resolved.tracks[0]
    embed = discord.Embed(
        title="바로 재생" if starts_now else "대기열에 추가",
        description=track_line(track),
        color=ACCENT,
    )
    if not starts_now:
        embed.set_footer(text=f"대기열 {queue_length}번째")
    if track.thumbnail:
        embed.set_thumbnail(url=track.thumbnail)
    return embed


def quality_hint(player: "GuildPlayer") -> str | None:
    """채널 비트레이트가 서버 한도보다 낮을 때 보여줄 안내."""
    channel = player.channel
    if channel is None:
        return None
    limit = int(player.guild.bitrate_limit)
    if channel.bitrate < limit:
        return (
            f"이 채널은 {channel.bitrate // 1000}kbps 로 설정되어 있습니다. "
            f"서버 한도는 {limit // 1000}kbps 입니다. `/음질` 에서 올릴 수 있습니다."
        )
    return None


def now_playing_embed(player: "GuildPlayer | None", *, autoplay: bool = False, panel: bool = False) -> discord.Embed:
    """지금 재생 중인 곡 카드. 노래 채널의 패널과 일반 알림에 함께 쓴다."""
    track = player.current if player else None
    if player is None or track is None:
        embed = discord.Embed(
            title="재생 중인 곡이 없습니다",
            description="이 채널에 **노래 제목이나 링크**를 입력하면 바로 재생됩니다." if panel else "`/재생` 으로 노래를 틀어보세요.",
            color=MUTED,
        )
        embed.set_footer(text=f"반복: {LoopMode.OFF.label} · 자동 재생: {'켬' if autoplay else '끔'}")
        return embed

    loading = player.current_plan is None
    title = "불러오는 중…" if loading else ("일시정지됨" if player.is_paused else "지금 재생 중")
    lines = [track_line(track)]
    requester = _requester(track)
    if requester:
        lines.append(f"신청: {requester}")
    if player.current_plan:
        lines.append(progress_bar(player.position, track.duration))
        lines.append(f"음질: {player.current_plan.describe()} (채널 {player.current_plan.channel_kbps}kbps)")
    if player.current_info and player.current_info.degraded:
        lines.append("⚠️ 유튜브 차단으로 음질이 낮은 우회 소스를 쓰고 있습니다. `/음질` 을 확인해 주세요.")
    embed = discord.Embed(title=title, description="\n".join(lines), color=ACCENT)
    if track.thumbnail:
        embed.set_thumbnail(url=track.thumbnail)

    if panel:
        if player.queue:
            preview = [
                f"`{i}.` {track_line(t, link=False)}"
                for i, t in enumerate(player.queue[:PANEL_QUEUE_PREVIEW], start=1)
            ]
            rest = len(player.queue) - PANEL_QUEUE_PREVIEW
            if rest > 0:
                preview.append(f"… 외 {rest}곡")
            embed.add_field(name=f"다음 곡 ({len(player.queue)})", value="\n".join(preview)[:1024], inline=False)
        hint = quality_hint(player)
        if hint:
            embed.add_field(name="음질 안내", value=hint, inline=False)

    embed.set_footer(
        text=f"반복: {player.loop_mode.label} · 자동 재생: {'켬' if player.autoplay else '끔'}"
    )
    return embed


def queue_embed(player: "GuildPlayer", page: int = 1) -> discord.Embed:
    total = len(player.queue)
    pages = max(1, (total + QUEUE_PAGE_SIZE - 1) // QUEUE_PAGE_SIZE)
    page = max(1, min(page, pages))
    start = (page - 1) * QUEUE_PAGE_SIZE

    lines = []
    if player.current:
        lines.append(f"**지금** {track_line(player.current)}")
        lines.append("")
    if total == 0:
        lines.append("대기 중인 곡이 없습니다.")
    for i, track in enumerate(player.queue[start : start + QUEUE_PAGE_SIZE], start=start + 1):
        lines.append(f"`{i}.` {track_line(track, link=False)}")

    known = [t.duration for t in player.queue if t.duration]
    footer = f"{page}/{pages} 쪽 · 총 {total}곡"
    if known:
        footer += f" · 약 {format_duration(sum(known))}"
    footer += f" · 반복: {player.loop_mode.label} · 자동 재생: {'켬' if player.autoplay else '끔'}"

    embed = discord.Embed(title="대기열", description="\n".join(lines)[:4000], color=ACCENT)
    embed.set_footer(text=footer)
    return embed


def playlist_saved_embed(playlist: "Playlist", replaced: bool) -> discord.Embed:
    verb = "덮어썼습니다" if replaced else "저장했습니다"
    embed = discord.Embed(
        title="플레이리스트 저장",
        description=f"💾 **{_escape(playlist.name)}** 에 **{playlist.track_count}곡**을 {verb}.",
        color=ACCENT,
    )
    embed.set_footer(text="패널의 '플리 불러오기' 버튼이나 /플리불러오기 로 다시 들을 수 있습니다.")
    return embed


def playlist_line(playlist: "Playlist") -> str:
    owner = f" · {_escape(playlist.owner_name)}" if playlist.owner_name else ""
    length = f" · {format_duration(playlist.total_seconds)}" if playlist.total_seconds else ""
    return f"**{_escape(playlist.name)}** · {playlist.track_count}곡{length}{owner}"


def playlist_list_embed(playlists: list["Playlist"]) -> discord.Embed:
    if not playlists:
        return discord.Embed(
            title="플레이리스트",
            description="저장된 플레이리스트가 없습니다.\n노래를 틀어 놓고 패널의 **플리 저장** 버튼을 눌러 보세요.",
            color=MUTED,
        )
    lines = [f"`{i}.` {playlist_line(p)}" for i, p in enumerate(playlists[:25], start=1)]
    if len(playlists) > 25:
        lines.append(f"… 외 {len(playlists) - 25}개")
    return discord.Embed(title="플레이리스트", description="\n".join(lines), color=ACCENT)


def playlist_detail_embed(playlist: "Playlist", tracks: list[Track]) -> discord.Embed:
    lines = [playlist_line(playlist), ""]
    lines += [f"`{i}.` {track_line(t, link=False)}" for i, t in enumerate(tracks[:10], start=1)]
    if len(tracks) > 10:
        lines.append(f"… 외 {len(tracks) - 10}곡")
    return discord.Embed(title="고른 플레이리스트", description="\n".join(lines)[:4000], color=ACCENT)
