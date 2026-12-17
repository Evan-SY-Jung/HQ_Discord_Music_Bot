"""/재생 요청이 검색 → 음성 연결 → 대기열 → 안내 카드까지 이어지는지 가짜 디스코드 객체로 확인한다."""

import asyncio
from types import SimpleNamespace

import discord
import pytest

import hqbot.player as player_module
from hqbot import ui
from hqbot.cogs.music import Music
from hqbot.models import LoopMode, Track
from hqbot.player import PlayerManager
from hqbot.sources import SourceError
from hqbot.sources.resolver import Resolved
from hqbot.store import Store

from .test_player import FakeSource, FakeVoice, FakeYouTube, FakeYTMusic, song


class FakeVoiceChannel:
    def __init__(self, channel_id=10, bitrate=384_000, allowed=True):
        self.id, self.bitrate, self.allowed = channel_id, bitrate, allowed
        self.members = [SimpleNamespace(bot=False)]
        self.mention = f"<#{channel_id}>"
        self.voice: FakeVoice | None = None

    def permissions_for(self, member):
        return discord.Permissions(view_channel=True, connect=self.allowed, speak=self.allowed)

    async def connect(self, **kwargs):
        self.voice = FakeVoice(hold=True)
        self.voice.channel = self
        return self.voice


class FakeResolver:
    def __init__(self):
        self.result: Resolved | Exception = Resolved([song(1)])
        self.queries: list[str] = []

    async def resolve(self, text):
        self.queries.append(text)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
def world(config, monkeypatch):
    monkeypatch.setattr(player_module.discord, "FFmpegOpusAudio", FakeSource)
    events = []
    bot = SimpleNamespace(
        config=config, store=Store(":memory:"), youtube=FakeYouTube(), ytmusic=FakeYTMusic(),
        resolver=FakeResolver(), dispatch=lambda name, *args: events.append((name, *args)),
    )
    bot.players = PlayerManager(bot)
    guild = SimpleNamespace(id=1, name="서버", me=SimpleNamespace(id=999), voice_client=None, bitrate_limit=384000.0)
    channel = FakeVoiceChannel()
    member = SimpleNamespace(id=42, display_name="에반", voice=SimpleNamespace(channel=channel))
    return SimpleNamespace(bot=bot, guild=guild, channel=channel, member=member, music=Music(bot), events=events)


async def wait_playing(player):
    async with asyncio.timeout(3):
        while not player.voice.played or player.current_plan is None:
            await asyncio.sleep(0.01)


async def test_first_request_connects_and_starts_playing(world):
    embed = await world.music.request_play(world.guild, world.member, "아무 노래", 555)
    assert embed.title == "바로 재생"
    player = world.bot.players.get(world.guild.id)
    await wait_playing(player)
    assert player.current.requester_id == 42 and player.text_channel_id == 555

    card = ui.now_playing_embed(player, panel=True)
    assert card.title == "지금 재생 중"
    assert "원본 그대로 전달" in card.description and "채널 384kbps" in card.description
    assert "<@42>" in card.description
    await world.bot.players.destroy(world.guild.id)


async def test_second_request_is_queued_and_playlist_summary_is_shown(world):
    await world.music.request_play(world.guild, world.member, "첫 곡", 555)
    player = world.bot.players.get(world.guild.id)
    await wait_playing(player)

    world.bot.resolver.result = Resolved([song(2)])
    embed = await world.music.request_play(world.guild, world.member, "둘째 곡", 555)
    assert embed.title == "대기열에 추가" and embed.footer.text == "대기열 1번째"

    spotify = [Track(title=f"S{n}", artist="A", duration=200, origin="spotify") for n in range(3)]
    world.bot.resolver.result = Resolved(spotify, title="내 플리")
    embed = await world.music.request_play(world.guild, world.member, "https://open.spotify.com/playlist/x", 555)
    assert "3곡" in embed.description and "유튜브 뮤직" in embed.footer.text
    assert len(player.queue) == 4

    queue_card = ui.queue_embed(player)
    assert "**지금**" in queue_card.description and "`4.`" in queue_card.description
    assert "총 4곡" in queue_card.footer.text

    player.set_loop(LoopMode.ALL)
    panel = ui.now_playing_embed(player, panel=True)
    assert panel.fields[0].name == "다음 곡 (4)" and "반복: 전체" in panel.footer.text
    await world.bot.players.destroy(world.guild.id)


async def test_requests_are_refused_with_a_reason(world):
    nobody = SimpleNamespace(id=1, display_name="x", voice=None)
    with pytest.raises(SourceError, match="음성 채널"):
        await world.music.request_play(world.guild, nobody, "노래", 555)

    world.channel.allowed = False
    with pytest.raises(SourceError, match="권한"):
        await world.music.request_play(world.guild, world.member, "노래", 555)
    world.channel.allowed = True

    world.bot.resolver.result = SourceError("검색 결과가 없습니다.")
    with pytest.raises(SourceError, match="검색 결과"):
        await world.music.request_play(world.guild, world.member, "없는 노래", 555)
    assert world.bot.players.get(world.guild.id) is None  # 실패한 요청으로는 음성 채널에 들어가지 않는다


async def test_other_channel_cannot_steal_a_bot_that_is_in_use(world):
    await world.music.request_play(world.guild, world.member, "노래", 555)
    player = world.bot.players.get(world.guild.id)
    await wait_playing(player)

    other = SimpleNamespace(id=7, display_name="다른 사람", voice=SimpleNamespace(channel=FakeVoiceChannel(20)))
    with pytest.raises(SourceError, match="사용 중"):
        await world.music.request_play(world.guild, other, "노래", 555)
    with pytest.raises(SourceError, match="들어와 있어야"):
        world.music.controllable_player(world.guild, other)
    assert world.music.controllable_player(world.guild, world.member) is player
    await world.bot.players.destroy(world.guild.id)


async def test_low_channel_bitrate_is_pointed_out(world):
    world.channel.bitrate = 64_000
    await world.music.request_play(world.guild, world.member, "노래", 555)
    player = world.bot.players.get(world.guild.id)
    await wait_playing(player)
    assert player.current_plan.mode == "encode" and player.current_plan.bitrate_kbps == 64
    hint = ui.quality_hint(player)
    assert "64kbps" in hint and "384kbps" in hint
    await world.bot.players.destroy(world.guild.id)


def test_idle_cards_render():
    assert ui.now_playing_embed(None, autoplay=True, panel=True).footer.text.endswith("자동 재생: 켬")
    assert "/재생" in ui.now_playing_embed(None).description
