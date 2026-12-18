"""python -m hqbot.session_check 로 유튜브 설정과 쿠키 파일만 확인한다."""

from yt_dlp.version import __version__

from .config import Config
from .sources.cookies import check_login_file
from .sources.routes import build_routes


def main() -> int:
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
        f"routes={','.join(routes.names)} fallback={len(config.fallback_clients)} yt-dlp={__version__}"
    )
    if not config.ytdlp_cookies_file:
        print("LOCAL no_file")
        return 2
    try:
        login, sid = check_login_file(config.ytdlp_cookies_file)
    except (OSError, ValueError):
        print("LOCAL file_error (파일 권한과 Netscape 형식을 확인하세요)")
        return 2
    print(f"LOCAL LOGIN_INFO={login} SID={sid}")
    return 0 if login == sid == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
