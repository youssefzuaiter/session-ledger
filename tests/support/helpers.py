"""Shared test helpers: guarded subprocesses and event factories."""

from __future__ import annotations

import itertools
import os
import sqlite3
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import rows

from session_ledger.db import NewEvent

SUPPORT = Path(__file__).resolve().parent
TESTS = SUPPORT.parent
SRC = TESTS.parent / "src"

# Every child installs the isolation guard before running any test code.
GUARD_PRELUDE = "import guard; guard.install()\n"

# GitHub's Macs are slower and shared, so there the tight time limits, of up to about a second, get half as much
# again. Everywhere else they are exact. Claude Code's own limit for a hook stays exact on GitHub too.
ROOM = 1.5 if os.environ.get("GITHUB_ACTIONS") == "true" else 1


def child_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(SRC), str(SUPPORT)])
    env.pop("PYTHONHOME", None)
    if extra:
        env.update(extra)
    return env


def python_argv(code: str, *args: str) -> list[str]:
    return [sys.executable, "-c", GUARD_PRELUDE + code, *args]


def run_python(code: str, *args: str, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    """Run guarded Python code in a child process (shell=False, captured, with a timeout)."""
    return subprocess.run(
        python_argv(code, *args),
        env=child_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=False,
        check=False,
    )


def popen_python(code: str, *args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        python_argv(code, *args),
        env=child_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        shell=False,
    )


_keys = itertools.count()


def make_event(
    session_id: str = "sess-0001",
    event_type: str = "session_start",
    occurred_ms: int = 1_796_000_000_000,
    *,
    key: str | None = None,
    capture_quality: str = "complete",
    run_kind: str = "unknown",
    **fields: Any,
) -> NewEvent:
    """A valid NewEvent with a unique idempotency key unless `key` is given."""
    return NewEvent(
        session_id=session_id,
        event_type=event_type,
        occurred_ms=occurred_ms,
        capture_quality=capture_quality,
        run_kind=run_kind,
        idempotency_key=key if key is not None else f"test-key-{next(_keys)}",
        **fields,
    )


def make_v1_db(path: Path, events: Sequence[NewEvent] = ()) -> None:
    """A version-1 ledger as an M1 binary leaves it: V1_DDL, WAL, user_version 1, and
    `events` inserted through M1's own insert path (which also builds `sessions`)."""
    _make_old_db(path, 1, events)


def make_v2_db(path: Path, events: Sequence[NewEvent] = ()) -> None:
    """A version-2 ledger as 0.2.0 leaves it: `events` as in `make_v1_db`, and two wraps.

    `w1` (session `sess-a`) has one evidence row and the open task `t1`; `w2` (session
    `sess-b`) has the verified task `t2`.
    """
    _make_old_db(path, 2, events)
    conn = sqlite3.connect(str(path), isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        rows.insert_wrap(conn, "w1", session_id="sess-a")
        rows.insert_evidence(conn, "e1", wrap_id="w1")
        rows.insert_task(conn, "t1", wrap_id="w1", session_id="sess-a", label="open", note="not started")
        rows.insert_wrap(conn, "w2", session_id="sess-b", created_ms=3)
        rows.insert_task(conn, "t2", wrap_id="w2", session_id="sess-b", evidence_ids_json="[]", created_ms=3)
    finally:
        conn.close()


def _make_old_db(path: Path, version: int, events: Sequence[NewEvent]) -> None:
    from session_ledger import db
    from session_ledger.config import ensure_private_dir
    from session_ledger.schema import MIGRATIONS

    ensure_private_dir(path.parent)
    conn = sqlite3.connect(str(path), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        for number, statements in MIGRATIONS:
            if number <= version:
                for statement in statements:
                    conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {version}")
        conn.execute("COMMIT")
        if events:
            with db.transaction(conn):
                for ev in events:
                    db.insert_event_locked(conn, ev)
    finally:
        conn.close()


def schema_objects(conn: sqlite3.Connection) -> dict[str, set[str]]:
    """Names of the tables, triggers and indexes in the DB (SQLite's autoindexes left out)."""
    out: dict[str, set[str]] = {"table": set(), "trigger": set(), "index": set()}
    for kind, name in conn.execute("SELECT type, name FROM sqlite_master"):
        if kind in out and not name.startswith("sqlite_autoindex_"):
            out[kind].add(name)
    return out


def event_id(conn: sqlite3.Connection, key: str) -> str:
    row = conn.execute("SELECT id FROM events WHERE idempotency_key = ?", (key,)).fetchone()
    assert row is not None, key
    return str(row[0])


def session_row(conn: sqlite3.Connection, session_id: str) -> dict[str, Any] | None:
    cur = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,))
    row = cur.fetchone()
    if row is None:
        return None
    return dict(zip([d[0] for d in cur.description], row))


def counts(conn: sqlite3.Connection) -> tuple[int, int]:
    events = conn.execute("SELECT count(*) FROM events").fetchone()[0]
    sessions = conn.execute("SELECT count(*) FROM sessions").fetchone()[0]
    return int(events), int(sessions)
