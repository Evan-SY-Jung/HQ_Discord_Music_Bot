import pytest
import yt_dlp

import hqbot.sources.youtube as youtube_module
from hqbot.sources import SourceError
from hqbot.sources.routes import Route, RouteBook, build_routes, classify_error, mask_proxy
from hqbot.sources.youtube import YouTube

BOT_CHECK = "ERROR: [youtube] abc: Sign in to confirm you’re not a bot. Use --cookies"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_error_classification():
    assert classify_error(BOT_CHECK) == "route"
    assert classify_error("ERROR: unable to download video data: HTTP Error 403: Forbidden") == "route"
    assert classify_error("ERROR: Unable to connect to proxy") == "route"
    assert classify_error("ERROR: [youtube] x: Private video. Sign in if you've been granted access") == "video"
    assert classify_error("ERROR: [youtube] x: Video unavailable. This video is not available in your country") == "video"
    assert classify_error("ERROR: something new") == "unknown"
    # 이유 없는 '사용할 수 없음'은 경로 탓일 수 있으므로 다른 경로도 시도한다.
    assert classify_error("ERROR: [youtube] x: Video unavailable") == "unknown"
    # 요청 제한 문구는 '사용할 수 없음'처럼 보여도 경로 문제다.
    assert classify_error("Video unavailable. This content isn't available, try again later.") == "route"


def test_routes_are_built_in_order_and_unset_ones_skipped():
    book = build_routes(["proxy", "warp", "direct"], None, "http://warp:1080", 1800)
    assert book.names == ["warp", "direct"]
    book = build_routes(["direct", "proxy"], "http://u:p@h:1", None, 1800)
    assert book.names == ["direct", "proxy"]
    assert build_routes(["warp"], None, None, 1800).names == ["direct"]  # 쓸 경로가 없으면 직접 연결


def test_blocked_route_is_tried_last_and_recovers_after_cooldown():
    clock = Clock()
    book = RouteBook([Route("warp", "http://warp:1080"), Route("direct", None)], cooldown=600, clock=clock)
    assert [r.name for r in book.ordered()] == ["warp", "direct"]
    book.mark_blocked("warp", "bot check")
    assert [r.name for r in book.ordered()] == ["direct", "warp"]
    assert book.is_cooling("warp")
    clock.now += 601
    assert [r.name for r in book.ordered()] == ["warp", "direct"]
    book.mark_blocked("warp")
    book.mark_ok("warp")
    assert not book.is_cooling("warp")


def test_unreachable_proxy_is_retried_soon_but_a_bot_check_rests_longer():
    clock = Clock()
    book = RouteBook([Route("warp", "http://warp:1080"), Route("direct", None)], cooldown=1800, clock=clock)
    book.mark_blocked("warp", "ERROR: Unable to connect to proxy ... Connection refused")
    clock.now += 61
    assert not book.is_cooling("warp")      # WARP 가 뜨는 중이었을 뿐이므로 1분 뒤 다시 쓴다
    book.mark_blocked("warp", BOT_CHECK)
    clock.now += 61
    assert book.is_cooling("warp")          # 유튜브가 막은 경우는 설정한 시간만큼 쉰다


def test_avoid_skips_a_route_but_never_leaves_nothing():
    book = RouteBook([Route("warp", "http://warp:1080"), Route("direct", None)])
    assert [r.name for r in book.ordered(avoid={"warp"})] == ["direct"]
    assert [r.name for r in book.ordered(avoid={"warp", "direct"})] == ["warp", "direct"]


def test_proxy_password_is_masked_in_logs():
    assert mask_proxy("http://user:secret@1.2.3.4:8080") == "http://***@1.2.3.4:8080"
    assert mask_proxy("http://warp:1080") == "http://warp:1080"
    book = RouteBook([Route("proxy", "http://user:secret@1.2.3.4:8080"), Route("direct", None)])
    assert "secret" not in book.describe()


class FakeYDL:
    """경로(프록시)별로 정해 둔 결과를 돌려주는 가짜 yt-dlp."""

    outcomes: dict = {}
    used: list = []

    def __init__(self, opts):
        self.proxy = opts.get("proxy")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, target, download=False, process=True):
        FakeYDL.used.append(self.proxy)
        outcome = FakeYDL.outcomes[self.proxy]
        if isinstance(outcome, str):
            raise yt_dlp.utils.DownloadError(outcome)
        return outcome


VIDEO = {
    "id": "abc123def45", "extractor_key": "Youtube", "title": "Song", "url": "https://googlevideo/x",
    "acodec": "opus", "abr": 141.0, "asr": 48000, "format_id": "251",
}


@pytest.fixture
def youtube(config, monkeypatch):
    object.__setattr__(config, "warp_proxy", "http://warp:1080")
    monkeypatch.setattr(youtube_module.yt_dlp, "YoutubeDL", FakeYDL)
    FakeYDL.used = []
    return YouTube(config)


def test_extraction_falls_back_to_the_next_route_when_blocked(youtube):
    FakeYDL.outcomes = {"http://warp:1080": BOT_CHECK, None: VIDEO}
    info = youtube.extract_stream("https://www.youtube.com/watch?v=abc123def45")
    assert FakeYDL.used == ["http://warp:1080", None]
    assert (info.route, info.proxy) == ("direct", None)
    assert youtube.routes.is_cooling("warp")

    # 막힌 경로는 쉬는 동안 뒤로 밀려서, 다음 곡은 바로 되는 경로부터 시도한다.
    FakeYDL.used = []
    youtube.extract_stream("https://www.youtube.com/watch?v=abc123def45")
    assert FakeYDL.used == [None]


def test_stream_carries_the_proxy_it_was_extracted_through(youtube):
    FakeYDL.outcomes = {"http://warp:1080": VIDEO, None: VIDEO}
    info = youtube.extract_stream("https://www.youtube.com/watch?v=abc123def45")
    assert (info.route, info.proxy) == ("warp", "http://warp:1080")
    info = youtube.extract_stream("https://www.youtube.com/watch?v=abc123def45", avoid={"warp"})
    assert (info.route, info.proxy) == ("direct", None)


def test_video_problems_do_not_burn_through_routes(youtube):
    FakeYDL.outcomes = {"http://warp:1080": "ERROR: [youtube] x: Private video", None: VIDEO}
    with pytest.raises(SourceError, match="비공개"):
        youtube.extract_stream("https://www.youtube.com/watch?v=abc123def45")
    assert FakeYDL.used == ["http://warp:1080"]
    assert not youtube.routes.is_cooling("warp")


def test_all_routes_blocked_reports_what_was_tried(youtube):
    FakeYDL.outcomes = {"http://warp:1080": BOT_CHECK, None: BOT_CHECK}
    with pytest.raises(SourceError) as excinfo:
        youtube.extract_stream("https://www.youtube.com/watch?v=abc123def45")
    assert "차단" in str(excinfo.value) and "Cloudflare WARP" in str(excinfo.value)
    assert FakeYDL.used == ["http://warp:1080", None]


def test_unknown_errors_try_the_next_route_without_cooling(youtube):
    FakeYDL.outcomes = {"http://warp:1080": "ERROR: something odd", None: VIDEO}
    info = youtube.extract_stream("https://www.youtube.com/watch?v=abc123def45")
    assert info.route == "direct" and not youtube.routes.is_cooling("warp")


class ClientAwareYDL(FakeYDL):
    """기본 클라이언트는 차단되고, 지정한 우회 클라이언트만 통과하는 상황."""

    working_client = "web_music"
    attempts: list = []

    def __init__(self, opts):
        super().__init__(opts)
        self.client = ((opts.get("extractor_args") or {}).get("youtube") or {}).get("player_client", [None])[0]
        self.format = opts.get("format")

    def extract_info(self, target, download=False, process=True):
        ClientAwareYDL.attempts.append((self.proxy, self.client))
        if self.client == ClientAwareYDL.working_client:
            return {
                "id": "abc123def45", "extractor_key": "Youtube", "title": "Song", "url": "https://googlevideo/18",
                "acodec": "mp4a.40.2", "vcodec": "avc1", "tbr": 158.0, "asr": 44100, "format_id": "18",
            }
        raise yt_dlp.utils.DownloadError(BOT_CHECK)


@pytest.fixture
def blocked_youtube(config, monkeypatch):
    object.__setattr__(config, "warp_proxy", "http://warp:1080")
    object.__setattr__(config, "fallback_clients", ("web_embedded", "web_music"))
    monkeypatch.setattr(youtube_module.yt_dlp, "YoutubeDL", ClientAwareYDL)
    ClientAwareYDL.attempts = []
    ClientAwareYDL.working_client = "web_music"
    return YouTube(config)


def test_last_resort_client_plays_in_lower_quality_when_every_route_is_blocked(blocked_youtube):
    info = blocked_youtube.extract_stream("https://www.youtube.com/watch?v=abc123def45")
    assert info.degraded and info.format_id == "18" and info.acodec == "aac"
    assert info.abr is None  # 영상이 섞인 포맷의 전체 비트레이트를 오디오 음질로 착각하지 않는다
    assert (info.route, info.proxy) == ("warp", "http://warp:1080")
    # 먼저 모든 경로를 정상 방식으로 시도한 뒤에만 우회 클라이언트를 쓴다.
    assert ClientAwareYDL.attempts == [
        ("http://warp:1080", None), (None, None),
        ("http://warp:1080", "web_embedded"), ("http://warp:1080", "web_music"),
    ]
    assert blocked_youtube.routes.is_cooling("warp") and blocked_youtube.routes.is_cooling("direct")


def test_normal_stream_is_not_marked_degraded(youtube):
    FakeYDL.outcomes = {"http://warp:1080": VIDEO, None: VIDEO}
    assert youtube.extract_stream("https://www.youtube.com/watch?v=abc123def45").degraded is False


def test_fallback_can_be_disabled_and_reports_block_when_nothing_works(blocked_youtube, config):
    ClientAwareYDL.working_client = "nothing"
    with pytest.raises(SourceError, match="차단"):
        blocked_youtube.extract_stream("https://www.youtube.com/watch?v=abc123def45")

    object.__setattr__(config, "fallback_clients", ())
    ClientAwareYDL.working_client = "web_music"
    ClientAwareYDL.attempts = []
    with pytest.raises(SourceError, match="차단"):
        blocked_youtube.extract_stream("https://www.youtube.com/watch?v=abc123def45")
    assert all(client is None for _, client in ClientAwareYDL.attempts)


def test_expired_cookies_are_noticed_and_mentioned(youtube):
    class ExpiredCookieYDL(FakeYDL):
        def __init__(self, opts):
            super().__init__(opts)
            opts["logger"].warning("The provided YouTube account cookies are no longer valid. They have likely been rotated")

    youtube_module.yt_dlp.YoutubeDL = ExpiredCookieYDL
    FakeYDL.outcomes = {"http://warp:1080": BOT_CHECK, None: BOT_CHECK}
    with pytest.raises(SourceError, match="쿠키가 만료"):
        youtube.extract_stream("https://www.youtube.com/watch?v=abc123def45")
    assert youtube.cookies_expired
