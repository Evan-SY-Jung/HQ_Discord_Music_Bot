"""합성 데이터와 모의 음성 연결만 사용한다."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hqbot import session_check
from hqbot.config import Config
from hqbot.models import Track
from hqbot.sources import SessionUnavailableError, SourceError
from hqbot.sources.resolver import Resolver
from hqbot.store import Store
from tests.test_cookies import HEADER, login_cookie
from tests.test_flow import wait_playing, world
from tests.test_player import BlockedYouTube, FakeVoice, env, make_player, settle, song, url, wait_for_login_notice


def enable(e, seconds=2100):
    e.bot.config = replace(e.bot.config, youtube_session_guard=True, youtube_recovery_seconds=seconds)
    e.bot.youtube = BlockedYouTube()


async def test_detect_during_prefetch_and_resume_at_head(env):
    enable(env)
    voice = FakeVoice(hold=True)
    player = make_player(env, voice)
    player.add([song(7), song(1), song(2)])
    player.start()
    try:
        await wait_for_login_notice(env)
        assert voice.played == [url(7)]
        assert not env.bot.store.interrupted(1)
        await player._prefetch(player.queue[0])
        assert sum(e[0] == "hq_track_error" for e in env.events) == 1
        voice._finish()
        async with asyncio.timeout(2):
            while not player._auth_wait:
                await asyncio.sleep(0.01)
        player.add([song(3)])
        player.remove(1)
        assert [t.title for t in env.bot.store.interrupted(1)] == ["곡1", "곡3"]
        env.bot.youtube.blocked = False
        await settle(player, 2)
        assert voice.played == [url(7), url(1)]
        assert not env.bot.store.interrupted(1)
        assert [t.title for t in player.queue] == ["곡3"]
        assert any("2100" in e[-1] for e in env.events if e[0] == "hq_track_error")
    finally:
        await player.close()


@pytest.mark.parametrize("control", ["stop", "skip", "manual", "shutdown", "timeout", "alone"])
async def test_queue_intent(env, control):
    enable(env, 0.15 if control == "timeout" else 2100)
    player = make_player(env)
    player.add([song(1), song(2)])
    player.start()
    await wait_for_login_notice(env)
    assert len(env.bot.store.interrupted(1)) == 2
    if control == "timeout":
        async with asyncio.timeout(2):
            while player.voice:
                await asyncio.sleep(0.01)
    elif control in ("skip", "stop"):
        getattr(player, control)()
    else:
        await env.bot.players.destroy(1, reason=control)
    saved = env.bot.store.interrupted(1)
    await player.close()
    assert bool(saved) == (control in ("timeout", "alone", "shutdown"))


async def test_restore_requires_manager_and_valid_session_and_empty_queue(world):
    enable(world)
    world.member.guild_permissions = SimpleNamespace(manage_guild=False)
    songs = [song(1), song(2)]
    world.bot.store.save_interrupted(1, songs)

    async def restore():
        return await world.music.restore_interrupted(world.guild, world.member, 4)

    with pytest.raises(SourceError, match="권한"):
        await restore()
    world.member.guild_permissions.manage_guild = True
    with pytest.raises(SourceError, match="인증"):
        await restore()
    assert len(world.bot.store.interrupted(1)) == 2
    world.bot.youtube.blocked = False
    results = await asyncio.gather(restore(), restore(), return_exceptions=True)
    assert results.count(2) == 1
    assert sum(isinstance(x, SourceError) for x in results) == 1
    player = world.bot.players.get(1)
    await wait_playing(player)
    assert player.voice.played == [url(1)]
    assert [t.title for t in player.queue] == ["곡2"]
    assert not world.bot.store.interrupted(1)
    await world.bot.players.destroy(1)


def test_restore_db_no_temporary_secrets_and_expiry(tmp_path):
    path = tmp_path / "state.db"
    store = Store(path)
    track = song(1)
    track.extra["stream"] = "secret-extra"
    track.thumbnail = "https://example.invalid/secret-image"
    track.page_url = "https://example.invalid/secret-signature"
    track.requester_name = "secret-who"
    other = Track(title="link", page_url="https://example.invalid/secret-link")
    assert store.save_interrupted(1, [track, song(2), other]) == 2
    store.close()
    store = Store(path)
    assert not store.interrupted(2)
    assert [t.title for t in store.interrupted(1)] == ["곡1", "곡2"]
    assert "secret" not in store._db.execute("SELECT tracks FROM interrupted_queues").fetchone()[0]
    store._db.execute("UPDATE interrupted_queues SET saved_at=1")
    assert not store.interrupted(1)
    store.close()


async def test_direct_yt_request_enters_recovery_queue(config):
    yt = Mock()
    yt.fetch.side_effect = SessionUnavailableError("waiting")
    address = "https://www.youtube.com/watch?v=abc123def45"
    resolver = Resolver(config, yt, Mock(), Mock())
    with pytest.raises(SessionUnavailableError):
        await resolver.resolve(address)
    cfg = replace(config, youtube_recovery_seconds=2100, youtube_session_guard=True)
    result = await Resolver(cfg, yt, Mock(), Mock()).resolve(address)
    assert result.tracks[0].video_id == "abc123def45"
    assert not result.tracks[0].extra


def test_check_watch_shows_only_changes_and_no_secrets(tmp_path, monkeypatch, capsys, config):
    path = tmp_path / "test.txt"
    path.write_text(HEADER + login_cookie("SAPISID"))
    cfg = replace(config, ytdlp_cookies_file=str(path), youtube_session_guard=True, youtube_recovery_seconds=2100)
    monkeypatch.setattr(session_check.Config, "from_env", lambda **k: cfg)
    call = 0

    def change(t):
        nonlocal call
        assert t == 1
        call += 1
        if call == 2:
            path.write_text(HEADER + login_cookie("SAPISID") + login_cookie("LOGIN_INFO"))
        if call == 3:
            path.write_text("secret-raw")
        if call == 4:
            raise KeyboardInterrupt

    monkeypatch.setattr(session_check.time, "sleep", change)
    assert session_check.main(watch=True) == 0
    printed = capsys.readouterr().out
    assert printed.count("LOCAL ") == 3
    assert "LOGIN_INFO=missing SID=ok" in printed and "LOGIN_INFO=ok SID=ok" in printed
    assert "file_error" in printed and "secret-raw" not in printed and "synthetic" not in printed


@pytest.mark.parametrize("guard,seconds,expected", [(False,"2100",False),(True,"0",True),
                                                     (True,"2100",True),(True,"5",False),(True,"86401",False)])
def test_settings(monkeypatch, tmp_path, guard, seconds, expected):
    monkeypatch.setattr("hqbot.config.load_dotenv", lambda: None)
    p = tmp_path / "test.txt"
    p.touch()
    for name, val in dict(YOUTUBE_SESSION_GUARD=str(guard), YOUTUBE_RECOVERY_SECONDS=seconds,
                          YTDLP_COOKIES_FILE=str(p), YTMUSIC_PREMIUM="true", YOUTUBE_ROUTE_ORDER="direct").items():
        monkeypatch.setenv(name, val)
    if expected:
        assert Config.from_env(require_token=False).youtube_recovery_seconds == int(seconds)
    else:
        with pytest.raises(RuntimeError):
            Config.from_env(require_token=False)


def test_restore_full_queue_preserves_head_and_checks_capacity(env):
    enable(env)
    env.bot.config = replace(env.bot.config, max_queue_size=2)
    player = make_player(env)
    saved = [song(1), song(2), song(3)]
    env.bot.store.save_interrupted(1, saved)
    with pytest.raises(SourceError, match="한도"):
        player.restore_queue([*saved, song(4)])
    assert len(env.bot.store.interrupted(1)) == 3 and not player.queue
    player.restore_queue(saved)
    assert [t.title for t in player.queue] == ["곡1", "곡2", "곡3"]
    assert not env.bot.store.interrupted(1)


async def test_valid_update_wakes_player_without_pinging_youtube(env):
    enable(env)
    player = make_player(env)
    player.add([song(1)])
    player.start()
    try:
        await wait_for_login_notice(env)
        await asyncio.sleep(0.05)
        env.bot.youtube.blocked = False
        await settle(player, 1, timeout=2.5)
        assert env.bot.youtube.checks == 1 and env.bot.youtube.rejections == 1
        assert not env.bot.store.interrupted(1)
    finally:
        await player.close()
