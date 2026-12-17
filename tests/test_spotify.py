import json

import pytest

from hqbot.sources import SourceError
from hqbot.sources.spotify import parse_embed_html, parse_ref


def page(entity: dict) -> str:
    data = {"props": {"pageProps": {"state": {"data": {"entity": entity}}}}}
    return (
        "<html><body><div id='__next'></div>"
        f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'
        "</body></html>"
    )


PLAYLIST = {
    "type": "playlist",
    "name": "내 플리",
    "uri": "spotify:playlist:37i9dQZF1DXcBWIGoYBM5M",
    "trackList": [
        {"uri": "spotify:track:1", "title": "Song A", "subtitle": "Artist One,\u00a0Artist Two", "duration": 208000},
        {"uri": "spotify:track:2", "title": "Song B", "subtitle": "Artist Three", "duration": 181500},
        {"uri": "spotify:episode:9", "title": "Podcast", "subtitle": "Host", "duration": 3600000},
    ],
}


def test_parse_ref_variants():
    assert parse_ref("https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC?si=x").kind == "track"
    ref = parse_ref("https://open.spotify.com/intl-ko/playlist/37i9dQZF1DXcBWIGoYBM5M")
    assert (ref.kind, ref.id) == ("playlist", "37i9dQZF1DXcBWIGoYBM5M")
    assert ref.embed_url == "https://open.spotify.com/embed/playlist/37i9dQZF1DXcBWIGoYBM5M"
    assert parse_ref("spotify:album:1DFixLWuPkv3KT3TnV35m3").kind == "album"
    assert parse_ref("https://open.spotify.com/artist/0TnOYISbd1XYRBk9myaseg") is None


def test_playlist_tracks_are_read_and_non_songs_skipped():
    name, tracks = parse_embed_html(page(PLAYLIST), limit=500)
    assert name == "내 플리"
    assert [(t.title, t.artist, t.duration) for t in tracks] == [
        ("Song A", "Artist One, Artist Two", 208),
        ("Song B", "Artist Three", 182),
    ]
    assert all(t.origin == "spotify" and t.video_id is None for t in tracks)
    assert tracks[0].search_query == "Artist One, Artist Two Song A"


def test_limit_is_applied():
    _, tracks = parse_embed_html(page(PLAYLIST), limit=1)
    assert len(tracks) == 1


def test_single_track_with_artist_objects():
    entity = {
        "type": "track",
        "name": "Solo",
        "uri": "spotify:track:abc",
        "artists": [{"name": "Singer"}, {"name": "Guest"}],
        "duration": 200000,
    }
    _, tracks = parse_embed_html(page(entity), limit=10)
    assert [(t.title, t.artist, t.duration) for t in tracks] == [("Solo", "Singer, Guest", 200)]


def test_album_fills_missing_track_artist_from_album():
    entity = {
        "type": "album",
        "name": "Album",
        "subtitle": "Band",
        "trackList": [{"uri": "spotify:track:1", "title": "One", "duration": 100000}],
    }
    _, tracks = parse_embed_html(page(entity), limit=10)
    assert tracks[0].artist == "Band"


def test_entity_is_found_even_if_page_nesting_changes():
    data = {"props": {"somethingNew": [{"wrapper": PLAYLIST}]}}
    html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'
    _, tracks = parse_embed_html(html, limit=10)
    assert len(tracks) == 2


def test_pages_without_data_raise_a_readable_error():
    with pytest.raises(SourceError):
        parse_embed_html("<html>nothing here</html>", limit=10)
    with pytest.raises(SourceError):
        parse_embed_html(page({"type": "show", "name": "x"}), limit=10)
