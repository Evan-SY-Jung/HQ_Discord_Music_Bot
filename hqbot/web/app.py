"""대시보드 웹 서버(aiohttp): 로그인, 서버 멤버 확인, 플레이리스트 API, 화면 파일."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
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
from .. import store as storage
from ..store import Playlist, PlaylistError, WebSession
from .discord_oauth import DiscordOAuth, OAuthError, avatar_url
from .search import KINDS, MusicSearch, SearchFailed, TooManySearches, clean_query

if TYPE_CHECKING:
    from ..bot import HQBot

# Some v4 installations have the original read-only dashboard store.
# Never import or register editing APIs on those deployments.
READ_ONLY = not hasattr(storage, "PLAYLIST_DESCRIPTION_MAX")
if not READ_ONLY:
    from ..store import (
        PLAYLIST_DESCRIPTION_MAX, PLAYLIST_NAME_MAX, PLAYLIST_TRACK_MAX,
        PlaylistConflict, PlaylistForbidden, PlaylistNameTaken, PlaylistNotFound,
    )

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
if READ_ONLY:
    # The v4 runner stages into /tmp. Keep the installed base image's UI.
    base_static = Path("/app/hqbot/web/static")
    if (base_static / "index.html").is_file():
        STATIC_DIR = base_static
# 로그인 버튼에 넣을 디스코드 아이콘. 디스코드가 배포하는 공식 파일을 이 자리에 두면 버튼에 나타난다.
DISCORD_MARK = STATIC_DIR / "discord-mark.svg"
SESSION_COOKIE = "hq_session"
STATE_COOKIE = "hq_oauth_state"
MEMBER_RECHECK_SECONDS = 10 * 60  # 서버를 나간 사람은 이 시간 안에 접근이 막힌다
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
MAX_BODY_BYTES = 64 * 1024  # 표지 사진을 뺀 나머지 요청은 짧은 글자뿐이다
MAX_COVER_BYTES = 2 * 1024 * 1024  # 화면에서 줄여서 보내므로 보통 100KB 안팎이다
COVER_NAME = re.compile(r"\d{1,18}-[0-9a-f]{12}\.(?:jpg|png|webp)")
COVER_TYPES = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
PLAYLIST_CODE = re.compile(r"PL[0-9A-Za-z]{12}")
VIDEO_ID = re.compile(r"[0-9A-Za-z_-]{11}")
PAGE_PATH = re.compile(r"/(?:library|playlist\?list=PL[0-9A-Za-z]{12}|search\?[0-9A-Za-z%=&+._~-]{1,900})?")  # 로그인 뒤 돌아갈 수 있는 화면
NEXT_COOKIE = "hq_next"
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


CODE_LETTERS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def playlist_code(guild_id: int, playlist_id: int) -> str:
    """플레이리스트 주소에 쓰는 고유 번호(예: PLx3Kd9…).

    번호에서 계산해 내므로 따로 저장하지 않고, 같은 플레이리스트는 언제나 같은 값이 나온다.
    주소를 보기 좋게 하려는 것이지 비밀이 아니다. 볼 수 있는지는 로그인과 서버 멤버 확인이 정한다.
    """
    digest = hmac.new(b"muzip playlist address", f"{guild_id}:{playlist_id}".encode(), hashlib.sha256).digest()
    number = int.from_bytes(digest, "big")
    letters = []
    for _ in range(12):
        number, rest = divmod(number, len(CODE_LETTERS))
        letters.append(CODE_LETTERS[rest])
    return "PL" + "".join(letters)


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
    def __init__(self, bot: "HQBot", oauth: DiscordOAuth, member_lookup: MemberLookup, music: MusicSearch) -> None:
        self.bot = bot
        self.config = bot.config
        self.store = bot.store
        self.oauth = oauth
        self.lookup = member_lookup
        self.music = music
        self.guild_id = bot.config.dashboard_guild_id or 0
        self.secure = (bot.config.dashboard_url or "").startswith("https://")
        parts = urlsplit(bot.config.dashboard_url or "")
        self.origin = f"{parts.scheme}://{parts.netloc}"
        self.covers_dir = Path(bot.config.data_dir) / "covers"
        if not READ_ONLY:
            self.sweep_covers()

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
            **({} if READ_ONLY else {"code": playlist_code(playlist.guild_id, playlist.id)}),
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
            **({} if READ_ONLY else {"cover": f"/covers/{playlist.cover}" if playlist.cover else None}),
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
            **({} if READ_ONLY else {"video_id": track.video_id}),
        }

    # -------------------------------------------------------------- pages

    async def index(self, request: web.Request) -> web.StreamResponse:
        response = web.FileResponse(STATIC_DIR / "index.html")
        response.headers["Cache-Control"] = "no-cache"
        return response

    async def old_library(self, request: web.Request) -> web.StreamResponse:
        raise web.HTTPFound("/library")

    async def old_playlist(self, request: web.Request) -> web.StreamResponse:
        """예전 주소(/playlist/3)를 새 주소로 넘긴다. 있는 번호인지는 알려 주지 않는다."""
        code = playlist_code(self.guild_id, int(request.match_info["playlist_id"]))
        raise web.HTTPFound(f"/playlist?list={code}")

    # --------------------------------------------------------------- auth

    async def login(self, request: web.Request) -> web.StreamResponse:
        state = secrets.token_urlsafe(24)
        # 만든 주소를 그대로 보낸다(aiohttp 가 다시 정리하면서 인코딩을 바꾸지 않도록).
        response = web.HTTPFound(URL(self.oauth.authorize_url(state), encoded=True))
        self._set_cookie(response, STATE_COOKIE, state, max_age=600, path="/auth")
        # 로그인 전에 보려던 화면. 이 사이트의 정해진 화면 주소만 받는다(다른 사이트로 보내는 데 쓰이지 않도록).
        wanted = request.query.get("next", "")
        if PAGE_PATH.fullmatch(wanted) and wanted != "/":
            self._set_cookie(response, NEXT_COOKIE, wanted, max_age=600, path="/auth")
        else:
            response.del_cookie(NEXT_COOKIE, path="/auth")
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
        wanted = request.cookies.get(NEXT_COOKIE, "")
        response = self._finish_login(None, wanted if PAGE_PATH.fullmatch(wanted) else "/")
        self._set_cookie(response, SESSION_COOKIE, token, max_age=30 * 24 * 3600)
        return response

    def _finish_login(self, problem: str | None, page: str = "/") -> web.HTTPFound:
        response = web.HTTPFound(page if problem is None else f"/?login={problem}")
        response.del_cookie(STATE_COOKIE, path="/auth")
        response.del_cookie(NEXT_COOKIE, path="/auth")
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
            return web.json_response(
                {"logged_in": False, "guild": self.guild_info(),
                 **({} if READ_ONLY else {"discord_mark": DISCORD_MARK.is_file()})}
            )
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
        wanted = request.match_info["playlist_id"]
        if PLAYLIST_CODE.fullmatch(wanted):  # 주소에 적힌 고유 번호로 찾기
            playlist = next(
                (p for p in self.store.list_playlists(self.guild_id) if playlist_code(p.guild_id, p.id) == wanted), None
            )
        else:
            playlist = self.store.get_playlist_by_id(self.guild_id, self._number(request, "playlist_id"))
        if playlist is None:
            raise json_error(404, "플레이리스트를 찾을 수 없습니다.", "not_found")
        return web.json_response(self.detail_json(playlist, viewer))

    @staticmethod
    async def _json_object(request: web.Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:  # 잘못된 JSON, 너무 큰 본문 등
            raise json_error(400, "요청을 읽을 수 없습니다.") from None
        if not isinstance(body, dict):
            raise json_error(400, "요청을 읽을 수 없습니다.")
        return body

    @staticmethod
    async def _text_fields(request: web.Request) -> tuple[str, str]:
        """요청에 담긴 제목과 설명. 길이는 저장할 때 다시 확인한다."""
        body = await Dashboard._json_object(request)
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
        self.remove_cover_file(playlist.cover)
        log.info("대시보드: %s 님이 플레이리스트 '%s' 을(를) 지움", viewer.display_name, playlist.name)
        return web.Response(status=204)

    # ------------------------------------------------------------- covers

    def remove_cover_file(self, name: str | None) -> None:
        if name and COVER_NAME.fullmatch(name):
            (self.covers_dir / name).unlink(missing_ok=True)

    def sweep_covers(self) -> None:
        """어느 플레이리스트도 쓰지 않는 표지 파일을 지운다(디스코드에서 플레이리스트를 지운 경우 등)."""
        if not self.covers_dir.is_dir():
            return
        used = self.store.cover_files()
        for path in self.covers_dir.iterdir():
            if path.is_file() and path.name not in used:
                path.unlink(missing_ok=True)

    @staticmethod
    def image_extension(data: bytes) -> str | None:
        """파일 앞부분으로 사진 종류를 알아낸다. 보낸 쪽이 적은 종류는 믿지 않는다."""
        if data[:3] == b"\xff\xd8\xff":
            return "jpg"
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return "png"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "webp"
        return None

    async def upload_cover(self, request: web.Request) -> web.StreamResponse:
        viewer = await self.member_session(request)
        playlist_id = self._number(request, "playlist_id")
        with playlist_errors():
            self.store.own_playlist(self.guild_id, playlist_id, viewer.user_id)  # 받기 전에 권한부터 본다
        too_big = json_error(400, "사진이 너무 큽니다.", "too_big")
        if request.content_length is not None and request.content_length > MAX_COVER_BYTES:
            raise too_big
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.content.iter_chunked(64 * 1024):
            size += len(chunk)
            if size > MAX_COVER_BYTES:
                raise too_big
            chunks.append(chunk)
        data = b"".join(chunks)
        extension = self.image_extension(data)
        if extension is None:
            raise json_error(400, "JPG, PNG, WebP 사진만 올릴 수 있습니다.", "not_image")

        name = f"{playlist_id}-{secrets.token_hex(6)}.{extension}"
        self.covers_dir.mkdir(parents=True, exist_ok=True)
        temporary = self.covers_dir / f".{name}.tmp"
        temporary.write_bytes(data)
        os.replace(temporary, self.covers_dir / name)
        try:
            with playlist_errors():
                playlist, old = self.store.set_playlist_cover(self.guild_id, playlist_id, viewer.user_id, name)
        except web.HTTPException:
            self.remove_cover_file(name)
            raise
        self.remove_cover_file(old)
        return web.json_response(self.detail_json(playlist, viewer))

    async def reset_cover(self, request: web.Request) -> web.StreamResponse:
        viewer = await self.member_session(request)
        playlist_id = self._number(request, "playlist_id")
        with playlist_errors():
            playlist, old = self.store.set_playlist_cover(self.guild_id, playlist_id, viewer.user_id, None)
        self.remove_cover_file(old)
        return web.json_response(self.detail_json(playlist, viewer))

    async def cover_file(self, request: web.Request) -> web.StreamResponse:
        await self.member_session(request)  # 표지도 서버 멤버만 볼 수 있다
        name = request.match_info["name"]
        path = self.covers_dir / name
        if not COVER_NAME.fullmatch(name) or not path.is_file():
            raise web.HTTPNotFound
        response = web.FileResponse(path)
        response.content_type = COVER_TYPES[name.rsplit(".", 1)[1]]
        # 사진을 바꾸면 파일 이름이 바뀌므로 오래 기억해도 된다.
        response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
        return response

    # ------------------------------------------------------------- search

    async def _search_request(self, request: web.Request) -> str:
        viewer = await self.member_session(request)
        query = clean_query(request.query.get("q", ""))
        if not query:
            raise json_error(400, "검색어를 확인해 주세요.", "bad_query")
        try:
            self.music.count(viewer.user_id)
        except TooManySearches:
            raise json_error(429, "검색을 너무 자주 했습니다.", "too_many") from None
        return query

    async def suggest(self, request: web.Request) -> web.StreamResponse:
        query = await self._search_request(request)
        try:
            return web.json_response({"suggestions": await self.music.suggest(query)})
        except SearchFailed:
            raise json_error(502, "유튜브 뮤직이 답하지 않습니다.", "search_failed") from None

    async def search(self, request: web.Request) -> web.StreamResponse:
        query = await self._search_request(request)
        kind = request.query.get("type", "songs")
        if kind not in KINDS:
            raise json_error(400, "검색 종류를 확인해 주세요.", "bad_query")
        try:
            return web.json_response({"type": kind, "results": await self.music.search(kind, query)})
        except SearchFailed:
            raise json_error(502, "유튜브 뮤직이 답하지 않습니다.", "search_failed") from None

    async def my_tracks(self, request: web.Request) -> web.StreamResponse:
        """내 플레이리스트마다 어떤 곡이 들어 있는지. 검색 결과에 '담김' 을 표시하는 데 쓴다."""
        viewer = await self.member_session(request)
        mine = [p for p in self.store.list_playlists(self.guild_id) if p.owner_id == viewer.user_id]
        return web.json_response(
            {"playlists": {str(p.id): [t.video_id for t in self.store.playlist_tracks(p.id) if t.video_id] for p in mine}}
        )

    async def add_track(self, request: web.Request) -> web.StreamResponse:
        viewer = await self.member_session(request)
        playlist_id = self._number(request, "playlist_id")
        body = await self._json_object(request)
        video_id, query = body.get("video_id"), body.get("q", "")
        if not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id) or not isinstance(query, str):
            raise json_error(400, "담을 곡을 확인해 주세요.")
        with playlist_errors():
            self.store.own_playlist(self.guild_id, playlist_id, viewer.user_id)  # 찾기 전에 권한부터 본다
        try:
            track = await self.music.track(video_id, clean_query(query))
        except SearchFailed:
            raise json_error(502, "유튜브 뮤직이 답하지 않습니다.", "search_failed") from None
        if track is None:
            raise json_error(409, "검색 결과가 오래되었습니다. 다시 검색해 주세요.", "stale_search")
        # 여기부터 저장까지는 중간에 끊기지 않으므로 다른 요청과 섞이지 않는다.
        with playlist_errors():
            playlist = self.store.own_playlist(self.guild_id, playlist_id, viewer.user_id)
            tracks = self.store.playlist_tracks(playlist.id)
            if any(t.video_id == video_id for t in tracks):
                raise json_error(409, "이미 담긴 곡입니다.", "already_added")
            if len(tracks) >= PLAYLIST_TRACK_MAX:
                raise json_error(409, f"곡은 {PLAYLIST_TRACK_MAX}개까지 담을 수 있습니다.", "playlist_full")
            playlist, _ = self.store.save_playlist(
                self.guild_id, viewer.user_id, playlist.owner_name, playlist.name, [*tracks, track]
            )
        return web.json_response(self.detail_json(playlist, viewer), status=201)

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
        409: web.HTTPConflict, 429: web.HTTPTooManyRequests, 502: web.HTTPBadGateway,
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
    music: MusicSearch | None = None,
) -> web.Application:
    config = bot.config
    oauth = oauth or DiscordOAuth(
        session=lambda: bot.session,  # type: ignore[arg-type, return-value]
        client_id=lambda: config.discord_client_id or bot.application_id,
        client_secret=config.discord_client_secret or "",
        redirect_uri=f"{config.dashboard_url}/auth/callback",
    )
    music = music or MusicSearch(lambda: bot.ytmusic.client)
    dashboard = Dashboard(bot, oauth, member_lookup or bot_member_lookup(bot), music)

    app = web.Application(middlewares=[security_middleware(dashboard.origin)], client_max_size=MAX_BODY_BYTES)
    app.router.add_get("/", dashboard.index)
    app.router.add_get("/auth/login", dashboard.login)
    app.router.add_get("/auth/callback", dashboard.callback)
    app.router.add_post("/auth/logout", dashboard.logout)
    app.router.add_get("/api/me", dashboard.me)
    app.router.add_get("/api/playlists", dashboard.playlists)
    app.router.add_get("/api/playlists/{playlist_id}", dashboard.playlist)
    if not READ_ONLY:
        app.router.add_get("/library", dashboard.index)
        app.router.add_get("/playlist", dashboard.index)
        app.router.add_get("/search", dashboard.index)
        app.router.add_get("/mine", dashboard.old_library)
        app.router.add_get("/playlist/{playlist_id:\\d{1,15}}", dashboard.old_playlist)
        app.router.add_get("/covers/{name}", dashboard.cover_file)
        app.router.add_post("/api/playlists", dashboard.create_playlist)
        app.router.add_patch("/api/playlists/{playlist_id}", dashboard.update_playlist)
        app.router.add_delete("/api/playlists/{playlist_id}", dashboard.delete_playlist)
        app.router.add_post("/api/playlists/{playlist_id}/tracks", dashboard.add_track)
        app.router.add_delete("/api/playlists/{playlist_id}/tracks/{position}", dashboard.remove_track)
        app.router.add_get("/api/search", dashboard.search)
        app.router.add_get("/api/search/suggest", dashboard.suggest)
        app.router.add_get("/api/my-tracks", dashboard.my_tracks)
        app.router.add_put("/api/playlists/{playlist_id}/cover", dashboard.upload_cover)
        app.router.add_delete("/api/playlists/{playlist_id}/cover", dashboard.reset_cover)
    app.router.add_static("/static/", STATIC_DIR, append_version=True)
    return app
