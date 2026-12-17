"""서버별 설정 저장소(SQLite). 노래 채널 위치와 자동 재생 여부를 기억한다."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PanelLocation:
    channel_id: int
    message_id: int | None


class Store:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path))
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS guild_settings (
                guild_id INTEGER PRIMARY KEY,
                channel_id INTEGER,
                panel_message_id INTEGER,
                autoplay INTEGER NOT NULL DEFAULT 0
            )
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
