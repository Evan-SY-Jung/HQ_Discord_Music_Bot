"""Optional v4 companion. The root-owned OVH selector is read-only here."""
from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import stat
import time
from urllib.parse import urlsplit

import discord

LOG = logging.getLogger("hqbot.ovh")
IPC = Path("/run/hq-audio")
LIMIT = 8192
ROUTES = {"active_down", "primary", "standby", "both_down", "backup_down", "single", "disabled", "config_changed"}
KEYS = {"unlocked", "open", "waiting", "manual", "changed", "disabled", "unsupported", "locked"}
TEXT = {
    "primary": "주 프록시로 연결해. 예비 경로도 정상 응답했어.",
    "standby": "예비 프록시로 전환했어. 진행 중이던 요청은 다음 시도부터 바뀔 수 있어.",
    "active_down": "사용 중인 프록시가 점검에 실패했어. 연결 장애가 반복되는지 확인 중이야.",
    "backup_down": "주 프록시를 사용 중이야. 예비 프록시 연결을 확인해 줘.",
    "both_down": "두 프록시 모두 점검에 실패했어. 마지막 경로를 유지하고 다시 확인해.",
    "config_changed": "OVH 프록시 설정이 변경돼 자동 전환을 멈췄어. 호스트 설정을 확인해 줘.",
    "unlocked": "OVH 기본 키링의 잠금을 자동으로 풀고 상태를 확인했어.",
    "manual": "자동 해제를 중단했어. OVH에서 기본 키링 암호를 다시 등록하거나 직접 잠금을 풀어 줘.",
    "changed": "등록한 기본 키링과 달라서 자동 해제를 중단했어.",
    "unsupported": "현재 GNOME 키링에서 자동 해제를 사용할 수 없어. 직접 잠금을 풀어 줘.",
    "stale": "OVH 자동 복구 상태가 갱신되지 않아. 타이머를 확인해 줘.",
}


def read_marker(name, path, primary):
    # The IPC directory belongs to the desktop. Never follow symlinks, block on
    # special files, or let the desktop choose an untrusted proxy for the bot.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_gid != 1000
                or stat.S_IMODE(st.st_mode) != 0o640 or st.st_nlink != 1 or st.st_size > LIMIT):
            raise ValueError
        data = json.loads(f.read(LIMIT+1))
    if data["v"] != 1 or data["kind"] != name or type(data["at"]) is not int:
        raise ValueError
    state = data["state"]
    if state not in (ROUTES if name == "route" else KEYS):
        raise ValueError
    url = primary
    slot = data.get("active") if name == "route" else None
    if name == "route":
        if data["base"] != hashlib.sha256(primary.encode()).hexdigest() or slot not in ("primary", "standby"):
            raise ValueError
        if slot == "standby":
            url = data["proxy"]
            if not re.fullmatch(r"http://[A-Za-z0-9_.~%\-]+:[A-Za-z0-9_.~%\-]+@[0-9.]+:[0-9]{1,5}", url):
                raise ValueError
            parts = urlsplit(url)
            host = ipaddress.IPv4Address(parts.hostname)
            if not parts.port or not host.is_global or host.is_multicast or parts.hostname == urlsplit(primary).hostname:
                raise ValueError
    if not -30 <= time.time() - data["at"] <= 180:
        if state != "disabled":
            raise TimeoutError
    return state, slot, url


def select(bot, url):
    """Swap references together on the event loop. In-flight jobs retain their own client."""
    if bot.config.ytdlp_proxy == url:
        return
    from .sources.routes import build_routes
    from .sources.ytmusic import YouTubeMusic

    cfg = dataclasses.replace(bot.config, ytdlp_proxy=url)
    music = YouTubeMusic(cfg)
    routes = build_routes(["proxy"], url, cfg.warp_proxy, cfg.route_cooldown)
    resolver, spotify, youtube = bot.resolver, bot.spotify, bot.youtube
    if not (resolver and spotify and youtube and routes.names == ["proxy"]):
        raise RuntimeError
    # Keep the current player, queue, waits, and the existing live session.
    bot.config = resolver._config = youtube._config = cfg
    youtube.routes = routes
    bot.ytmusic = resolver._ytmusic = music
    spotify._proxy = url


class HostGuard:
    def __init__(self, bot):
        self.bot = bot
        self.primary = bot.config.ytdlp_proxy
        self.last = {}
        self.pending = {}
        self.cool = {}

    def poll(self, name):
        try:
            state, slot, url = read_marker(name, IPC / f"hq42-{name}.json", self.primary)
            if name == "route":
                select(self.bot, url)
        except FileNotFoundError:
            if name not in self.last or self.last[name][0] == "disabled":
                return
            state, slot = "stale", None
        except Exception:
            state, slot = "stale", None
        old = self.last.get(name)
        if (state, slot) == old:
            return
        self.last[name] = state, slot
        LOG.info("HQ_GUARD kind=%s state=%s active=%s", name, state, slot or "none")
        # Drop superseded alerts for this subsystem, e.g. an already resolved lock.
        if state in ("open", "disabled", "single"):
            for key in list(self.pending):
                if key[1] == name:
                    self.pending.pop(key, None)
        if state in TEXT and (old or state != "primary"):
            diag = self.bot.get_cog("AuthLog")
            if diag:
                for guild in self.bot.guilds:
                    panel = diag.panel(guild.id)
                    if panel and not guild.unavailable:
                        self.pending[(guild.id, name)] = (panel, state)

    def summary(self):
        routes = {"primary": "주·예비 정상", "standby": "예비 사용 중", "active_down": "현재 경로 점검 실패",
                  "both_down": "두 경로 점검 실패", "backup_down": "예비 경로 점검 실패",
                  "config_changed": "설정 변경 감지", "single": "예비 미등록"}
        keys = {"open": "열림", "locked": "잠김", "unlocked": "자동 해제 완료", "waiting": "세션 확인 대기",
                "changed": "기본 키링 변경 감지", "unsupported": "직접 해제 필요", "manual": "암호 재등록 필요"}
        lines = []
        for name, title, labels in (("route", "프록시", routes), ("key", "키링", keys)):
            if name in self.last:
                state, _ = self.last[name]
                labels.update(stale="호스트 점검 필요", disabled="자동화 꺼짐")
                lines.append(f"{title} · {labels.get(state, '확인 중')}")
        return lines

    async def send(self):
        diag = self.bot.get_cog("AuthLog")
        if not diag or not self.bot.is_ready():
            return
        for key, (panel, state) in list(self.pending.items()):
            if self.cool.get(key, 0) > time.monotonic():
                continue
            g, name = key
            guild = self.bot.get_guild(g)
            if guild is None or diag.panel(g) != panel:
                self.pending.pop(key, None)
                continue
            self.cool[key] = time.monotonic() + 60
            if not diag.store.thread(g, panel):
                continue
            try:
                thread = await diag.destination(guild, panel)
                if diag.panel(g) != panel or self.pending.get(key) != (panel, state):
                    continue
                title = "프록시 자동 전환" if name == "route" else "키링 자동 복구"
                color = 0x28AA78 if state in ("primary", "unlocked") else 0xE7A53A
                embed = discord.Embed(title=title, description=TEXT[state], colour=color)
                await thread.send(embed=embed, allowed_mentions=discord.AllowedMentions.none(), silent=True)
                if self.pending.get(key) == (panel, state):
                    self.pending.pop(key, None)
            except Exception:
                LOG.warning("HQ_GUARD notice=retry")

    async def run(self):
        await self.bot.wait_until_ready()
        while True:
            for name in ("route", "key"):
                try:
                    self.poll(name)
                except Exception:
                    LOG.warning("HQ_GUARD monitor=retry")
            await asyncio.sleep(2)
