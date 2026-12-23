"""Simulated 4.1 failures only. No network, media, or live account."""
import asyncio
from dataclasses import fields
import logging
from pathlib import Path
import socket
import ssl
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import aiohttp
import discord
import pytest

from hqbot import incident as i, voice_recovery as v
from hqbot.sources import SessionUnavailableError
from hqbot.sources.resolver import Resolver
from tests.test_flow import world, wait_playing
from tests.test_player import FakeVoice, make_player, song, wait_for_login_notice


@pytest.fixture
def sim(world, monkeypatch):
    bot, ch = world.bot, world.channel
    cfg = bot.config
    bot.config = NS(**{f.name: getattr(cfg, f.name) for f in fields(cfg)})
    bot.config.youtube_chrome_audio = True
    bot.config.youtube_recovery_seconds = 2100
    bot.config.route_order = ("proxy",)
    bot.config.ytdlp_proxy = "http://user:private@example.invalid:80"
    bot.is_ready = lambda: True
    bot.user = world.guild.me
    world.guild.me.voice = NS(channel=ch)
    world.guild.me.guild = world.guild
    world.guild.get_channel = lambda n: ch if n == ch.id else None
    monkeypatch.setattr(v, "POLL", 0.003)
    monkeypatch.setattr(v, "JOIN_AT", (0, 1))
    monkeypatch.setattr(v, "LIMIT", 0.085)
    return world


async def playing(w):
    await w.music.request_play(w.guild, w.member, "test", 7)
    p = w.bot.players.get(w.guild.id)
    await wait_playing(p)
    p.add([song(2)])
    return p


async def hold(w):
    def unavailable(*args, **kw):
        w.bot.youtube.hq_hold = ("network", time.time(), time.monotonic() + 45)
        raise SessionUnavailableError("test")
    w.bot.youtube.fetch = unavailable
    w.bot.youtube.session_ready = lambda: False
    p = make_player(w, await w.channel.connect())
    p.add([song(1), song(2)])
    p.start()
    await wait_for_login_notice(w)
    return p


@pytest.mark.parametrize("code", [1000, 4014, 4021, 4022, 4004, 0])
async def test_not_automatically_rejoining_removal(sim, code):
    p = await hold(sim)
    sim.channel.connect = AsyncMock()
    p.voice.connected = False
    p.link.loss("voice_closed", code=code, external=not code)
    await p.link.task
    sim.channel.connect.assert_not_called()
    assert sim.bot.players.get(1) is None
    assert [t.title for t in sim.bot.store.interrupted(1)] == ["곡1", "곡2"]


async def test_disconnect_during_network_hold_resumes_same_player(sim):
    p = await hold(sim)
    old = p.voice
    old.connected = False
    p.link.loss("transport", code=1006)
    job = p.link.task
    p.link.loss("voice_none")
    assert p.link.task is job
    await job
    assert p.voice is not old and p.voice.is_connected() and p._auth_wait
    assert len(sim.bot.store.interrupted(1)) == 2
    assert p.current.title == "곡1" and p.queue[0].title == "곡2"
    assert not p.voice.played
    await sim.bot.players.destroy(1, reason="shutdown")
    assert len(sim.bot.store.interrupted(1)) == 2


@pytest.mark.parametrize("paused", [True, False])
async def test_audio_resume_keeps_offset_order_pause_and_rejects_late_callback(sim, paused):
    p = await playing(sim)
    old = p.voice
    p.current.duration = 180
    p._position_base = 28
    if paused:
        assert p.pause()
    stale = old._after
    old.connected = False
    p.link.loss("timeout")
    old.stop()
    await p.link.task
    await wait_playing(p)
    assert p.voice is not old
    assert p._position_base >= 28
    assert p.is_paused is paused
    assert p.current.title == "곡1" and len(p.queue) == 1
    assert not sim.bot.store.interrupted(1)
    stale(None)
    await asyncio.sleep(0.02)
    assert len(p.voice.played) == 1
    assert p.current.title == "곡1" and not p.history
    await sim.bot.players.destroy(1)


async def test_native_resume_does_not_open_second_client(sim):
    p = await playing(sim)
    old = p.voice
    old.connected = False
    p.link.loss("timeout")
    sim.channel.connect = AsyncMock()
    old.connected = True
    await p.link.task
    assert p.is_playing and not p.link.pending and not p._voice_wait
    assert sim.bot.players.get(1) is p and p.voice is old
    sim.channel.connect.assert_not_called()
    assert len(old.played) == 1
    await sim.bot.players.destroy(1)


@pytest.mark.parametrize("reason", ["alone", "permissions", "moved", "gone", "manual", "shutdown", "external", "gateway"])
async def test_no_join_after_veto_or_losing_ownership(sim,reason):
    p = await hold(sim)
    sim.channel.connect = AsyncMock()
    p.voice.connected = False
    p.link.loss("transport", code=1006)
    job = p.link.task
    if reason == "alone":
        sim.channel.members.clear()
    elif reason == "permissions":
        sim.channel.allowed = False
    elif reason == "moved":
        sim.guild.me.voice = NS(channel=NS(id=345))
    elif reason == "gone":
        sim.guild.get_channel = lambda n: None
    elif reason == "external":
        p.link.loss("voice_none", external=True)
    elif reason == "gateway":
        sim.bot.is_ready = lambda: False
    else:
        await sim.bot.players.destroy(1, reason=reason)
    await asyncio.gather(job,return_exceptions=True)
    assert p._closed and bool(sim.bot.store.interrupted(1)) == (reason != "manual")
    sim.channel.connect.assert_not_called()


async def test_join_when_returning_before_network_retry(sim, monkeypatch):
    p = await hold(sim)
    p.voice.connected = False
    sim.channel.connect = AsyncMock(side_effect=TimeoutError)
    p.link.loss("timeout")
    await p.link.task
    assert p._closed and len(sim.bot.store.interrupted(1)) == 2
    assert sim.channel.connect.await_count == 1


async def test_raw_gateway_leave_never_implies_permission(sim):
    p = await hold(sim)
    p.voice.connected = False
    sim.channel.connect = AsyncMock()
    await sim.music.on_voice_state_update(sim.guild.me, NS(channel=sim.channel), NS(channel=None))
    same = await sim.bot.players.ensure(sim.guild, sim.channel, 55)
    assert same is p
    await p.link.task
    sim.channel.connect.assert_not_called()
    assert len(sim.bot.store.interrupted(1)) == 2


async def test_network_backoff_never_overrides_worker_or_extends_deadline(sim):
    p = make_player(sim)
    track = song(3)
    now = time.monotonic()
    p.bot.youtube.hq_hold = ("network", time.time(), now + 45)
    for n, delay in enumerate((45, 90, 180, 300, 300), start=1):
        assert p._network_hold(track,n,2100)-now == pytest.approx(delay,abs=.1)
    assert p._network_hold(track,5,10)-now == pytest.approx(10,abs=.1)
    p.bot.youtube.hq_hold = ("network",time.time(),now+160)
    assert p._network_hold(track,2,600)-now == pytest.approx(160,abs=.1)
    for why in ("429","challenge","login","desktop"):
        p.bot.youtube.hq_hold = (why,time.time(),now+180)
        assert p._network_hold(track,1,2100) == 0


@pytest.mark.parametrize("stage", ["search","audio","replacement"])
async def test_selected_source_and_shared_hold_are_distinct(sim,stage,caplog):
    p = make_player(sim)
    def fail():
        sim.bot.youtube.hq_hold = ("network",time.time(),time.monotonic()+45)
        raise SessionUnavailableError("do not log this")
    track = song(5)
    with pytest.raises(SessionUnavailableError):
        await p._request(track,stage,fail)
    with caplog.at_level(logging.INFO):
        p._network_hold(track,1,2100)
        p._network_hold(song(1),1,2100)
    assert f"stage={stage} " in caplog.text and "stage=gate " in caplog.text
    assert "do not log this" not in caplog.text


async def test_first_resolver_hold_origin(sim):
    def fail(url):
        sim.bot.youtube.hq_hold = ("network", time.time(), time.monotonic()+45)
        raise SessionUnavailableError("test")
    sim.bot.youtube.fetch = fail
    resolver = Resolver(sim.bot.config, sim.bot.youtube, Mock(), Mock())
    item = (await resolver.resolve("https://www.youtube.com/watch?v=example0001")).tracks[0]
    assert item.extra["network_origin"][1] == "audio"


async def test_probe_no_credentials_no_wrong_route(sim, monkeypatch):
    observed = []
    async def fake(client,url,proxy):
        assert not client.trust_env and isinstance(client.cookie_jar,aiohttp.DummyCookieJar)
        observed.append((url,proxy))
        return "ok"
    monkeypatch.setattr(i, "probe_one", fake)
    cfg = sim.bot.config
    assert (await i.probes(cfg))["proxy"] == "ok"
    assert (i.MUSIC,cfg.ytdlp_proxy) in observed and (i.MUSIC,None) not in observed
    assert (i.GATEWAY,None) in observed
    cfg.ytdlp_proxy = None
    observed.clear()
    result=await i.probes(cfg)
    assert result["proxy"] == "missing" and not any(url==i.MUSIC for url,_ in observed)


@pytest.mark.parametrize(("exc","why"),[
    (TimeoutError(), "timeout"), (ConnectionResetError(), "reset"), (ssl.SSLError(), "tls"),
    (aiohttp.ClientConnectorError(Mock(),socket.gaierror()), "dns"),
    (aiohttp.ClientHttpProxyError(Mock(), (), status=407), "proxy_407"),
    (aiohttp.ClientConnectorError(Mock(),ConnectionRefusedError()), "refused"),
    (ValueError("private"), "error"),
])
async def test_probe_errors_are_redacted(exc,why):
    client=Mock()
    client.head.side_effect=exc
    assert await i.probe_one(client,"ignored") == why
    client.head.assert_called_once_with("ignored",proxy=None,allow_redirects=False)


async def test_observer_keeps_exception_and_numeric_code(monkeypatch):
    from discord.voice_state import VoiceConnectionState
    ws=NS(poll_event=AsyncMock(side_effect=discord.ConnectionClosed(NS(close_code=4014),shard_id=None,code=4014)))
    monkeypatch.setattr(VoiceConnectionState,"_connect_websocket",AsyncMock(return_value=ws))
    view=v.ObservedState.__new__(v.ObservedState)
    view.voice_client=Mock()
    view.ws=ws
    view._expecting_disconnect=False
    changed=await view._connect_websocket(False)
    with pytest.raises(discord.ConnectionClosed) as err:
        await changed.poll_event()
    view.voice_client.signal.assert_called_once_with(err.value)
    assert err.value.code == 4014


async def test_outbox_persist_isolate_and_redact(sim, monkeypatch, caplog):
    bot=sim.bot
    bot.wait_until_ready=AsyncMock(side_effect=asyncio.CancelledError)
    bot.latency=0.04
    thread=NS(send=AsyncMock())
    diag=NS(panel=lambda g: 8,store=NS(thread=lambda *a: True),destination=AsyncMock(return_value=thread))
    bot.get_cog=lambda name: diag
    bot.hq_incidents=i.Reporter(bot)
    p=make_player(sim)
    with caplog.at_level(logging.INFO):
        i.report(p,"lost",why="transport",code=1006,origin="private",proxy="http://private.invalid",saved=1234567890123)
    assert "private" not in caplog.text
    await bot.hq_incidents.close()
    bot.hq_incidents=i.Reporter(bot)
    try:
        reporter=bot.hq_incidents
        await reporter.deliver(sim.guild,diag,99)
        thread.send.assert_not_called()
        await reporter.deliver(sim.guild,diag,8)
        thread.send.assert_awaited_once()
        body=str(thread.send.await_args.kwargs["embed"].to_dict())
        assert "1006" in body and "private" not in body
        assert reporter.db.execute("SELECT sent FROM records").fetchone()[0]==1
        await reporter.deliver(sim.guild,diag,8)
        thread.send.assert_awaited_once()
    finally:
        await bot.hq_incidents.close()


async def test_removal_during_join_cancels_candidate(sim):
    p = await hold(sim)
    old = p.voice
    old.connected = False
    connect = sim.channel.connect

    async def removed(**kw):
        candidate = await connect(**kw)
        sim.guild.voice_client = candidate
        old.leave_expected = True
        await sim.music.on_voice_state_update(sim.guild.me, NS(channel=sim.channel), NS(channel=None))
        return candidate

    sim.channel.connect = AsyncMock(side_effect=removed)
    p.link.loss("timeout")
    await p.link.task
    sim.channel.connect.assert_awaited_once()
    assert p.link.veto == "voice_none"
    assert not sim.channel.voice.connected and p._closed
    assert len(sim.bot.store.interrupted(1)) == 2


@pytest.mark.parametrize("alive", [True, False])
async def test_only_dead_reader_may_be_replaced_with_stale_flag(sim, alive):
    p = await hold(sim)
    old = p.voice
    old._connection = NS(ws=object(), _runner=NS(done=lambda: not alive))
    sim.guild.voice_client = old

    async def cleanup(**kwargs):
        old.connected = False
        sim.guild.voice_client = None

    old.disconnect = cleanup
    sim.channel.connect = AsyncMock(wraps=sim.channel.connect)
    p.link.loss("transport")
    await p.link.task
    if alive:
        sim.channel.connect.assert_not_called()
        assert p._closed
    else:
        sim.channel.connect.assert_awaited_once()
        assert p.voice is not old and p.voice.is_connected()
        await sim.bot.players.destroy(1)


async def test_skip_during_lost_voice_preserves_only_remaining_queue(sim):
    p = await hold(sim)
    p.voice.connected = False
    p.link.loss("voice_none", external=True)
    p.skip()
    assert [x.title for x in sim.bot.store.interrupted(1)] == ["곡2"]
    await p.link.task
    assert p._closed
    assert [x.title for x in sim.bot.store.interrupted(1)] == ["곡2"]


async def test_gateway_event_blocks_rejoin_until_resume(sim):
    p = await hold(sim)
    p.voice.connected = False
    await sim.music.on_disconnect()
    sim.channel.connect = AsyncMock(wraps=sim.channel.connect)
    p.link.loss("timeout")
    await asyncio.sleep(.01)
    sim.channel.connect.assert_not_called()
    await sim.music.on_resumed()
    await p.link.task
    sim.channel.connect.assert_awaited_once()
    await sim.bot.players.destroy(1)


async def test_probe_deduplicates_and_does_not_recycle_stale_results(sim, monkeypatch):
    sim.bot.wait_until_ready = AsyncMock(side_effect=asyncio.CancelledError)
    sim.bot.get_cog = lambda name: None
    probe = AsyncMock(return_value={"proxy": "ok"})
    monkeypatch.setattr(i, "probes", probe)
    output = Mock()
    monkeypatch.setattr(i, "report", output)
    reporter = i.Reporter(sim.bot)
    p = make_player(sim)
    try:
        reporter.check(p)
        reporter.check(p)
        await asyncio.gather(*list(reporter.tasks), return_exceptions=True)
        reporter.check(p)
        probe.assert_awaited_once()
        output.assert_called_once_with(p, "probe", "checks", proxy="ok")
    finally:
        await reporter.close()


async def test_network_and_voice_recover_end_to_end(sim, caplog):
    original = sim.bot.youtube.fetch
    fail = True
    def fetch(*args, **kwargs):
        nonlocal fail
        if fail:
            fail = False
            sim.bot.youtube.hq_hold = ("network", time.time(), time.monotonic())
            raise SessionUnavailableError("test")
        sim.bot.youtube.hq_hold = None
        return original(*args, **kwargs)
    sim.bot.youtube.fetch = fetch
    sim.bot.youtube.session_ready = lambda: True
    p = make_player(sim, await sim.channel.connect())
    with caplog.at_level(logging.INFO):
        p.add([song(1), song(2)])
        p.start()
        await wait_for_login_notice(sim)
        p.voice.connected = False
        p.link.loss("transport", code=1006)
        await p.link.task
        p._wake.set()
        await wait_playing(p)
        assert p.current.title == "곡1" and p.queue[0].title == "곡2"
        assert not sim.bot.store.interrupted(1) and not p._auth_wait
        assert len(p.voice.played) == 1
        for event in ("network", "saved", "lost", "joined", "resumed"):
            assert f"case={p.incident_id} event={event} " in caplog.text
        await sim.bot.players.destroy(1)
