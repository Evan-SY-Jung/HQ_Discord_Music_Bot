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
from hqbot.web.app import BotNotReady, MemberInfo, create_app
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
    assert page.status == 200 and "<title>HQ Music</title>" in await page.text()
    for asset in ("/static/app.js", "/static/app.css"):
        assert (await site.client.get(asset)).status == 200

    me = await (await site.client.get("/api/me")).json()
    assert me == {"logged_in": False, "guild": {"name": "우리 서버", "icon": None}}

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
        "thumbnail": "https://i.ytimg.com/1.jpg", "url": "https://www.youtube.com/watch?v=vid00000001",
    }
    assert (await site.client.get(f"/api/playlists/{theirs.id}")).status == 200


async def test_missing_or_foreign_playlists_are_not_found(site):
    elsewhere, _ = site.store.save_playlist(GUILD + 1, OWNER, "에반", "다른 서버", songs(1))
    await login(site)
    for path in (f"/api/playlists/{elsewhere.id}", "/api/playlists/999", "/api/playlists/abc"):
        response = await site.client.get(path)
        assert response.status == 404, path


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
