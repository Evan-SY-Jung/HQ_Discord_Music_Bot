"""One bounded voice recovery per player. Leave authority stays with Discord."""
from __future__ import annotations

import asyncio
import contextlib
import time

import aiohttp
import discord
from discord.voice_state import VoiceConnectionState

from .incident import report

LIMIT = 120
JOIN_AT = (10, 30, 60, 95)
TRANSIENT = {1001, 1006, 1011, 1012, 1013, 4015}
NEVER_REJOIN = {1000, 4014, 4021, 4022}
POLL = 0.5


class ObservedState(VoiceConnectionState):
    """Observe the voice websocket owned by this client only (discord.py 2.7.1).

    Let discord.py handle every connection transition and exception. No gateway
    payloads, Discord IDs, endpoints or exception text are retained.
    """
    async def _connect_websocket(self, resume):
        ws = await super()._connect_websocket(resume)
        original = ws.poll_event

        async def observe():
            try:
                return await original()
            except (discord.ConnectionClosed, OSError, aiohttp.ClientError) as exc:
                if not self._expecting_disconnect and self.ws is ws:
                    with contextlib.suppress(Exception):
                        self.voice_client.signal(exc)
                raise

        ws.poll_event = observe
        return ws

    async def _voice_disconnect(self):
        # A gateway leave without a preceding local disconnect is not evidence
        # of a transport outage. Do not rejoin on an unexplained kick.
        self.voice_client.local_leave = True
        try:
            await super()._voice_disconnect()
        finally:
            self.voice_client.local_leave = False


class ObservedVoice(discord.VoiceClient):
    local_leave = False
    leave_expected = False

    def create_connection_state(self):
        return ObservedState(self)

    def owner(self):
        player = self.client.players.get(self.guild.id)
        if player and player.voice is self and not player._closed:
            return player.link
        return None

    def signal(self, exc):
        link = self.owner()
        if link and not self.local_leave:
            code = getattr(exc, "code", 0) or 0
            why = "voice_closed" if isinstance(exc, discord.ConnectionClosed) else (
                "timeout" if isinstance(exc, TimeoutError) else "transport")
            link.loss(why, code=code)

    async def on_voice_state_update(self, data):
        if data.get("channel_id") is None:
            self.leave_expected = self.local_leave or self._connection._expecting_disconnect
            link = self.owner()
            if link:
                link.loss("voice_none", external=not self.leave_expected)
        else:
            self.leave_expected = False
        await super().on_voice_state_update(data)


def listeners(channel):
    return sum(1 for member in getattr(channel, "members", ()) if not member.bot)


class VoiceRecovery:
    def __init__(self, player):
        self.p = player
        self.enabled = bool(getattr(player.bot.config, "youtube_chrome_audio", False)
                            and player.bot.config.youtube_recovery_seconds)
        self.task = None
        self.original = None
        self.veto = None
        self.allow_join = False
        self.restart = None
        self.paused = False
        self.elapsed = 0
        self.seen_down = False
        self.attempt = 0
        self.socket = None

    @property
    def pending(self):
        return self.task is not None and not self.task.done()

    def owns(self):
        p = self.p
        return not p._closed and p.bot.players.get(p.guild.id) is p

    def cancel(self):
        if self.pending and self.task is not asyncio.current_task():
            self.task.cancel()
        self.restart = None

    def moved(self, channel):
        if self.pending and channel != self.original:
            self.veto = "moved"
            report(self.p, "moved", why="moved")

    def loss(self, why="unknown", *, code=0, external=False):
        p = self.p
        if not self.enabled or not self.owns() or not p.voice:
            return
        initial = not self.pending
        if initial:
            self.original = p.channel
            self.socket = getattr(getattr(p.voice, "_connection", None), "ws", None)
            self.seen_down = False
            self.veto = None
            self.attempt = 0
            self.allow_join = False
            self.started = time.monotonic()
            self.paused = p.is_paused
            self.offset = p.position or 0
            self.interrupted = p.current if p.current_plan and not p._auth_wait else None
            self.restart = None
            p._voice_wait = True
            report(p, "lost", why=why, listeners=listeners(self.original), code=code or None)
            p._save_auth_wait()
            self.task = asyncio.create_task(self.run())
        if not p.voice.is_connected() or why == "voice_none":
            self.seen_down = True
        if external:
            self.veto = "voice_none"
        if code in NEVER_REJOIN or (code and code not in TRANSIENT):
            self.veto = "no_rejoin"
        if why in ("timeout", "transport") or code in TRANSIENT:
            self.allow_join = True
            monitor = getattr(p.bot, "hq_incidents", None)
            if monitor:
                monitor.check(p)
        if not initial and (code or external):
            report(p, "ws", why=why, code=code or None)

    async def ready(self):
        p = self.p
        if not self.enabled:
            return True
        if not self.pending and p.voice and not p.voice.is_connected():
            self.loss()
        while self.pending:
            job = self.task
            try:
                await asyncio.shield(job)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                return False
        return bool(self.owns() and p.voice and p.voice.is_connected())

    def guard(self):
        p = self.p
        if not self.owns() or p._stop_requested or (p._skip_requested and not p.queue):
            return "manual"
        if not (p.current or p.queue):
            return "no_track"
        if (not p.bot.is_ready() or getattr(p, "gateway_lost", False)
                or getattr(p.guild, "unavailable", False)):
            return "gateway"
        ch = self.original
        if not ch or p.guild.get_channel(ch.id) != ch:
            return "gone"
        if not listeners(ch):
            return "alone"
        if p.guild.me is None:
            return "permissions"
        current = getattr(p.guild.me.voice, "channel", None)
        if current is not None and current != ch:
            return "moved"
        permissions = ch.permissions_for(p.guild.me)
        if not (permissions.view_channel and permissions.connect and permissions.speak):
            return "permissions"
        if isinstance(ch, discord.StageChannel):
            return "stage"
        return self.veto

    async def attempt_join(self):
        p = self.p
        manager = p.bot.players
        async with manager.lock(p.guild.id):
            if self.guard() or not self.allow_join:
                return
            # Do not race an in-flight native resume, or another guild session.
            existing = p.guild.voice_client
            if existing is not None and existing is not p.voice:
                return
            native = getattr(getattr(p.voice, "_connection", None), "_runner", None)
            # A dead websocket reader can leave is_connected() set. Never
            # replace a live reader, even if its handshake is taking a while.
            if (native is not None and not native.done()) or (native is None and p.voice.is_connected()):
                return
            self.attempt += 1
            report(p, "join", attempt=self.attempt, elapsed_s=self.elapsed)
            try:
                if existing is p.voice:
                    await asyncio.wait_for(existing.disconnect(force=True), 5)
                if self.guard() or p.guild.voice_client is not None:
                    return
                new = await self.original.connect(cls=ObservedVoice, timeout=12, reconnect=False, self_deaf=True)
                if self.guard() or new.channel != self.original or not new.is_connected():
                    await asyncio.wait_for(new.disconnect(force=True), 5)
                    return
                p.voice = new
                self.seen_down = True
            except (discord.DiscordException, OSError, aiohttp.ClientError) as exc:
                code = getattr(exc, "code", None)
                if isinstance(exc, discord.Forbidden):
                    self.veto = "permissions"
                elif isinstance(exc, discord.ConnectionClosed) and code not in TRANSIENT:
                    self.veto = "no_rejoin"
                report(p, "failed", why=self.veto or ("timeout" if isinstance(exc, TimeoutError) else "failed"),
                       attempt=self.attempt, code=code)
            finally:
                # Discord registers the candidate before connect() completes.
                # Do not leave a failed attempt registered or disconnect a successor.
                candidate = p.guild.voice_client
                if (candidate and candidate is not p.voice and isinstance(candidate, ObservedVoice)
                        and candidate.channel == self.original and manager.get(p.guild.id) in (p, None)):
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(candidate.disconnect(force=True), 3)

    def recovered(self):
        p = self.p
        if not p.voice or not p.voice.is_connected():
            self.seen_down = True
            return False
        native = getattr(getattr(p.voice, "_connection", None), "_runner", None)
        if native is not None and native.done():
            return False
        socket = getattr(getattr(p.voice, "_connection", None), "ws", None)
        if not self.seen_down and socket is self.socket:
            return False
        current = getattr(p.guild.me.voice, "channel", None) if p.guild.me else None
        return bool(p.bot.is_ready() and current is not None and p.voice.channel == current)

    async def monitor(self):
        p = self.p
        announced = None
        while self.owns():
            self.elapsed = int(time.monotonic() - self.started)
            reason = self.guard()
            if reason in (None, "voice_none", "no_rejoin", "moved") and self.recovered():
                report(p, "joined" if self.attempt else "native", elapsed_s=self.elapsed)
                if (self.interrupted is p.current and p.current and not p.is_playing
                        and not p._skip_requested and not p._stop_requested):
                    self.restart = (p.current, self.offset, self.paused)
                    p._finished.set()
                else:
                    p._voice_restored()
                p._wake.set()
                return True
            if reason and reason != "gateway":
                if reason != announced:
                    report(p, "denied", why=reason, elapsed_s=self.elapsed)
                    announced = reason
                if reason in ("manual", "alone", "no_track", "permissions", "gone", "stage", "moved"):
                    return False
                # Allow an in-progress channel move to settle. An unexplained
                # removal can only heal passively. Never initiate a new join.
                if reason == "no_rejoin" and self.elapsed >= 5:
                    return False
            elif reason is None and self.allow_join and self.attempt < len(JOIN_AT):
                if self.elapsed >= JOIN_AT[self.attempt]:
                    await self.attempt_join()
            elif not self.allow_join and self.elapsed >= 5 and not announced:
                report(p, "denied", why="unconfirmed")
                announced = "unconfirmed"
            await asyncio.sleep(POLL)
        return False

    async def run(self):
        p = self.p
        try:
            async with asyncio.timeout(LIMIT):
                if await self.monitor():
                    return
        except TimeoutError:
            report(p, "expired", why="deadline", elapsed_s=LIMIT)
        except Exception:
            report(p, "failed", why="error")
        if self.owns():
            # Never call back into the play loop when recovery failed. The
            # snapshot survives a disconnect for the existing restore command.
            await p.bot.players.destroy(p.guild.id, reason="disconnected")
