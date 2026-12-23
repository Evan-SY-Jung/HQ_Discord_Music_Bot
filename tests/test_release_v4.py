"""Offline deployment checks. No real network, Discord guilds, Docker or tokens."""
import asyncio
import json
from pathlib import Path
import sqlite3
import sys
import types
from unittest.mock import AsyncMock, Mock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy" / "v4"))
sys.path.insert(0, str(ROOT))
import child
import release as rel
import runner
from hqbot.update_status import ReleaseStatus, card


def pack(tag, content=b"enable = True\n"):
    raw = {"schema": 1, "version": tag, "files": {rel.STATUS: {"commit": "a"*40, "sha256": rel.digest(content)}}}
    return json.dumps(raw).encode(), {rel.STATUS: content}


@pytest.fixture
def db(tmp_path, monkeypatch):
    base, files = pack(rel.SEED)
    monkeypatch.setattr(runner, "seed", lambda: (base, files))
    monkeypatch.setattr(runner, "DB", tmp_path / "deploy.sqlite3")
    monkeypatch.setattr(runner, "READY", tmp_path / "ready")
    s = runner.Journal(runner.DB)
    assert s.boot() == "4.0.0"
    yield s
    s.db.close()


def test_main_channel():
    spec = rel.parse((ROOT / "deploy/v4/stable.json").read_bytes())
    assert rel.STATUS in spec["files"]
    if spec["version"] == rel.SEED:
        rel.check_files(spec, {rel.STATUS: (ROOT / rel.STATUS).read_bytes()})


@pytest.mark.parametrize("value", ["4.00.1", "5.0.0", "4.0.0-beta", "4.0.0\n", "4.0.-1", None, True, 4])
def test_semver(value):
    with pytest.raises(ValueError):
        rel.version(value)


@pytest.mark.parametrize("name", ["../hqbot/bot.py", "hqbot/../.env", "hqbot/store.py", "hqbot/config.py",
    "hqbot/chrome_worker.py", "hqbot/sources/cookies.py", "hqbot/web/static/.env", "hqbot/web/static/a.sh",
    "data/x.py", "hqbot/aaa.py?a", "https://invalid/test", "hqbot/aaa.py#x", "hqbot/__main__.py",
    "docker-compose.yml", "/etc/a", "deploy/v4/runner.py", "hqbot/web/static/../index.html"])
def test_disallow(name):
    assert not rel.path_ok(name)


def test_manifest_errors():
    raw, files = pack("4.0.1")
    for bad in (raw.replace(b'"schema": 1', b'"schema": 1,"schema": 1'),
                raw.replace(b"a"*40, b"x"*40), raw.replace(b'"schema": 1', b'"schema": true'),
                raw.replace(b'"files":', b'"url":"https://invalid","files":'), b"x"*32769):
        with pytest.raises(ValueError):
            rel.parse(bad)
    with pytest.raises(ValueError):
        rel.check_files(rel.parse(raw), {rel.STATUS: b"oops"})
    with pytest.raises(ValueError):
        rel.check_files(rel.parse(raw), {**files, "hqbot/cogs/new.py": b"more"})
    raw, bodies = pack("4.0.1", b"def notvalid!")
    with pytest.raises(SyntaxError):
        rel.check_files(rel.parse(raw), bodies)


def test_network_pins_and_hash(db):
    cur, known = db.load("4.0.0")
    raw, files = pack("4.0.10", b"x = 3")
    calls = []
    def get(k, length):
        calls.append(k)
        return raw if k == rel.CHANNEL else files[rel.STATUS]
    phase, result = runner.get_candidate(db.read(), cur, known, get)
    assert phase == "candidate" and result == (raw, files)
    assert calls == [rel.CHANNEL, "a"*40+"/"+rel.STATUS]
    with pytest.raises(ValueError):
        runner.get_candidate(db.read(), cur, known, lambda name, _: raw)
    with pytest.raises(ValueError):
        runner.get_candidate(db.read(), cur, known, lambda name, _: pack("4.0.0", b"edit")[0])
    db.set(highest="4.0.11")
    assert runner.get_candidate(db.read(), cur, known, get) == ("blocked", None)


@pytest.mark.asyncio
async def test_queue_idle():
    p = types.SimpleNamespace(_players={}, _background=set(), _locks={})
    bot = types.SimpleNamespace(players=p, is_ready=lambda: True, is_closed=lambda: False, voice_clients=[])
    gate = child.Admission(bot, RuntimeError)
    gate.open = True
    assert not gate.drain(True, 0)
    for player in [dict(queue=[1]), dict(current=1, paused=True), dict(auth_wait=True), dict(autoplay=True)]:
        p._players[2] = player
        assert not gate.drain(True, 180)
        p._players.clear()
        assert not gate.drain(True, 181)
    bot.voice_clients.append(1)
    assert not gate.drain(True, 300)
    bot.voice_clients.clear()
    p._locks[2] = asyncio.Lock()
    async with p._locks[2]:
        assert not gate.drain(True, 500)
    p._background.add(1)
    assert not gate.drain(True, 600)
    p._background.clear()
    assert not gate.drain(True, 601)
    event = asyncio.Event()
    bot.play = event.wait
    gate.wrap(bot, "play")
    active = asyncio.create_task(bot.play())
    await asyncio.sleep(0)
    assert not gate.drain(True, 670)
    event.set()
    await active
    assert not gate.drain(True, 672)
    assert not gate.drain(True, 731)
    assert gate.drain(True, 732)
    with pytest.raises(RuntimeError):
        await bot.play()


def test_preflight_blocks(db):
    watch = runner.Watcher(db)
    with patch.object(runner, "stage", return_value=False):
        watch.prepare(*pack("4.0.1"))
    assert db.read()["active"] == "4.0.0"
    assert db.read()["blocked"] == "4.0.1"
    assert not watch.next_job
    assert db.db.execute("SELECT count(*) FROM notes").fetchone()[0] == 1


class Fake:
    def __init__(self, db, tag):
        self.tag = tag
        self.enabled = False
        self.closed = False
        self.proc = Mock()
    def enable(self):
        self.enabled = True
    def start(self, enabled):
        self.enabled = enabled
    def close(self):
        self.closed = True
    def signal(self, want):
        self.want = want


@pytest.mark.parametrize("why", ["exit", "timeout", ""])
def test_transition(db, monkeypatch, why):
    monkeypatch.setattr(runner, "Job", Fake)
    monkeypatch.setattr(runner, "stage", lambda *a: True)
    monkeypatch.setattr(runner, "await_health", lambda job, stopping: why)
    watch = runner.Watcher(db)
    watch.job = Fake(db, rel.SEED)
    watch.prepare(*pack("4.1.0"))
    watch.tick()
    assert watch.job.want and not watch.next_job.enabled
    watch.change()
    assert watch.job.enabled
    if why:
        assert db.read()["active"] == rel.SEED
        assert db.read()["blocked"] == "4.1.0" and watch.job.tag == rel.SEED
        assert db.db.execute("SELECT kind FROM notes").fetchone()[0] == "restored"
    else:
        assert db.boot() == "4.1.0"
        db.control("previous")
        watch.tick()
        watch.change()
        assert watch.job.tag == rel.SEED
        assert db.read()["paused"] == "1"
        assert db.boot() == rel.SEED
        db.control("resume")
        assert db.read()["poll"] == "1"


def test_pause_and_cancel(db, monkeypatch):
    monkeypatch.setattr(runner, "Job", Fake)
    monkeypatch.setattr(runner, "stage", lambda *a: True)
    watch = runner.Watcher(db)
    watch.job = Fake(db, rel.SEED)
    watch.prepare(*pack("4.2.0"))
    db.control("pause")
    watch.tick()
    assert not watch.next_job and not watch.job.want
    assert db.read()["active"] == rel.SEED
    with pytest.raises(ValueError):
        db.control("previous")
    db.control("resume")
    db.control("poll")
    assert db.read()["poll"] == "1"


def test_power_loss_and_bad_cache(db):
    db.cache(*pack("4.0.1"))
    db.set(trial="4.0.1", highest="4.0.1")
    assert db.boot() == rel.SEED and db.read()["blocked"] == "4.0.1"
    db.cache(*pack("4.0.2"))
    db.set(active="4.0.2", highest="4.0.2")
    db.db.execute("UPDATE files SET body=x'00'")
    db.db.commit()
    assert db.boot() == rel.SEED and db.read()["paused"] == "1"


def test_release_health_needs_continuous_readiness():
    job = Mock()
    job.proc.poll.return_value = None
    job.ready.side_effect = [True, False, True, True, True]
    clk = iter([0, 1, 1, 2, 8, 9, 9, 9, 15, 16, 20, 21, 22, 23])
    with patch.object(runner.time, "monotonic", side_effect=lambda: next(clk)), patch.object(runner.time, "sleep"):
        assert runner.await_health(job, lambda: False, timeout=30) == ""
    assert job.ready.call_count == 5


@pytest.mark.asyncio
async def test_thread_retries_and_redacts(db, tmp_path):
    with db.db:
        db.note("updated", "4.0.0", "4.0.1")
    guild = types.SimpleNamespace(id=12, unavailable=False)
    bot = types.SimpleNamespace(guilds=[guild])
    target = Mock()
    target.send = AsyncMock(side_effect=[OSError("private error"), None])
    diag = types.SimpleNamespace(panel=lambda _: 33, store=Mock(), destination=AsyncMock(return_value=target))
    service = ReleaseStatus(bot, runner.DB, rel.SEED, tmp_path)
    service.distribute(diag)
    await service.send_one(diag, guild)
    assert db.db.execute("SELECT sent FROM deliveries").fetchone()[0] == 0
    service.retry.clear()
    await service.send_one(diag, guild)
    assert db.db.execute("SELECT sent FROM deliveries").fetchone()[0] == 1
    assert "4.0.1" in target.send.call_args.kwargs["embed"].description
    service.retry.clear()
    await service.send_one(diag, guild)
    assert target.send.await_count == 2
    assert "secret" not in card(dict(kind="blocked", old="4.0.0", new="secret",
                                      at=1000, reason="secret")).description
    await service.cog_unload()


def test_withdrawn_release_during_long_playlist(db, monkeypatch):
    monkeypatch.setattr(runner, "Job", Fake)
    monkeypatch.setattr(runner, "stage", lambda *a: True)
    watch = runner.Watcher(db)
    watch.job = Fake(db, rel.SEED)
    watch.prepare(*pack("4.0.7"))
    watch.tick()
    assert watch.job.want
    watch.next_poll = 0
    watch.fetch = Mock()
    watch.tick()
    assert not watch.job.want and watch.next_job is None
    watch.fetch.assert_called_once()
    assert db.read()["active"] == rel.SEED


def test_control_cancel_manual(db, monkeypatch):
    monkeypatch.setattr(runner, "Job", Fake)
    monkeypatch.setattr(runner, "stage", lambda *a: True)
    db.cache(*pack("4.1.2"))
    db.set(trial="4.1.2", highest="4.1.2")
    db.promote("4.1.2")
    db.control("previous")
    db.control("pause")
    assert db.read()["manual"] == ""
    db.control("resume")
    assert db.read()["paused"] == "0"


def test_timeout_does_not_request_switch(db):
    watch = runner.Watcher(db)
    watch.job = Fake(db, rel.SEED)
    watch.inbox = runner.SimpleQueue()
    watch.fetch_started = runner.time.monotonic() - 180
    watch.tick()
    assert watch.inbox is None and watch.next_job is None
    assert db.read()["phase"] == "offline" and db.read()["active"] == rel.SEED


def test_publisher_retains_earlier_files(monkeypatch, tmp_path):
    import build_index
    raw, original = pack("4.0.0")
    file = tmp_path / "hqbot/ui.py"
    file.parent.mkdir()
    new_content = b"COLOR = 1\n"
    file.write_bytes(new_content)
    monkeypatch.setattr(build_index, "ROOT", tmp_path)
    def git(*args):
        if args[0] == "rev-parse":
            return b"b" * 40
        return original[rel.STATUS] if args[1].endswith(rel.STATUS) else new_content
    monkeypatch.setattr(build_index, "git", git)
    new = rel.parse(build_index.build(rel.parse(raw), "4.0.1", ["hqbot/ui.py"]))
    assert new["files"][rel.STATUS] == rel.parse(raw)["files"][rel.STATUS]
    assert new["files"]["hqbot/ui.py"]["sha256"] == rel.digest(new_content)
    file.write_bytes(b"local uncommitted edit")
    with pytest.raises(ValueError):
        build_index.build(rel.parse(raw), "4.0.2", ["hqbot/ui.py"])

