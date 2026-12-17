"""실행 진입점: ``python -m hqbot``."""

from __future__ import annotations

import logging
import sys

import discord

from .bot import HQBot
from .config import Config


def main() -> int:
    try:
        config = Config.from_env()
    except (RuntimeError, ValueError) as exc:
        print(f"설정 오류: {exc}", file=sys.stderr)
        return 1

    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logging.getLogger("discord.gateway").setLevel(logging.WARNING)
    logging.getLogger("discord.client").setLevel(logging.WARNING)

    bot = HQBot(config)
    try:
        bot.run(config.token, log_handler=None)
    except discord.LoginFailure:
        print("로그인 실패: DISCORD_TOKEN 이 올바른지 확인해 주세요.", file=sys.stderr)
        return 1
    except discord.PrivilegedIntentsRequired:
        print(
            "메시지 내용 인텐트가 꺼져 있습니다. 디스코드 개발자 포털 → Bot → "
            "'Message Content Intent' 를 켜거나, .env 에 MESSAGE_CONTENT_INTENT=false 를 넣어주세요.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
