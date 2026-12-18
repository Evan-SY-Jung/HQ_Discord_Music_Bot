"""내려받아 재생하는 흐름과 음원 보관함."""

import os
import time
from dataclasses import replace
from pathlib import Path

import pytest
import yt_dlp

import hqbot.cache as cache_module
import hqbot.sources.youtube as youtube_module
from hqbot.cache import AudioCache
from hqbot.models import StreamInfo
from hqbot.sources import SourceError
from hqbot.sources.youtube import YouTube, video_id_from_url

URL = "https://www.youtube.com/watch?v=abc123def45"


class DownloadingYDL:
    """추출 후 같은 세션에서 파일을 내려받는 yt-dlp 를 흉내 낸다."""

    sessions: list = []
    raw: dict = {}
    download_error: str | None = None

    def __init__(self, opts):
        self.opts = opts
        self.calls: list[str] = []
        DownloadingYDL.sessions.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, target, download=False, process=True):
        self.calls.append(f"extract(process={process})")
        return dict(DownloadingYDL.raw)

    def process_ie_result(self, raw, download=True):
        self.calls.append(f"process(download={download})")
        info = dict(raw, url="https://rr1.googlevideo.example/audio", acodec="opus", abr=141.0, asr=48000, format_id="251")
        if download:
            if DownloadingYDL.download_error:
                raise yt_dlp.utils.DownloadError(DownloadingYDL.download_error)
            path = self.opts["outtmpl"]["default"] % {"id": raw["id"], "format_id": "251", "ext": "webm"}
            Path(path).write_bytes(b"x" * 4096)
            info["requested_downloads"] = [{"filepath": path}]
        return info


@pytest.fixture
def youtube(config, monkeypatch):
    monkeypatch.setattr(youtube_module.yt_dlp, "YoutubeDL", DownloadingYDL)
    DownloadingYDL.sessions = []
    DownloadingYDL.download_error = None
    DownloadingYDL.raw = {"id": "abc123def45", "extractor_key": "Youtube", "title": "Song", "duration": 200}
    return YouTube(config)


def test_video_id_from_url():
    assert video_id_from_url(URL) == "abc123def45"
    assert video_id_from_url("https://youtu.be/abc123def45?si=x") == "abc123def45"
    assert video_id_from_url("https://music.youtube.com/watch?list=RD1&v=abc123def45") == "abc123def45"
    assert video_id_from_url("https://www.youtube.com/playlist?list=PLabc") is None
    assert video_id_from_url(None) is None


def test_song_is_downloaded_in_the_same_session_and_played_from_the_file(youtube, config):
    info = youtube.fetch(URL)
    assert info.local and info.route == "direct" and info.size == 4096
    assert Path(info.url).parent == config.cache_dir and Path(info.url).name == "abc123def45.251.webm"
    assert (info.acodec, info.abr, info.video_id) == ("opus", 141.0, "abc123def45")
    # 주소를 따로 뽑아 ffmpeg 에 넘기지 않고, 한 세션에서 추출과 내려받기를 한다.
    assert DownloadingYDL.sessions[0].calls == ["extract(process=False)", "process(download=True)"]
    assert DownloadingYDL.sessions[0].opts["skip_download"] is False


def test_replay_uses_the_stored_file_without_contacting_youtube(youtube):
    first = youtube.fetch(URL)
    DownloadingYDL.sessions = []
    again = youtube.fetch(URL)
    assert DownloadingYDL.sessions == []
    assert again.route == "cache" and again.url == first.url
    assert (again.acodec, again.abr, again.title, again.duration) == ("opus", 141.0, "Song", 200)


def test_live_and_very_long_videos_are_streamed_instead(youtube, config):
    DownloadingYDL.raw["is_live"] = True
    info = youtube.fetch(URL)
    assert not info.local and info.url.startswith("https://")
    assert DownloadingYDL.sessions[-1].calls[-1] == "process(download=False)"

    DownloadingYDL.raw = {"id": "abc123def45", "extractor_key": "Youtube", "title": "Mix",
                          "duration": config.max_download_minutes * 60 + 1}
    assert not youtube.fetch(URL).local
    assert list(config.cache_dir.glob("*.webm")) == []


def test_download_refused_by_youtube_is_reported_as_a_block(youtube):
    DownloadingYDL.download_error = "ERROR: unable to download video data: HTTP Error 403: Forbidden"
    with pytest.raises(SourceError, match="음원을 가져오지 못했습니다|차단"):
        youtube.fetch(URL)
    assert youtube.routes.is_cooling("direct")


def make_info(directory: Path, video_id: str, size: int, **extra) -> StreamInfo:
    path = directory / f"{video_id}.251.webm"
    path.write_bytes(b"x" * size)
    return StreamInfo(url=str(path), acodec="opus", abr=141.0, asr=48000, extractor="Youtube",
                      video_id=video_id, local=True, size=size, title=video_id, **extra)


def age(directory: Path, video_id: str, seconds: float) -> None:
    stamp = time.time() - seconds
    for path in directory.glob(f"{video_id}.*"):
        os.utime(path, (stamp, stamp))


def test_cache_evicts_least_recently_used_but_never_files_in_use(tmp_path):
    cache = AudioCache(tmp_path, max_bytes=2500)
    for video_id in ("old", "mid", "new"):
        cache.store(make_info(tmp_path, video_id, 1000))
    age(tmp_path, "old", 3 * 3600)
    age(tmp_path, "mid", 2 * 3600)

    assert cache.evict() == 1
    assert cache.lookup("old") is None
    assert cache.lookup("mid") is not None and cache.lookup("new") is not None
    assert not (tmp_path / "old.json").exists()

    # 방금 쓴 파일은 한도를 넘어도 지우지 않는다(재생 중일 수 있음).
    tight = AudioCache(tmp_path, max_bytes=0)
    assert tight.evict() == 0
    assert cache.lookup("new") is not None


def test_lookup_marks_a_file_as_recently_used(tmp_path):
    cache = AudioCache(tmp_path, max_bytes=1500)
    cache.store(make_info(tmp_path, "a", 1000))
    cache.store(make_info(tmp_path, "b", 1000))
    age(tmp_path, "a", 3 * 3600)
    age(tmp_path, "b", 2 * 3600)
    assert cache.lookup("a") is not None     # a 를 다시 들었다
    age(tmp_path, "b", 2 * 3600)
    cache.evict()
    assert cache.lookup("b") is None and (tmp_path / "a.251.webm").exists()


def test_low_quality_fallback_files_are_only_reused_briefly(tmp_path, monkeypatch):
    cache = AudioCache(tmp_path, max_bytes=10_000)
    cache.store(make_info(tmp_path, "low", 1000, degraded=True))
    assert cache.lookup("low").degraded is True
    monkeypatch.setattr(cache_module, "DEGRADED_TTL_SECONDS", -1)
    assert cache.lookup("low") is None       # 차단이 풀리면 원본으로 다시 받도록
    assert not (tmp_path / "low.251.webm").exists()


def test_missing_or_broken_entries_are_forgotten(tmp_path):
    cache = AudioCache(tmp_path, max_bytes=10_000)
    info = make_info(tmp_path, "gone", 1000)
    cache.store(info)
    Path(info.url).unlink()
    assert cache.lookup("gone") is None and not (tmp_path / "gone.json").exists()

    (tmp_path / "bad.json").write_text("{not json")
    assert cache.lookup("bad") is None
    assert cache.lookup(None) is None

    kept = make_info(tmp_path, "kept", 1000)
    cache.store(kept)
    cache.discard("kept")
    assert cache.lookup("kept") is None and not Path(kept.url).exists()


def test_files_outside_the_cache_folder_are_never_indexed(tmp_path):
    cache = AudioCache(tmp_path / "cache", max_bytes=10_000)
    outside = make_info(tmp_path, "x", 10)
    cache.store(outside)
    cache.store(replace(outside, local=False))
    assert cache.lookup("x") is None


class PremiumYDL(DownloadingYDL):
    """유튜브 뮤직 클라이언트로 요청하면 프리미엄 계정에만 256kbps Opus(774)를 주는 상황."""

    account_is_premium = True
    no_premium_version: set[str] = set()  # 유튜브 뮤직에 프리미엄 음원이 없는 영상(일반 업로드 등)

    def process_ie_result(self, raw, download=True):
        args = (self.opts.get("extractor_args") or {}).get("youtube") or {}
        if self.opts.get("format") in (youtube_module.PREMIUM_FORMAT, youtube_module.PLAYBACK_FORMAT):
            self.calls.append("premium-request")
            assert args.get("player_client") == ["web_music"]
            if not PremiumYDL.account_is_premium or raw["id"] in PremiumYDL.no_premium_version:
                if self.opts["format"] == youtube_module.PLAYBACK_FORMAT:
                    return super().process_ie_result(raw, download)
                # 실제 yt-dlp 도 처리 단계에서는 DownloadError 로 감싸지 않고 그대로 던진다.
                raise yt_dlp.utils.ExtractorError(
                    f"[youtube] {raw['id']}: Requested format is not available. "
                    "Use --list-formats for a list of available formats",
                    expected=True,
                )
            info = dict(raw, url="https://rr1.googlevideo.example/hq", acodec="opus", abr=251.0, asr=48000, format_id="774")
            if download:
                path = self.opts["outtmpl"]["default"] % {"id": raw["id"], "format_id": "774", "ext": "webm"}
                Path(path).write_bytes(b"h" * 8192)
                info["requested_downloads"] = [{"filepath": path}]
            return info
        return super().process_ie_result(raw, download)


@pytest.fixture
def premium_youtube(config, monkeypatch, tmp_path):
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    object.__setattr__(config, "ytdlp_cookies_file", str(cookies))
    object.__setattr__(config, "ytmusic_premium", True)
    monkeypatch.setattr(youtube_module.yt_dlp, "YoutubeDL", PremiumYDL)
    DownloadingYDL.sessions = []
    DownloadingYDL.download_error = None
    DownloadingYDL.raw = {"id": "abc123def45", "extractor_key": "Youtube", "title": "Song", "duration": 200}
    PremiumYDL.account_is_premium = True
    PremiumYDL.no_premium_version = set()
    return YouTube(config)


def test_premium_account_gets_the_256k_stream_from_youtube_music(premium_youtube):
    info = premium_youtube.fetch(URL)
    assert (info.format_id, info.acodec, info.abr) == ("774", "opus", 251.0)
    assert Path(info.url).name == "abc123def45.774.webm" and info.premium_tried
    assert len(DownloadingYDL.sessions) == 1  # 일반 음원은 따로 요청하지 않는다


def test_free_account_falls_back_to_the_normal_stream_and_stops_wasting_requests(premium_youtube):
    PremiumYDL.account_is_premium = False
    info = premium_youtube.fetch(URL)
    assert info.format_id == "251" and not info.degraded and info.premium_tried

    assert premium_requests() == 1
    for n in range(youtube_module.PREMIUM_MISSES_BEFORE_PAUSE):
        premium_youtube.fetch(f"https://www.youtube.com/watch?v=other{n:06d}")
    # 연달아 실패하면 한동안 프리미엄 요청을 하지 않는다.
    before = premium_requests()
    assert before == youtube_module.PREMIUM_MISSES_BEFORE_PAUSE
    premium_youtube.fetch("https://www.youtube.com/watch?v=another0001")
    assert premium_requests() == before


def premium_requests() -> int:
    return sum(call == "premium-request" for session in DownloadingYDL.sessions for call in session.calls)


def test_videos_without_a_premium_version_play_the_normal_stream(premium_youtube, monkeypatch):
    """팬 영상·커버처럼 유튜브 뮤직에 프리미엄 음원이 없는 영상도 일반 음원으로 재생된다."""
    ids = [f"upload{n:05d}" for n in range(youtube_module.PREMIUM_MISSES_BEFORE_PAUSE + 2)]
    PremiumYDL.no_premium_version = set(ids)

    first = premium_youtube.fetch(URL)  # 이 계정이 프리미엄인 것을 확인
    assert first.format_id == "774"
    for video_id in ids:
        monkeypatch.setitem(DownloadingYDL.raw, "id", video_id)
        info = premium_youtube.fetch(f"https://www.youtube.com/watch?v={video_id}")
        assert info.format_id == "251" and not info.degraded and info.premium_tried

    # 프리미엄이 동작하는 계정이면, 프리미엄 음원이 없는 영상이 이어져도 프리미엄 시도를 멈추지 않는다.
    assert premium_requests() == 1 + len(ids)
    monkeypatch.setitem(DownloadingYDL.raw, "id", "musicsong01")
    assert premium_youtube.fetch("https://www.youtube.com/watch?v=musicsong01").format_id == "774"


def test_songs_stored_before_premium_was_enabled_are_fetched_again(youtube, config, tmp_path, monkeypatch):
    first = youtube.fetch(URL)               # 프리미엄을 켜기 전: 일반 음원이 보관됨
    assert first.format_id == "251"

    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    object.__setattr__(config, "ytdlp_cookies_file", str(cookies))
    object.__setattr__(config, "ytmusic_premium", True)
    monkeypatch.setattr(youtube_module.yt_dlp, "YoutubeDL", PremiumYDL)
    PremiumYDL.account_is_premium = True
    upgraded = YouTube(config).fetch(URL)
    assert upgraded.format_id == "774" and upgraded.route != "cache"
    assert YouTube(config).fetch(URL).route == "cache"   # 이후에는 보관된 프리미엄 파일을 쓴다


def test_renewed_cookies_recheck_a_track_cached_during_premium_pause(premium_youtube):
    yt = premium_youtube
    yt._premium_paused_until = time.monotonic() + 3600
    normal = yt.fetch(URL)
    assert normal.format_id == "251" and not normal.premium_tried
    assert yt.fetch(URL).route == "cache" and premium_requests() == 0
    yt.cookies.path.write_text("# Netscape HTTP Cookie File\n# new session\n")
    assert yt.fetch(URL).format_id == "774" and premium_requests() == 1


@pytest.mark.parametrize("partial", [b"", b"{}", b"\xff"])
def test_cached_track_plays_while_cookie_file_is_unreadable(premium_youtube, partial):
    yt = premium_youtube
    original = yt.fetch(URL)
    yt.cookies.path.write_bytes(partial)
    cached = yt.fetch(URL)
    assert cached.route == "cache" and cached.url == original.url and cached.format_id == "774"
    with pytest.raises(SourceError, match="쿠키 파일"):
        yt.fetch("https://www.youtube.com/watch?v=another0001")
    assert len(DownloadingYDL.sessions) == 1
    yt.cookies.path.write_text("# Netscape HTTP Cookie File\n# restored\n")
    assert yt.fetch(URL).route == "cache" and len(DownloadingYDL.sessions) == 1


def test_premium_timeout_does_not_pin_the_normal_track(premium_youtube, monkeypatch):
    yt = premium_youtube
    run = yt._run
    attempts = 0

    def flaky(*args, **kwargs):
        nonlocal attempts
        if kwargs.get("format") == youtube_module.PREMIUM_FORMAT:
            attempts += 1
            if attempts <= 2:
                raise yt_dlp.utils.DownloadError("Connection timed out")
        return run(*args, **kwargs)

    monkeypatch.setattr(yt, "_run", flaky)
    normal = yt.fetch(URL)
    assert normal.format_id == "251" and not normal.premium_tried
    assert yt.fetch(URL).route == "cache"
    assert len(DownloadingYDL.sessions) == 1 and yt._premium_misses == 0
    assert yt.fetch(URL).format_id == "774"
    assert yt.fetch(URL).route == "cache" and attempts == 3


def test_negative_format_check_is_reused_until_session_changes(premium_youtube):
    yt = premium_youtube
    PremiumYDL.no_premium_version.add("abc123def45")
    assert yt.fetch(URL).format_id == "251"
    assert yt.fetch(URL).route == "cache" and premium_requests() == 1
    PremiumYDL.no_premium_version.clear()
    yt.cookies.path.write_text("# Netscape HTTP Cookie File\n# different session\n")
    assert yt.fetch(URL).format_id == "774" and premium_requests() == 2


def test_invalid_session_and_login_challenge_stop_route_retries(premium_youtube, monkeypatch):
    yt = premium_youtube
    calls = []

    def rejected(*args, **kwargs):
        calls.append(args)
        yt.cookies_expired = True
        raise yt_dlp.utils.DownloadError("Sign in to confirm you're not a bot")

    monkeypatch.setattr(yt, "_run", rejected)
    with pytest.raises(SourceError, match="로그인 세션"):
        yt.fetch(URL)
    assert len(calls) == 1
    assert not yt.routes.is_cooling("direct")


def test_premium_setting_without_cookies_does_nothing(youtube, config):
    object.__setattr__(config, "ytmusic_premium", True)
    assert YouTube(config).premium_enabled is False
