"""대시보드 웹 서버(aiohttp): 로그인, 서버 멤버 확인, 플레이리스트 API, 화면 파일."""

from __future__ import annotations

import logging
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Iterator
from urllib.parse import urlsplit

import discord
from aiohttp import web
from yarl import URL

from ..models import Track
from ..store import (
    PLAYLIST_DESCRIPTION_MAX,
    PLAYLIST_NAME_MAX,
    Playlist,
    PlaylistConflict,
    PlaylistError,
    PlaylistForbidden,
    PlaylistNameTaken,
    PlaylistNotFound,
    WebSession,
)
from .discord_oauth import DiscordOAuth, OAuthError, avatar_url

if TYPE_CHECKING:
    from ..bot import HQBot

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
SESSION_COOKIE = "hq_session"
STATE_COOKIE = "hq_oauth_state"
MEMBER_RECHECK_SECONDS = 10 * 60  # 서버를 나간 사람은 이 시간 안에 접근이 막힌다
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
MAX_BODY_BYTES = 64 * 1024  # 대시보드가 받는 요청은 짧은 글자뿐이다
FONT_STYLES = "https://fonts.googleapis.com"
FONT_FILES = "https://fonts.gstatic.com"

CSP = "; ".join(
    [
        "default-src 'self'",
        "img-src 'self' data: https://i.ytimg.com https://*.googleusercontent.com https://*.ggpht.com "
        "https://cdn.discordapp.com https://i.scdn.co",
        f"style-src 'self' {FONT_STYLES}",
        f"font-src 'self' {FONT_FILES}",
        "script-src 'self'",
        "connect-src 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        "form-action 'self'",
    ]
)


class BotNotReady(Exception):
    """봇이 아직 디스코드에 연결되지 않아 멤버를 확인할 수 없음."""


@dataclass(frozen=True)
class MemberInfo:
    display_name: str
    avatar_url: str | None


# 사용자 ID → 서버 멤버 정보(멤버가 아니면 None). 봇이 준비되지 않았으면 BotNotReady.
MemberLookup = Callable[[int], Awaitable[MemberInfo | None]]


def bot_member_lookup(bot: "HQBot") -> MemberLookup:
    async def lookup(user_id: int) -> MemberInfo | None:
        guild = bot.get_guild(bot.config.dashboard_guild_id or 0)
        if guild is None:
            raise BotNotReady
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.NotFound:
                return None
            except discord.HTTPException as exc:
                raise BotNotReady from exc
        return MemberInfo(member.display_name, member.display_avatar.url)

    return lookup


class Dashboard:
    def __init__(self, bot: "HQBot", oauth: DiscordOAuth, member_lookup: MemberLookup) -> None:
        self.bot = bot
        self.config = bot.config
        self.store = bot.store
        self.oauth = oauth
        self.lookup = member_lookup
        self.guild_id = bot.config.dashboard_guild_id or 0
        self.secure = (bot.config.dashboard_url or "").startswith("https://")
        parts = urlsplit(bot.config.dashboard_url or "")
        self.origin = f"{parts.scheme}://{parts.netloc}"

    # ------------------------------------------------------------- helpers

    def _set_cookie(self, response: web.StreamResponse, name: str, value: str, max_age: int, path: str = "/") -> None:
        response.set_cookie(
            name, value, max_age=max_age, path=path, httponly=True, secure=self.secure, samesite="Lax"
        )

    async def session(self, request: web.Request) -> tuple[str | None, WebSession | None]:
        """요청의 로그인 상태. 서버 멤버인지는 일정 시간마다 다시 확인한다."""
        token = request.cookies.get(SESSION_COOKIE)
        session = self.store.get_session(token)
        if session is None or token is None:
            return None, None
        if time.time() - session.checked_at > MEMBER_RECHECK_SECONDS:
            try:
                info = await self.lookup(session.user_id)
            except BotNotReady:
                return token, session  # 확인할 수 없으면 지난 결과를 그대로 쓴다
            self.store.update_session_member(
                token, info is not None, info.display_name if info else None, info.avatar_url if info else None
            )
            session = self.store.get_session(token)
        return token, session

    async def member_session(self, request: web.Request) -> WebSession:
        _, session = await self.session(request)
        if session is None:
            raise json_error(401, "로그인이 필요합니다.", "login")
        if not session.member:
            raise json_error(403, "이 서버 멤버만 이용할 수 있습니다.", "not_member")
        return session

    def guild_info(self) -> dict[str, Any]:
        guild = self.bot.get_guild(self.guild_id)
        if guild is None:
            return {"name": None, "icon": None}
        return {"name": guild.name, "icon": guild.icon.url if guild.icon else None}

    def playlist_json(self, playlist: Playlist, viewer: WebSession, covers: list[str]) -> dict[str, Any]:
        return {
            "id": playlist.id,
            "name": playlist.name,
            "description": playlist.description,
            "owner": {"id": str(playlist.owner_id), "name": playlist.owner_name},
            "mine": playlist.owner_id == viewer.user_id,
            "track_count": playlist.track_count,
            "total_seconds": playlist.total_seconds,
            "updated_at": playlist.updated_at,
            "likes": playlist.likes,
            "dislikes": playlist.dislikes,
            "covers": covers,
        }

    @staticmethod
    def track_json(position: int, track: Track) -> dict[str, Any]:
        return {
            "position": position,
            "title": track.title,
            "artist": track.artist,
            "duration": track.duration,
            "thumbnail": track.thumbnail,
            "url": track.url,
            "video_id": track.video_id,
        }

    # -------------------------------------------------------------- pages

    async def index(self, request: web.Request) -> web.StreamResponse:
        response = web.FileResponse(STATIC_DIR / "index.html")
        response.headers["Cache-Control"] = "no-cache"
        return response

    # --------------------------------------------------------------- auth

    async def login(self, request: web.Request) -> web.StreamResponse:
        state = secrets.token_urlsafe(24)
        # 만든 주소를 그대로 보낸다(aiohttp 가 다시 정리하면서 인코딩을 바꾸지 않도록).
        response = web.HTTPFound(URL(self.oauth.authorize_url(state), encoded=True))
        self._set_cookie(response, STATE_COOKIE, state, max_age=600, path="/auth")
        return response

    async def callback(self, request: web.Request) -> web.StreamResponse:
        expected = request.cookies.get(STATE_COOKIE, "")
        state = request.query.get("state", "")
        code = request.query.get("code")
        if request.query.get("error"):
            return self._finish_login("cancelled")
        if not code or not expected or not secrets.compare_digest(state, expected):
            return self._finish_login("failed")

        try:
            access_token = await self.oauth.exchange_code(code)
            user = await self.oauth.fetch_user(access_token)
        except OAuthError as exc:
            log.warning("대시보드 로그인 실패: %s", exc)
            return self._finish_login("failed")

        user_id = int(user["id"])
        try:
            info = await self.lookup(user_id)
        except BotNotReady:
            return self._finish_login("not_ready")
        user_name = str(user.get("username") or user_id)
        display = info.display_name if info else str(user.get("global_name") or user_name)
        token = self.store.create_session(
            user_id, user_name, display, info.avatar_url if info else avatar_url(user), info is not None
        )
        log.info("대시보드 로그인: %s (%s)%s", display, user_id, "" if info else " — 서버 멤버 아님")
        response = self._finish_login(None)
        self._set_cookie(response, SESSION_COOKIE, token, max_age=30 * 24 * 3600)
        return response

    def _finish_login(self, problem: str | None) -> web.HTTPFound:
        response = web.HTTPFound("/" if problem is None else f"/?login={problem}")
        response.del_cookie(STATE_COOKIE, path="/auth")
        return response

    async def logout(self, request: web.Request) -> web.StreamResponse:
        self.store.delete_session(request.cookies.get(SESSION_COOKIE))
        response = web.Response(status=204)
        response.del_cookie(SESSION_COOKIE, path="/")
        return response

    # ---------------------------------------------------------------- api

    async def me(self, request: web.Request) -> web.StreamResponse:
        _, session = await self.session(request)
        if session is None:
            return web.json_response({"logged_in": False, "guild": self.guild_info()})
        return web.json_response(
            {
                "logged_in": True,
                "member": session.member,
                "user": {"id": str(session.user_id), "name": session.display_name, "avatar": session.avatar_url},
                "guild": self.guild_info(),
            }
        )

    async def playlists(self, request: web.Request) -> web.StreamResponse:
        viewer = await self.member_session(request)
        playlists = self.store.list_playlists(self.guild_id)
        covers = self.store.playlist_covers([p.id for p in playlists])
        return web.json_response(
            {"playlists": [self.playlist_json(p, viewer, covers[p.id]) for p in playlists]}
        )

    @staticmethod
    def _number(request: web.Request, name: str) -> int:
        text = request.match_info[name]
        if not text.isascii() or not text.isdigit() or len(text) > 18:
            raise json_error(404, "플레이리스트를 찾을 수 없습니다.", "not_found")
        return int(text)

    def detail_json(self, playlist: Playlist, viewer: WebSession) -> dict[str, Any]:
        tracks = self.store.playlist_tracks(playlist.id)
        body = self.playlist_json(playlist, viewer, self.store.playlist_covers([playlist.id])[playlist.id])
        body["my_vote"] = self.store.my_vote(playlist.id, viewer.user_id)
        body["tracks"] = [self.track_json(i, t) for i, t in enumerate(tracks, start=1)]
        return body

    async def playlist(self, request: web.Request) -> web.StreamResponse:
        viewer = await self.member_session(request)
        playlist = self.store.get_playlist_by_id(self.guild_id, self._number(request, "playlist_id"))
        if playlist is None:
            raise json_error(404, "플레이리스트를 찾을 수 없습니다.", "not_found")
        return web.json_response(self.detail_json(playlist, viewer))

    @staticmethod
    async def _text_fields(request: web.Request) -> tuple[str, str]:
        """요청에 담긴 제목과 설명. 길이는 저장할 때 다시 확인한다."""
        try:
            body = await request.json()
        except Exception:  # 잘못된 JSON, 너무 큰 본문 등
            raise json_error(400, "요청을 읽을 수 없습니다.") from None
        if not isinstance(body, dict):
            raise json_error(400, "요청을 읽을 수 없습니다.")
        name = body.get("name", "")
        description = body.get("description", "")
        if not isinstance(name, str) or not isinstance(description, str):
            raise json_error(400, "제목과 설명은 글자여야 합니다.")
        if len(name) > PLAYLIST_NAME_MAX * 4 or len(description) > PLAYLIST_DESCRIPTION_MAX * 4:
            raise json_error(400, "제목이나 설명이 너무 깁니다.")
        return name, description

    async def create_playlist(self, request: web.Request) -> web.StreamResponse:
        viewer = await self.member_session(request)
        name, description = await self._text_fields(request)
        with playlist_errors():
            playlist = self.store.create_playlist(
                self.guild_id, viewer.user_id, viewer.display_name, name, description
            )
        log.info("대시보드: %s 님이 플레이리스트 '%s' 을(를) 만듦", viewer.display_name, playlist.name)
        return web.json_response(self.detail_json(playlist, viewer), status=201)

    async def update_playlist(self, request: web.Request) -> web.StreamResponse:
        viewer = await self.member_session(request)
        playlist_id = self._number(request, "playlist_id")
        name, description = await self._text_fields(request)
        with playlist_errors():
            playlist = self.store.update_playlist(
                self.guild_id, playlist_id, viewer.user_id, name=name, description=description
            )
        return web.json_response(self.detail_json(playlist, viewer))

    async def delete_playlist(self, request: web.Request) -> web.StreamResponse:
        viewer = await self.member_session(request)
        playlist_id = self._number(request, "playlist_id")
        with playlist_errors():
            # 대시보드에서는 서버 관리자라도 남의 플레이리스트를 지울 수 없다.
            playlist = self.store.delete_playlist(self.guild_id, playlist_id, viewer.user_id)
        log.info("대시보드: %s 님이 플레이리스트 '%s' 을(를) 지움", viewer.display_name, playlist.name)
        return web.Response(status=204)

    async def remove_track(self, request: web.Request) -> web.StreamResponse:
        viewer = await self.member_session(request)
        playlist_id = self._number(request, "playlist_id")
        position = self._number(request, "position")
        video_id = request.query.get("video")
        with playlist_errors():
            playlist = self.store.remove_playlist_track(
                self.guild_id, playlist_id, viewer.user_id, position, video_id=video_id
            )
        return web.json_response(self.detail_json(playlist, viewer))


def json_error(status: int, message: str, code: str | None = None) -> web.HTTPException:
    """화면이 읽을 수 있는 오류. code 는 화면이 자기 말투로 바꿔 보여줄 때 쓴다."""
    error_class = {
        400: web.HTTPBadRequest, 401: web.HTTPUnauthorized, 403: web.HTTPForbidden, 404: web.HTTPNotFound,
        409: web.HTTPConflict,
    }
    body = {"error": message} if code is None else {"error": message, "code": code}
    return error_class.get(status, web.HTTPInternalServerError)(
        text=web.json_response(body).text, content_type="application/json"
    )


@contextmanager
def playlist_errors() -> Iterator[None]:
    """저장소가 거절한 이유를 알맞은 응답으로 바꾼다."""
    try:
        yield
    except PlaylistNotFound as exc:
        raise json_error(404, str(exc), "not_found") from None
    except PlaylistForbidden as exc:
        raise json_error(403, str(exc), "not_owner") from None
    except PlaylistNameTaken as exc:
        raise json_error(409, str(exc), "name_taken") from None
    except PlaylistConflict as exc:
        raise json_error(409, str(exc), "changed") from None
    except PlaylistError as exc:
        raise json_error(400, str(exc)) from None


def security_middleware(origin: str) -> Callable:
    @web.middleware
    async def middleware(request: web.Request, handler: Callable) -> web.StreamResponse:
        # 다른 사이트에서 보낸 쓰기 요청(CSRF)을 막는다.
        if request.method not in SAFE_METHODS:
            sent_from = request.headers.get("Origin")
            if sent_from is None:
                same_site = request.headers.get("Sec-Fetch-Site") == "same-origin"
            else:
                same_site = sent_from == origin
            if not same_site:
                raise json_error(403, "허용되지 않은 요청입니다.")
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            response = exc
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if request.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        elif request.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-cache")  # 업데이트하면 바로 새 화면이 보이게
        if isinstance(response, web.HTTPException):
            raise response
        return response

    return middleware


def create_app(
    bot: "HQBot",
    *,
    oauth: DiscordOAuth | None = None,
    member_lookup: MemberLookup | None = None,
) -> web.Application:
    config = bot.config
    oauth = oauth or DiscordOAuth(
        session=lambda: bot.session,  # type: ignore[arg-type, return-value]
        client_id=lambda: config.discord_client_id or bot.application_id,
        client_secret=config.discord_client_secret or "",
        redirect_uri=f"{config.dashboard_url}/auth/callback",
    )
    dashboard = Dashboard(bot, oauth, member_lookup or bot_member_lookup(bot))

    app = web.Application(middlewares=[security_middleware(dashboard.origin)], client_max_size=MAX_BODY_BYTES)
    app.router.add_get("/", dashboard.index)
    app.router.add_get("/auth/login", dashboard.login)
    app.router.add_get("/auth/callback", dashboard.callback)
    app.router.add_post("/auth/logout", dashboard.logout)
    app.router.add_get("/api/me", dashboard.me)
    app.router.add_get("/api/playlists", dashboard.playlists)
    app.router.add_post("/api/playlists", dashboard.create_playlist)
    app.router.add_get("/api/playlists/{playlist_id}", dashboard.playlist)
    app.router.add_patch("/api/playlists/{playlist_id}", dashboard.update_playlist)
    app.router.add_delete("/api/playlists/{playlist_id}", dashboard.delete_playlist)
    app.router.add_delete("/api/playlists/{playlist_id}/tracks/{position}", dashboard.remove_track)
    app.router.add_static("/static/", STATIC_DIR, append_version=True)
    return app
