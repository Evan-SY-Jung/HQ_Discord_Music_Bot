"""서버별 저장소(SQLite): 노래 채널 위치, 자동 재생 여부, 저장한 플레이리스트, 최근 재생 곡.

플레이리스트는 나중에 웹 대시보드 같은 다른 프로그램이 같은 파일을 읽고 쓸 수 있도록
단순한 표 두 개(playlists, playlist_tracks)로 둔다. 구조는 README 에 적어 두었다.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from .models import Track

RECENT_LIMIT = 25
PLAYLIST_NAME_MAX = 40
PLAYLIST_DESCRIPTION_MAX = 200
PLAYLIST_TRACK_MAX = 500
PLAYLISTS_PER_GUILD_MAX = 100
SESSION_SECONDS = 30 * 24 * 3600  # 대시보드 로그인 유지 기간
COVER_IMAGES = 4


class PlaylistError(Exception):
    """사용자에게 그대로 보여줄 수 있는 플레이리스트 관련 오류."""


class PlaylistForbidden(PlaylistError):
    """만든 사람이 아니라서 할 수 없는 일."""


class PlaylistNotFound(PlaylistError):
    """그런 플레이리스트(또는 곡)가 없음."""


class PlaylistNameTaken(PlaylistError):
    """이 서버에 같은 이름의 플레이리스트가 이미 있음."""


class PlaylistConflict(PlaylistError):
    """화면에 보이던 것과 저장된 것이 달라서 그대로 하면 엉뚱한 것이 바뀜."""


@dataclass(frozen=True)
class Playlist:
    id: int
    guild_id: int
    owner_id: int
    owner_name: str | None
    name: str
    track_count: int
    total_seconds: int
    updated_at: float
    description: str = ""
    likes: int = 0
    dislikes: int = 0
    cover: str | None = None  # 올린 표지 사진의 파일 이름


@dataclass(frozen=True)
class WebSession:
    """대시보드 로그인 상태."""

    user_id: int
    user_name: str  # 디스코드 사용자 이름
    display_name: str  # 서버 별명(없으면 전체 표시 이름)
    avatar_url: str | None
    member: bool  # 마지막으로 확인했을 때 서버 멤버였는지
    checked_at: float
    expires_at: float


@dataclass(frozen=True)
class PanelLocation:
    channel_id: int
    message_id: int | None


class Store:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), timeout=10)
        self._db.execute("PRAGMA foreign_keys = ON")
        if str(path) != ":memory:":
            # 나중에 대시보드 같은 다른 프로그램이 같은 파일을 함께 읽고 쓸 수 있게 한다.
            self._db.execute("PRAGMA journal_mode = WAL")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS guild_settings (
                guild_id INTEGER PRIMARY KEY,
                channel_id INTEGER,
                panel_message_id INTEGER,
                autoplay INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS playlists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                owner_id INTEGER NOT NULL,
                owner_name TEXT,
                name TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                UNIQUE (guild_id, name)
            );
            CREATE TABLE IF NOT EXISTS playlist_tracks (
                playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
                position INTEGER NOT NULL,
                title TEXT NOT NULL,
                artist TEXT,
                duration INTEGER,
                video_id TEXT,
                page_url TEXT,
                thumbnail TEXT,
                PRIMARY KEY (playlist_id, position)
            );
            CREATE TABLE IF NOT EXISTS recent_tracks (
                guild_id INTEGER NOT NULL,
                video_id TEXT NOT NULL,
                title TEXT NOT NULL,
                artist TEXT,
                duration INTEGER,
                thumbnail TEXT,
                played_at REAL NOT NULL,
                PRIMARY KEY (guild_id, video_id)
            );
            CREATE TABLE IF NOT EXISTS playlist_votes (
                playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL,
                value INTEGER NOT NULL CHECK (value IN (-1, 1)),
                created_at REAL NOT NULL,
                PRIMARY KEY (playlist_id, user_id)
            );
            CREATE TABLE IF NOT EXISTS web_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                user_name TEXT NOT NULL,
                display_name TEXT NOT NULL,
                avatar_url TEXT,
                member INTEGER NOT NULL,
                created_at REAL NOT NULL,
                checked_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS interrupted_queues (
                guild_id INTEGER PRIMARY KEY,
                saved_at REAL NOT NULL,
                tracks TEXT NOT NULL
            );
            """
        )
        self._migrate()
        self._purge_interrupted()
        self._db.commit()

    def _migrate(self) -> None:
        """예전 버전이 만든 파일에 새 열을 더한다."""
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(playlists)")}
        if "description" not in columns:
            self._db.execute("ALTER TABLE playlists ADD COLUMN description TEXT NOT NULL DEFAULT ''")
        if "cover" not in columns:
            # 대시보드에서 올린 표지 사진의 파일 이름(data/covers 안). 없으면 담긴 곡의 표지를 쓴다.
            self._db.execute("ALTER TABLE playlists ADD COLUMN cover TEXT")

    def close(self) -> None:
        self._db.close()

    def _purge_interrupted(self) -> None:
        self._db.execute("DELETE FROM interrupted_queues WHERE saved_at <= ?", (time.time() - 86400,))

    def save_interrupted(self, guild_id: int, tracks: list[Track]) -> int:
        """서버별 1건. 임시 스트림, 링크, 헤더, 신청자 정보는 복구 데이터에 넣지 않는다."""
        safe = []
        for track in tracks:
            video_id = track.video_id
            if video_id and not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                continue
            if not video_id and (track.page_url or not track.title):
                continue
            title = track.title[:512]
            artist = (track.artist or "")[:512] or None
            if "://" in title or (artist and "://" in artist):
                if not video_id:
                    continue
                title, artist = video_id, None
            safe.append([title, artist, track.duration, video_id])
        with self._db:
            self._purge_interrupted()
            if safe:
                self._db.execute("INSERT OR REPLACE INTO interrupted_queues VALUES (?, ?, ?)",
                                 (guild_id, time.time(), json.dumps(safe, ensure_ascii=False)))
            else:
                self._db.execute("DELETE FROM interrupted_queues WHERE guild_id = ?", (guild_id,))
        return len(safe)

    def interrupted(self, guild_id: int) -> list[Track]:
        with self._db:
            self._purge_interrupted()
            row = self._db.execute("SELECT tracks FROM interrupted_queues WHERE guild_id = ?", (guild_id,)).fetchone()
        if not row:
            return []
        return [Track(title=t, artist=a, duration=d, video_id=v, origin="playlist")
                for t, a, d, v in json.loads(row[0])]

    def _ensure_row(self, guild_id: int) -> None:
        self._db.execute("INSERT OR IGNORE INTO guild_settings (guild_id) VALUES (?)", (guild_id,))

    # ----------------------------------------------------------------- panel

    def get_panel(self, guild_id: int) -> PanelLocation | None:
        row = self._db.execute(
            "SELECT channel_id, panel_message_id FROM guild_settings WHERE guild_id = ?", (guild_id,)
        ).fetchone()
        if row is None or row[0] is None:
            return None
        return PanelLocation(channel_id=row[0], message_id=row[1])

    def set_panel(self, guild_id: int, channel_id: int, message_id: int | None) -> None:
        self._ensure_row(guild_id)
        self._db.execute(
            "UPDATE guild_settings SET channel_id = ?, panel_message_id = ? WHERE guild_id = ?",
            (channel_id, message_id, guild_id),
        )
        self._db.commit()

    def clear_panel(self, guild_id: int) -> None:
        self._db.execute(
            "UPDATE guild_settings SET channel_id = NULL, panel_message_id = NULL WHERE guild_id = ?",
            (guild_id,),
        )
        self._db.commit()

    def panel_channel_ids(self) -> set[int]:
        rows = self._db.execute(
            "SELECT channel_id FROM guild_settings WHERE channel_id IS NOT NULL"
        ).fetchall()
        return {row[0] for row in rows}

    # -------------------------------------------------------------- autoplay

    def get_autoplay(self, guild_id: int) -> bool:
        row = self._db.execute(
            "SELECT autoplay FROM guild_settings WHERE guild_id = ?", (guild_id,)
        ).fetchone()
        return bool(row[0]) if row else False

    def set_autoplay(self, guild_id: int, enabled: bool) -> None:
        self._ensure_row(guild_id)
        self._db.execute(
            "UPDATE guild_settings SET autoplay = ? WHERE guild_id = ?", (int(enabled), guild_id)
        )
        self._db.commit()

    # -------------------------------------------------------------- playlists

    @staticmethod
    def _playlist_from_row(row: tuple) -> Playlist:
        return Playlist(
            id=row[0], guild_id=row[1], owner_id=row[2], owner_name=row[3], name=row[4],
            track_count=row[5], total_seconds=row[6] or 0, updated_at=row[7],
            description=row[8] or "", likes=row[9], dislikes=row[10], cover=row[11],
        )

    _PLAYLIST_QUERY = """
        SELECT p.id, p.guild_id, p.owner_id, p.owner_name, p.name,
               COUNT(t.position), SUM(t.duration), p.updated_at, p.description,
               (SELECT COUNT(*) FROM playlist_votes v WHERE v.playlist_id = p.id AND v.value = 1),
               (SELECT COUNT(*) FROM playlist_votes v WHERE v.playlist_id = p.id AND v.value = -1),
               p.cover
        FROM playlists p LEFT JOIN playlist_tracks t ON t.playlist_id = p.id
    """

    def list_playlists(self, guild_id: int) -> list[Playlist]:
        """이 서버에 저장된 플레이리스트. 최근에 고친 것이 먼저."""
        rows = self._db.execute(
            self._PLAYLIST_QUERY + " WHERE p.guild_id = ? GROUP BY p.id ORDER BY p.updated_at DESC",
            (guild_id,),
        ).fetchall()
        return [self._playlist_from_row(row) for row in rows]

    def get_playlist(self, guild_id: int, name: str) -> Playlist | None:
        row = self._db.execute(
            self._PLAYLIST_QUERY + " WHERE p.guild_id = ? AND p.name = ? GROUP BY p.id",
            (guild_id, name.strip()),
        ).fetchone()
        return self._playlist_from_row(row) if row else None

    def get_playlist_by_id(self, guild_id: int, playlist_id: int) -> Playlist | None:
        row = self._db.execute(
            self._PLAYLIST_QUERY + " WHERE p.guild_id = ? AND p.id = ? GROUP BY p.id",
            (guild_id, playlist_id),
        ).fetchone()
        return self._playlist_from_row(row) if row else None

    def playlist_covers(self, playlist_ids: list[int]) -> dict[int, list[str]]:
        """플레이리스트마다 앞쪽 곡의 앨범 표지(서로 다른 것으로 최대 4개)."""
        covers: dict[int, list[str]] = {playlist_id: [] for playlist_id in playlist_ids}
        if not playlist_ids:
            return covers
        marks = ",".join("?" * len(playlist_ids))
        rows = self._db.execute(
            f"SELECT playlist_id, thumbnail FROM playlist_tracks WHERE playlist_id IN ({marks}) "
            "AND thumbnail IS NOT NULL AND thumbnail != '' ORDER BY playlist_id, position",
            playlist_ids,
        )
        for playlist_id, thumbnail in rows:
            images = covers[playlist_id]
            if len(images) < COVER_IMAGES and thumbnail not in images:
                images.append(thumbnail)
        return covers

    def my_vote(self, playlist_id: int, user_id: int) -> int:
        row = self._db.execute(
            "SELECT value FROM playlist_votes WHERE playlist_id = ? AND user_id = ?", (playlist_id, user_id)
        ).fetchone()
        return row[0] if row else 0

    def playlist_tracks(self, playlist_id: int) -> list[Track]:
        rows = self._db.execute(
            "SELECT title, artist, duration, video_id, page_url, thumbnail FROM playlist_tracks "
            "WHERE playlist_id = ? ORDER BY position",
            (playlist_id,),
        ).fetchall()
        return [
            Track(
                title=row[0], artist=row[1], duration=row[2], video_id=row[3], page_url=row[4],
                thumbnail=row[5], origin="playlist",
            )
            for row in rows
        ]

    def save_playlist(
        self,
        guild_id: int,
        owner_id: int,
        owner_name: str | None,
        name: str,
        tracks: list[Track],
        *,
        can_manage: bool = False,
    ) -> tuple[Playlist, bool]:
        """플레이리스트를 저장한다. 같은 이름이 있으면 만든 사람(또는 관리자)만 덮어쓸 수 있다.

        (저장된 플레이리스트, 덮어썼는지)를 돌려준다.
        """
        name = self._clean_name(name)
        if not tracks:
            raise PlaylistError("저장할 곡이 없습니다.")
        tracks = tracks[:PLAYLIST_TRACK_MAX]

        now = time.time()
        existing = self.get_playlist(guild_id, name)
        if existing is not None:
            if existing.owner_id != owner_id and not can_manage:
                who = existing.owner_name or "다른 사람"
                raise PlaylistError(f"'{name}' 은(는) {who} 님이 만든 플레이리스트라 덮어쓸 수 없습니다. 다른 이름을 써 주세요.")
            playlist_id = existing.id
            self._db.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,))
            self._db.execute("UPDATE playlists SET updated_at = ? WHERE id = ?", (now, playlist_id))
        else:
            count = self._db.execute(
                "SELECT COUNT(*) FROM playlists WHERE guild_id = ?", (guild_id,)
            ).fetchone()[0]
            if count >= PLAYLISTS_PER_GUILD_MAX:
                raise PlaylistError(f"플레이리스트는 서버당 {PLAYLISTS_PER_GUILD_MAX}개까지 저장할 수 있습니다.")
            cursor = self._db.execute(
                "INSERT INTO playlists (guild_id, owner_id, owner_name, name, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (guild_id, owner_id, owner_name, name, now, now),
            )
            playlist_id = cursor.lastrowid

        self._db.executemany(
            "INSERT INTO playlist_tracks (playlist_id, position, title, artist, duration, video_id, page_url, thumbnail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (playlist_id, index, t.title, t.artist, t.duration, t.video_id, t.page_url, t.thumbnail)
                for index, t in enumerate(tracks, start=1)
            ],
        )
        self._db.commit()
        saved = self.get_playlist_by_id(guild_id, playlist_id)
        assert saved is not None
        return saved, existing is not None

    @staticmethod
    def _clean_name(name: str) -> str:
        name = " ".join(name.split())
        if not name:
            raise PlaylistError("플레이리스트 이름을 입력해 주세요.")
        if len(name) > PLAYLIST_NAME_MAX:
            raise PlaylistError(f"이름은 {PLAYLIST_NAME_MAX}자까지 쓸 수 있습니다.")
        return name

    @staticmethod
    def _clean_description(description: str) -> str:
        description = "\n".join(" ".join(line.split()) for line in description.strip().splitlines())
        if len(description) > PLAYLIST_DESCRIPTION_MAX:
            raise PlaylistError(f"설명은 {PLAYLIST_DESCRIPTION_MAX}자까지 쓸 수 있습니다.")
        return description

    def own_playlist(self, guild_id: int, playlist_id: int, user_id: int) -> Playlist:
        playlist = self.get_playlist_by_id(guild_id, playlist_id)
        if playlist is None:
            raise PlaylistNotFound("플레이리스트를 찾을 수 없습니다.")
        if playlist.owner_id != user_id:
            raise PlaylistForbidden("내가 만든 플레이리스트만 고칠 수 있습니다.")
        return playlist

    def create_playlist(
        self, guild_id: int, owner_id: int, owner_name: str | None, name: str, description: str = ""
    ) -> Playlist:
        """곡이 없는 새 플레이리스트를 만든다(대시보드). 이름은 서버 안에서 하나뿐이어야 한다."""
        name = self._clean_name(name)
        description = self._clean_description(description)
        count = self._db.execute("SELECT COUNT(*) FROM playlists WHERE guild_id = ?", (guild_id,)).fetchone()[0]
        if count >= PLAYLISTS_PER_GUILD_MAX:
            raise PlaylistError(f"플레이리스트는 서버당 {PLAYLISTS_PER_GUILD_MAX}개까지 저장할 수 있습니다.")
        now = time.time()
        try:
            with self._db:
                cursor = self._db.execute(
                    "INSERT INTO playlists (guild_id, owner_id, owner_name, name, created_at, updated_at, description) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (guild_id, owner_id, owner_name, name, now, now, description),
                )
        except sqlite3.IntegrityError:
            raise PlaylistNameTaken("같은 이름의 플레이리스트가 이미 있습니다. 다른 이름을 써 주세요.") from None
        created = self.get_playlist_by_id(guild_id, cursor.lastrowid)  # type: ignore[arg-type]
        assert created is not None
        return created

    def update_playlist(
        self, guild_id: int, playlist_id: int, user_id: int, *, name: str, description: str
    ) -> Playlist:
        """제목과 설명을 고친다. 만든 사람만 할 수 있다."""
        self.own_playlist(guild_id, playlist_id, user_id)
        name = self._clean_name(name)
        description = self._clean_description(description)
        try:
            with self._db:
                self._db.execute(
                    "UPDATE playlists SET name = ?, description = ?, updated_at = ? WHERE id = ?",
                    (name, description, time.time(), playlist_id),
                )
        except sqlite3.IntegrityError:
            raise PlaylistNameTaken("같은 이름의 플레이리스트가 이미 있습니다. 다른 이름을 써 주세요.") from None
        updated = self.get_playlist_by_id(guild_id, playlist_id)
        assert updated is not None
        return updated

    def set_playlist_cover(
        self, guild_id: int, playlist_id: int, user_id: int, cover: str | None
    ) -> tuple[Playlist, str | None]:
        """표지 사진 파일 이름을 바꾼다(None 이면 기본 표지). (바뀐 플레이리스트, 전에 쓰던 파일 이름)을 돌려준다."""
        before = self.own_playlist(guild_id, playlist_id, user_id)
        with self._db:
            self._db.execute(
                "UPDATE playlists SET cover = ?, updated_at = ? WHERE id = ?", (cover, time.time(), playlist_id)
            )
        updated = self.get_playlist_by_id(guild_id, playlist_id)
        assert updated is not None
        return updated, before.cover

    def cover_files(self) -> set[str]:
        """지금 쓰이고 있는 표지 사진 파일 이름 전부."""
        return {row[0] for row in self._db.execute("SELECT cover FROM playlists WHERE cover IS NOT NULL")}

    def remove_playlist_track(
        self, guild_id: int, playlist_id: int, user_id: int, position: int, *, video_id: str | None = None
    ) -> Playlist:
        """position 번째 곡을 빼고 뒤의 곡을 한 칸씩 당긴다. 만든 사람만 할 수 있다.

        video_id 를 주면 그 자리에 그 곡이 있을 때만 뺀다(다른 창에서 목록이 바뀐 경우를 막는다).
        """
        self.own_playlist(guild_id, playlist_id, user_id)
        row = self._db.execute(
            "SELECT video_id FROM playlist_tracks WHERE playlist_id = ? AND position = ?", (playlist_id, position)
        ).fetchone()
        if row is None:
            raise PlaylistNotFound("그 곡을 찾을 수 없습니다.")
        if video_id is not None and row[0] != video_id:
            raise PlaylistConflict("목록이 바뀌었습니다. 새로 불러온 뒤 다시 해 주세요.")
        with self._db:
            self._db.execute(
                "DELETE FROM playlist_tracks WHERE playlist_id = ? AND position = ?", (playlist_id, position)
            )
            # 번호가 겹치지 않도록 음수로 잠깐 옮겼다가 한 칸 당긴 자리로 되돌린다.
            self._db.execute(
                "UPDATE playlist_tracks SET position = -position WHERE playlist_id = ? AND position > ?",
                (playlist_id, position),
            )
            self._db.execute(
                "UPDATE playlist_tracks SET position = -position - 1 WHERE playlist_id = ? AND position < 0",
                (playlist_id,),
            )
            self._db.execute("UPDATE playlists SET updated_at = ? WHERE id = ?", (time.time(), playlist_id))
        updated = self.get_playlist_by_id(guild_id, playlist_id)
        assert updated is not None
        return updated

    def delete_playlist(self, guild_id: int, playlist_id: int, user_id: int, *, can_manage: bool = False) -> Playlist:
        playlist = self.get_playlist_by_id(guild_id, playlist_id)
        if playlist is None:
            raise PlaylistNotFound("플레이리스트를 찾을 수 없습니다.")
        if playlist.owner_id != user_id and not can_manage:
            raise PlaylistForbidden("만든 사람이나 서버 관리자만 지울 수 있습니다.")
        self._db.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
        self._db.commit()
        return playlist

    # ---------------------------------------------------------------- recent

    def add_recent(self, guild_id: int, track: Track) -> None:
        """방금 재생한 곡을 최근 목록에 올린다(서버별 최대 25곡)."""
        if not track.video_id:
            return
        self._db.execute(
            "INSERT INTO recent_tracks (guild_id, video_id, title, artist, duration, thumbnail, played_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (guild_id, video_id) DO UPDATE SET "
            "title = excluded.title, artist = excluded.artist, duration = excluded.duration, "
            "thumbnail = excluded.thumbnail, played_at = excluded.played_at",
            (guild_id, track.video_id, track.title, track.artist, track.duration, track.thumbnail, time.time()),
        )
        self._db.execute(
            "DELETE FROM recent_tracks WHERE guild_id = ? AND video_id NOT IN ("
            "SELECT video_id FROM recent_tracks WHERE guild_id = ? ORDER BY played_at DESC LIMIT ?)",
            (guild_id, guild_id, RECENT_LIMIT),
        )
        self._db.commit()

    def recent(self, guild_id: int, limit: int = RECENT_LIMIT) -> list[Track]:
        rows = self._db.execute(
            "SELECT video_id, title, artist, duration, thumbnail FROM recent_tracks "
            "WHERE guild_id = ? ORDER BY played_at DESC LIMIT ?",
            (guild_id, limit),
        ).fetchall()
        return [
            Track(title=row[1], artist=row[2], duration=row[3], video_id=row[0], thumbnail=row[4], origin="recent")
            for row in rows
        ]

    # ---------------------------------------------------------- web sessions

    @staticmethod
    def _token_hash(token: str) -> str:
        # 파일이 새어 나가도 로그인에 쓸 수 없도록 원래 값은 저장하지 않는다.
        return hashlib.sha256(token.encode()).hexdigest()

    def create_session(
        self, user_id: int, user_name: str, display_name: str, avatar_url: str | None, member: bool
    ) -> str:
        """로그인 상태를 만들고 브라우저 쿠키에 넣을 값을 돌려준다."""
        token = secrets.token_urlsafe(32)
        now = time.time()
        self._db.execute(
            "INSERT INTO web_sessions (token_hash, user_id, user_name, display_name, avatar_url, member, "
            "created_at, checked_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self._token_hash(token), user_id, user_name, display_name, avatar_url, int(member), now, now,
             now + SESSION_SECONDS),
        )
        self._db.execute("DELETE FROM web_sessions WHERE expires_at < ?", (now,))
        self._db.commit()
        return token

    def get_session(self, token: str | None) -> WebSession | None:
        if not token:
            return None
        row = self._db.execute(
            "SELECT user_id, user_name, display_name, avatar_url, member, checked_at, expires_at "
            "FROM web_sessions WHERE token_hash = ?",
            (self._token_hash(token),),
        ).fetchone()
        if row is None or row[6] < time.time():
            return None
        return WebSession(
            user_id=row[0], user_name=row[1], display_name=row[2], avatar_url=row[3], member=bool(row[4]),
            checked_at=row[5], expires_at=row[6],
        )

    def update_session_member(
        self, token: str, member: bool, display_name: str | None = None, avatar_url: str | None = None
    ) -> None:
        """서버 멤버인지 다시 확인한 결과를 반영한다."""
        self._db.execute(
            "UPDATE web_sessions SET member = ?, checked_at = ?, "
            "display_name = COALESCE(?, display_name), avatar_url = COALESCE(?, avatar_url) WHERE token_hash = ?",
            (int(member), time.time(), display_name, avatar_url, self._token_hash(token)),
        )
        self._db.commit()

    def delete_session(self, token: str | None) -> None:
        if token:
            self._db.execute("DELETE FROM web_sessions WHERE token_hash = ?", (self._token_hash(token),))
            self._db.commit()
