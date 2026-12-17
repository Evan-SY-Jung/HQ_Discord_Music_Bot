"""서버별 저장소(SQLite): 노래 채널 위치, 자동 재생 여부, 저장한 플레이리스트, 최근 재생 곡.

플레이리스트는 나중에 웹 대시보드 같은 다른 프로그램이 같은 파일을 읽고 쓸 수 있도록
단순한 표 두 개(playlists, playlist_tracks)로 둔다. 구조는 README 에 적어 두었다.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from .models import Track

RECENT_LIMIT = 25
PLAYLIST_NAME_MAX = 40
PLAYLIST_TRACK_MAX = 500
PLAYLISTS_PER_GUILD_MAX = 100


class PlaylistError(Exception):
    """사용자에게 그대로 보여줄 수 있는 플레이리스트 관련 오류."""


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
            """
        )
        self._db.commit()

    def close(self) -> None:
        self._db.close()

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
        )

    _PLAYLIST_QUERY = """
        SELECT p.id, p.guild_id, p.owner_id, p.owner_name, p.name,
               COUNT(t.position), SUM(t.duration), p.updated_at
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
        name = " ".join(name.split())
        if not name:
            raise PlaylistError("플레이리스트 이름을 입력해 주세요.")
        if len(name) > PLAYLIST_NAME_MAX:
            raise PlaylistError(f"이름은 {PLAYLIST_NAME_MAX}자까지 쓸 수 있습니다.")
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

    def delete_playlist(self, guild_id: int, playlist_id: int, user_id: int, *, can_manage: bool = False) -> Playlist:
        playlist = self.get_playlist_by_id(guild_id, playlist_id)
        if playlist is None:
            raise PlaylistError("플레이리스트를 찾을 수 없습니다.")
        if playlist.owner_id != user_id and not can_manage:
            raise PlaylistError("만든 사람이나 서버 관리자만 지울 수 있습니다.")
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
