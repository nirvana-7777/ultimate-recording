"""Zustand der Aufnahmen in SQLite (/config/state.db)."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL, channel_id TEXT NOT NULL, country TEXT,
    epg_id TEXT, title TEXT NOT NULL,
    start_ts INTEGER NOT NULL, end_ts INTEGER NOT NULL,
    mode TEXT NOT NULL DEFAULT 'catchup',
    status TEXT NOT NULL, reason TEXT,
    path TEXT, size INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
    window_s INTEGER NOT NULL,
    created REAL NOT NULL, updated REAL NOT NULL, finished REAL,
    requested_mode TEXT, padding_start INTEGER NOT NULL DEFAULT 0, padding_end INTEGER NOT NULL DEFAULT 0,
    epg_event_id TEXT, ultimate_epg_id TEXT,
    parts INTEGER NOT NULL DEFAULT 0, gaps TEXT, captured_from REAL, captured_to REAL,
    thumbnail TEXT
);
CREATE INDEX IF NOT EXISTS idx_rec_status ON recordings(status);
"""

COLUMNS = ("provider", "channel_id", "country", "epg_id", "title", "start_ts", "end_ts",
           "mode", "status", "reason", "path", "size", "attempts", "window_s", "finished",
           "requested_mode", "padding_start", "padding_end", "epg_event_id", "ultimate_epg_id",
           "parts", "gaps", "captured_from", "captured_to", "thumbnail")

# Spalten, die M3 zu einer bestehenden M2-Datenbank hinzufügt
MIGRATIONS = {
    "requested_mode": "TEXT", "padding_start": "INTEGER NOT NULL DEFAULT 0",
    "padding_end": "INTEGER NOT NULL DEFAULT 0", "epg_event_id": "TEXT", "ultimate_epg_id": "TEXT",
    "parts": "INTEGER NOT NULL DEFAULT 0", "gaps": "TEXT", "captured_from": "REAL", "captured_to": "REAL",
    "thumbnail": "TEXT",
}


class RecordingDb:
    def __init__(self, path: Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        have = {r["name"] for r in self.conn.execute("PRAGMA table_info(recordings)")}
        for col, ddl in MIGRATIONS.items():
            if col not in have:
                self.conn.execute(f"ALTER TABLE recordings ADD COLUMN {col} {ddl}")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def insert(self, row: dict) -> None:
        now = time.time()
        row = {"country": None, "epg_id": None, "mode": "catchup", "reason": None, "path": None,
               "size": 0, "attempts": 0, "finished": None, **row, "created": now, "updated": now}
        cols = ",".join(row)
        self.conn.execute(f"INSERT INTO recordings ({cols}) VALUES ({','.join('?' * len(row))})", list(row.values()))
        self.conn.commit()

    def update(self, rid: str, **fields) -> None:
        bad = set(fields) - set(COLUMNS)
        if bad:
            raise ValueError(f"unbekannte Spalten: {bad}")
        fields["updated"] = time.time()
        sets = ",".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE recordings SET {sets} WHERE id=?", [*fields.values(), rid])
        self.conn.commit()

    def get(self, rid: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM recordings WHERE id=?", (rid,)).fetchone()
        return dict(r) if r else None

    def find(self, provider: str, channel_id: str, start_ts: int, end_ts: int) -> dict | None:
        r = self.conn.execute(
            "SELECT * FROM recordings WHERE provider=? AND channel_id=? AND start_ts=? AND end_ts=? "
            "AND status NOT IN ('failed','cancelled') ORDER BY created DESC LIMIT 1",
            (provider, str(channel_id), start_ts, end_ts)).fetchone()
        return dict(r) if r else None

    def list(self, status: str | None = None) -> list[dict]:
        if status:
            rows = self.conn.execute("SELECT * FROM recordings WHERE status=? ORDER BY start_ts DESC", (status,))
        else:
            rows = self.conn.execute("SELECT * FROM recordings ORDER BY start_ts DESC")
        return [dict(r) for r in rows.fetchall()]

    def active_live(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM recordings WHERE mode='live' AND status IN ('scheduled','recording')")
        return [dict(r) for r in rows.fetchall()]

    def delete(self, rid: str) -> None:
        self.conn.execute("DELETE FROM recordings WHERE id=?", (rid,))
        self.conn.commit()
