"""같은 로그인 세션의 yt-dlp 요청끼리만 쿠키 저장소를 공유한다.

외부에서 쿠키 파일을 교체하면 새 저장소를 만든다. 진행 중이던 요청이 늦게
끝나더라도 이전 세션의 응답이 새 세션의 쿠키를 덮어쓰거나 지울 수 없다.
"""

from __future__ import annotations

import copy
import io
import logging
import math
import os
import re
import tempfile
import threading
from functools import partial
from http.cookiejar import Cookie
from pathlib import Path
from urllib.parse import urlsplit

from yt_dlp.cookies import LenientSimpleCookie, YoutubeDLCookieJar

log = logging.getLogger(__name__)
_YOUTUBE_URL = "https://www.youtube.com"
_SID_NAMES = ("SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID")
_LOGIN_NAMES = frozenset(("LOGIN_INFO", *_SID_NAMES))


def _login_parts(jar: YoutubeDLCookieJar) -> tuple[bool, bool]:
    # yt-dlp의 _has_auth_cookies에 필요한 두 종류의 항목을 확인한다.
    # 값이 빈 항목도 거부한다. 서버가 실제로 세션을 인정하는지는 알 수 없다.
    cookies = LenientSimpleCookie(jar.get_cookie_header(_YOUTUBE_URL))
    login = bool("LOGIN_INFO" in cookies and cookies["LOGIN_INFO"].value)
    sid = any(name in cookies and cookies[name].value for name in _SID_NAMES)
    return login, sid


def _has_login(jar: YoutubeDLCookieJar) -> bool:
    return all(_login_parts(jar))


class _SessionJar(YoutubeDLCookieJar):
    """응답 전후의 인증 상태 변화만 보관한다. 쿠키 값, 헤더, URL은 기록하지 않는다."""

    response_loss: tuple[str, str] | None = None
    response_restores: int = 0

    def extract_cookies(self, response, request):
        with self._cookies_lock:
            signed_in = _has_login(self)
            before = self.get_cookies_for_url(_YOUTUBE_URL) if signed_in else []
            super().extract_cookies(response, request)
            if not signed_in and self.response_loss is None:
                return
            # get_cookie_header()가 만료 항목을 청소하기 전에 응답 처리 직후의 상태를 본다.
            after = {(c.domain, c.path, c.name): c for c in self if c.name in _LOGIN_NAMES}
            login, sid = _login_parts(self)
            if login and sid:
                # 같은 저장소의 후속 HTTPS 응답 자체가 필요한 항목을 다시 제공한 경우만 센다.
                if not signed_in and self.response_loss is not None:
                    target = urlsplit(request.get_full_url())
                    if target.scheme == "https" and target.hostname in {
                        "youtube.com", "www.youtube.com", "music.youtube.com"
                    }:
                        self.response_restores += 1
                self.response_loss = None
            elif signed_in:
                self.response_loss = (
                    "ok" if login else _loss_type(("LOGIN_INFO",), before, after),
                    "ok" if sid else _loss_type(_SID_NAMES, before, after),
                )


def _loss_type(
    names: tuple[str, ...], before: list[Cookie], after: dict[tuple[str, str, str], Cookie]
) -> str:
    """이전에 전송할 수 있었던 항목을 도메인·경로·이름으로 대조한다."""
    changes = set()
    for old in before:
        if old.name not in names or not old.value:
            continue
        item = after.get((old.domain, old.path, old.name))
        if item is None:
            changes.add("removed")
        elif item.is_expired():
            changes.add("expired")
        elif not item.value:
            changes.add("empty")
        else:
            changes.add("unusable")
    if not changes:
        return "unknown"
    return changes.pop() if len(changes) == 1 else "mixed"


def _read_jar(path: Path) -> YoutubeDLCookieJar:
    # yt-dlp는 잘못된 행을 통째로 stderr에 출력한 뒤 건너뛴다. 같은 스냅샷을
    # 먼저 검증해 민감한 행이 출력되거나 일부만 읽은 파일이 채택되지 않게 한다.
    data = io.StringIO(path.read_text(encoding="utf-8-sig"))
    for number, raw in enumerate(data, start=1):
        line = raw.removeprefix("#HttpOnly_")
        if line.startswith("#") or not line.strip():
            continue
        fields = line.rstrip("\n").split("\t")
        if len(fields) != 7:
            raise OSError(f"쿠키 파일 {number}행의 필드 수가 올바르지 않습니다.")
        domain, subdomains, _, secure, expires, _, _ = fields
        if not domain or subdomains != ("TRUE" if domain.startswith(".") else "FALSE"):
            raise OSError(f"쿠키 파일 {number}행의 도메인이 올바르지 않습니다.")
        valid_expiry = not expires or (
            re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", expires) and math.isfinite(float(expires))
        )
        if secure not in ("TRUE", "FALSE") or not valid_expiry:
            raise OSError(f"쿠키 파일 {number}행의 형식이 올바르지 않습니다.")
    jar = _SessionJar(str(path))
    data.seek(0)
    try:
        jar.load(data)
    except (OSError, ValueError, OverflowError):
        raise OSError("쿠키 파일의 형식이 올바르지 않습니다.") from None
    return jar


def check_login_file(path: str | os.PathLike[str]) -> tuple[str, str]:
    """파일을 수정하거나 외부 요청을 하지 않고 로그인 항목별 상태만 반환한다."""
    jar = _read_jar(Path(path))
    # 헤더를 만들면 메모리에서 만료된 항목이 제거될 수 있어 그 전에 기록한다.
    stored = tuple(jar)
    login, sid = _login_parts(jar)

    def status(names: tuple[str, ...], usable: bool) -> str:
        if usable:
            return "ok"
        items = [c for c in stored if c.name in names]
        if not items:
            return "missing"
        if all(c.is_expired() for c in items):
            return "expired"
        if not any(c.value for c in items):
            return "empty"
        return "unusable"  # 도메인, 경로 등 현재 요청에 쓸 수 없는 항목

    return status(("LOGIN_INFO",), login), status(_SID_NAMES, sid)


class CookieStore:
    def __init__(self, path: str | os.PathLike[str], *, persist: bool = True) -> None:
        self.path = Path(path)
        self._persist = persist
        self.jar = YoutubeDLCookieJar(str(self.path))
        self._lock = threading.Lock()
        self._stamp: tuple[int, int, int] | None = None
        self._reloaded_during_save = False
        self._save_failed = False
        try:
            self._load()
        except (OSError, UnicodeError):
            # 재시작 시 파일을 교체 중이어도 캐시를 재생하고 다음 요청에서 다시 읽는다.
            log.warning("쿠키 파일을 읽지 못했습니다. 다음 요청에서 다시 확인합니다.")

    # ------------------------------------------------------------------ file

    def _file_stamp(self) -> tuple[int, int, int] | None:
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            return None
        return stat.st_ino, stat.st_mtime_ns, stat.st_size

    def _load(self) -> None:
        # 교체 도중의 빈 파일이나 잘못된 형식 때문에 기존 저장소가 비지 않게 한다.
        stamp = self._file_stamp()
        if stamp is None:
            if self._stamp is not None:
                raise OSError("쿠키 파일이 사라졌습니다.")
            return
        incoming = _read_jar(self.path)
        if stamp != self._file_stamp():
            raise OSError("읽는 중 쿠키 파일이 바뀌었습니다.")
        if (self.jar and not incoming) or (_has_login(self.jar) and not _has_login(incoming)):
            raise OSError("교체할 파일의 쿠키가 비었거나 로그인 정보가 불완전합니다.")
        self.jar = incoming
        self._stamp = stamp

    def has_login(self) -> bool:
        """현재 쿠키 중 YouTube 로그인에 필요한 항목을 보낼 수 있는지 확인한다."""
        with self._lock:
            return _has_login(self.jar)

    def refresh(self) -> bool:
        """파일이 밖에서 바뀌었으면 다시 읽는다. 다시 읽었으면 True."""
        with self._lock:
            if self._file_stamp() != self._stamp:
                self._load()
            elif not self._reloaded_during_save:
                return False
            self._reloaded_during_save = False
        log.info("쿠키 파일이 바뀌어 새로 읽었습니다: %s", self.path)
        return True

    def save(self, bound_jar: YoutubeDLCookieJar | None = None) -> None:
        """지금 쿠키를 파일에 쓴다. yt-dlp 실행이 끝날 때마다 불린다."""
        if not self._persist:
            return
        with self._lock:
            if bound_jar is not None and bound_jar is not self.jar:
                return  # 파일 교체 전의 요청이 뒤늦게 끝났다.
            try:
                if self._file_stamp() != self._stamp:
                    # 외부에서 교체한 파일을 덮어쓰지 않는다.
                    self._load()
                    self._reloaded_during_save = True
                    return
            except (OSError, UnicodeError):
                # 진행 중이던 요청을 실패시키거나 교체 중인 파일을 덮지 않는다.
                return
            temp: Path | None = None
            try:
                # yt-dlp의 save()는 만료일이 없는 쿠키의 expires를 0으로 바꾼다.
                # 계속 쓸 원본 쿠키가 다음 요청에서 만료되지 않도록 객체까지 복사한다.
                snapshot = YoutubeDLCookieJar()
                with self.jar._cookies_lock:  # noqa: SLF001
                    for cookie in self.jar:
                        snapshot.set_cookie(copy.copy(cookie))
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=self.path.parent,
                    prefix=self.path.name + ".", suffix=".tmp", delete=False,
                ) as stream:
                    temp = Path(stream.name)
                    snapshot.save(stream)
                    stream.flush()
                    written = os.fstat(stream.fileno())
                if self._file_stamp() != self._stamp:
                    # 저장 중에 운영자가 교체한 파일은 다음 요청 직전에 읽는다.
                    return
                os.replace(temp, self.path)
                temp = None
            except OSError as exc:
                if not self._save_failed:
                    log.warning("쿠키 파일을 저장하지 못했습니다(읽기 전용?): %s", exc)
                self._save_failed = True
                return
            finally:
                if temp is not None:
                    try:
                        temp.unlink(missing_ok=True)
                    except OSError:
                        log.warning("임시 쿠키 파일을 정리하지 못했습니다: %s", temp)
            self._save_failed = False
            # 교체 직후 다른 파일이 들어온 경우에도 다음 refresh에서 감지한다.
            self._stamp = written.st_ino, written.st_mtime_ns, written.st_size

    # ---------------------------------------------------------------- yt-dlp

    def attach(self, ydl: object) -> YoutubeDLCookieJar:
        """yt-dlp 실행이 자기 쿠키를 파일에서 따로 읽는 대신 이 저장소를 쓰게 한다.

        yt-dlp 는 쿠키를 처음 쓸 때 파일에서 읽으므로(cached_property) 만든 직후에 바꿔 끼우면 되고,
        끝날 때의 저장도 이 저장소의 저장으로 바꾼다.
        """
        with self._lock:
            jar = self.jar
            ydl.__dict__["cookiejar"] = jar
            ydl.save_cookies = partial(self.save, jar)  # type: ignore[attr-defined]
            return jar
