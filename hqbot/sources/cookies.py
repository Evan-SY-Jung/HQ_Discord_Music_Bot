"""yt-dlp 요청들이 함께 쓰는 쿠키 저장소.

유튜브는 로그인 쿠키를 쓰는 도중에도 새 값으로 바꿔 보낸다(세션 회전). yt-dlp 는 실행이 끝날 때
바뀐 쿠키를 파일에 다시 쓰는데, 다음 곡 미리 받기·현재 곡·프리미엄 확인처럼 여러 실행이 동시에
돌면 각자 시작할 때 읽은 쿠키를 끝날 때 덮어쓴다. 그러면 먼저 시작한 실행이 오래된 쿠키로
최신 쿠키를 덮을 수 있고, 유튜브는 회전이 어긋난 세션을 무효로 만든다.

그래서 쿠키를 메모리의 저장소 하나에 두고 모든 실행이 그것을 같이 쓰게 한다. 파일에는 이
저장소만, 한 번에 하나씩, 통째로 바꿔 쓴다(쓰다 끊겨도 반쪽 파일이 남지 않게).
파일이 밖에서 바뀌면(새 쿠키로 교체) 다음 요청 전에 다시 읽으므로 재시작하지 않아도 된다.
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

from yt_dlp.cookies import YoutubeDLCookieJar

log = logging.getLogger(__name__)


class CookieStore:
    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self.jar = YoutubeDLCookieJar(str(self.path))
        self._lock = threading.Lock()
        self._stamp: tuple[int, int] | None = None
        self._save_failed = False
        self._load()

    # ------------------------------------------------------------------ file

    def _file_stamp(self) -> tuple[int, int] | None:
        try:
            stat = self.path.stat()
        except OSError:
            return None
        return stat.st_mtime_ns, stat.st_size

    def _load(self) -> None:
        # 같은 저장소 객체를 그대로 두고 내용만 바꾼다: 진행 중인 요청도 새 쿠키를 보게 된다.
        with self.jar._cookies_lock:  # noqa: SLF001 — http.cookiejar 의 잠금을 같이 쓴다
            self.jar.clear()
            if os.access(self.path, os.R_OK):
                self.jar.load()
        self._stamp = self._file_stamp()

    def refresh(self) -> bool:
        """파일이 밖에서 바뀌었으면 다시 읽는다. 다시 읽었으면 True."""
        with self._lock:
            if self._file_stamp() == self._stamp:
                return False
            self._load()
        log.info("쿠키 파일이 바뀌어 새로 읽었습니다: %s", self.path)
        return True

    def save(self) -> None:
        """지금 쿠키를 파일에 쓴다. yt-dlp 실행이 끝날 때마다 불린다."""
        with self._lock:
            if self._file_stamp() != self._stamp:
                # 그사이 누군가 파일을 새 쿠키로 바꿨다: 덮어쓰지 않고 그쪽을 따른다.
                self._load()
                log.info("쿠키 파일이 바뀌어 새로 읽었습니다: %s", self.path)
                return
            temp = self.path.with_name(self.path.name + ".tmp")
            try:
                with self.jar._cookies_lock:  # noqa: SLF001
                    self.jar.save(str(temp))
                os.chmod(temp, 0o600)  # 로그인 정보라 다른 사용자가 읽지 못하게
                os.replace(temp, self.path)
            except OSError as exc:
                temp.unlink(missing_ok=True)
                if not self._save_failed:
                    log.warning("쿠키 파일을 저장하지 못했습니다(읽기 전용?): %s", exc)
                self._save_failed = True
                return
            self._save_failed = False
            self._stamp = self._file_stamp()

    # ---------------------------------------------------------------- yt-dlp

    def attach(self, ydl: object) -> None:
        """yt-dlp 실행이 자기 쿠키를 파일에서 따로 읽는 대신 이 저장소를 쓰게 한다.

        yt-dlp 는 쿠키를 처음 쓸 때 파일에서 읽으므로(cached_property) 만든 직후에 바꿔 끼우면 되고,
        끝날 때의 저장도 이 저장소의 저장으로 바꾼다.
        """
        ydl.__dict__["cookiejar"] = self.jar
        ydl.save_cookies = self.save  # type: ignore[attr-defined]
