from hqbot.models import Track
from hqbot.sources.youtube import clean_artist, friendly_error, stream_info_from, track_from_flat_entry
from hqbot.sources.ytmusic import normalize, score_candidate, track_from_item


def test_track_from_search_item():
    item = {
        "videoId": "abc123def45",
        "title": "좋은 날",
        "artists": [{"name": "아이유", "id": "x"}],
        "duration": "3:53",
        "duration_seconds": 233,
        "thumbnails": [{"url": "small"}, {"url": "big"}],
    }
    track = track_from_item(item)
    assert (track.title, track.artist, track.duration, track.video_id, track.thumbnail) == (
        "좋은 날", "아이유", 233, "abc123def45", "big",
    )


def test_track_from_radio_item_uses_length_text():
    track = track_from_item({"videoId": "v", "title": "T", "length": "1:02:03", "thumbnail": [{"url": "u"}]})
    assert track.duration == 3723 and track.thumbnail == "u"


def test_items_without_video_are_skipped():
    assert track_from_item({"title": "no id"}) is None


def test_normalize_strips_decorations():
    assert normalize("Good Day (Official Video)") == normalize("good day")
    assert normalize("좋은 날 (feat. 누군가)") == "좋은 날"


def test_matching_prefers_same_song_over_live_and_remix():
    original = Track(title="Blinding Lights", artist="The Weeknd", duration=200)
    live = Track(title="Blinding Lights (Live)", artist="The Weeknd", duration=262)
    remix = Track(title="Blinding Lights Remix", artist="The Weeknd, ROSALÍA", duration=223)
    want = dict(title="Blinding Lights", artist="The Weeknd", duration=200)
    scores = {t.title: score_candidate(t, **want) for t in (original, live, remix)}
    assert max(scores, key=scores.get) == "Blinding Lights"


def test_matching_keeps_a_requested_live_version():
    studio = Track(title="Song", artist="Band", duration=200)
    live = Track(title="Song (Live)", artist="Band", duration=260)
    want = dict(title="Song - Live", artist="Band", duration=260)
    assert score_candidate(live, **want) > score_candidate(studio, **want)


def test_clean_artist():
    assert clean_artist("IU - Topic") == "IU"
    assert clean_artist(None) is None


def test_flat_playlist_entries():
    entry = {
        "id": "abc123def45", "ie_key": "Youtube", "title": "Song", "duration": 181.0,
        "channel": "Artist - Topic", "url": "https://www.youtube.com/watch?v=abc123def45",
        "thumbnails": [{"url": "a"}, {"url": "b"}],
    }
    track = track_from_flat_entry(entry)
    assert (track.video_id, track.artist, track.duration, track.thumbnail) == ("abc123def45", "Artist", 181, "b")
    assert track.url == "https://www.youtube.com/watch?v=abc123def45"
    assert track_from_flat_entry({"id": "x", "title": "[Private video]"}) is None
    assert track_from_flat_entry({"id": "x", "title": "[Deleted video]"}) is None


def test_non_youtube_entry_plays_from_its_page():
    track = track_from_flat_entry({"id": "1", "title": "S", "ie_key": "Soundcloud", "url": "https://soundcloud.com/a/s"})
    assert track.video_id is None and track.playback_url == "https://soundcloud.com/a/s"


def test_stream_info_reads_the_selected_audio_format():
    info = stream_info_from({
        "id": "abc123def45", "extractor_key": "Youtube", "title": "Song", "channel": "Artist - Topic",
        "duration": 200, "url": "https://rr.googlevideo.com/x", "acodec": "opus", "abr": 141.2, "asr": 48000,
        "format_id": "251", "http_headers": {"User-Agent": "UA"},
    })
    assert (info.acodec, info.abr, info.asr, info.format_id, info.video_id) == ("opus", 141.2, 48000, "251", "abc123def45")
    assert info.uploader == "Artist" and info.http_headers == {"User-Agent": "UA"}


def test_stream_info_normalizes_aac_and_merged_formats():
    info = stream_info_from({
        "extractor_key": "Youtube", "id": "x", "title": "S",
        "requested_formats": [
            {"url": "video", "acodec": "none", "vcodec": "avc1"},
            {"url": "audio", "acodec": "mp4a.40.2", "abr": 129.5, "asr": 44100, "format_id": "140"},
        ],
    })
    assert (info.url, info.acodec, info.asr) == ("audio", "aac", 44100)


def test_friendly_errors_point_to_the_fix():
    assert "차단" in friendly_error(Exception("ERROR: [youtube] x: Sign in to confirm you're not a bot"))
    assert "비공개" in friendly_error(Exception("ERROR: Private video"))
    assert "Deno" in friendly_error(Exception("No supported JavaScript runtime could be found"))
