"""플레이어의 대기열 동작을 가짜 음성 연결로 검증한다."""

import asyncio
import shlex
import threading
from types import SimpleNamespace

import pytest

import hqbot.player as player_module
from hqbot.models import LoopMode, StreamInfo, Track
from hqbot.player import GuildPlayer, PlayerManager
from hqbot.sources import SessionUnavailableError, SourceError
from hqbot.sources.routes import Route, RouteBook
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
    def __init__(self, routes=None):
        self.fail: set[str] = set()
        self.routes = routes or RouteBook([Route("direct", None)])
        self.calls: list[tuple[str, tuple]] = []
        self.cache = SimpleNamespace(discard=lambda video_id: None)

    def fetch(self, url, avoid=()):
        return self.extract_stream(url, avoid)

    def extract_stream(self, url, avoid=()):
        self.calls.append((url, tuple(avoid)))
        if url in self.fail:
            raise SourceError("가져올 수 없음")
        route = self.routes.ordered(avoid)[0]
        return StreamInfo(
            url="stream:" + url, acodec="opus", abr=141.0, asr=48000, extractor="Youtube",
            route=route.name, proxy=route.proxy,
        )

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


class BlockedYouTube(FakeYouTube):
    def __init__(self):
        super().__init__()
        self.blocked = True
        self.rejections = 0
        self.checks = 0

    def fetch(self, address, avoid=()):
        if self.blocked and address == song(1).playback_url:
            self.rejections += 1
            raise SessionUnavailableError("로그인 확인 필요")
        return super().fetch(address, avoid)

    def session_ready(self):
        self.checks += 1
        return not self.blocked


async def wait_for_login_notice(env):
    async with asyncio.timeout(2):
        while not any(e[0] == "hq_track_error" for e in env.events):
            await asyncio.sleep(0.005)


async def test_session_wait_keeps_order_and_resumes_only_after_recovery(env, monkeypatch):
    monkeypatch.setattr(player_module, "SESSION_POLL_SECONDS", 0.01)
    env.bot.youtube = yt = BlockedYouTube()
    player = make_player(env)
    tracks = [song(1), song(2)]
    player.add(tracks)
    player.start()
    await wait_for_login_notice(env)
    player.add([song(3)])
    async with asyncio.timeout(2):
        while yt.checks < 2:
            await asyncio.sleep(0.005)
    assert yt.rejections == 1 and player._failures == 0
    assert player.current is tracks[0] and [t.title for t in player.queue] == ["곡2", "곡3"]
    assert player.voice.played == []
    yt.blocked = False
    await settle(player, 3)
    assert player.voice.played == [url(1), url(2), url(3)]
    assert len([e for e in env.events if e[0] == "hq_track_error"]) == 1
    await player.close()


@pytest.mark.parametrize("control", ["skip", "stop"])
async def test_session_wait_honours_controls_immediately(env, control):
    env.bot.youtube = BlockedYouTube()
    player = make_player(env)
    player.add([song(1), song(2)])
    player.start()
    await wait_for_login_notice(env)
    if control == "skip":
        assert player.skip()
        await settle(player, 1, timeout=1)
        assert player.voice.played == [url(2)]
    else:
        player.stop()
        async with asyncio.timeout(1):
            while player.current:
                await asyncio.sleep(0.005)
        assert not player.queue and player.voice.played == []
    await player.close()


async def test_session_timeout_disconnects_without_draining_queue_or_autoplay(env, config):
    object.__setattr__(config, "idle_timeout", 0.08)
    env.bot.youtube = yt = BlockedYouTube()
    player = make_player(env)
    player.set_autoplay(True)
    player._last_played = song(5)
    env.bot.ytmusic.radio_tracks = [song(7)]
    player.add([song(1), song(2)])
    voice = player.voice
    player.start()
    async with asyncio.timeout(2):
        while player.voice:
            await asyncio.sleep(0.005)
    assert not voice.played and yt.rejections == 1 and not yt.calls
    assert len([e for e in env.events if e[0] == "hq_track_error"]) == 1
    assert any(e[0] == "hq_player_closed" and e[2] == "idle" for e in env.events)


async def test_three_unavailable_videos_preserve_the_rest_in_order(env, monkeypatch):
    monkeypatch.setattr(player_module, "FAILURE_BACKOFF_SECONDS", 0.02)
    player = make_player(env)
    for n in range(1, 4):
        env.bot.youtube.fail.add(song(n).playback_url)
    player.add([song(n) for n in range(1, 11)])
    player.start()
    await settle(player, 7, timeout=6)
    assert player.voice.played == [url(n) for n in range(4, 11)]
    assert player._failures == 0
    errors = [e for e in env.events if e[0] == "hq_track_error"]
    assert len(errors) == 3 and "7곡을 유지" in errors[-1][3]
    await player.close()


async def test_autoplay_stops_after_failures_until_manual_add(env):
    player = make_player(env)
    player.set_autoplay(True)
    player._last_played = song(1)
    env.bot.ytmusic.radio_tracks = [song(7)]
    player._failures = player_module.MAX_CONSECUTIVE_FAILURES
    object.__setattr__(env.bot.config, "idle_timeout", 0.02)
    assert await player._next_track() is None
    assert player.autoplay and env.bot.store.get_autoplay(env.guild.id)
    player.add([song(2)])
    assert (await player._next_track()).title == "곡2"
    assert (await player._next_track()).title == "곡7"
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


async def test_stream_that_dies_immediately_is_retried_on_another_route(env, monkeypatch):
    monkeypatch.setattr(player_module, "QUICK_FAIL_SECONDS", 5.0)  # 가짜 재생은 즉시 끝나므로 '바로 끊김'으로 본다
    routes = RouteBook([Route("warp", "http://warp:1080"), Route("direct", None)])
    env.bot.youtube = FakeYouTube(routes)
    player = make_player(env)
    track = Track(title="곡", video_id="id000000001", duration=200)
    player.add([track])
    player.start()
    await settle(player, 2, timeout=5)

    calls = env.bot.youtube.calls
    assert calls[0][1] == () and calls[1][1] == ("warp",)   # 두 번째는 막힌 경로를 피해서
    assert routes.is_cooling("warp")
    assert [s for s in player.voice.played] == [url(1), url(1)]
    # 두 번째도 바로 끊기면 더 반복하지 않고 한 번만 알린다.
    await asyncio.sleep(1.3)
    errors = [e for e in env.events if e[0] == "hq_track_error"]
    assert len(player.voice.played) == 2 and len(errors) == 1
    assert "retried" not in track.extra and "avoid_routes" not in track.extra
    await player.close()


async def test_ffmpeg_receives_the_same_proxy_as_extraction(env, monkeypatch):
    class HttpYouTube(FakeYouTube):
        def extract_stream(self, url, avoid=()):
            route = self.routes.ordered(avoid)[0]
            return StreamInfo(
                url="https://rr1.googlevideo.example/audio", acodec="opus", abr=141.0, asr=48000,
                extractor="Youtube", route=route.name, proxy=route.proxy,
            )

    captured = []

    def spy(source_url, **kwargs):
        captured.append(shlex.split(kwargs["before_options"]))
        return FakeSource(source_url, **kwargs)

    monkeypatch.setattr(player_module.discord, "FFmpegOpusAudio", spy)
    env.bot.youtube = HttpYouTube(RouteBook([Route("warp", "http://warp:1080"), Route("direct", None)]))
    player = make_player(env)
    player.add([Track(title="곡", video_id="id000000001", duration=1)])
    player.start()
    await settle(player, 1)
    assert captured[0][captured[0].index("-http_proxy") + 1] == "http://warp:1080"

    env.bot.youtube.routes.mark_blocked("warp")      # WARP 가 막히면 직접 연결로, 프록시 옵션 없이
    player.add([Track(title="곡2", video_id="id000000002", duration=1)])
    await settle(player, 2)
    assert "-http_proxy" not in captured[1]
    await player.close()


async def test_next_song_is_prepared_while_the_current_one_plays(env):
    voice = FakeVoice(hold=True)
    player = make_player(env, voice)
    player.add([song(1), song(2), song(3)])
    player.start()
    await settle(player, 1)
    fetched = [call[0] for call in env.bot.youtube.calls]
    assert fetched == [f"https://www.youtube.com/watch?v=id{n:09d}" for n in (1, 2)]  # 3번은 아직

    voice._finish()
    await settle(player, 2)
    # 미리 받아 둔 2번은 다시 받지 않고, 이제 3번을 미리 받는다.
    fetched = [call[0] for call in env.bot.youtube.calls]
    assert fetched == [f"https://www.youtube.com/watch?v=id{n:09d}" for n in (1, 2, 3)]
    await player.close()


async def test_a_song_added_during_playback_is_prepared_right_away(env):
    voice = FakeVoice(hold=True)
    player = make_player(env, voice)
    player.add([song(1)])
    player.start()
    await settle(player, 1)
    player.add([song(2)])
    await asyncio.sleep(0.1)
    assert len(env.bot.youtube.calls) == 2
    await player.close()


# ---------------------------------------------------------------- 이전 곡 · 구간 이동 · 바로 재생


def long_song(n: int) -> Track:
    return Track(title=f"곡{n}", video_id=f"id{n:09d}", duration=200)


async def test_position_follows_playback_and_stops_while_paused(env):
    voice = FakeVoice(hold=True)
    player = make_player(env, voice)
    assert player.position is None
    player.add([long_song(1)])
    player.start()
    await settle(player, 1)
    first = player.position
    assert first is not None and 0 <= first < 1
    await asyncio.sleep(0.15)
    assert player.position > first

    assert player.pause()
    frozen = player.position
    await asyncio.sleep(0.15)
    assert player.position == pytest.approx(frozen, abs=0.01)  # 일시정지 중에는 시간이 가지 않는다
    assert player.resume()
    await asyncio.sleep(0.1)
    assert player.position > frozen
    await player.close()


async def test_seek_restarts_the_same_track_at_the_new_position(env):
    voice = FakeVoice(hold=True)
    player = make_player(env, voice)
    player.add([long_song(1), long_song(2)])
    player.start()
    await settle(player, 1)

    assert player.seek(90)
    await settle(player, 2)
    assert voice.played == [url(1), url(1)]  # 다음 곡으로 넘어가지 않고 같은 곡을 다시 연다
    assert player.current.title == "곡1" and len(player.queue) == 1
    assert 90 <= player.position < 92
    assert len([e for e in env.events if e[0] == "hq_track_start"]) == 1  # 곡 시작 안내는 한 번만

    assert player.seek(10_000)  # 곡 길이를 넘기면 끝 바로 앞으로
    await settle(player, 3)
    assert 199 <= player.position <= 200
    await player.close()


async def test_seek_is_refused_when_nothing_plays(env):
    player = make_player(env)
    assert player.seek(10) is False


async def test_previous_goes_back_and_keeps_the_interrupted_track(env):
    voice = FakeVoice(hold=True)
    player = make_player(env, voice)
    assert player.previous() is False  # 아직 들은 곡이 없다
    player.add([long_song(1), long_song(2), long_song(3)])
    player.start()
    await settle(player, 1)
    assert player.skip()
    await settle(player, 2)
    assert [t.title for t in player.history] == ["곡1"]

    assert player.previous()
    await settle(player, 3)
    assert voice.played == [url(1), url(2), url(1)]
    assert [t.title for t in player.queue] == ["곡2", "곡3"]  # 듣던 곡은 바로 다음 차례로 돌아간다
    assert player.history == []
    await player.close()


async def test_play_now_jumps_to_a_queued_track_and_clear_empties_the_queue(env):
    voice = FakeVoice(hold=True)
    player = make_player(env, voice)
    player.add([long_song(n) for n in range(1, 5)])
    player.start()
    await settle(player, 1)

    assert player.play_now(99) is None
    assert player.play_now(3).title == "곡4"
    await settle(player, 2)
    assert voice.played[-1] == url(4)
    assert [t.title for t in player.queue] == ["곡2", "곡3"]

    assert player.clear_queue() == 2
    assert player.queue == [] and player.current.title == "곡4"  # 지금 곡은 계속 재생된다
    await player.close()
