"""T01, T03, T04: schema, append-only triggers, refusing a newer schema (v3 since M3-CP-A)."""

from __future__ import annotations

import sqlite3

import pytest
from helpers import make_event

from session_ledger import db
from session_ledger.schema import SCHEMA_VERSION


def _objects(c: sqlite3.Connection) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {"table": set(), "trigger": set(), "index": set()}
    for kind, name in c.execute("SELECT type, name FROM sqlite_master"):
        if kind in out and not name.startswith("sqlite_autoindex_"):
            out[kind].add(name)
    return out


def test_t01_schema_created_wal_and_foreign_keys(conn: sqlite3.Connection) -> None:
    assert SCHEMA_VERSION == 3
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert conn.isolation_level is None
    assert _objects(conn) == {
        "table": {"events", "sessions", "wraps", "evidence", "tasks", "closures"},
        "trigger": {"events_no_update", "events_no_delete", "wraps_no_update", "wraps_no_delete",
                    "evidence_no_update", "evidence_no_delete", "tasks_no_update", "tasks_no_delete",
                    "closures_no_update", "closures_no_delete"},
        "index": {"idx_events_session", "idx_events_type_time", "idx_sessions_repo", "idx_sessions_lifecycle",
                  "idx_wraps_session", "idx_tasks_repo", "idx_evidence_wrap"},
    }


def test_t01_reopening_is_a_no_op(isolated, conn: sqlite3.Connection) -> None:
    db.insert_event(conn, make_event())
    again = db.connect(isolated.paths.db, busy_timeout_ms=1000)
    try:
        assert again.execute("PRAGMA user_version").fetchone()[0] == 3
        assert again.execute("SELECT count(*) FROM events").fetchone()[0] == 1
    finally:
        again.close()


def test_t03_events_are_append_only(conn: sqlite3.Connection) -> None:
    db.insert_event(conn, make_event(source="startup"))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE events SET source = 'resume'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM events")
    assert conn.execute("SELECT count(*), max(source) FROM events").fetchone() == (1, "startup")


def test_t04_refuses_newer_user_version_without_writing(isolated) -> None:
    path = isolated.paths.db
    path.parent.mkdir(parents=True)
    raw = sqlite3.connect(str(path))
    raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    raw.close()
    with pytest.raises(db.SchemaTooNewError):
        db.connect(path, busy_timeout_ms=1000)
    raw = sqlite3.connect(str(path))
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION + 1
        assert raw.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0
        assert raw.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    finally:
        raw.close()
