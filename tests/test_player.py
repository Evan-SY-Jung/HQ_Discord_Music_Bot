"""플레이어의 대기열 동작을 가짜 음성 연결로 검증한다."""

import asyncio
import threading
from types import SimpleNamespace

import pytest

import hqbot.player as player_module
from hqbot.models import LoopMode, StreamInfo, Track
from hqbot.player import GuildPlayer, PlayerManager
from hqbot.sources import SourceError
from hqbot.store import Store


class FakeSource:
    def __init__(self, url, **kwargs):
        self.url, self.kwargs = url, kwargs

    def cleanup(self):
        pass


class FakeVoice:
    """play() 가 불리면 곧바로(다른 스레드에서) 끝났다고 알려주는 음성 연결."""

    def __init__(self, humans=1, hold=False):
        self.channel = SimpleNamespace(
            bitrate=384_000, members=[SimpleNamespace(bot=False) for _ in range(humans)], mention="#voice"
        )
        self.played: list[str] = []
        self.hold = hold
        self._after = None
        self._playing = False
        self._paused = False
        self.connected = True

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return self._playing and not self._paused

    def is_paused(self):
        return self._paused

    def pause(self):
        self._paused = True

    def resume(self):
        self._paused = False

    def play(self, source, after=None):
        self.played.append(source.url)
        self._after, self._playing = after, True
        if not self.hold:
            threading.Timer(0.01, self._finish).start()

    def _finish(self):
        if self._playing:
            self._playing = self._paused = False
            self._after(None)

    def stop(self):
        self._finish()

    async def disconnect(self, force=False):
        self.connected = False


class FakeYouTube:
    def __init__(self):
        self.fail: set[str] = set()

    def extract_stream(self, url):
        if url in self.fail:
            raise SourceError("가져올 수 없음")
        return StreamInfo(url="stream:" + url, acodec="opus", abr=141.0, asr=48000, extractor="Youtube")

    def search_first(self, query):
        return None


class FakeYTMusic:
    def __init__(self):
        self.radio_tracks: list[Track] = []
        self.matches: dict[str, Track] = {}

    def radio(self, video_id, limit=25):
        return list(self.radio_tracks)

    def find_match(self, title, artist, duration):
        return self.matches.get(title)


@pytest.fixture
def env(config, monkeypatch):
    monkeypatch.setattr(player_module.discord, "FFmpegOpusAudio", FakeSource)
    monkeypatch.setattr(player_module, "QUICK_FAIL_SECONDS", 0.0)  # 가짜 재생은 즉시 끝난다
    events: list[tuple] = []
    bot = SimpleNamespace(
        config=config,
        store=Store(":memory:"),
        youtube=FakeYouTube(),
        ytmusic=FakeYTMusic(),
        dispatch=lambda name, *args: events.append((name, *args)),
    )
    bot.players = PlayerManager(bot)
    guild = SimpleNamespace(id=1, name="테스트 서버")
    return SimpleNamespace(bot=bot, guild=guild, events=events)


def make_player(env, voice=None) -> GuildPlayer:
    player = GuildPlayer(env.bot, env.guild)
    player.voice = voice or FakeVoice()
    env.bot.players._players[env.guild.id] = player
    return player


def song(n: int) -> Track:
    return Track(title=f"곡{n}", video_id=f"id{n:09d}", duration=1)


def url(n: int) -> str:
    return f"stream:https://www.youtube.com/watch?v=id{n:09d}"


async def settle(player: GuildPlayer, count: int, timeout: float = 3.0) -> None:
    """곡이 count 번 재생될 때까지 기다린다."""
    async with asyncio.timeout(timeout):
        while len(player.voice.played) < count:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.08)


async def test_queue_plays_in_order_and_reports_quality(env):
    player = make_player(env)
    assert player.add([song(1), song(2), song(3)]) == 3
    player.start()
    await settle(player, 3)
    assert player.voice.played == [url(1), url(2), url(3)]
    assert player.current is None and player.queue == []
    starts = [e for e in env.events if e[0] == "hq_track_start"]
    assert len(starts) == 3 and starts[0][3].is_passthrough
    await player.close()


async def test_loop_one_repeats_until_skipped(env):
    voice = FakeVoice(hold=True)
    player = make_player(env, voice)
    player.set_loop(LoopMode.ONE)
    player.add([song(1), song(2)])
    player.start()
    await settle(player, 1)
    voice._finish()            # 곡이 자연스럽게 끝남 → 같은 곡 반복
    await settle(player, 2)
    assert voice.played == [url(1), url(1)]
    assert player.skip()       # 스킵하면 한 곡 반복이어도 다음 곡으로
    await settle(player, 3)
    assert voice.played[-1] == url(2)
    await player.close()


async def test_loop_all_cycles_the_queue(env):
    player = make_player(env)
    player.set_loop(LoopMode.ALL)
    player.add([song(1), song(2)])
    player.start()
    await settle(player, 5)
    assert player.voice.played[:5] == [url(1), url(2), url(1), url(2), url(1)]
    await player.close()


async def test_stop_clears_queue_and_does_not_requeue_or_autoplay(env):
    voice = FakeVoice(hold=True)
    player = make_player(env, voice)
    player.set_loop(LoopMode.ALL)
    player.set_autoplay(True)
    env.bot.ytmusic.radio_tracks = [song(9)]
    player.add([song(1), song(2)])
    player.start()
    await settle(player, 1)
    player.stop()
    await asyncio.sleep(0.2)
    assert voice.played == [url(1)]
    assert player.queue == [] and player.current is None
    await player.close()


async def test_autoplay_continues_with_a_similar_song_not_recently_played(env):
    player = make_player(env)
    player.set_autoplay(True)
    assert env.bot.store.get_autoplay(env.guild.id) is True  # 설정이 저장된다
    env.bot.ytmusic.radio_tracks = [song(1), song(7)]  # 곡1은 방금 들었으니 건너뛰어야 한다
    player.add([song(1)])
    player.start()
    await settle(player, 2)
    assert player.voice.played[:2] == [url(1), url(7)]
    await player.close()


async def test_autoplay_waits_when_nobody_is_listening(env):
    player = make_player(env, FakeVoice(humans=0))
    player.set_autoplay(True)
    env.bot.ytmusic.radio_tracks = [song(7)]
    player.add([song(1)])
    player.start()
    await settle(player, 1)
    await asyncio.sleep(0.2)
    assert player.voice.played == [url(1)]
    await player.close()


async def test_spotify_track_is_matched_on_youtube_music_before_playing(env):
    player = make_player(env)
    env.bot.ytmusic.matches["Song A"] = Track(title="Song A", video_id="id000000042", duration=1)
    track = Track(title="Song A", artist="Artist", duration=1, origin="spotify")
    player.add([track])
    player.start()
    await settle(player, 1)
    assert player.voice.played == [url(42)]
    assert track.video_id == "id000000042"
    await player.close()


async def test_failed_tracks_are_reported_and_skipped(env):
    player = make_player(env)
    env.bot.youtube.fail.add("https://www.youtube.com/watch?v=id000000002")
    player.add([song(1), song(2), song(3)])
    player.start()
    await settle(player, 2, timeout=5)
    assert player.voice.played == [url(1), url(3)]
    errors = [e for e in env.events if e[0] == "hq_track_error"]
    assert len(errors) == 1 and errors[0][2].title == "곡2"
    await player.close()


async def test_repeated_failures_clear_the_queue_instead_of_spamming(env):
    player = make_player(env)
    for n in range(1, 11):
        env.bot.youtube.fail.add(f"https://www.youtube.com/watch?v=id{n:09d}")
    player.add([song(n) for n in range(1, 11)])
    player.start()
    async with asyncio.timeout(8):
        while player.queue or player.current:
            await asyncio.sleep(0.05)
    errors = [e for e in env.events if e[0] == "hq_track_error"]
    assert len(errors) == 3 and "비웠습니다" in errors[-1][3]
    await player.close()


async def test_queue_helpers(env):
    player = make_player(env, FakeVoice(hold=True))
    player.add([song(n) for n in range(1, 6)])
    assert player.remove(2).title == "곡2"
    assert player.remove(99) is None
    assert [t.title for t in player.queue] == ["곡1", "곡3", "곡4", "곡5"]
    player.add([song(6)], front=True)
    assert player.queue[0].title == "곡6"
    assert player.shuffle() == 5
    assert sorted(t.title for t in player.queue) == ["곡1", "곡3", "곡4", "곡5", "곡6"]
    await player.close()


async def test_queue_size_limit(env, config):
    object.__setattr__(config, "max_queue_size", 3)
    player = make_player(env, FakeVoice(hold=True))
    assert player.add([song(n) for n in range(1, 6)]) == 3
    assert player.add([song(9)]) == 0
    await player.close()


async def test_pause_toggle(env):
    voice = FakeVoice(hold=True)
    player = make_player(env, voice)
    assert player.toggle_pause() is None
    player.add([song(1)])
    player.start()
    await settle(player, 1)
    assert player.toggle_pause() is True and player.is_paused
    assert player.toggle_pause() is False and not player.is_paused
    await player.close()


async def test_idle_player_leaves_after_timeout(env, config):
    object.__setattr__(config, "idle_timeout", 0.2)
    player = make_player(env)
    player.add([song(1)])
    player.start()
    await settle(player, 1)
    await asyncio.sleep(0.6)
    assert env.bot.players.get(env.guild.id) is None
    assert player.voice is None
    assert any(e[0] == "hq_player_closed" and e[2] == "idle" for e in env.events)


async def test_leaves_when_alone_and_stays_if_someone_returns(env, config):
    object.__setattr__(config, "idle_timeout", 0.2)
    voice = FakeVoice(hold=True)
    player = make_player(env, voice)
    player.add([song(1)])
    player.start()
    await settle(player, 1)

    voice.channel.members = []
    player.on_listeners_changed()
    await asyncio.sleep(0.05)
    voice.channel.members = [SimpleNamespace(bot=False)]
    player.on_listeners_changed()      # 돌아오면 취소
    await asyncio.sleep(0.4)
    assert env.bot.players.get(env.guild.id) is player

    voice.channel.members = [SimpleNamespace(bot=True)]  # 다른 봇만 남은 경우도 혼자로 본다
    player.on_listeners_changed()
    await asyncio.sleep(0.5)
    assert env.bot.players.get(env.guild.id) is None
