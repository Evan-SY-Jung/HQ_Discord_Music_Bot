"""Keep OVH changes local to a verified v4 marker, independent of Discord."""
import dataclasses
import hashlib
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hqbot import ovh_guard as g
from hqbot.sources.resolver import Resolver
from hqbot.sources.spotify import Spotify
from hqbot.sources.youtube import YouTube
from hqbot.sources.ytmusic import YouTubeMusic

PRIMARY = "http://testing:one@8.8.8.8:12323"
OTHER = "http://testing:two%25@1.1.1.1:12323"


@pytest.fixture
def desktop(config, monkeypatch, tmp_path):
    cfg = dataclasses.replace(config, route_order=("proxy",), ytdlp_proxy=PRIMARY)
    client = SimpleNamespace(config=cfg, youtube=YouTube(cfg), ytmusic=YouTubeMusic(cfg),
                             spotify=Spotify(Mock(), proxy=PRIMARY), players=object(),
                             guilds=[], get_cog=lambda _: None)
    client.resolver = Resolver(cfg, client.youtube, client.ytmusic, client.spotify)
    monkeypatch.setattr(g, "IPC", tmp_path)
    return client


@pytest.fixture
def marker(tmp_path,monkeypatch):
    target = tmp_path / "hq42-route.json"
    backup = os.fstat
    def fake(fd):
        st = backup(fd)
        return SimpleNamespace(st_mode=st.st_mode, st_uid=0, st_gid=1000, st_nlink=st.st_nlink, st_size=st.st_size)
    monkeypatch.setattr(g.os, "fstat", fake)
    def save(**kw):
        item = dict(v=1, kind="route", at=int(g.time.time()), state="standby", active="standby",
                    base=hashlib.sha256(PRIMARY.encode()).hexdigest(), proxy=OTHER)
        item.update(kw)
        target.write_text(json.dumps(item))
        target.chmod(0o640)
        return target
    return save


def test_consumers_and_queue(desktop, marker, monkeypatch, caplog):
    guard = g.HostGuard(desktop)
    q, old = desktop.players, desktop.ytmusic
    old._client = object()
    guard.poll("route")
    assert not guard.last
    marker()
    guard.poll("route")
    assert desktop.players is q and desktop.config.ytdlp_proxy == OTHER
    assert desktop.youtube._config is desktop.resolver._config is desktop.config
    assert desktop.youtube.routes.ordered()[0].proxy == OTHER
    assert desktop.spotify._proxy == OTHER and desktop.resolver._spotify is desktop.spotify
    assert desktop.ytmusic is desktop.resolver._ytmusic and old is not desktop.ytmusic
    assert old._config.ytdlp_proxy == PRIMARY and desktop.ytmusic._client is None
    before = desktop.ytmusic
    guard.poll("route")
    assert desktop.ytmusic is before
    marker(at=2)
    guard.poll("route")
    assert desktop.config.ytdlp_proxy == OTHER and guard.last["route"][0] == "stale"
    marker(state="primary", active="primary")
    guard.poll("route")
    assert desktop.youtube.routes.ordered()[0].proxy == PRIMARY and desktop.players is q
    assert "testing" not in caplog.text


@pytest.mark.parametrize("change", [
    {"at": 123}, {"at": int(g.time.time())+1000}, {"active":"direct"}, {"state":"invalid"},
    {"proxy": "http://x:y@localhost:123"}, {"proxy":"http://x:y@10.1.2.3:80"},
    {"proxy":PRIMARY}, {"proxy":"http://x:y@1.1.1.1:0"}, {"proxy":"file://bad"},
    {"kind":"key"}, {"v":3}, {"base":"wrong"},
])
def test_reject_marker(desktop, marker, change):
    marker(**change)
    guard = g.HostGuard(desktop)
    guard.poll("route")
    assert desktop.config.ytdlp_proxy == PRIMARY and guard.last["route"][0] == "stale"


def test_reject_permissions_and_symlink(desktop,marker):
    p = marker()
    p.chmod(0o644)
    with pytest.raises(ValueError):
        g.read_marker("route",p,PRIMARY)
    other = p.with_name("other")
    p.rename(other)
    p.symlink_to(other)
    with pytest.raises(OSError):
        g.read_marker("route",p,PRIMARY)


async def test_only_safe_status_in_thread(desktop,marker,caplog):
    t = SimpleNamespace(send=AsyncMock())
    diag = SimpleNamespace(store=Mock(), destination=AsyncMock(return_value=t), panel=lambda _: 20)
    desktop.guilds=[SimpleNamespace(id=42,unavailable=False)]
    desktop.is_ready=lambda:True
    desktop.get_guild=lambda _:desktop.guilds[0]
    desktop.get_cog=lambda _:diag
    guard=g.HostGuard(desktop)
    marker()
    guard.poll("route")
    guard.poll("route")
    await guard.send()
    await guard.send()
    t.send.assert_awaited_once()
    msg=t.send.call_args.kwargs["embed"].to_dict()
    assert "예비" in str(msg) and "testing" not in str(msg)
    assert "testing" not in caplog.text


def test_key_marker_ignores_extraneous_fields(desktop, tmp_path, marker, caplog):
    target=marker(kind="key",state="unlocked",active="do-not-log")
    target.rename(tmp_path/"hq42-key.json")
    guard=g.HostGuard(desktop)
    with caplog.at_level("INFO"):
        guard.poll("key")
    assert guard.summary() == ["키링 · 자동 해제 완료"]
    assert "unlocked" in caplog.text and "do-not-log" not in caplog.text
    assert desktop.config.ytdlp_proxy == PRIMARY
