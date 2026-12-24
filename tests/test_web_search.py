"""대시보드 검색과 곡 담기."""

import asyncio
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from hqbot.store import PLAYLIST_TRACK_MAX
from hqbot.web import search as search_module
from hqbot.web.app import create_app
from hqbot.web.search import MusicSearch, SearchFailed, TooManySearches, clean_query, sized

from .test_web import GUILD, OTHER, OWNER, URL, World, login, songs

SAME_SITE = {"Origin": URL}
IMAGE = "https://yt3.googleusercontent.com/abc"


def song(n, **changes):
    return {
        "resultType": "song", "title": f"노래{n}", "videoId": f"song{n:07d}", "isAvailable": True,
        "artists": [{"name": "AKMU (악뮤)", "id": "UC1"}, {"name": "이찬혁", "id": "UC2"}],
        "album": {"name": "개화", "id": "MPREb_1"}, "duration": "3:36", "duration_seconds": 216,
        "thumbnails": [{"url": f"{IMAGE}=w60-h60-l90-rj"}, {"url": f"{IMAGE}=w120-h120-l90-rj"}], **changes,
    }


class FakeClient:
    """ytmusicapi 대신 정해진 결과를 주고, 무엇을 몇 번 물었는지 기억한다."""

    def __init__(self):
        self.asked: list[tuple[str, str]] = []
        self.broken = False
        self.delay = 0.0
        self.results = {
            "songs": [song(1), song(2), song(3, isAvailable=False), song(4, videoId=None), song(5, album=None)],
            "artists": [
                {"artist": "AKMU (악뮤)", "browseId": "UC1", "thumbnails": [{"url": f"{IMAGE}=w120-h120-p-l90-rj"}]},
                {"artist": "주소 없는 가수", "browseId": None},
            ],
            "albums": [
                {"title": "개화", "type": "앨범", "year": None, "views": "2026년", "browseId": "MPREb_1",
                 "artists": [{"name": "AKMU (악뮤)"}], "thumbnails": [{"url": f"{IMAGE}=w544-h544-l90-rj"}]},
                {"title": "Love Lee", "type": "싱글", "year": "2023", "browseId": "MPREb_2", "artists": [], "thumbnails": []},
            ],
        }

    def _answer(self, kind, query, value):
        self.asked.append((kind, query))
        if self.delay:
            time.sleep(self.delay)
        if self.broken:
            raise KeyError("구글이 화면 구성을 바꿈")
        return value

    def search(self, query, filter, limit):  # noqa: A002 - ytmusicapi 와 같은 이름
        return self._answer(filter, query, self.results[filter])

    def get_search_suggestions(self, query):
        return self._answer("suggest", query, [f"{query} 노래모음", " ", f"{query} 다이노소어", *(f"{query} {n}" for n in range(12))])


@pytest.fixture
async def site(config):
    world = World(config)
    world.music_client = FakeClient()
    world.music = MusicSearch(lambda: world.music_client)
    app = create_app(world.bot, oauth=world.oauth, member_lookup=world.lookup, music=world.music)
    world.client = TestClient(TestServer(app))
    await world.client.start_server()
    yield world
    await world.client.close()
    world.store.close()


async def get(site, path, **params):
    response = await site.client.get(path, params=params)
    return response.status, await response.json()


async def test_songs_artists_and_albums_have_what_the_screen_needs(site):
    await login(site)
    status, body = await get(site, "/api/search", q="  악뮤  ")
    assert status == 200 and body["type"] == "songs"
    assert [r["video_id"] for r in body["results"]] == ["song0000001", "song0000002", "song0000005"]  # 못 트는 곡은 뺀다
    assert body["results"][0] == {
        "video_id": "song0000001", "title": "노래1", "artist": "AKMU (악뮤), 이찬혁", "album": "개화", "duration": 216,
        "thumbnail": f"{IMAGE}=w120-h120-l90-rj",
    }
    assert body["results"][2]["album"] == ""
    assert site.music_client.asked == [("songs", "악뮤")]

    _, artists = await get(site, "/api/search", q="악뮤", type="artists")
    assert artists["results"] == [{"id": "UC1", "name": "AKMU (악뮤)", "thumbnail": f"{IMAGE}=w300-h300-p-l90-rj"}]
    _, albums = await get(site, "/api/search", q="악뮤", type="albums")
    assert [(a["title"], a["type"], a["year"], a["artist"], a["thumbnail"]) for a in albums["results"]] == [
        ("개화", "앨범", "2026", "AKMU (악뮤)", f"{IMAGE}=w400-h400-l90-rj"), ("Love Lee", "싱글", "2023", "", None)]


async def test_suggestions(site):
    await login(site)
    status, body = await get(site, "/api/search/suggest", q="악뮤")
    assert status == 200 and body["suggestions"][:2] == ["악뮤 노래모음", "악뮤 다이노소어"]
    assert len(body["suggestions"]) == search_module.SUGGEST_LIMIT


async def test_same_search_is_asked_only_once(site):
    await login(site)
    site.music_client.delay = 0.05
    await asyncio.gather(*(get(site, "/api/search", q="AKMU") for _ in range(6)))
    await get(site, "/api/search", q="akmu")
    assert len(site.music_client.asked) == 1


async def test_bad_or_failed_searches_say_why(site):
    await login(site)
    for params in ({}, {"q": "   "}, {"q": "가" * 101}, {"q": "악뮤", "type": "videos"}):
        status, body = await get(site, "/api/search", **params)
        assert status == 400 and body["code"] == "bad_query", params
    assert site.music_client.asked == []

    site.music_client.broken = True
    for path in ("/api/search", "/api/search/suggest"):
        status, body = await get(site, path, q="악뮤")
        assert status == 502 and body["code"] == "search_failed"
    site.music_client.broken = False  # 실패는 기억하지 않는다
    assert (await get(site, "/api/search", q="악뮤"))[0] == 200


async def test_too_many_searches_are_refused(site, monkeypatch):
    monkeypatch.setattr(search_module, "PER_MINUTE", 3)
    await login(site)
    statuses = [(await get(site, "/api/search", q=f"검색{n}"))[0] for n in range(5)]
    assert statuses == [200, 200, 200, 429, 429]
    assert len(site.music_client.asked) == 3


async def test_search_and_adding_need_login_and_membership(site):
    mine = site.store.create_playlist(GUILD, OWNER, "에반", "드라이브")
    paths = ("/api/search?q=x", "/api/search/suggest?q=x", "/api/my-tracks")
    for path in paths:
        assert (await site.client.get(path)).status == 401
    add = f"/api/playlists/{mine.id}/tracks"
    assert (await site.client.post(add, json={"video_id": "song0000001"}, headers=SAME_SITE)).status == 401

    await login(site)
    assert (await site.client.post(add, json={"video_id": "song0000001"}, headers={"Origin": "https://evil.example"})).status == 403
    site.members.clear()
    site.store._db.execute("UPDATE web_sessions SET checked_at = 0")
    for path in paths:
        assert (await site.client.get(path)).status == 403
    assert site.music_client.asked == [] and site.store.playlist_tracks(mine.id) == []


async def add(site, playlist_id, video_id, **more):
    response = await site.client.post(
        f"/api/playlists/{playlist_id}/tracks", json={"video_id": video_id, **more}, headers=SAME_SITE
    )
    return response.status, await response.json()


async def test_adding_a_song_keeps_everything_else(site):
    mine, _ = site.store.save_playlist(GUILD, OWNER, "에반", "드라이브", songs(1, 2))
    site.store.update_playlist(GUILD, mine.id, OWNER, name="드라이브", description="설명")
    site.store.set_playlist_cover(GUILD, mine.id, OWNER, f"{mine.id}-0123456789ab.jpg")
    await login(site)
    await get(site, "/api/search", q="악뮤")

    status, body = await add(site, mine.id, "song0000002")
    assert status == 201
    assert [t["title"] for t in body["tracks"]] == ["곡1", "곡2", "노래2"]
    assert (body["name"], body["description"], body["track_count"]) == ("드라이브", "설명", 3)
    assert body["cover"] == f"/covers/{mine.id}-0123456789ab.jpg"
    saved = site.store.playlist_tracks(mine.id)[-1]
    assert (saved.title, saved.artist, saved.duration, saved.video_id) == ("노래2", "AKMU (악뮤), 이찬혁", 216, "song0000002")
    assert saved.thumbnail == f"{IMAGE}=w400-h400-l90-rj"

    status, body = await add(site, mine.id, "song0000002")
    assert status == 409 and body["code"] == "already_added"
    _, owned = await get(site, "/api/my-tracks")
    assert owned["playlists"] == {str(mine.id): ["vid00000001", "vid00000002", "song0000002"]}


async def test_song_details_come_from_the_search_not_the_browser(site):
    mine = site.store.create_playlist(GUILD, OWNER, "에반", "드라이브")
    await login(site)
    # 봇이 다시 시작해 검색 결과를 잊었어도 검색어가 있으면 다시 찾는다
    status, body = await add(site, mine.id, "song0000001", q="악뮤", title="가짜 제목", thumbnail="https://evil.example/x.png")
    assert status == 201 and body["tracks"][0]["title"] == "노래1"
    assert body["tracks"][0]["thumbnail"].startswith(IMAGE)

    status, body = await add(site, mine.id, "zzzzzzzzzzz", q="악뮤")
    assert status == 409 and body["code"] == "stale_search"
    status, body = await add(site, mine.id, "zzzzzzzzzzz")
    assert status == 409 and body["code"] == "stale_search"
    for bad in ("", "short", "song0000001x", "../../../..", None, 5, ["song0000001"]):
        assert (await add(site, mine.id, bad))[0] == 400, bad
    assert len(site.store.playlist_tracks(mine.id)) == 1


async def test_only_the_owner_can_add_and_full_playlists_refuse(site):
    theirs = site.store.create_playlist(GUILD, OTHER, "친구", "새벽")
    elsewhere = site.store.create_playlist(GUILD + 1, OWNER, "에반", "다른 서버")
    full, _ = site.store.save_playlist(GUILD, OWNER, "에반", "가득", songs(*range(PLAYLIST_TRACK_MAX)))
    await login(site)
    await get(site, "/api/search", q="악뮤")
    status, body = await add(site, theirs.id, "song0000001")
    assert status == 403 and body["code"] == "not_owner"
    assert (await add(site, elsewhere.id, "song0000001"))[0] == 404
    status, body = await add(site, full.id, "song0000001")
    assert status == 409 and body["code"] == "playlist_full"
    assert len(site.store.playlist_tracks(full.id)) == PLAYLIST_TRACK_MAX
    assert site.store.playlist_tracks(theirs.id) == [] == site.store.playlist_tracks(elsewhere.id)


async def test_adding_at_the_same_time_loses_nothing(site):
    mine = site.store.create_playlist(GUILD, OWNER, "에반", "드라이브")
    site.music_client.results["songs"] = [song(n) for n in range(10)]
    site.music_client.delay = 0.03
    await login(site)
    answers = await asyncio.gather(*(add(site, mine.id, f"song{n:07d}", q="악뮤") for n in range(10)))
    assert [status for status, _ in answers] == [201] * 10
    assert len({t.video_id for t in site.store.playlist_tracks(mine.id)}) == 10


async def test_memory_stays_small_and_slow_answers_give_up(monkeypatch):
    client = FakeClient()
    music = MusicSearch(lambda: client)
    monkeypatch.setattr(search_module, "CACHE_ENTRIES", 5)
    monkeypatch.setattr(search_module, "REMEMBERED_TRACKS", 2)
    for n in range(12):
        await music.search("songs", f"검색{n}")
    assert len(music._cache) == 5 and len(music._tracks) == 2 and not music._running
    monkeypatch.setattr(search_module, "REQUEST_SECONDS", 0.01)
    client.delay = 0.1
    with pytest.raises(SearchFailed):
        await music.search("songs", "느린 검색")
    monkeypatch.setattr(search_module, "PER_MINUTE", 1)
    music.count(1)
    music.count(2)
    with pytest.raises(TooManySearches):
        music.count(1)


def test_small_helpers():
    assert clean_query("  악뮤   200%  ") == "악뮤 200%" and clean_query("가" * 101) == "" and clean_query(" ") == ""
    assert sized("https://i.ytimg.com/vi/x/hq.jpg", 400) == "https://i.ytimg.com/vi/x/hq.jpg" and sized(None, 9) is None
