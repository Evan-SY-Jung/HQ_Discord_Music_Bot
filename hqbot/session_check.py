"""로컬 세션 진단. --watch는 계정 요청 없이 상태가 달라질 때만 출력한다."""

import argparse
import time

from yt_dlp.version import __version__

from .config import Config
from .sources.cookies import check_login_file
from .sources.routes import build_routes


def _local(path: str) -> tuple[str, int]:
    try:
        login, sid = check_login_file(path)
    except (OSError, ValueError):
        return "LOCAL file_error (파일 권한과 Netscape 형식을 확인하세요)", 2
    return f"LOCAL LOGIN_INFO={login} SID={sid}", 0 if login == sid == "ok" else 1


def main(*, watch: bool = False) -> int:
    # 설정 오류나 로드 예외에 경로 또는 쿠키 원문이 포함될 수 있다.
    try:
        config = Config.from_env(require_token=False)
    except (OSError, RuntimeError, ValueError):
        print("SESSION config_error (환경변수와 쿠키 파일 경로를 확인하세요)")
        return 2
    routes = build_routes(list(config.route_order), config.ytdlp_proxy, config.warp_proxy, config.route_cooldown)
    print(
        f"SESSION guard={'on' if config.youtube_session_guard else 'off'} "
        f"premium={'on' if config.ytmusic_premium else 'off'} "
        f"routes={','.join(routes.names)} fallback={len(config.fallback_clients)} yt-dlp={__version__} "
        f"standard_auth={'on' if config.youtube_standard_auth else 'off'} recovery_s={config.youtube_recovery_seconds}"
    )
    if not config.ytdlp_cookies_file:
        print("LOCAL no_file")
        return 2
    previous = None
    if watch:
        print(f"WATCH interval_s=1 auth_wait_s={config.youtube_recovery_seconds or config.idle_timeout} "
              f"cooldown_s={config.route_cooldown}", flush=True)
    while True:
        message, status = _local(config.ytdlp_cookies_file)
        if message != previous:
            prefix = time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) if watch else ""
            print(prefix + message, flush=True)
            previous = message
        if not watch:
            return status
        try:
            time.sleep(1)
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--watch", action="store_true", help="상태가 바뀔 때만 출력합니다")
    raise SystemExit(main(watch=parser.parse_args().watch))
