"""실제 yt-dlp 선택기와 합성 응답으로 원본 영상 재생을 검사한다. 외부 접속은 하지 않는다."""

import io
import logging
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
import yt_dlp
from yt_dlp.networking import Response

from hqbot.models import StreamInfo
from hqbot.sources import SessionUnavailableError, SourceError
from hqbot.sources.youtube import YouTube, video_id_from_url
from tests.test_audio_pipeline import LAVFI, packet_ms, read_packets, run, source_packet_sizes
from tests.test_player import env, make_player, settle, song, wait_for_login_notice
from tests.test_session_guard import URL, guarded

ID = "abc123def45"
MUSIC = f"https://music.youtube.com/watch?v={ID}"


def raw_video(*ids, video_id=ID):
    formats = []
    for itag in ids:
        opus = itag in ("774", "251", "250", "249")
        formats.append({
            "url": f"https://example.invalid/media/{itag}", "format_id": itag,
            "vcodec": "avc1" if itag == "18" else "none",
            "acodec": "opus" if opus else "mp4a.40.2", "asr": 48000 if opus else 44100,
            "ext": "webm" if opus else ("mp4" if itag == "18" else "m4a"),
            "abr": 256 if itag in ("774", "141") else 130,
        })
    return dict(id=video_id, title="Custom remix", extractor="youtube", extractor_key="Youtube",
                duration=10, formats=formats)


@pytest.mark.parametrize("available,expected", [
    (("140", "251", "141", "774"), "774"), (("251", "141"), "141"),
    (("140", "251"), "251"), (("140", "250"), "140"), (("250",), "250"), (("18",), "18"),
])
def test_format_selection_from_one_response(guarded, monkeypatch, caplog, available, expected):
    yt = YouTube(guarded)
    calls = []
    caplog.set_level(logging.INFO)

    def extract(ydl, target, download):
        assert ydl.cookiejar is yt.cookies.jar
        calls.append(target)
        return ydl.process_ie_result(raw_video(*available), download=download)

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract)
    info = yt.extract_stream(URL)
    assert calls == [MUSIC]
    assert (info.video_id, info.format_id, info.title) == (ID, expected, "Custom remix")
    assert info.premium_tried and not info.degraded
    assert yt._premium_confirmed is (expected in ("774", "141"))
    assert yt._last_hq is None and yt._premium_misses == 0
    assert f"format={expected} download=False source=music" in caplog.text
    assert "synthetic" not in caplog.text and "example.invalid" not in caplog.text


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg 필요")
@pytest.mark.parametrize("itag,mode", [("251", "passthrough"), ("140", "encode")])
def test_original_media_through_downloader_cache_and_discord_source(
    guarded, monkeypatch, tmp_path, itag, mode
):
    sample = tmp_path / ("original.webm" if itag == "251" else "original.m4a")
    codec = ["-c:a", "libopus", "-frame_duration", "20"] if itag == "251" else ["-ar", "44100", "-c:a", "aac"]
    run(*LAVFI, *codec, "-b:a", "128k", str(sample))
    body = sample.read_bytes()
    yt = YouTube(guarded)
    calls = []

    def extract(ydl, target, download, process):
        assert not download and not process and target == MUSIC
        calls.append(target)
        return raw_video(itag)

    def media(ydl, request):
        assert request.url == f"https://example.invalid/media/{itag}"
        calls.append(request.url)
        return Response(io.BytesIO(body), request.url, {"Content-Length": str(len(body))})

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract)
    monkeypatch.setattr(yt_dlp.YoutubeDL, "urlopen", media)
    info = yt.fetch(URL)
    assert info.local and info.video_id == ID and info.format_id == itag
    assert Path(info.url).read_bytes() == body
    assert yt.fetch(URL).route == "cache" and len(calls) == 2
    assert yt._last_hq is None and not yt._premium_confirmed
    packets, actual_mode = read_packets(info, channel_bps=384_000)
    assert actual_mode == mode and 495 <= len(packets) <= 505
    assert all(packet_ms(packet) == 20 for packet in packets)
    if itag == "251":
        assert [len(packet) for packet in packets] == source_packet_sizes(sample)


@pytest.mark.parametrize("enabled", [False, True])
def test_watch_only_when_music_lacks_formats(guarded, monkeypatch, enabled):
    yt = YouTube(replace(guarded, youtube_standard_auth=enabled))
    seen = []

    def extract(ydl, target, **kwargs):
        seen.append((target, ydl.cookiejar is yt.cookies.jar))
        if target == MUSIC:
            raise yt_dlp.utils.DownloadError("This video is not available on YouTube Music")
        if target.startswith("ytsearch") or "/playlist?" in target:
            return {"_type": "playlist", "entries": []}
        return ydl.process_ie_result(raw_video("251"), download=False)

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract)
    original = URL + "&list=PLabc"
    info = yt.extract_stream(original)
    assert (info.video_id, info.format_id) == (ID, "251")
    yt.search_first("test")
    yt.extract_playlist("https://www.youtube.com/playlist?list=PLabc", 5)
    assert seen == [(MUSIC, True), (URL if enabled else original, enabled),
                    ("ytsearch1:test", False), ("https://www.youtube.com/playlist?list=PLabc", False)]


@pytest.mark.parametrize("url", [
    f"https://example.invalid/watch?v={ID}", f"https://example.invalid/?next=youtu.be/{ID}",
    f"https://www.youtube.com/playlist?v={ID}", URL + "&v=00000000000",
    f"https://www.youtube.com@other.invalid/watch?v={ID}", f"ytsearch1:{URL}",
])
def test_untrusted_targets_do_not_select_an_account_video(url):
    assert video_id_from_url(url) is None


@pytest.mark.parametrize("wrong", [
    {"id": "different01"}, {"_type": "playlist", "id": ID, "entries": [raw_video("251")]},
    {"id": None},
])
def test_mismatch_cannot_download_another_video(guarded, monkeypatch, wrong):
    yt = YouTube(guarded)
    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", lambda *a, **kw: wrong)
    monkeypatch.setattr(yt_dlp.YoutubeDL, "process_ie_result",
                        lambda *a, **kw: pytest.fail("unexpected download"))
    with pytest.raises(SourceError, match="영상이 달라"):
        yt.fetch(URL)
    assert not list(yt.cache.directory.iterdir())


def test_a_run_of_normal_videos_does_not_disable_premium(guarded, monkeypatch):
    yt = YouTube(guarded)
    seen = []

    def extract(ydl, target, download):
        assert target.startswith("https://music.youtube.com/")
        seen.append(target)
        return ydl.process_ie_result(raw_video("774" if target == MUSIC else "251",
                                               video_id=video_id_from_url(target)), download=False)

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract)
    for n in range(8):
        assert yt.extract_stream(song(n).playback_url).format_id == "251"
    assert yt._premium_ready and not yt._premium_confirmed
    assert yt.extract_stream(URL).format_id == "774" and len(seen) == 9


@pytest.mark.parametrize("reason", ["Private video", "Join this channel", "Sign in to confirm your age",
                                    "This content is not available in your country"])
def test_restricted_response_does_not_start_another_request(guarded, monkeypatch, reason):
    yt = YouTube(replace(guarded, youtube_standard_auth=True))
    calls = []

    def reject(route, url, *a, **kw):
        calls.append(url)
        raise yt_dlp.utils.DownloadError(reason + " https://example.invalid/private-token")

    monkeypatch.setattr(yt, "_run", reject)
    with pytest.raises(SourceError) as exc:
        yt.fetch(URL)
    assert calls == [MUSIC] and yt.session_ready()
    assert "private-token" not in str(exc.value)


def test_cache_upgrade_does_not_download_a_second_normal_copy(guarded, monkeypatch):
    yt = YouTube(guarded)
    cached_path = yt.cache.directory / f"{ID}.251.webm"
    cached_path.write_bytes(b"cached")
    yt.cache.store(StreamInfo(url=str(cached_path), acodec="opus", abr=130, asr=48000,
                              extractor="Youtube", video_id=ID, local=True, format_id="251"))
    calls = []

    def extract(ydl, target, download, process):
        calls.append((target, ydl.params["format"]))
        return raw_video("251")

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract)
    monkeypatch.setattr(yt_dlp.YoutubeDL, "urlopen", lambda *a: pytest.fail("unexpected download"))
    for _ in range(2):
        info = yt.fetch(URL)
        assert info.route == "cache" and info.premium_tried
        assert Path(info.url).read_bytes() == b"cached"
    assert calls == [(MUSIC, "774/141")]


@pytest.mark.parametrize("account", [True, False])
@pytest.mark.parametrize("reason", ["Sign in to confirm you're not a bot", "HTTP Error 429"])
def test_standard_challenge_stops_requests_without_login_loss(guarded, monkeypatch, account, reason):
    yt = YouTube(replace(guarded, youtube_standard_auth=account))
    calls = []

    def extract(route, target, download, **kw):
        calls.append((target, kw.get("account", False)))
        if target == MUSIC:
            raise yt_dlp.utils.DownloadError("Requested format is not available")
        raise yt_dlp.utils.DownloadError(reason)

    monkeypatch.setattr(yt, "_run", extract)
    for _ in range(3):
        with pytest.raises(SessionUnavailableError):
            yt.fetch(URL)
    assert calls == [(MUSIC, True), (URL, account)]
    assert not yt.cookies_expired and not yt.session_ready()


async def test_challenge_on_watch_preserves_original_queue_and_resumes(guarded, env, monkeypatch):
    cfg = replace(guarded, youtube_standard_auth=True, youtube_recovery_seconds=2100)
    yt = YouTube(cfg)
    env.bot.youtube, env.bot.config = yt, cfg
    calls = []

    def extract(route, target, download, **kw):
        calls.append(target)
        if target.startswith("https://music."):
            raise yt_dlp.utils.DownloadError("Requested format is not available")
        if len(calls) == 2:
            raise yt_dlp.utils.DownloadError("Sign in to confirm you're not a bot")
        return {"id": video_id_from_url(target), "format_id": "251", "acodec": "opus",
                "extractor_key": "Youtube", "url": target, "title": "test"}

    monkeypatch.setattr(yt, "_run", extract)
    player = make_player(env)
    tracks = [song(n) for n in range(1, 5)]
    try:
        player.add(tracks)
        player.start()
        await wait_for_login_notice(env)
        assert player.current is tracks[0] and player.queue == tracks[1:] and player._failures == 0
        assert [t.video_id for t in env.bot.store.interrupted(1)] == [t.video_id for t in tracks]
        assert len(calls) == 2 and not yt.cookies_expired
        yt._cooldown_until = 0
        player._wake.set()
        await settle(player, len(tracks))
        assert player.voice.played == [t.playback_url for t in tracks]
        assert not env.bot.store.interrupted(1)
    finally:
        await player.close()
