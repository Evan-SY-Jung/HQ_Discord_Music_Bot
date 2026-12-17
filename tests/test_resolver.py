import pytest

from hqbot.sources import SourceError
from hqbot.sources.resolver import classify


@pytest.mark.parametrize(
    "text, kind, value",
    [
        ("아이유 좋은 날", "search", "아이유 좋은 날"),
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "yt_video", "dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ?si=abc", "yt_video", "dQw4w9WgXcQ"),
        ("https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=RDAMVMdQw4w9WgXcQ", "yt_video", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "yt_video", "dQw4w9WgXcQ"),
        ("<https://www.youtube.com/watch?v=dQw4w9WgXcQ>", "yt_video", "dQw4w9WgXcQ"),
        (
            "https://music.youtube.com/playlist?list=PLabc123&si=x",
            "yt_playlist",
            "https://www.youtube.com/playlist?list=PLabc123",
        ),
        (
            "https://www.youtube.com/playlist?list=OLAK5uy_abc",
            "yt_playlist",
            "https://www.youtube.com/playlist?list=OLAK5uy_abc",
        ),
        ("https://music.youtube.com/browse/MPREb_abcdef", "ytm_album", "MPREb_abcdef"),
        ("https://www.youtube.com/clip/Ugkxabc", "url", "https://www.youtube.com/clip/Ugkxabc"),
    ],
)
def test_classify(text, kind, value):
    item = classify(text)
    assert (item.kind, item.value) == (kind, value)


@pytest.mark.parametrize(
    "text",
    [
        "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC?si=abc",
        "https://open.spotify.com/intl-ko/album/1DFixLWuPkv3KT3TnV35m3",
        "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
        "spotify:track:4uLU6hMCjMI75M1A2tKUQC",
    ],
)
def test_classify_spotify(text):
    assert classify(text).kind == "spotify"


def test_classify_spotify_short_link():
    assert classify("https://spotify.link/AbCdEfGh").kind == "spotify_short"


def test_unsupported_links_explain_why():
    with pytest.raises(SourceError):
        classify("https://open.spotify.com/artist/0TnOYISbd1XYRBk9myaseg")
    with pytest.raises(SourceError):
        classify("https://www.youtube.com/@somechannel")


@pytest.mark.parametrize(
    "text",
    [
        "https://soundcloud.com/artist/song",
        "http://localhost:8080/admin",
        "http://169.254.169.254/latest/meta-data/",
        "https://youtube.com.evil.example/watch?v=dQw4w9WgXcQ",
        "https://evilspotify.com/track/4uLU6hMCjMI75M1A2tKUQC",
    ],
)
def test_only_supported_sites_are_fetched(text):
    with pytest.raises(SourceError):
        classify(text)
