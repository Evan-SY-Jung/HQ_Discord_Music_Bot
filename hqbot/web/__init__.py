"""웹 대시보드: 서버 멤버가 디스코드로 로그인해 플레이리스트를 보고 관리한다."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from aiohttp import web

if TYPE_CHECKING:
    from ..bot import HQBot

log = logging.getLogger(__name__)


async def start_dashboard(bot: "HQBot") -> web.AppRunner | None:
    """설정이 갖춰져 있으면 대시보드 웹 서버를 띄운다. 문제가 있어도 봇은 계속 동작한다."""
    config = bot.config
    if not config.dashboard_enabled:
        return None
    problems = config.dashboard_problems()
    if problems:
        log.error("웹 대시보드를 켜지 못했습니다: %s", ", ".join(problems))
        return None

    from .app import create_app

    runner = web.AppRunner(create_app(bot), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, config.web_host, config.web_port).start()
    except OSError as exc:
        await runner.cleanup()
        log.error("웹 대시보드를 %s:%d 에서 열지 못했습니다: %s", config.web_host, config.web_port, exc)
        return None
    log.info("웹 대시보드: %s (내부 %s:%d)", config.dashboard_url, config.web_host, config.web_port)
    return runner
