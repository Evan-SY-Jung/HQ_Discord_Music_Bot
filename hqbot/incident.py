"""Supplemental, allowlisted incident evidence for the v4 playback thread."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import math
import re
import secrets
import socket
import sqlite3
import ssl
import time

import aiohttp
import discord
import requests

log = logging.getLogger(__name__)
PROBE_INTERVAL = 60
PROBE_TIMEOUT = 4
BASELINE = "https://www.cloudflare.com/cdn-cgi/trace"
GATEWAY = "https://discord.com/api/v10/gateway"
MUSIC = "https://music.youtube.com/"
HOPS = {"internet": "일반 HTTPS", "discord": "Discord HTTPS", "proxy": "프록시 HTTPS", "music": "Music 홈페이지"}
STAGE = {"checks": "로그인 정보 없는 HTTPS 점검", "audio": "원본 음원 요청", "replacement": "대체 음원 요청", "search": "대체곡 검색",
         "gate": "이미 설정된 요청 대기", "voice": "음성 연결", "gateway": "디스코드 게이트웨이",
         "control": "재생 제어", "queue": "대기열"}
LABEL = {
    "prefetch": "다음 곡 네트워크 응답 실패", "network": "네트워크 응답 실패", "probe": "장애 직후 경로 점검", "retry": "같은 곡 재시도 대기",
    "lost": "음성 연결 끊김 감지", "native": "기존 음성 연결 복구", "join": "원래 채널 재연결 시도",
    "joined": "음성 채널 재연결 성공", "continued": "같은 곡 다시 시작", "saved": "복구 목록 저장",
    "resumed": "네트워크 대기 후 재생 시작",
    "save_error": "복구 목록 저장 실패", "partial": "복구 목록 일부 저장", "denied": "자동 재입장 보류",
    "closed": "재생 세션 종료", "failed": "음성 재연결 실패", "expired": "음성 연결 복구 시간 만료",
    "gateway_down": "게이트웨이 연결 끊김", "gateway_up": "게이트웨이 연결 복원",
    "ws": "음성 통신 종료 신호", "cancel": "자동 복구 취소", "moved": "음성 채널 이동 감지",
}
WHY = {
    "proxy_request": "요청 중 프록시 연결 오류를 받았어.",
    "tls": "요청 단계에서 TLS 오류를 받았어.", "dns": "요청 단계에서 이름 조회가 실패했어.",
    "reset": "요청 도중 연결이 초기화됐어.", "refused": "요청 연결이 거절됐어.",
    "upstream": "검색 서버에서 5xx 응답이 왔어.",
    "network": "요청 단계에서 네트워크 오류를 받았어.", "unknown": "구체적인 원인은 확인되지 않았어.",
    "voice_none": "서버에서 봇의 음성 채널이 해제됐어. 누가 해제했는지는 확인할 수 없어.",
    "timeout": "응답 시간이 초과됐어.", "transport": "음성 통신 오류가 감지됐어.",
    "voice_closed": "음성 웹소켓이 종료됐어.", "no_rejoin": "재입장을 허용하지 않는 종료 신호야.",
    "alone": "채널에 청취자가 없어.", "moved": "채널이 바뀌어 기존 채널로 돌아가지 않아.",
    "gone": "기존 채널을 확인하지 못했어.", "permissions": "음성 채널 입장 또는 발언 권한이 없어.",
    "manual": "사용자가 나가기 또는 정지를 요청했어.", "shutdown": "봇 종료 절차가 시작됐어.",
    "idle": "유휴 대기 시간이 끝났어.", "hold_end": "음원 요청 대기 한도에 도달했어.",
    "error": "플레이어 내부 오류가 발생했어.", "disconnected": "음성 연결을 복구하지 못했어.",
    "unconfirmed": "일시적인 끊김인지 강제 퇴장인지 구분할 증거가 부족해.",
    "no_track": "진행 중인 재생 요청이 없어.", "failed": "연결 시도가 실패했어.",
    "busy": "기존 음성 연결을 정리하는 중이야.", "stage": "스테이지의 발언 승인이 필요해.",
    "deadline": "복구 대기 한도에 도달했어.", "gateway": "게이트웨이가 준비되지 않았어.",
    "restored": "기존 순서를 유지했어.", "paused": "일시정지를 유지했어.",
    "live": "실시간 스트림은 이전 위치로 돌아갈 수 없어.", "none": "",
}
RESULT = re.compile(r"(?:http_[1-5]\d\d|proxy_[1-5]\d\d|timeout|tls|dns|refused|connect|reset|error|missing|unsupported|ok|skipped)")
NUMBERS = {"code": "종료 코드", "attempt": "시도", "wait_s": "다음 확인(초)", "elapsed_s": "경과(초)",
           "listeners": "청취자", "saved": "저장 곡", "position": "재개 위치(초)", "gateway_ms": "게이트웨이 지연(ms)"}


def request_failure(error, stage):
    # Inspect types only, even when the inner error contains URL credentials.
    # The desktop IPC intentionally exposes no underlying exception.
    cause = "network"
    for _ in range(6):
        if error is None:
            break
        if isinstance(error, (TimeoutError, requests.exceptions.Timeout)):
            return "timeout"
        if isinstance(error, socket.gaierror):
            return "dns"
        if isinstance(error, (ssl.SSLError, requests.exceptions.SSLError)):
            return "tls"
        if isinstance(error, requests.exceptions.ProxyError):
            return "proxy_request"
        if isinstance(error, ConnectionResetError):
            return "reset"
        if isinstance(error, ConnectionRefusedError):
            return "refused"
        if stage == "search" and type(error).__name__ == "SearchHold" and not error.__context__:
            cause = "upstream"
        error = error.__cause__ or error.__context__
    return cause


def token():
    return secrets.token_hex(4)


def clean(fields):
    # Run again after reading the outbox. Unknown strings never reach logs or Discord.
    out = {}
    for key, value in fields.items():
        if key in NUMBERS and type(value) is int and 0 <= value <= 999999:
            out[key] = value
        if key in HOPS and isinstance(value, str) and RESULT.fullmatch(value):
            out[key] = value
    return out


def embed(row):
    details = clean(json.loads(row["details"]))
    phase, why = row["phase"], row["why"]
    lines = [STAGE[row["stage"]], WHY[why]]
    if phase == "probe":
        control = (details.get("internet"), details.get("discord"))
        proxy = details.get("proxy")
        if proxy in ("proxy_407", "http_407"):
            lines.append("프록시 인증 단계에서 407 응답을 받았어.")
        elif proxy in ("timeout","tls","dns","connect","reset","refused") and control[0] == "ok":
            lines.append("같은 검사 주소의 직접 연결은 성공했고 프록시 경로는 실패했어.")
        elif proxy == "ok" and details.get("music") != "ok":
            lines.append("프록시 검사는 성공했어. Music 홈페이지 응답을 확인해 줘.")
        elif all(value in ("connect","timeout","dns","reset","refused") for value in control):
            lines.append("서로 다른 두 외부 서비스에 직접 연결하지 못했어.")
        elif all(details.get(k) in ("ok","skipped") for k in HOPS):
            lines.append("검사 시점에 장애가 재현되지 않았어. 최초 원인은 미확인이야.")
        lines += [f"{label} · {details[key]}" for key, label in HOPS.items() if key in details]
        lines.append("오류 직후의 별도 검사야. 재생 당시와 결과가 다를 수 있어.")
    if phase in ("denied", "expired"):
        lines.append("저장된 목록이 있으면 관리자가 빈 대기열에서 /대기열복구 를 사용할 수 있어.")
    if phase == "lost":
        lines.append("복구 대기 한도는 120초야. 강제 퇴장 가능성이 있으면 자동으로 재입장하지 않아.")
    lines += [f"{label} · {details[key]}" for key, label in NUMBERS.items() if key in details]
    good = phase in {"native", "joined", "continued", "gateway_up", "saved", "resumed"}
    card = discord.Embed(title=LABEL[phase], description="\n".join(filter(None, lines)),
                         timestamp=dt.datetime.fromtimestamp(row["at"], dt.timezone.utc),
                         colour=0x2CAC78 if good else 0xDB5257 if phase in ("expired", "save_error", "failed") else 0xE9AA39)
    card.set_footer(text=f"HQ 4.1 · {row['ticket']} · {phase} / {why}")
    return card


async def probe_one(client, url, proxy=None):
    # No redirects, cookies, account headers, media, or response bodies.
    try:
        async with client.head(url, proxy=proxy, allow_redirects=False) as response:
            return "ok" if 200 <= response.status < 300 else f"http_{response.status}"
    except aiohttp.ClientHttpProxyError as exc:
        return f"proxy_{exc.status}"
    except (ssl.SSLError, aiohttp.ClientSSLError):
        return "tls"
    except TimeoutError:
        return "timeout"
    except aiohttp.ClientConnectorError as exc:
        if isinstance(exc.os_error, socket.gaierror):
            return "dns"
        return "refused" if isinstance(exc.os_error, ConnectionRefusedError) else "connect"
    except (ConnectionResetError, aiohttp.ServerDisconnectedError):
        return "reset"
    except Exception:
        return "error"


async def probes(config):
    # Direct controls go only to independent public services. Music uses the
    # configured route exclusively, and is skipped for ambiguous configurations.
    jobs = {"internet": (BASELINE, None), "discord": (GATEWAY, None)}
    route = tuple(config.route_order)
    out = {"proxy": "skipped", "music": "skipped"}
    if route == ("proxy",):
        proxy = config.ytdlp_proxy
        if proxy and proxy.lower().startswith(("http://", "https://")):
            jobs.update(proxy=(BASELINE, proxy), music=(MUSIC, proxy))
        else:
            out["proxy"] = "unsupported" if proxy else "missing"
    elif route == ("direct",):
        jobs["music"] = (MUSIC, None)
    async with aiohttp.ClientSession(trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                                     timeout=aiohttp.ClientTimeout(total=PROBE_TIMEOUT)) as client:
        results = await asyncio.gather(*(probe_one(client, *args) for args in jobs.values()))
    return {**out, **dict(zip(jobs, results))}


def report(player, phase, stage="voice", why="none", **kw):
    """Synchronous snapshot on the event loop, including the original session ID."""
    if phase not in LABEL or stage not in STAGE or why not in WHY:
        return
    bot = player.bot
    ticket = player.incident_id
    if not re.fullmatch("[0-9a-f]{8}", ticket):
        return
    latency = getattr(bot, "latency", None)
    if isinstance(latency, (int, float)) and math.isfinite(latency) and 0 <= latency <= 999:
        kw["gateway_ms"] = round(1000 * latency)
    values = clean(kw)
    log.info("HQ_RECOVERY case=%s event=%s stage=%s reason=%s %s", ticket, phase, stage, why,
             " ".join(f"{k}={v}" for k, v in values.items()))
    monitor = getattr(bot, "hq_incidents", None)
    if monitor:
        try:
            monitor.add(player.guild.id, ticket, phase, stage, why, values)
        except Exception:
            log.warning("HQ_RECOVERY event=record_failed")


class Reporter:
    """Sidecar outbox so a rollback never changes the v4 diagnostic schema."""
    def __init__(self, bot):
        self.bot = bot
        path = bot.config.data_dir / "recovery-41.sqlite3"
        self.db = sqlite3.connect(path, timeout=0.12)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS records (
              seq INTEGER PRIMARY KEY, g INTEGER, c INTEGER, at INTEGER, ticket TEXT, phase TEXT,
              stage TEXT, why TEXT, details TEXT, sent INTEGER DEFAULT 0);
            CREATE INDEX IF NOT EXISTS waiting ON records(g,c,sent,seq);
        """)
        path.chmod(0o600)
        self.tasks = set()
        self.interval = {}
        self.next_probe = 0.0
        self.last_probe = None
        self.recipients = set()
        self.wake = asyncio.Event()
        self.start(self.run())

    def start(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def close(self):
        running = list(self.tasks)
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        self.db.close()

    def add(self, g, ticket, phase, stage, why, values):
        diag = self.bot.get_cog("AuthLog")
        channel = diag.panel(g) if diag else None
        if not channel:
            return
        with self.db:
            self.db.execute("INSERT INTO records(g,c,at,ticket,phase,stage,why,details) VALUES (?,?,?,?,?,?,?,?)",
                            (g, channel, int(time.time()), ticket, phase, stage, why, json.dumps(values)))
            self.db.execute("""DELETE FROM records WHERE g=? AND seq<=
                (SELECT seq FROM records WHERE g=? ORDER BY seq DESC LIMIT 1 OFFSET 1000)""", (g, g))
        self.wake.set()

    def check(self, player):
        # Coalesce simultaneous holds, never reuse stale observations for a new outage.
        now = time.monotonic()
        if now >= self.next_probe:
            self.next_probe = now + PROBE_INTERVAL
            self.recipients.clear()
            self.last_probe = self.start(self.measure())
        if self.last_probe and not self.last_probe.done() and player.incident_id not in self.recipients:
            self.recipients.add(player.incident_id)
            self.start(self.summarize(player, self.last_probe))

    async def measure(self):
        try:
            async with asyncio.timeout(PROBE_TIMEOUT + 1):
                return await probes(self.bot.config)
        except Exception:
            return {key: "error" for key in HOPS}

    async def summarize(self, player, pending):
        info = await asyncio.shield(pending)
        report(player, "probe", "checks", **info)

    async def deliver(self, guild, diag, c):
        key = (guild.id, c)
        row = self.db.execute("SELECT * FROM records WHERE g=? AND c=? AND sent=0 ORDER BY seq LIMIT 1", key).fetchone()
        if not row or not diag.store.thread(*key):
            return
        self.interval[key] = time.monotonic() + 30
        try:
            thread = await diag.destination(guild, c)
            if diag.panel(guild.id) != c:
                return
            await thread.send(embed=embed(row), silent=True, allowed_mentions=discord.AllowedMentions.none())
            with self.db:
                self.db.execute("UPDATE records SET sent=1 WHERE seq=?", (row["seq"],))
            self.interval[key] = time.monotonic() + 3
        except Exception:
            log.warning("HQ_RECOVERY event=delivery_pending")

    async def run(self):
        await self.bot.wait_until_ready()
        while True:
            self.wake.clear()
            try:
                diag = self.bot.get_cog("AuthLog")
                if diag and self.bot.is_ready():
                    for guild in self.bot.guilds:
                        c = diag.panel(guild.id)
                        if c and not guild.unavailable and self.interval.get((guild.id, c), 0) <= time.monotonic():
                            await self.deliver(guild, diag, c)
            except Exception:
                log.warning("HQ_RECOVERY event=outbox_wait")
            try:
                await asyncio.wait_for(self.wake.wait(), 4)
            except TimeoutError:
                pass
