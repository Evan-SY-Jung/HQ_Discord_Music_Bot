"""여러 yt-dlp 실행이 쿠키 파일을 같이 쓸 때 오래된 쿠키가 최신 쿠키를 덮어쓰지 않는지."""

import http.cookiejar
import os
import stat
import time
from email.message import Message
from types import SimpleNamespace
from urllib.request import Request

import pytest
import yt_dlp
from yt_dlp.extractor.youtube import YoutubeIE

from hqbot.sources import youtube as youtube_module
from hqbot.sources.cookies import CookieStore
from hqbot.sources.youtube import YouTube

HEADER = "# Netscape HTTP Cookie File\n"


def cookie_line(value: str) -> str:
    return f".youtube.com\tTRUE\t/\tTRUE\t2000000000\t__Secure-1PSIDTS\t{value}\n"


def make_cookie(value: str) -> http.cookiejar.Cookie:
    return http.cookiejar.Cookie(
        0, "__Secure-1PSIDTS", value, None, False, ".youtube.com", True, True, "/", True, True,
        2000000000, False, None, None, {},
    )


def value_in(path) -> str:
    jar = http.cookiejar.MozillaCookieJar(str(path))
    jar.load(ignore_discard=True, ignore_expires=True)
    return next(c.value for c in jar if c.name == "__Secure-1PSIDTS")


def write_cookies(path, value: str) -> None:
    path.write_text(HEADER + cookie_line(value))


def login_cookie(name: str, *, domain=".youtube.com", expires="0") -> str:
    return f"{domain}\tTRUE\t/\tTRUE\t{expires}\t{name}\tsynthetic-{name}\n"


def session(path, store=None):
    """실제 yt-dlp 실행 하나. 시작할 때 쿠키를 읽는다(네트워크는 쓰지 않는다)."""
    ydl = yt_dlp.YoutubeDL({"cookiefile": str(path), "quiet": True})
    if store is not None:
        store.attach(ydl)
    _ = ydl.cookiejar  # 첫 요청 때처럼 쿠키를 읽게 한다
    return ydl


def test_without_sharing_an_older_run_overwrites_the_rotated_cookie(tmp_path):
    """고치기 전의 문제를 그대로 재현한다: 먼저 시작한 실행이 나중에 끝나며 새 쿠키를 덮어쓴다."""
    path = tmp_path / "cookies.txt"
    write_cookies(path, "first")
    older, newer = session(path), session(path)

    newer.cookiejar.set_cookie(make_cookie("rotated"))  # 유튜브가 새 값을 보냈다
    newer.close()
    assert value_in(path) == "rotated"
    older.close()
    assert value_in(path) == "first"  # 오래된 값으로 되돌아갔다


def test_shared_store_keeps_the_newest_cookie(tmp_path):
    path = tmp_path / "cookies.txt"
    write_cookies(path, "first")
    store = CookieStore(path)
    older, newer = session(path, store), session(path, store)
    assert older.cookiejar is newer.cookiejar is store.jar

    newer.cookiejar.set_cookie(make_cookie("rotated"))
    newer.close()
    older.close()
    assert value_in(path) == "rotated"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600  # 로그인 정보라 소유자만 읽게
    assert not (tmp_path / "cookies.txt.tmp").exists()


def test_replaced_file_is_read_again_instead_of_overwritten(tmp_path):
    path = tmp_path / "cookies.txt"
    write_cookies(path, "old-account")
    store = CookieStore(path)
    running = session(path, store)

    time.sleep(0.01)
    write_cookies(path, "fresh-export-from-incognito")  # 사용자가 새 쿠키로 교체했다
    running.close()  # 진행 중이던 실행이 끝나도 새 파일을 덮지 않는다
    assert value_in(path) == "fresh-export-from-incognito"
    assert {c.value for c in store.jar} == {"fresh-export-from-incognito"}
    assert store.refresh()  # 저장 중에 바뀌어도 상위 코드에서 만료 표시를 해제해야 한다
    assert not store.refresh()


def test_late_response_cannot_clear_login_or_rewrite_replaced_file(tmp_path):
    path = tmp_path / "cookies.txt"
    login = login_cookie("LOGIN_INFO") + login_cookie("SAPISID")
    path.write_text(HEADER + login + cookie_line("old"))
    store = CookieStore(path)
    with yt_dlp.YoutubeDL({"cookiefile": str(path), "quiet": True}) as old:
        assert store.attach(old) is old.cookiejar is store.jar
        replacement = tmp_path / "new.txt"
        replacement.write_text(HEADER + login + cookie_line("new"))
        replacement.replace(path)
        assert store.refresh()
        assert store.jar is not old.cookiejar
        new_inode = path.stat().st_ino
        # 교체 전 요청에 대한 삭제 응답을 쿠키 저장소에 전달한다.
        headers = Message()
        headers["Set-Cookie"] = "LOGIN_INFO=; Domain=.youtube.com; Path=/; Secure; Max-Age=0"
        old.cookiejar.extract_cookies(
            SimpleNamespace(info=lambda: headers), Request("https://www.youtube.com/")
        )
        assert not YoutubeIE(old).is_authenticated
        assert store.has_login()
    assert path.stat().st_ino == new_inode
    assert value_in(path) == "new"
    assert CookieStore(path).has_login()


@pytest.mark.parametrize("sid", ["SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"])
def test_login_matches_yt_dlp_for_usable_session_cookies(tmp_path, sid):
    path = tmp_path / "cookies.txt"
    path.write_text(HEADER + "#HttpOnly_" + login_cookie("LOGIN_INFO") + login_cookie(sid))
    store = CookieStore(path)
    with session(path, store) as running:
        assert store.has_login() is YoutubeIE(running).is_authenticated is True
    assert CookieStore(path).has_login()


@pytest.mark.parametrize("rows", [
    login_cookie("LOGIN_INFO"),
    login_cookie("SAPISID"),
    login_cookie("LOGIN_INFO", expires="10") + login_cookie("SAPISID"),
    login_cookie("LOGIN_INFO") + login_cookie("SAPISID", domain=".music.youtube.com"),
])
def test_missing_or_inapplicable_login_cookies(tmp_path, rows):
    path = tmp_path / "cookies.txt"
    path.write_text(HEADER + rows)
    store = CookieStore(path)
    with session(path, store) as running:
        assert store.has_login() is YoutubeIE(running).is_authenticated is False


@pytest.mark.parametrize("partial", [
    HEADER,
    HEADER + login_cookie("SAPISID"),
    HEADER + "malformed\tprivate-value\n",
    HEADER + cookie_line("private-value").replace("2000000000", "bad"),
    HEADER + "#HttpOnly_" + cookie_line("private-value").replace(".youtube.com", "youtube.com"),
])
def test_incomplete_replacement_is_rejected_without_printing_values(tmp_path, capfd, caplog, partial):
    path = tmp_path / "cookies.txt"
    path.write_text(HEADER + login_cookie("LOGIN_INFO") + login_cookie("SAPISID"))
    store = CookieStore(path)
    old = store.jar
    path.write_text(partial)
    with pytest.raises(OSError) as error:
        store.refresh()
    store.save()
    assert store.jar is old and store.has_login()
    assert path.read_text() == partial
    out, err = capfd.readouterr()
    assert "private-value" not in out + err + caplog.text + str(error.value)


def test_missing_replacement_does_not_recreate_or_clear_cookies(tmp_path):
    path = tmp_path / "cookies.txt"
    write_cookies(path, "old")
    store = CookieStore(path)
    path.unlink()
    with pytest.raises(OSError):
        store.refresh()
    store.save()
    assert not path.exists()
    assert {cookie.value for cookie in store.jar} == {"old"}
    write_cookies(path, "new")
    assert store.refresh()
    assert {cookie.value for cookie in store.jar} == {"new"}


def test_external_replacement_immediately_after_save_is_observed(tmp_path, monkeypatch):
    path = tmp_path / "cookies.txt"
    write_cookies(path, "old")
    store = CookieStore(path)
    new = tmp_path / "new.txt"
    write_cookies(new, "new")
    replace = os.replace

    def replace_twice(source, dest):
        replace(source, dest)
        replace(new, dest)

    monkeypatch.setattr(os, "replace", replace_twice)
    store.save()
    assert store.refresh()
    assert {cookie.value for cookie in store.jar} == {"new"}


def test_saving_preserves_session_cookies_for_the_next_request(tmp_path):
    path = tmp_path / "cookies.txt"
    path.write_text(HEADER + ".example.invalid\tTRUE\t/\tTRUE\t0\tsession\ttest\n")
    store = CookieStore(path)
    for _ in range(2):
        store.save()
        cookies = store.jar.get_cookies_for_url("https://example.invalid/")
        assert [(c.name, c.expires) for c in cookies] == [("session", None)]
    assert next(iter(CookieStore(path).jar)).expires is None
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(tmp_path.glob("*.tmp"))


def test_diagnostic_session_does_not_overwrite_bot_cookies(tmp_path, config):
    path = tmp_path / "cookies.txt"
    write_cookies(path, "original")
    object.__setattr__(config, "ytdlp_cookies_file", str(path))
    diagnostic = YouTube(config, persist_cookies=False)
    diagnostic.cookies.jar.set_cookie(make_cookie("diagnostic"))
    diagnostic.cookies.save()
    assert value_in(path) == "original"


def test_partial_replacement_does_not_clear_memory_or_get_overwritten(tmp_path):
    path = tmp_path / "cookies.txt"
    write_cookies(path, "old")
    store = CookieStore(path)
    path.write_bytes(b"")
    store.save()
    assert path.read_bytes() == b""
    assert {cookie.value for cookie in store.jar} == {"old"}
    write_cookies(path, "replacement")
    assert store.refresh()
    assert {cookie.value for cookie in store.jar} == {"replacement"}


def test_youtube_picks_up_new_cookies_without_a_restart(tmp_path, config):
    path = tmp_path / "cookies.txt"
    write_cookies(path, "expired")
    object.__setattr__(config, "ytdlp_cookies_file", str(path))
    youtube = YouTube(config)
    youtube.cookies_expired = True
    youtube._premium_paused_until = time.time() + 3600

    youtube._refresh_cookies()
    assert youtube.cookies_expired  # 파일이 그대로면 아무것도 바꾸지 않는다

    time.sleep(0.01)
    write_cookies(path, "new")
    youtube._refresh_cookies()
    assert not youtube.cookies_expired and youtube._premium_paused_until == 0.0
    assert {c.value for c in youtube.cookies.jar} == {"new"}


def test_every_youtube_run_uses_the_shared_store(tmp_path, config, monkeypatch):
    path = tmp_path / "cookies.txt"
    write_cookies(path, "first")
    object.__setattr__(config, "ytdlp_cookies_file", str(path))
    youtube = YouTube(config)
    seen = []

    class RecordingYDL(yt_dlp.YoutubeDL):
        def extract_info(self, *args, **kwargs):
            seen.append(self.cookiejar)
            self.cookiejar.set_cookie(make_cookie(f"rotated-{len(seen)}"))
            return {"id": "x", "title": "t", "url": "https://example.invalid/a", "acodec": "opus", "ext": "webm"}

    monkeypatch.setattr(youtube_module.yt_dlp, "YoutubeDL", RecordingYDL)
    route = youtube.routes.ordered()[0]
    youtube._run(route, "https://www.youtube.com/watch?v=x", download=False)
    youtube._run(route, "https://www.youtube.com/watch?v=x", download=False)
    assert seen[0] is seen[1] is youtube.cookies.jar
    assert value_in(path) == "rotated-2"


def test_no_cookies_configured_means_no_store(config):
    assert YouTube(config).cookies is None


def test_read_only_file_does_not_break_playback(tmp_path, monkeypatch, caplog):
    path = tmp_path / "cookies.txt"
    write_cookies(path, "first")
    store = CookieStore(path)

    def refuse(*args):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(os, "replace", refuse)
    store.save()
    store.save()
    assert value_in(path) == "first"
    assert not (tmp_path / "cookies.txt.tmp").exists()
    assert sum("저장하지 못했습니다" in r.message for r in caplog.records) == 1  # 경고는 한 번만


def test_missing_file_starts_empty(tmp_path):
    store = CookieStore(tmp_path / "none.txt")
    assert list(store.jar) == []


def test_saving_while_other_runs_update_cookies(tmp_path):
    import threading

    path = tmp_path / "cookies.txt"
    write_cookies(path, "0")
    store = CookieStore(path)
    errors = []

    def rotate(worker):
        try:
            for i in range(200):
                store.jar.set_cookie(make_cookie(f"{worker}-{i}"))
                extra = make_cookie("x")
                extra.name = f"EXTRA_{worker}_{i % 7}"
                store.jar.set_cookie(extra)
                store.save()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=rotate, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert value_in(path).endswith("-199")  # 파일은 깨지지 않고 마지막 값 중 하나로 남는다
