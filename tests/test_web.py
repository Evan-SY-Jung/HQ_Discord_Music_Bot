"""웹 대시보드: 로그인, 서버 멤버 확인, 플레이리스트 API, 보안 헤더."""

import dataclasses
import sqlite3
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from hqbot.config import Config
from hqbot.models import Track
from hqbot.store import Store
from hqbot.web import app as app_module
from hqbot.web.app import BotNotReady, MemberInfo, PLAYLIST_CODE, create_app, playlist_code
from hqbot.web.discord_oauth import OAuthError, avatar_url

URL = "http://localhost:8080"
GUILD = 1000
OWNER = 42
OTHER = 7


class FakeOAuth:
    """디스코드 대신 정해진 사용자로 로그인시켜 주는 가짜."""

    def __init__(self):
        self.user = {"id": str(OWNER), "username": "evan", "global_name": "에반", "avatar": None}
        self.fail = False
        self.codes: list[str] = []
        self.redirect_uri = f"{URL}/auth/callback"

    def authorize_url(self, state):
        return f"https://discord.com/oauth2/authorize?state={state}"

    async def exchange_code(self, code):
        self.codes.append(code)
        if self.fail:
            raise OAuthError("거절")
        return "access-token"

    async def fetch_user(self, token):
        assert token == "access-token"
        return dict(self.user)


class World:
    def __init__(self, config):
        self.store = Store(":memory:")
        self.members: dict[int, MemberInfo] = {OWNER: MemberInfo("에반(서버 별명)", "https://cdn.discordapp.com/a.png")}
        self.lookups: list[int] = []
        self.not_ready = False
        guild = SimpleNamespace(name="우리 서버", icon=None)
        self.bot = SimpleNamespace(
            config=dataclasses.replace(
                config, dashboard_url=URL, dashboard_guild_id=GUILD, discord_client_secret="secret"
            ),
            store=self.store,
            get_guild=lambda guild_id: guild if guild_id == GUILD else None,
            application_id=555,
            session=None,
        )
        self.oauth = FakeOAuth()

    async def lookup(self, user_id):
        self.lookups.append(user_id)
        if self.not_ready:
            raise BotNotReady
        return self.members.get(user_id)


def songs(*numbers):
    return [
        Track(title=f"곡{n}", artist="가수", duration=200, video_id=f"vid{n:08d}", thumbnail=f"https://i.ytimg.com/{n}.jpg")
        for n in numbers
    ]


@pytest.fixture
async def site(config: Config):
    world = World(config)
    app = create_app(world.bot, oauth=world.oauth, member_lookup=world.lookup)
    client = TestClient(TestServer(app), cookie_jar=aiohttp.CookieJar(unsafe=True))
    await client.start_server()
    world.client = client
    yield world
    await client.close()
    world.store.close()


async def login(world, code="abc"):
    """로그인 버튼 → 디스코드 → 돌아오기 를 그대로 거친다."""
    start = await world.client.get("/auth/login", allow_redirects=False)
    assert start.status == 302
    state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]
    back = await world.client.get(f"/auth/callback?code={code}&state={state}", allow_redirects=False)
    return back


# ---------------------------------------------------------------- 로그인 전


async def test_page_loads_and_everything_else_needs_login(site):
    page = await site.client.get("/")
    assert page.status == 200 and "<title>muzip</title>" in await page.text()
    for asset in ("/static/app.js", "/static/app.css", "/static/muzip-02/header-44-on-dark.svg", "/static/muzip-02/header-34-on-dark.svg",
                  "/static/muzip-02/muzip-02-hq-on-dark.svg", "/static/muzip-02/favicon.svg", "/static/muzip-02/favicon.ico"):
        assert (await site.client.get(asset)).status == 200
    # 화면 주소(/library, /playlist?list=…)는 모두 같은 첫 화면을 준다. 내용은 로그인해야 받을 수 있다.
    for path in ("/library", "/playlist?list=PLabcdefghijkl", "/playlist"):
        deep = await site.client.get(path)
        assert deep.status == 200 and "<title>muzip</title>" in await deep.text(), path
    for path in ("/playlist/abc", "/playlist/3/extra", "/nothing", "/playlist/"):
        assert (await site.client.get(path)).status == 404, path

    me = await (await site.client.get("/api/me")).json()
    assert me == {"logged_in": False, "guild": {"name": "우리 서버", "icon": None}, "discord_mark": False}

    for path in ("/api/playlists", "/api/playlists/1"):
        response = await site.client.get(path)
        assert response.status == 401
        assert (await response.json())["error"] == "로그인이 필요합니다."


async def test_security_headers_are_set(site):
    for path in ("/", "/api/me", "/api/playlists"):
        response = await site.client.get(path)
        assert "script-src 'self'" in response.headers["Content-Security-Policy"]
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert (await site.client.get("/api/me")).headers["Cache-Control"] == "no-store"


# ---------------------------------------------------------------- 로그인


async def test_member_logs_in_and_sees_their_server_profile(site):
    back = await login(site)
    assert back.status == 302 and back.headers["Location"] == "/"
    cookie = back.cookies["hq_session"]
    assert cookie["httponly"] and cookie["samesite"] == "Lax"

    me = await (await site.client.get("/api/me")).json()
    assert me["logged_in"] and me["member"]
    assert me["user"] == {"id": str(OWNER), "name": "에반(서버 별명)", "avatar": "https://cdn.discordapp.com/a.png"}
    assert (await site.client.get("/api/playlists")).status == 200


async def test_login_redirect_keeps_the_encoded_callback_address(config):
    world = World(config)
    real = app_module.DiscordOAuth(lambda: None, lambda: 555, "s", f"{URL}/auth/callback")
    client = TestClient(TestServer(create_app(world.bot, oauth=real, member_lookup=world.lookup)))
    await client.start_server()
    response = await client.get("/auth/login", allow_redirects=False)
    assert response.headers["Location"].startswith(
        "https://discord.com/oauth2/authorize?client_id=555&response_type=code"
        "&redirect_uri=http%3A%2F%2Flocalhost%3A8080%2Fauth%2Fcallback&scope=identify&state="
    )
    await client.close()


async def test_login_state_must_match(site):
    await site.client.get("/auth/login", allow_redirects=False)
    forged = await site.client.get("/auth/callback?code=abc&state=forged", allow_redirects=False)
    assert forged.headers["Location"] == "/?login=failed"
    assert site.oauth.codes == []  # 토큰 요청도 하지 않는다
    assert not (await (await site.client.get("/api/me")).json())["logged_in"]

    fresh = TestClient(site.client.server, cookie_jar=aiohttp.CookieJar(unsafe=True))
    no_cookie = await fresh.get("/auth/callback?code=abc&state=anything", allow_redirects=False)
    assert no_cookie.headers["Location"] == "/?login=failed"
    await fresh.close()


async def test_login_problems_are_reported(site):
    cancelled = await site.client.get("/auth/callback?error=access_denied&state=x", allow_redirects=False)
    assert cancelled.headers["Location"] == "/?login=cancelled"

    site.oauth.fail = True
    assert (await login(site)).headers["Location"] == "/?login=failed"

    site.oauth.fail = False
    site.not_ready = True
    assert (await login(site)).headers["Location"] == "/?login=not_ready"
    assert not (await (await site.client.get("/api/me")).json())["logged_in"]


async def test_non_member_can_log_in_but_cannot_see_anything(site):
    site.oauth.user = {"id": str(OTHER), "username": "stranger", "global_name": "외부인", "avatar": "abc"}
    back = await login(site)
    assert back.headers["Location"] == "/"

    me = await (await site.client.get("/api/me")).json()
    assert me["logged_in"] and not me["member"]
    assert me["user"]["name"] == "외부인"
    assert me["user"]["avatar"] == f"https://cdn.discordapp.com/avatars/{OTHER}/abc.png?size=128"

    site.store.save_playlist(GUILD, OWNER, "에반", "비밀 플리", songs(1))
    for path in ("/api/playlists", "/api/playlists/1"):
        response = await site.client.get(path)
        assert response.status == 403
        assert "서버 멤버만" in (await response.json())["error"]


async def test_membership_is_checked_again_after_a_while(site, monkeypatch):
    await login(site)
    assert (await site.client.get("/api/playlists")).status == 200
    checks = len(site.lookups)

    await site.client.get("/api/playlists")
    assert len(site.lookups) == checks  # 바로 다시 확인하지는 않는다

    del site.members[OWNER]  # 서버를 나갔다
    later = time.time() + app_module.MEMBER_RECHECK_SECONDS + 5
    monkeypatch.setattr(app_module.time, "time", lambda: later)
    assert (await site.client.get("/api/playlists")).status == 403
    assert len(site.lookups) == checks + 1

    site.members[OWNER] = MemberInfo("돌아온 에반", None)  # 다시 들어왔다
    later2 = later + app_module.MEMBER_RECHECK_SECONDS + 5
    monkeypatch.setattr(app_module.time, "time", lambda: later2)
    assert (await site.client.get("/api/playlists")).status == 200
    assert (await (await site.client.get("/api/me")).json())["user"]["name"] == "돌아온 에반"


async def test_recheck_keeps_the_last_result_while_the_bot_restarts(site, monkeypatch):
    await login(site)
    site.not_ready = True
    later = time.time() + app_module.MEMBER_RECHECK_SECONDS + 5
    monkeypatch.setattr(app_module.time, "time", lambda: later)
    assert (await site.client.get("/api/playlists")).status == 200


async def test_logout_needs_a_same_site_request(site):
    await login(site)
    attack = await site.client.post("/auth/logout", headers={"Origin": "https://evil.example"})
    assert attack.status == 403
    no_origin = await site.client.post("/auth/logout", headers={"Sec-Fetch-Site": "cross-site"})
    assert no_origin.status == 403
    assert (await (await site.client.get("/api/me")).json())["logged_in"]

    out = await site.client.post("/auth/logout", headers={"Origin": URL})
    assert out.status == 204
    assert not (await (await site.client.get("/api/me")).json())["logged_in"]


async def test_stolen_database_does_not_contain_login_cookies(site):
    back = await login(site)
    token = back.cookies["hq_session"].value
    rows = site.store._db.execute("SELECT token_hash FROM web_sessions").fetchall()
    assert rows and all(token not in row[0] for row in rows)


# ---------------------------------------------------------------- 플레이리스트


async def test_playlists_are_listed_with_covers_owner_and_votes(site):
    mine, _ = site.store.save_playlist(GUILD, OWNER, "에반", "드라이브", songs(1, 2, 3, 4, 5))
    theirs, _ = site.store.save_playlist(GUILD, OTHER, "친구", "새벽", songs(9))
    site.store.save_playlist(GUILD + 1, OWNER, "에반", "다른 서버 플리", songs(1))
    site.store._db.execute("UPDATE playlists SET description = '출근길에 듣는 노래' WHERE id = ?", (mine.id,))
    site.store._db.executemany(
        "INSERT INTO playlist_votes (playlist_id, user_id, value, created_at) VALUES (?, ?, ?, 0)",
        [(mine.id, 1, 1), (mine.id, 2, 1), (mine.id, 3, -1)],
    )
    await login(site)

    body = await (await site.client.get("/api/playlists")).json()
    by_name = {p["name"]: p for p in body["playlists"]}
    assert set(by_name) == {"드라이브", "새벽"}  # 다른 서버의 플리는 보이지 않는다
    drive = by_name["드라이브"]
    assert drive["mine"] and not by_name["새벽"]["mine"]
    assert drive["owner"] == {"id": str(OWNER), "name": "에반"}
    assert drive["description"] == "출근길에 듣는 노래"
    assert (drive["track_count"], drive["total_seconds"]) == (5, 1000)
    assert (drive["likes"], drive["dislikes"]) == (2, 1)
    assert drive["covers"] == [f"https://i.ytimg.com/{n}.jpg" for n in (1, 2, 3, 4)]
    assert by_name["새벽"]["covers"] == ["https://i.ytimg.com/9.jpg"]

    detail = await (await site.client.get(f"/api/playlists/{mine.id}")).json()
    assert detail["my_vote"] == 0
    assert [t["title"] for t in detail["tracks"]] == ["곡1", "곡2", "곡3", "곡4", "곡5"]
    first = detail["tracks"][0]
    assert first == {
        "position": 1, "title": "곡1", "artist": "가수", "duration": 200,
        "thumbnail": "https://i.ytimg.com/1.jpg", "url": "https://www.youtube.com/watch?v=vid00000001", "video_id": "vid00000001",
    }
    assert (await site.client.get(f"/api/playlists/{theirs.id}")).status == 200


async def test_missing_or_foreign_playlists_are_not_found(site):
    elsewhere, _ = site.store.save_playlist(GUILD + 1, OWNER, "에반", "다른 서버", songs(1))
    await login(site)
    for path in (f"/api/playlists/{elsewhere.id}", "/api/playlists/999", "/api/playlists/abc"):
        response = await site.client.get(path)
        assert response.status == 404, path


# ---------------------------------------------------------------- 만들기 · 고치기 · 지우기

SAME_SITE = {"Origin": URL}


async def test_member_creates_edits_and_deletes_their_own_playlist(site):
    await login(site)
    made = await site.client.post(
        "/api/playlists", json={"name": " 여름밤  산책 ", "description": "밤에 걸으면서 듣기 좋은 노래"}, headers=SAME_SITE
    )
    assert made.status == 201
    body = await made.json()
    assert (body["name"], body["description"], body["mine"], body["tracks"]) == (
        "여름밤 산책", "밤에 걸으면서 듣기 좋은 노래", True, [])
    assert body["owner"] == {"id": str(OWNER), "name": "에반(서버 별명)"}
    playlist_id = body["id"]
    assert site.store.get_playlist(GUILD, "여름밤 산책").owner_id == OWNER  # 봇에서 이름으로 불러올 수 있다

    edited = await site.client.patch(
        f"/api/playlists/{playlist_id}", json={"name": "여름밤", "description": ""}, headers=SAME_SITE
    )
    assert edited.status == 200
    assert ((await edited.json())["name"], site.store.get_playlist_by_id(GUILD, playlist_id).description) == ("여름밤", "")

    gone = await site.client.delete(f"/api/playlists/{playlist_id}", headers=SAME_SITE)
    assert gone.status == 204
    assert site.store.get_playlist_by_id(GUILD, playlist_id) is None
    again = await site.client.delete(f"/api/playlists/{playlist_id}", headers=SAME_SITE)
    assert again.status == 404 and (await again.json())["code"] == "not_found"


async def test_bad_playlist_input_is_refused_with_a_reason(site):
    site.store.create_playlist(GUILD, OTHER, "친구", "새벽")
    await login(site)

    taken = await site.client.post("/api/playlists", json={"name": "새벽"}, headers=SAME_SITE)
    assert taken.status == 409 and (await taken.json())["code"] == "name_taken"

    for payload in ({"name": ""}, {"name": "   "}, {"name": "가" * 41}, {"name": "이름", "description": "가" * 201},
                    {"name": 5}, {"name": "이름", "description": ["목록"]}, ["목록"], "글자"):
        response = await site.client.post("/api/playlists", json=payload, headers=SAME_SITE)
        assert response.status == 400, payload
    broken = await site.client.post(
        "/api/playlists", data=b"{", headers={**SAME_SITE, "Content-Type": "application/json"}
    )
    assert broken.status == 400
    huge = await site.client.post("/api/playlists", json={"name": "이름", "description": "가" * 100_000}, headers=SAME_SITE)
    assert huge.status in (400, 413)
    assert [p.name for p in site.store.list_playlists(GUILD)] == ["새벽"]


async def test_nobody_can_change_someone_elses_playlist(site):
    theirs, _ = site.store.save_playlist(GUILD, OTHER, "친구", "새벽", songs(1, 2, 3))
    elsewhere, _ = site.store.save_playlist(GUILD + 1, OWNER, "에반", "다른 서버", songs(1))
    await login(site)

    attempts = [
        ("patch", f"/api/playlists/{theirs.id}", {"json": {"name": "내 것", "description": ""}}),
        ("delete", f"/api/playlists/{theirs.id}", {}),
        ("delete", f"/api/playlists/{theirs.id}/tracks/1", {}),
    ]
    for method, path, extra in attempts:
        response = await getattr(site.client, method)(path, headers=SAME_SITE, **extra)
        assert response.status == 403 and (await response.json())["code"] == "not_owner", path
    # 내가 만들었어도 다른 서버의 것은 이 대시보드에서 건드릴 수 없다
    for method, path, extra in (
        ("patch", f"/api/playlists/{elsewhere.id}", {"json": {"name": "이름", "description": ""}}),
        ("delete", f"/api/playlists/{elsewhere.id}", {}),
        ("delete", f"/api/playlists/{elsewhere.id}/tracks/1", {}),
    ):
        response = await getattr(site.client, method)(path, headers=SAME_SITE, **extra)
        assert response.status == 404, path

    assert site.store.get_playlist_by_id(GUILD, theirs.id).name == "새벽"
    assert len(site.store.playlist_tracks(theirs.id)) == 3
    assert len(site.store.playlist_tracks(elsewhere.id)) == 1


async def test_owner_removes_a_song_and_stale_screens_are_caught(site):
    mine, _ = site.store.save_playlist(GUILD, OWNER, "에반", "드라이브", songs(1, 2, 3))
    await login(site)

    removed = await site.client.delete(f"/api/playlists/{mine.id}/tracks/2?video=vid00000002", headers=SAME_SITE)
    assert removed.status == 200
    body = await removed.json()
    assert [(t["position"], t["title"]) for t in body["tracks"]] == [(1, "곡1"), (2, "곡3")]
    assert body["track_count"] == 2

    stale = await site.client.delete(f"/api/playlists/{mine.id}/tracks/2?video=vid00000002", headers=SAME_SITE)
    assert stale.status == 409 and (await stale.json())["code"] == "changed"
    for path in (f"/api/playlists/{mine.id}/tracks/9", f"/api/playlists/{mine.id}/tracks/0",
                 f"/api/playlists/{mine.id}/tracks/-1", f"/api/playlists/{mine.id}/tracks/abc"):
        assert (await site.client.delete(path, headers=SAME_SITE)).status == 404, path
    assert [t.title for t in site.store.playlist_tracks(mine.id)] == ["곡1", "곡3"]


async def test_writes_need_login_membership_and_a_same_site_request(site):
    mine, _ = site.store.save_playlist(GUILD, OWNER, "에반", "드라이브", songs(1, 2))
    writes = [
        ("post", "/api/playlists", {"json": {"name": "새 플리"}}),
        ("patch", f"/api/playlists/{mine.id}", {"json": {"name": "바꿈", "description": ""}}),
        ("delete", f"/api/playlists/{mine.id}/tracks/1", {}),
        ("delete", f"/api/playlists/{mine.id}", {}),
    ]
    for method, path, extra in writes:  # 로그인 전
        response = await getattr(site.client, method)(path, headers=SAME_SITE, **extra)
        assert response.status == 401 and (await response.json())["code"] == "login", path

    await login(site)
    for method, path, extra in writes:  # 다른 사이트가 시킨 요청
        for headers in ({"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"}, {}):
            response = await getattr(site.client, method)(path, headers=headers, **extra)
            assert response.status == 403, (path, headers)

    site.members.clear()  # 서버를 나간 뒤
    site.store._db.execute("UPDATE web_sessions SET checked_at = 0")
    for method, path, extra in writes:
        response = await getattr(site.client, method)(path, headers=SAME_SITE, **extra)
        assert response.status == 403 and (await response.json())["code"] == "not_member", path

    assert [p.name for p in site.store.list_playlists(GUILD)] == ["드라이브"]
    assert len(site.store.playlist_tracks(mine.id)) == 2


# ---------------------------------------------------------------- 플레이리스트 고유 번호


async def test_each_playlist_has_its_own_stable_address(site):
    first, _ = site.store.save_playlist(GUILD, OWNER, "에반", "드라이브", songs(1, 2))
    second, _ = site.store.save_playlist(GUILD, OTHER, "친구", "새벽", songs(3))
    elsewhere, _ = site.store.save_playlist(GUILD + 1, OWNER, "에반", "다른 서버", songs(4))
    await login(site)
    listing = (await (await site.client.get("/api/playlists")).json())["playlists"]
    codes = {p["name"]: p["code"] for p in listing}
    assert len(set(codes.values())) == 2 and all(PLAYLIST_CODE.fullmatch(code) for code in codes.values())

    detail = await (await site.client.get(f"/api/playlists/{codes['드라이브']}")).json()
    assert (detail["id"], detail["name"], len(detail["tracks"])) == (first.id, "드라이브", 2)
    assert (await (await site.client.get(f"/api/playlists/{codes['새벽']}")).json())["id"] == second.id

    # 이름을 고치거나 곡을 다시 저장해도 주소는 그대로다
    await site.client.patch(f"/api/playlists/{first.id}", json={"name": "퇴근길", "description": ""}, headers=SAME_SITE)
    assert (await (await site.client.get(f"/api/playlists/{codes['드라이브']}")).json())["name"] == "퇴근길"

    # 다른 서버의 것, 없는 것, 이상한 값은 찾을 수 없다
    for wanted in (playlist_code(GUILD + 1, elsewhere.id), playlist_code(GUILD, 999), "PLabc", "PL" + "a" * 13, "x"):
        missing = await site.client.get(f"/api/playlists/{wanted}")
        assert missing.status == 404 and (await missing.json())["code"] == "not_found", wanted


async def test_playlist_codes_do_not_collide_or_change():
    codes = {playlist_code(GUILD, n) for n in range(1, 5001)}
    assert len(codes) == 5000
    assert playlist_code(1000, 3) == playlist_code(1000, 3) != playlist_code(1001, 3)
    assert playlist_code(1000, 3) == "PLfmJAhVuJaNjZ"  # 바뀌면 이미 나눈 링크가 모두 깨진다


async def test_old_addresses_lead_to_the_new_ones(site):
    mine, _ = site.store.save_playlist(GUILD, OWNER, "에반", "드라이브", songs(1))
    moved = await site.client.get(f"/playlist/{mine.id}", allow_redirects=False)
    assert moved.status == 302 and moved.headers["Location"] == f"/playlist?list={playlist_code(GUILD, mine.id)}"
    library = await site.client.get("/mine", allow_redirects=False)
    assert library.status == 302 and library.headers["Location"] == "/library"


async def test_playlist_by_code_needs_login(site):
    mine, _ = site.store.save_playlist(GUILD, OWNER, "에반", "드라이브", songs(1))
    refused = await site.client.get(f"/api/playlists/{playlist_code(GUILD, mine.id)}")
    assert refused.status == 401


# ---------------------------------------------------------------- 로그인 뒤 보려던 화면으로


async def test_login_returns_to_the_page_that_was_asked_for(site):
    start = await site.client.get("/auth/login", params={"next": "/playlist?list=PLabcdefABC123"}, allow_redirects=False)
    state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]
    back = await site.client.get(f"/auth/callback?code=abc&state={state}", allow_redirects=False)
    assert back.status == 302 and back.headers["Location"] == "/playlist?list=PLabcdefABC123"

    # 그다음 로그인은 다시 홈으로 간다(지난 주소가 남지 않는다)
    again = await login(site)
    assert again.headers["Location"] == "/"


async def test_login_never_sends_people_to_another_site(site):
    for wanted in ("https://evil.example", "//evil.example", "/\\evil.example", "/playlist/1/../../x",
                   "/search?q=<b>", "/search?q=x\r\nSet-Cookie:a=b", "/searchx?q=1", "//search?q=1", "/search",
                   "/playlist?list=PLabcdefABC123&x=1", "/playlist?list=PL../../abc12", "/library/../x",
                   "/auth/logout", "/api/me", "/mine?x=1", "/playlist/1#x", "javascript:alert(1)", ""):
        start = await site.client.get("/auth/login", params={"next": wanted}, allow_redirects=False)
        state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]
        back = await site.client.get(f"/auth/callback?code=abc&state={state}", allow_redirects=False)
        assert back.headers["Location"] == "/", wanted
    # 누가 쿠키를 직접 바꿔 넣어도 마찬가지다
    start = await site.client.get("/auth/login", allow_redirects=False)
    state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]
    back = await site.client.get(
        f"/auth/callback?code=abc&state={state}", allow_redirects=False,
        headers={"Cookie": f"hq_oauth_state={state}; hq_next=https://evil.example"},
    )
    assert back.headers["Location"] in ("/", "/?login=failed")


async def test_login_returns_to_a_search(site):
    wanted = "/search?q=%EC%95%85%EB%AE%A4&type=albums&list=PLabcdefABC123"
    start = await site.client.get("/auth/login", params={"next": wanted}, allow_redirects=False)
    state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]
    back = await site.client.get(f"/auth/callback?code=abc&state={state}", allow_redirects=False)
    place = urlsplit(back.headers["Location"])
    assert place.path == "/search" and parse_qs(place.query) == parse_qs(urlsplit(wanted).query)


# ---------------------------------------------------------------- 표지 사진

JPEG = b"\xff\xd8\xff\xe0" + b"j" * 300
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 300
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"w" * 300


def cover_files(site):
    folder = site.bot.config.data_dir / "covers"
    return sorted(path.name for path in folder.iterdir()) if folder.is_dir() else []


async def test_owner_uploads_replaces_and_resets_a_cover(site):
    mine, _ = site.store.save_playlist(GUILD, OWNER, "에반", "드라이브", songs(1, 2))
    await login(site)
    assert (await (await site.client.get(f"/api/playlists/{mine.id}")).json())["cover"] is None

    first = await site.client.put(f"/api/playlists/{mine.id}/cover", data=JPEG, headers=SAME_SITE)
    assert first.status == 200
    address = (await first.json())["cover"]
    assert address.startswith(f"/covers/{mine.id}-") and address.endswith(".jpg")
    shown = await site.client.get(address)
    assert shown.status == 200 and await shown.read() == JPEG
    assert shown.headers["Content-Type"] == "image/jpeg" and shown.headers["X-Content-Type-Options"] == "nosniff"
    listing = (await (await site.client.get("/api/playlists")).json())["playlists"][0]
    assert listing["cover"] == address and listing["covers"]  # 곡 표지는 그대로 남아 있다

    # 보낸 쪽이 적은 종류가 아니라 실제 내용으로 종류를 정한다. 새 사진을 올리면 예전 파일은 지운다.
    second = await site.client.put(
        f"/api/playlists/{mine.id}/cover", data=PNG, headers={**SAME_SITE, "Content-Type": "image/jpeg"}
    )
    newer = (await second.json())["cover"]
    assert newer.endswith(".png") and newer != address
    assert (await site.client.get(newer)).headers["Content-Type"] == "image/png"
    assert (await site.client.get(address)).status == 404
    assert cover_files(site) == [newer.rsplit("/", 1)[1]]
    assert (await (await site.client.put(f"/api/playlists/{mine.id}/cover", data=WEBP, headers=SAME_SITE)).json())[
        "cover"].endswith(".webp")

    reset = await site.client.delete(f"/api/playlists/{mine.id}/cover", headers=SAME_SITE)
    assert reset.status == 200 and (await reset.json())["cover"] is None
    assert cover_files(site) == []


async def test_only_real_small_images_are_accepted(site):
    mine, _ = site.store.save_playlist(GUILD, OWNER, "에반", "드라이브", songs(1))
    await login(site)
    path = f"/api/playlists/{mine.id}/cover"
    for data in (b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>", b"<html><script>alert(1)</script>",
                 b"GIF89a" + b"g" * 100, b"", b"\xff\xd8", b"RIFF\x00\x00\x00\x00WAVEfmt "):
        refused = await site.client.put(path, data=data, headers={**SAME_SITE, "Content-Type": "image/jpeg"})
        assert refused.status == 400 and (await refused.json())["code"] == "not_image", data[:12]
    huge = await site.client.put(path, data=JPEG + b"x" * (2 * 1024 * 1024), headers=SAME_SITE)
    assert huge.status == 400 and (await huge.json())["code"] == "too_big"
    assert cover_files(site) == [] and site.store.get_playlist_by_id(GUILD, mine.id).cover is None


async def test_covers_are_for_members_and_changes_are_for_the_owner(site):
    theirs, _ = site.store.save_playlist(GUILD, OTHER, "친구", "새벽", songs(1))
    site.members[OTHER] = MemberInfo("친구", None)
    await login(site)

    for method in ("put", "delete"):
        extra = {"data": JPEG} if method == "put" else {}
        refused = await getattr(site.client, method)(f"/api/playlists/{theirs.id}/cover", headers=SAME_SITE, **extra)
        assert refused.status == 403 and (await refused.json())["code"] == "not_owner"
        outside = await getattr(site.client, method)(f"/api/playlists/{theirs.id}/cover", headers={}, **extra)
        assert outside.status == 403
    assert cover_files(site) == []

    # 주인이 올린 표지: 멤버는 볼 수 있고, 로그아웃하면 볼 수 없다
    name = f"{theirs.id}-0123456789ab.jpg"
    folder = site.bot.config.data_dir / "covers"
    folder.mkdir()
    (folder / name).write_bytes(JPEG)
    site.store.set_playlist_cover(GUILD, theirs.id, OTHER, name)
    assert (await site.client.get(f"/covers/{name}")).status == 200
    for bad in ("../bot.sqlite3", "..%2Fbot.sqlite3", f"{theirs.id}-0123456789ab.svg", "nope.jpg", name + ".tmp"):
        assert (await site.client.get(f"/covers/{bad}")).status == 404, bad
    await site.client.post("/auth/logout", headers=SAME_SITE)
    assert (await site.client.get(f"/covers/{name}")).status == 401


async def test_cover_files_do_not_outlive_their_playlist(site):
    mine, _ = site.store.save_playlist(GUILD, OWNER, "에반", "드라이브", songs(1))
    other, _ = site.store.save_playlist(GUILD, OWNER, "에반", "새벽", songs(2))
    await login(site)
    for playlist in (mine, other):
        await site.client.put(f"/api/playlists/{playlist.id}/cover", data=JPEG, headers=SAME_SITE)
    assert len(cover_files(site)) == 2

    await site.client.delete(f"/api/playlists/{mine.id}", headers=SAME_SITE)  # 대시보드에서 지움
    assert len(cover_files(site)) == 1 and cover_files(site)[0].startswith(f"{other.id}-")

    # 디스코드에서 지운 플레이리스트의 표지는 다음에 대시보드가 켜질 때 치운다
    site.store.delete_playlist(GUILD, other.id, OWNER)
    (site.bot.config.data_dir / "covers" / "남의파일.txt").write_text("치워질 파일")
    create_app(site.bot, oauth=site.oauth, member_lookup=site.lookup)
    assert cover_files(site) == []


# ---------------------------------------------------------------- 그 밖


def test_default_avatars_follow_discord_rules():
    assert avatar_url({"id": "175928847299117063", "avatar": None}).startswith("https://cdn.discordapp.com/embed/avatars/")
    assert avatar_url({"id": "1", "avatar": "a_123"}).endswith("/a_123.gif?size=128")


def test_old_database_files_are_upgraded(tmp_path):
    path = tmp_path / "bot.sqlite3"
    old = sqlite3.connect(path)
    old.executescript(
        """
        CREATE TABLE playlists (
            id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, owner_id INTEGER NOT NULL,
            owner_name TEXT, name TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
            UNIQUE (guild_id, name)
        );
        INSERT INTO playlists (guild_id, owner_id, owner_name, name, created_at, updated_at)
        VALUES (1, 42, '에반', '예전 플리', 0, 0);
        """
    )
    old.commit()
    old.close()

    store = Store(path)
    playlist = store.get_playlist(1, "예전 플리")
    assert playlist.description == "" and playlist.likes == 0
    store.close()


def test_dashboard_settings_are_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("DEV_GUILD_ID", "123")
    monkeypatch.setenv("DASHBOARD_DOMAIN", "https://music.example.com/")
    monkeypatch.delenv("DASHBOARD_URL", raising=False)
    monkeypatch.delenv("DASHBOARD_GUILD_ID", raising=False)
    monkeypatch.delenv("DISCORD_CLIENT_SECRET", raising=False)
    config = Config.from_env()
    assert config.dashboard_url == "https://music.example.com"
    assert config.dashboard_guild_id == 123  # 따로 정하지 않으면 DEV_GUILD_ID
    assert config.dashboard_problems() == ["DISCORD_CLIENT_SECRET 이 비어 있습니다"]

    monkeypatch.setenv("DASHBOARD_URL", "http://music.example.com")
    with pytest.raises(RuntimeError, match="https"):
        Config.from_env()

    monkeypatch.delenv("DASHBOARD_URL")
    monkeypatch.delenv("DASHBOARD_DOMAIN")
    assert Config.from_env().dashboard_enabled is False
