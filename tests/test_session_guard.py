"""합성 세션과 로컬 응답으로 점검한다. YouTube, Discord에 접속하지 않는다."""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request

import pytest
import yt_dlp
from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.extractor.youtube import YoutubeIE

from hqbot import session_check
from hqbot.sources import SessionUnavailableError
from hqbot.sources.youtube import YouTube
from tests.test_cache import DownloadingYDL, PremiumYDL
from tests.test_cookies import HEADER, login_cookie

URL = "https://www.youtube.com/watch?v=abc123def45"
SYNTHETIC = HEADER + login_cookie("LOGIN_INFO") + login_cookie("SAPISID")


@pytest.fixture
def guarded(config, tmp_path):
    path = tmp_path / "cookies.txt"
    path.write_text(SYNTHETIC)
    return replace(config, ytdlp_cookies_file=str(path), ytmusic_premium=True,
                   route_order=("direct",), youtube_session_guard=True)


def test_late_warning_cannot_expire_replacement(guarded):
    yt = YouTube(guarded)
    with yt._open(yt._options(account=True)) as old:
        temp = yt.cookies.path.with_suffix(".new")
        temp.write_text(SYNTHETIC.replace("synthetic", "next"))
        temp.replace(yt.cookies.path)
        yt._refresh_cookies()
        old.report_warning("The provided YouTube account cookies are no longer valid")
        assert yt.cookies.jar is not old.cookiejar
    assert yt.session_ready() and yt._premium_ready


def test_removal_in_response_suspends_without_retries_and_survives_restart(guarded, monkeypatch, caplog):
    yt = YouTube(guarded)
    calls = []

    def remove_login(ydl, *args, **kwargs):
        calls.append(1)
        ie = YoutubeIE(ydl)
        ie._initialize_cookie_auth()
        msg = Message()
        msg["Set-Cookie"] = "LOGIN_INFO=; Domain=.youtube.com; Secure; Path=/; Max-Age=0"
        ydl.cookiejar.extract_cookies(SimpleNamespace(info=lambda: msg), Request("https://www.youtube.com/"))
        ie._request_webpage(URL, None)
        raise yt_dlp.utils.DownloadError("Sign in to confirm you’re not a bot")

    monkeypatch.setattr(InfoExtractor, "_request_webpage", lambda *a, **kw: True)
    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", remove_login)
    for _ in range(3):
        with pytest.raises(SessionUnavailableError):
            yt.fetch(URL)
    assert len(calls) == 1 and not yt.session_ready()
    assert "reason=response" in caplog.text and "synthetic" not in caplog.text
    assert "LOGIN_INFO=removed SID=ok" in caplog.text
    restarted = YouTube(guarded)
    assert not restarted.session_ready()
    with pytest.raises(SessionUnavailableError):
        restarted.fetch(URL)
    assert len(calls) == 1
    yt.cookies.path.write_text(SYNTHETIC)
    assert yt.session_ready() and yt._premium_ready
    assert len(calls) == 1


@pytest.mark.parametrize(("header", "detail"), [
    ("LOGIN_INFO=; Max-Age=0", "LOGIN_INFO=removed SID=ok"),
    ("LOGIN_INFO=; Expires=Thu, 01 Jan 1970 00:00:00 GMT", "LOGIN_INFO=removed SID=ok"),
    ("LOGIN_INFO=; Max-Age=600", "LOGIN_INFO=empty SID=ok"),
    ("SAPISID=; Max-Age=0", "LOGIN_INFO=ok SID=removed"),
])
def test_response_diagnostics_distinguish_deletion_and_empty_value(guarded, caplog, header, detail):
    yt = YouTube(guarded)
    msg = Message()
    msg["Set-Cookie"] = header + "; Domain=.youtube.com; Path=/; Secure"
    msg["Set-Cookie"] = "VISITOR=test-private; Domain=.youtube.com; Path=/"
    yt.cookies.jar.extract_cookies(SimpleNamespace(info=lambda: msg), Request(URL + "&secret=test-private"))
    assert not yt.session_ready()
    assert "reason=response" in caplog.text and detail in caplog.text
    assert not any(key in caplog.text for key in ("test-private", "synthetic", "Set-Cookie", URL))


def test_response_diagnostics_capture_expiry_before_cookiejar_cleanup(guarded, caplog, monkeypatch):
    clock = [1_900_000_000]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    Path(guarded.ytdlp_cookies_file).write_text(
        HEADER + login_cookie("LOGIN_INFO", expires=str(clock[0] + 1)) + login_cookie("SAPISID")
    )
    yt = YouTube(guarded)

    def info():
        clock[0] += 2
        return Message()  # 쿠키를 바꾸지 않는 응답

    yt.cookies.jar.extract_cookies(SimpleNamespace(info=info), Request(URL))
    assert not yt.session_ready()
    assert "reason=response" in caplog.text and "LOGIN_INFO=expired SID=ok" in caplog.text


def test_recovery_clears_response_diagnostics_before_a_later_warning(guarded, caplog):
    yt = YouTube(guarded)
    jar = yt.cookies.jar
    for value in ("; Max-Age=0", "synthetic-new; Max-Age=1200"):
        msg = Message()
        msg["Set-Cookie"] = f"LOGIN_INFO={value}; Domain=.youtube.com; Secure; Path=/"
        jar.extract_cookies(SimpleNamespace(info=lambda: msg), Request(URL))
    assert yt.session_ready()
    yt._lost_login(jar)
    assert "reason=warning" in caplog.text and "reason=response" not in caplog.text


def test_rotating_login_and_losing_only_one_sid_keeps_session(guarded):
    Path(guarded.ytdlp_cookies_file).write_text(SYNTHETIC + login_cookie("__Secure-3PAPISID"))
    yt = YouTube(guarded)
    msg = Message()
    msg["Set-Cookie"] = "LOGIN_INFO=synthetic-new; Domain=.youtube.com; Path=/; Secure"
    msg["Set-Cookie"] = "SAPISID=; Domain=.youtube.com; Path=/; Max-Age=0"
    yt.cookies.jar.extract_cookies(SimpleNamespace(info=lambda: msg), Request(URL))
    assert yt.session_ready() and yt.cookies.jar.response_loss is None


@pytest.mark.parametrize("reason", ["Sign in to confirm you’re not a bot", "HTTP Error 429: Too Many Requests"])
def test_challenge_does_not_mark_valid_cookie_as_expired(guarded, monkeypatch, reason):
    yt = YouTube(guarded)
    calls = []

    def reject(*a, **kw):
        calls.append(1)
        raise yt_dlp.utils.DownloadError(reason)

    monkeypatch.setattr(yt, "_run", reject)
    for _ in range(3):
        with pytest.raises(SessionUnavailableError):
            yt.fetch(URL)
    assert not yt.session_ready() and not yt.cookies_expired
    assert len(calls) == 1
    yt._cooldown_until = time.monotonic() - 1
    assert yt.session_ready()


def test_guard_only_sends_cookies_during_premium_extraction(guarded, monkeypatch):
    yt = YouTube(guarded)
    seen = []

    def record(ydl, *args, **kwargs):
        is_login = bool(ydl.params.get("cookiefile"))
        seen.append((is_login, ydl.cookiejar is yt.cookies.jar))
        if is_login:
            raise yt_dlp.utils.DownloadError("Requested format is not available")
        return {"id": "abc123def45", "format_id": "251", "acodec": "opus",
                "url": "https://example.invalid/track", "title": "audio"}

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", record)
    assert yt.extract_stream(URL).format_id == "251"
    yt.search_first("test")
    yt.extract_playlist(URL, 1)
    assert seen == [(True, True)] + [(False, False)] * 3
    assert yt.session_ready()


def test_parallel_play_and_prefetch_share_one_download(guarded, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    yt = YouTube(guarded)
    monkeypatch.setattr(yt_dlp, "YoutubeDL", PremiumYDL)
    monkeypatch.setattr(DownloadingYDL, "sessions", [])
    monkeypatch.setattr(DownloadingYDL, "raw", {"id": "abc123def45", "extractor_key": "Youtube",
                                              "duration": 30, "title": "Audio"})
    monkeypatch.setattr(PremiumYDL, "account_is_premium", True)
    monkeypatch.setattr(PremiumYDL, "no_premium_version", set())
    start = threading.Barrier(8)

    def worker(_):
        start.wait(timeout=5)
        return yt.fetch(URL)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(8)))
    assert all(info.format_id == "774" for info in results)
    assert sum(info.route == "cache" for info in results) == 7
    assert len(DownloadingYDL.sessions) == 1
    assert "format=774" in caplog.text and "synthetic" not in caplog.text
    yt.cookies_expired = True
    assert yt.fetch(URL).route == "cache"
    assert len(DownloadingYDL.sessions) == 1


def test_unreadable_cookie_file_recovers_only_when_replaced(guarded):
    yt = YouTube(guarded)
    yt.cookies.path.write_text(HEADER)
    with pytest.raises(SessionUnavailableError):
        yt.fetch(URL)
    assert not yt.session_ready()
    yt.cookies.path.write_text(SYNTHETIC)
    assert yt.session_ready()


def test_rate_limit_survives_cookie_replacement(guarded, monkeypatch):
    yt = YouTube(guarded)
    calls = []

    def limited(*a, **kw):
        calls.append(1)
        raise yt_dlp.utils.DownloadError("Too Many Requests")

    monkeypatch.setattr(yt, "_run", limited)
    with pytest.raises(SessionUnavailableError):
        yt.fetch(URL)
    replacement = yt.cookies.path.with_suffix(".new")
    replacement.write_text(SYNTHETIC)
    replacement.replace(yt.cookies.path)
    assert not yt.session_ready() and not yt.cookies_expired
    with pytest.raises(SessionUnavailableError):
        yt.fetch(URL)
    assert len(calls) == 1


def test_403_is_separate_from_login_loss(guarded, monkeypatch, caplog):
    yt = YouTube(guarded)
    calls = []

    def refuse(*a, **kw):
        authenticated = kw.get("account", False)
        calls.append(authenticated)
        if authenticated:
            raise yt_dlp.utils.DownloadError("HTTP Error 403: Forbidden")
        return {"id": "abc123def45", "format_id": "251", "acodec": "opus",
                "url": "https://example.invalid/audio", "title": "audio"}

    monkeypatch.setattr(yt, "_run", refuse)
    assert yt.extract_stream(URL).format_id == "251"
    assert calls == [True, False] and yt.session_ready()
    assert "http=403" in caplog.text and "synthetic" not in caplog.text


def test_listed_format_without_file_does_not_count_as_download(guarded, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    yt = YouTube(guarded)
    monkeypatch.setattr(yt, "_run", lambda *a, **kw: {
        "id": "abc123def45", "format_id": "774", "url": "https://example.invalid/no-file",
        "requested_downloads": [{"filepath": "/nonexistent/path/774.webm"}],
    })
    assert yt.extract_stream(URL).format_id == "774"
    assert "download=False" in caplog.text and yt._last_hq is None


@pytest.mark.parametrize(("row", "expected"), [
    ("", "missing"),
    (login_cookie("LOGIN_INFO", expires="10"), "expired"),
    (login_cookie("LOGIN_INFO", domain=".music.youtube.com"), "unusable"),
    (login_cookie("LOGIN_INFO").replace("synthetic-LOGIN_INFO", ""), "empty"),
    (login_cookie("LOGIN_INFO"), "ok"),
])
def test_session_check_is_read_only_and_agrees_with_guard(guarded, monkeypatch, capfd, row, expected):
    cfg = replace(guarded, route_order=("proxy",), ytdlp_proxy="http://user:private@example.invalid")
    monkeypatch.setattr(session_check.Config, "from_env", lambda **kw: cfg)
    path = Path(cfg.ytdlp_cookies_file)
    text = HEADER + login_cookie("__Secure-3PAPISID") + row
    path.write_text(text)
    stamp = path.stat().st_mtime_ns
    assert session_check.main() == (0 if expected == "ok" else 1)
    out, err = capfd.readouterr()
    assert "SESSION guard=on premium=on routes=proxy fallback=0" in out
    assert f"LOCAL LOGIN_INFO={expected} SID=ok" in out
    assert not err and "synthetic" not in out and "private" not in out
    assert path.read_text() == text and path.stat().st_mtime_ns == stamp
    assert YouTube(cfg).session_ready() is (expected == "ok")


def test_session_check_hides_broken_cookie_rows(guarded, monkeypatch, capfd):
    monkeypatch.setattr(session_check.Config, "from_env", lambda **kw: guarded)
    Path(guarded.ytdlp_cookies_file).write_text(HEADER + "bad\tprivate-value\n")
    assert session_check.main() == 2
    out, err = capfd.readouterr()
    assert "file_error" in out and "private-value" not in out + err


def respond(jar, restore, *, origin="https://music.youtube.com/"):
    message = Message()
    value = "synthetic-reissued; Max-Age=3600" if restore else "; Max-Age=0"
    message["Set-Cookie"] = f"LOGIN_INFO={value}; Domain=.youtube.com; Path=/; Secure"
    jar.extract_cookies(SimpleNamespace(info=lambda: message), Request(origin))


@pytest.mark.parametrize("recovery,origin,ok", [
    (0, "https://music.youtube.com/", False),
    (2100, "https://music.youtube.com/", True),
    (2100, "https://www.youtube.com/", True),
    (2100, "https://other.youtube.com/", False),
    (2100, "http://www.youtube.com/", False),
])
def test_only_recover_after_server_reissues_in_same_store(guarded, monkeypatch, caplog, recovery, origin, ok):
    caplog.set_level(logging.INFO)
    yt = YouTube(replace(guarded, youtube_recovery_seconds=recovery))
    monkeypatch.setattr(yt, "_run", lambda *a, **kw: pytest.fail("unexpected network call"))
    jar = yt.cookies.jar
    respond(jar, False)
    assert not yt.session_ready()
    assert not yt.session_ready()
    respond(jar, True, origin=origin)
    assert yt.session_ready() is ok
    assert "synthetic" not in caplog.text
    assert ("응답에서 인증 항목 복원" in caplog.text) is ok


def test_inflight_reissue_cannot_cancel_cooldown_or_loop(guarded):
    yt = YouTube(replace(guarded, youtube_recovery_seconds=2100))
    jar = yt.cookies.jar
    respond(jar, False)
    assert not yt.session_ready()
    yt._cooldown_until = time.monotonic() + 100
    respond(jar, True)
    assert not yt.session_ready()
    yt._cooldown_until = 0
    assert yt.session_ready()
    respond(jar, False)
    assert not yt.session_ready()
    respond(jar, True)
    assert not yt.session_ready()  # 새 다운로드 성공 전에는 다시 자동 활성화하지 않는다.


def test_warnings_stay_blocked_without_observed_response_loss(guarded):
    yt = YouTube(replace(guarded, youtube_recovery_seconds=2100))
    jar = yt.cookies.jar
    yt._lost_login(jar)
    respond(jar, True)
    assert not yt.session_ready()


def test_old_session_reissue_cannot_reactivate_new_one(guarded):
    yt = YouTube(replace(guarded, youtube_recovery_seconds=2100))
    old = yt.cookies.jar
    respond(old, False)
    assert not yt.session_ready()
    path = Path(guarded.ytdlp_cookies_file)
    tmp = path.with_suffix(".next")
    tmp.write_text(SYNTHETIC)
    tmp.replace(path)
    assert yt.session_ready()
    respond(yt.cookies.jar, False)
    assert not yt.session_ready()
    respond(old, True)
    assert not yt.session_ready()
