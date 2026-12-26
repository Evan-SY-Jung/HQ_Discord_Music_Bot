"""Optional v4 deployment status. No deployment controls or raw exceptions in Discord."""
from __future__ import annotations

import asyncio
import contextlib
import datetime
import logging
from pathlib import Path
import re
import sqlite3
import time

import discord
from discord import app_commands
from discord.ext import commands

LOG = logging.getLogger("hqbot.updates")
VERSION = re.compile(r"4\.[0-9]{1,5}\.[0-9]{1,5}")
EVENTS = {
    "installed": ("자동 업데이트 시작", "봇이 준비됐어. 새 배포 버전을 5분마다 확인해.", 0x28AA78),
    "updated": ("봇 업데이트 완료", "디스코드 연결과 재생기 통신을 확인했어.", 0x28AA78),
    "blocked": ("업데이트 보류", "새 버전이 사전 검사를 통과하지 못해 현재 버전을 유지했어.", 0xE7A53A),
    "restored": ("봇 자동 복원", "새 버전이 시작되지 않아 이전 버전으로 돌아왔어.", 0xD46840),
    "manual": ("이전 버전 복원", "관리자 요청으로 이전 버전을 복원하고 자동 업데이트를 일시 중지했어.", 0x5865F2),
    "interrupted": ("업데이트 중단", "전환 도중 종료되어 마지막으로 확인한 버전을 다시 실행했어.", 0xD46840),
}
REASON = {"preflight": "모듈 사전 검사", "timeout": "시작 시간 초과", "exit": "시작 중 종료",
          "cache": "저장 파일 검증", "health": "연결 검사", "restart": "전환 중 재시작"}
STATES = {"waiting": "모든 서버에서 재생 종료와 퇴장을 기다리는 중",
          "checking": "새 버전 확인 중", "current": "최근 확인 완료", "offline": "배포 서버 확인 재시도 예정",
          "invalid": "배포 정보 검증 실패", "blocked": "실패한 버전 제외 중",
          "trial": "새 버전 시작 확인 중", "paused": "일시 중지", "boot": "시작 중",
          "restore": "이전 버전으로 전환 대기"}


def safe_version(value):
    return value if isinstance(value, str) and VERSION.fullmatch(value) else "확인 중"


def card(row):
    title, body, color = EVENTS[row["kind"]]
    old, new = safe_version(row["old"]), safe_version(row["new"])
    if row["kind"] == "blocked":
        body += f"\n보류한 버전 {new} · 실행 버전 {old}"
    elif old == new:
        body += f"\n실행 버전 {new}"
    else:
        body += f"\n{old} → {new}"
    if row["reason"] in REASON:
        body += "\n" + REASON[row["reason"]]
    return discord.Embed(title=title, description=body, colour=color,
                         timestamp=datetime.datetime.fromtimestamp(row["at"], datetime.timezone.utc))


class ReleaseStatus(commands.Cog):
    def __init__(self, bot, path: Path, version: str, enabled: Path):
        self.bot = bot
        self.version = safe_version(version)
        self.enabled = enabled
        self.db = sqlite3.connect(path, timeout=0.3)
        self.db.row_factory = sqlite3.Row
        self.retry = {}
        self.task = None
        self.guard = self.guard_task = None

    async def cog_load(self):
        self.task = asyncio.create_task(self.monitor())
        cfg = getattr(self.bot, "config", None)
        if (getattr(cfg, "youtube_chrome_audio", False) and cfg.route_order == ("proxy",)
                and cfg.ytdlp_proxy):
            from .ovh_guard import HostGuard
            self.guard = HostGuard(self.bot)
            self.guard_task = asyncio.create_task(self.guard.run())

    async def cog_unload(self):
        if self.guard_task:
            self.guard_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.guard_task
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
        self.db.close()

    def distribute(self, diag):
        rows = self.db.execute("SELECT id FROM notes WHERE routed=0 ORDER BY id LIMIT 20").fetchall()
        if not rows:
            return
        panels = [(g.id, diag.panel(g.id)) for g in self.bot.guilds if not g.unavailable]
        # Snapshot destinations once. A later /setup must not expose historical notes.
        with self.db:
            for row in rows:
                self.db.executemany("INSERT OR IGNORE INTO deliveries(note,g,c) VALUES(?,?,?)",
                                    [(row["id"], g, c) for g, c in panels if c])
                self.db.execute("UPDATE notes SET routed=1 WHERE id=?", (row["id"],))

    async def send_one(self, diag, guild):
        g = guild.id
        c = diag.panel(g)
        if not c or not diag.store.thread(g, c) or self.retry.get(g, 0) > time.monotonic():
            return
        row = self.db.execute(
            "SELECT n.* FROM notes n JOIN deliveries d ON n.id=d.note "
            "WHERE d.g=? AND d.c=? AND d.sent=0 ORDER BY n.id LIMIT 1", (g, c)
        ).fetchone()
        if not row:
            return
        self.retry[g] = time.monotonic() + 60
        try:
            thread = await diag.destination(guild, c)
            if diag.panel(g) != c:
                return
            await thread.send(embed=card(row), allowed_mentions=discord.AllowedMentions.none(), silent=True)
            with self.db:
                self.db.execute("UPDATE deliveries SET sent=1 WHERE note=? AND g=? AND c=?", (row["id"], g, c))
            self.retry[g] = time.monotonic() + 5
        except Exception:
            LOG.warning("HQ_AUTO notice=retry")

    async def monitor(self):
        await self.bot.wait_until_ready()
        while True:
            try:
                diag = self.bot.get_cog("AuthLog")
                if diag and self.bot.is_ready() and self.enabled.exists():
                    if self.guard:
                        await self.guard.send()
                    self.distribute(diag)
                    for guild in self.bot.guilds:
                        if not guild.unavailable:
                            await self.send_one(diag, guild)
            except Exception:
                LOG.warning("HQ_AUTO notice=waiting")
            await asyncio.sleep(5)

    @app_commands.command(name="업데이트상태", description="자동 업데이트 버전과 대기 상태를 확인합니다.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def status(self, interaction: discord.Interaction):
        info = dict(self.db.execute("SELECT k,v FROM state"))
        state = "paused" if info.get("paused") == "1" and not info.get("manual") else info.get("phase")
        lines = [f"실행 버전 {self.version}", STATES.get(state, "상태 확인 중")]
        if self.guard:
            lines.extend(self.guard.summary())
        if info.get("pending"):
            lines.append("대상 버전 " + safe_version(info["pending"]))
        if info.get("checked", "").isdigit():
            lines.append(f"마지막 배포 정보 확인 <t:{int(info['checked'])}:R>")
        await interaction.response.send_message("\n".join(lines), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

