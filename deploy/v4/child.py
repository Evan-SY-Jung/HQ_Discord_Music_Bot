"""Run exactly one Discord client. Queue admission and the idle decision share its event loop."""
from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
from pathlib import Path
import signal
import sys
import time

QUIET = 60


class Admission:
    def __init__(self, bot, error):
        self.bot = bot
        self.error = error
        self.open = False
        self.count = 0
        self.since = None

    def wrap(self, obj, name):
        original = getattr(obj, name)

        @functools.wraps(original)
        async def guard(*args, **kwargs):
            if not self.open:
                raise self.error("봇 업데이트를 확인 중이야. 잠시 후 다시 시도해 줘.")
            self.since = None
            self.count += 1
            try:
                return await original(*args, **kwargs)
            finally:
                self.count -= 1
        setattr(obj, name, guard)

    def install(self):
        self.wrap(self.bot.players, "ensure")
        music = self.bot.get_cog("Music")
        for name in ("request_play", "enqueue", "load_playlist", "restore_interrupted"):
            self.wrap(music, name)
        self.wrap(self.bot.get_cog("Panel"), "handle_search")

    def occupied(self):
        p = self.bot.players
        # Includes a stopped or paused guild, auth waits, prefetch and autoplay gaps.
        return bool(not self.bot.is_ready() or self.bot.is_closed() or self.count
                    or self.bot.voice_clients or p._players or p._background
                    or any(lock.locked() for lock in p._locks.values()))

    def drain(self, requested, now):
        if not self.open or not requested or self.occupied():
            self.since = None
            return False
        if self.since is None:
            self.since = now
        if now - self.since < QUIET:
            return False
        # No await between checking ALL guilds and refusing new work.
        self.open = False
        return True


def check_audio(cfg):
    from hqbot import chrome_audio
    try:
        chrome_audio.request(cfg.route_order[0])
    except chrome_audio.AudioError as exc:
        # A valid hold from the worker proves IPC, not an authenticated stream.
        return exc.code in ("login", "429", "challenge", "busy", "forbidden", "network", "desktop")
    return True


def suitable(bot):
    diag = bot.get_cog("AuthLog")
    if not (bot.is_ready() and bot.user and not bot.is_closed() and diag
            and diag.loop_task and not diag.loop_task.done()
            and bot.get_cog("Music") and bot.get_cog("Panel") and bot.get_cog("ReleaseStatus")):
        return False
    if bot.config.dashboard_enabled and not bot.dashboard:
        return False
    diag.store.db.execute("SELECT 1 FROM threads LIMIT 1")
    return True


def imports(root, tag):
    sys.path.insert(0, str(root))
    import hqbot
    hqbot.__version__ = tag
    from hqbot import authlog, bot, config, playlist_probe, update_status
    from hqbot.cogs import music, panel
    from hqbot.web.app import create_app
    from hqbot.sources import SourceError
    from hqbot.player import PlayerManager
    cfg = config.Config.from_env()
    if not (cfg.youtube_chrome_audio and cfg.youtube_session_guard and cfg.ytmusic_premium
            and cfg.youtube_recovery_seconds and len(cfg.route_order) == 1):
        raise RuntimeError("invalid config")
    for cls, fields in (
        (music.Music, ("enqueue", "request_play", "load_playlist", "restore_interrupted")),
        (panel.Panel, ("handle_search",)), (authlog.AuthLog, ("destination", "panel")),
        (PlayerManager, ("ensure",)), (update_status.ReleaseStatus, ("monitor",))
    ):
        if not all(callable(getattr(cls, field, None)) for field in fields):
            raise RuntimeError("incompatible bot interface")
    return cfg, bot.HQBot, update_status.ReleaseStatus, SourceError, playlist_probe


async def run(root, tag, signal_dir, database):
    cfg, base, status, error, _ = imports(root, tag)
    logging.basicConfig(level=getattr(logging, cfg.log_level, logging.INFO),
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    for name in ("discord.gateway", "discord.client"):
        logging.getLogger(name).setLevel(logging.WARNING)
    enabled = signal_dir / "enabled"
    ready = signal_dir / "ready"
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)

    class ManagedBot(base):
        async def setup_hook(self):
            await self.add_cog(status(self, database, tag, enabled))
            await super().setup_hook()
            guard.install()

    bot = ManagedBot(cfg)
    guard = Admission(bot, error)
    drained = False
    probe_at = 0
    local_ok = False
    async with bot:
        session = asyncio.create_task(bot.start(cfg.token))
        try:
            while not session.done() and not stop.is_set():
                now = time.monotonic()
                pending = (signal_dir / "switch").exists()
                if enabled.exists():
                    guard.open = True
                if not guard.open or pending or not local_ok:
                    if now >= probe_at:
                        local_ok = await asyncio.to_thread(check_audio, cfg)
                        probe_at = time.monotonic() + 8
                if local_ok and suitable(bot):
                    ready.touch()
                else:
                    ready.unlink(missing_ok=True)
                if guard.drain(pending and ready.exists() and (signal_dir / "switch").exists(),
                               time.monotonic()):
                    drained = True
                    break
                await asyncio.sleep(1)
            if session.done():
                session.result()
        finally:
            if not session.done():
                session.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await session
    if drained:
        (signal_dir / "drained").touch()
    return 0 if drained or stop.is_set() else 1


def main(argv):
    mode, root, tag, *rest = argv
    if mode == "probe":
        *_, probe = imports(Path(root), tag)
        return probe.main("offline")
    return asyncio.run(run(Path(root), tag, Path(rest[0]), Path(rest[1])))


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as exc:
        print("HQ_AUTO bot_error=" + type(exc).__name__, file=sys.stderr, flush=True)
        sys.exit(1)

