"""음원 출처별 처리(유튜브, 유튜브 뮤직, 스포티파이)."""


class SourceError(Exception):
    """사용자에게 그대로 보여줄 수 있는 음원 관련 오류."""


class SessionUnavailableError(SourceError):
    """곡을 건너뛰지 않고 로그인 상태가 바뀌기를 기다려야 하는 오류."""


class RouteBlockedError(SourceError):
    """모든 접속 경로에서 유튜브가 차단한 경우."""
