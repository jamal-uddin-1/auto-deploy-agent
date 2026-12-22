"""The agent's memory between runs, in SQLite (state_dir/state.db)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS failed_versions (
  target TEXT NOT NULL, version TEXT NOT NULL, failed_at TEXT NOT NULL,
  PRIMARY KEY (target, version));
CREATE TABLE IF NOT EXISTS approvals (
  target TEXT NOT NULL, version TEXT NOT NULL, approved_at TEXT NOT NULL,
  PRIMARY KEY (target, version));
CREATE TABLE IF NOT EXISTS holds (
  target TEXT NOT NULL, version TEXT NOT NULL, reason TEXT NOT NULL, held_at TEXT NOT NULL,
  PRIMARY KEY (target, version));
CREATE TABLE IF NOT EXISTS paused (
  target TEXT PRIMARY KEY, paused_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS deploys (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  target TEXT NOT NULL, from_version TEXT, to_version TEXT NOT NULL, digest TEXT,
  started_at TEXT NOT NULL, finished_at TEXT, result TEXT NOT NULL DEFAULT 'running',
  detail TEXT);
CREATE TABLE IF NOT EXISTS alerts (
  target TEXT NOT NULL, event TEXT NOT NULL, version TEXT NOT NULL,
  last_sent TEXT NOT NULL, suppressed INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (target, event, version));
CREATE TABLE IF NOT EXISTS counters (
  target TEXT NOT NULL, name TEXT NOT NULL, value INTEGER NOT NULL,
  PRIMARY KEY (target, name));
"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class DeployRecord:
    id: int
    target: str
    from_version: str | None
    to_version: str
    digest: str | None
    started_at: str
    finished_at: str | None
    result: str
    detail: str | None


class State:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._conn() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA busy_timeout=30000")
            yield db
        finally:
            db.close()

    # --- failed versions ------------------------------------------------
    def is_failed(self, target: str, version: str) -> bool:
        with self._conn() as db:
            row = db.execute(
                "SELECT 1 FROM failed_versions WHERE target=? AND version=?", (target, version)
            ).fetchone()
        return row is not None

    def add_failed(self, target: str, version: str) -> None:
        with self._conn() as db:
            db.execute(
                "INSERT OR IGNORE INTO failed_versions VALUES (?, ?, ?)", (target, version, _now())
            )

    def clear_failed(self, target: str, version: str) -> bool:
        with self._conn() as db:
            cur = db.execute(
                "DELETE FROM failed_versions WHERE target=? AND version=?", (target, version)
            )
        return cur.rowcount > 0

    def failed_versions(self, target: str) -> list[str]:
        with self._conn() as db:
            rows = db.execute(
                "SELECT version FROM failed_versions WHERE target=? ORDER BY failed_at", (target,)
            ).fetchall()
        return [r[0] for r in rows]

    def import_legacy_failed(self, path: Path, target: str) -> int:
        """Import the bash script's failed-versions file (one version per line)."""
        try:
            lines = Path(path).read_text(encoding="utf-8").split()
        except FileNotFoundError:
            return 0
        for version in lines:
            self.add_failed(target, version)
        return len(lines)

    # --- approvals and holds --------------------------------------------
    def approve(self, target: str, version: str) -> None:
        with self._conn() as db:
            db.execute(
                "INSERT OR REPLACE INTO approvals VALUES (?, ?, ?)", (target, version, _now())
            )
            db.execute("DELETE FROM holds WHERE target=? AND version=?", (target, version))

    def is_approved(self, target: str, version: str) -> bool:
        with self._conn() as db:
            row = db.execute(
                "SELECT 1 FROM approvals WHERE target=? AND version=?", (target, version)
            ).fetchone()
        return row is not None

    def record_hold(self, target: str, version: str, reason: str) -> bool:
        """Record a hold. True if it is new (so the agent notifies only once)."""
        with self._conn() as db:
            cur = db.execute(
                "INSERT OR IGNORE INTO holds VALUES (?, ?, ?, ?)", (target, version, reason, _now())
            )
        return cur.rowcount > 0

    def holds(self, target: str) -> list[tuple[str, str]]:
        with self._conn() as db:
            return db.execute(
                "SELECT version, reason FROM holds WHERE target=? ORDER BY held_at", (target,)
            ).fetchall()

    # --- pause ----------------------------------------------------------
    def pause(self, target: str) -> None:
        with self._conn() as db:
            db.execute("INSERT OR IGNORE INTO paused VALUES (?, ?)", (target, _now()))

    def resume(self, target: str) -> bool:
        with self._conn() as db:
            cur = db.execute("DELETE FROM paused WHERE target=?", (target,))
        return cur.rowcount > 0

    def is_paused(self, target: str) -> bool:
        with self._conn() as db:
            return (
                db.execute("SELECT 1 FROM paused WHERE target=?", (target,)).fetchone() is not None
            )

    # --- deploys --------------------------------------------------------
    def start_deploy(
        self, target: str, from_version: str | None, to_version: str, digest: str | None
    ) -> int:
        with self._conn() as db:
            cur = db.execute(
                "INSERT INTO deploys (target, from_version, to_version, digest, started_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (target, from_version, to_version, digest, _now()),
            )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def finish_deploy(self, deploy_id: int, result: str, detail: str | None = None) -> None:
        with self._conn() as db:
            db.execute(
                "UPDATE deploys SET result=?, detail=?, finished_at=? WHERE id=?",
                (result, detail, _now(), deploy_id),
            )

    def recent_deploys(self, target: str, limit: int = 5) -> list[DeployRecord]:
        with self._conn() as db:
            rows = db.execute(
                "SELECT id, target, from_version, to_version, digest, started_at, finished_at,"
                " result, detail FROM deploys WHERE target=? ORDER BY id DESC LIMIT ?",
                (target, limit),
            ).fetchall()
        return [DeployRecord(*row) for row in rows]

    # --- alerts (rate limiting) -----------------------------------------
    def alert_last_sent(self, target: str, event: str, version: str) -> datetime | None:
        with self._conn() as db:
            row = db.execute(
                "SELECT last_sent FROM alerts WHERE target=? AND event=? AND version=?",
                (target, event, version),
            ).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def alert_suppressed(self, target: str, event: str, version: str) -> None:
        with self._conn() as db:
            db.execute(
                "UPDATE alerts SET suppressed = suppressed + 1"
                " WHERE target=? AND event=? AND version=?",
                (target, event, version),
            )

    def alert_pending(self, target: str, event: str, version: str) -> int:
        """How many alerts of this kind were held back since the last one was sent."""
        with self._conn() as db:
            row = db.execute(
                "SELECT suppressed FROM alerts WHERE target=? AND event=? AND version=?",
                (target, event, version),
            ).fetchone()
        return row[0] if row else 0

    def alert_sent(self, target: str, event: str, version: str, when: datetime) -> None:
        with self._conn() as db:
            db.execute(
                "INSERT OR REPLACE INTO alerts VALUES (?, ?, ?, ?, 0)",
                (target, event, version, when.astimezone(UTC).isoformat(timespec="seconds")),
            )

    # --- counters -------------------------------------------------------
    def counter(self, target: str, name: str) -> int:
        with self._conn() as db:
            row = db.execute(
                "SELECT value FROM counters WHERE target=? AND name=?", (target, name)
            ).fetchone()
        return row[0] if row else 0

    def set_counter(self, target: str, name: str, value: int) -> None:
        with self._conn() as db:
            db.execute("INSERT OR REPLACE INTO counters VALUES (?, ?, ?)", (target, name, value))
