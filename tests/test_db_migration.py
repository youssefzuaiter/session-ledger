"""Migrations: /wrap's tables (docs/M2.md §3.2), `closures` (docs/M3.md §3.2), and upgrading v1 and v2 ledgers."""

from __future__ import annotations

import sqlite3
import time
from typing import Any

import pytest
from helpers import make_event, make_v1_db, make_v2_db, popen_python, schema_objects
from rows import insert_closure, insert_evidence, insert_task, insert_wrap

from session_ledger import db
from session_ledger.schema import MIGRATIONS, SCHEMA_VERSION

M2_TABLES = ("wraps", "evidence", "tasks")
V3_OBJECTS = {
    "table": {"events", "sessions", *M2_TABLES, "closures"},
    "trigger": {"events_no_update", "events_no_delete"}
    | {f"{table}_no_{op}" for table in (*M2_TABLES, "closures") for op in ("update", "delete")},
    "index": {
        "idx_events_session", "idx_events_type_time", "idx_sessions_repo", "idx_sessions_lifecycle",
        "idx_wraps_session", "idx_tasks_repo", "idx_evidence_wrap",
    },
}


def _m1_events() -> list:
    """Rows an M1 ledger holds: starts, ends, a resume, a headless run and a reconcile event."""
    return [
        make_event("sess-a", "session_start", 1_796_000_000_000, source="startup", run_kind="interactive",
                   repo_root="/r", git_common_dir="/r/.git", head_sha="a" * 40, dirty_count=1,
                   dirty_files=[{"xy": "??", "path": "n.txt", "orig": None}]),
        make_event("sess-a", "session_end", 1_796_000_060_000, end_reason="prompt_input_exit", run_kind="interactive"),
        make_event("sess-a", "session_start", 1_796_000_120_000, source="resume", run_kind="interactive"),
        make_event("sess-b", "session_start", 1_796_000_200_000, source="startup", run_kind="headless"),
        make_event("sess-c", "reconcile_discovered", 1_796_000_300_000, capture_quality="partial"),
    ]


def _dump(path) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table in the ledger."""
    raw = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return {table: raw.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                for table in sorted(schema_objects(raw)["table"])}
    finally:
        raw.close()


def _user_version(path) -> int:
    raw = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return int(raw.execute("PRAGMA user_version").fetchone()[0])
    finally:
        raw.close()


OLD_LEDGERS = [pytest.param(make_v1_db, 1, id="v1"), pytest.param(make_v2_db, 2, id="v2")]


def test_fresh_db_is_v3_with_every_object(conn: sqlite3.Connection) -> None:
    assert SCHEMA_VERSION == 3
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    assert schema_objects(conn) == V3_OBJECTS


@pytest.mark.parametrize(("make_old", "version"), OLD_LEDGERS)
def test_an_old_ledger_keeps_every_row_and_stays_append_only(isolated, make_old, version: int) -> None:
    path = isolated.paths.db
    make_old(path, _m1_events())
    assert _user_version(path) == version
    before = _dump(path)
    assert {table: len(found) for table, found in before.items()} == (
        {"events": 5, "sessions": 3} if version == 1 else
        {"events": 5, "sessions": 3, "wraps": 2, "evidence": 1, "tasks": 2}
    )

    conn = db.connect(path, busy_timeout_ms=5000)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert schema_objects(conn) == V3_OBJECTS
        for table in sorted(before.keys() - {"sessions"}):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(f"UPDATE {table} SET id = 'x'")
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(f"DELETE FROM {table}")
    finally:
        conn.close()
    assert _dump(path) == {**dict.fromkeys((*M2_TABLES, "closures"), []), **before}


def test_a_v3_db_reopened_is_left_alone(isolated, conn: sqlite3.Connection) -> None:
    db.insert_event(conn, make_event())
    again = db.connect(isolated.paths.db, busy_timeout_ms=1000)
    try:
        assert again.execute("PRAGMA user_version").fetchone()[0] == 3
        assert schema_objects(again) == V3_OBJECTS
        assert again.execute("SELECT count(*) FROM events").fetchone()[0] == 1
    finally:
        again.close()


@pytest.mark.parametrize(("make_old", "version"), OLD_LEDGERS)
def test_concurrent_first_open_of_an_old_ledger_migrates_once(isolated, make_old, version: int) -> None:
    path = isolated.paths.db
    make_old(path, _m1_events())
    before = _dump(path)
    start_at = time.time() + 2.0
    code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from session_ledger import db\n"
        "start_at = float(sys.argv[2])\n"
        "while time.time() < start_at:\n"
        "    time.sleep(0.001)\n"
        "c = db.connect(Path(sys.argv[1]), busy_timeout_ms=5000)\n"
        "c.close()\n"
    )
    procs = [popen_python(code, str(path), repr(start_at)) for _ in range(5)]
    results = [p.communicate(timeout=60) + (p.returncode,) for p in procs]
    for out, err, rc in results:
        assert (rc, err) == (0, ""), err
    assert _user_version(path) == 3
    raw = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        assert schema_objects(raw) == V3_OBJECTS
    finally:
        raw.close()
    assert _dump(path) == {**dict.fromkeys((*M2_TABLES, "closures"), []), **before}


def test_a_migration_that_fails_halfway_leaves_v2_as_it_was(isolated, monkeypatch: pytest.MonkeyPatch) -> None:
    path = isolated.paths.db
    make_v2_db(path, _m1_events())
    before = _dump(path)
    last, statements = MIGRATIONS[-1]
    with monkeypatch.context() as m:
        m.setattr(db, "MIGRATIONS", (*MIGRATIONS[:-1], (last, (*statements, "NOT SQL"))))
        with pytest.raises(db.LedgerDBError, match="syntax error"):
            db.connect(path, busy_timeout_ms=1000)
    assert (_user_version(path), _dump(path)) == (2, before)

    db.connect(path, busy_timeout_ms=1000).close()  # the next open migrates it normally
    assert _user_version(path) == 3


@pytest.fixture
def two_wraps(conn: sqlite3.Connection) -> sqlite3.Connection:
    """`t1` in `w1`, and the later `t2` in `w2`, which can close it."""
    insert_wrap(conn, "w1")
    insert_task(conn, "t1", label="open")
    insert_wrap(conn, "w2", session_id="sess-b", created_ms=3)
    insert_task(conn, "t2", wrap_id="w2", session_id="sess-b", created_ms=3)
    return conn


def test_closures_are_append_only(two_wraps: sqlite3.Connection) -> None:
    insert_closure(two_wraps, "t1")
    with pytest.raises(sqlite3.IntegrityError, match="closures is append-only"):
        two_wraps.execute("UPDATE closures SET created_ms = 99")
    with pytest.raises(sqlite3.IntegrityError, match="closures is append-only"):
        two_wraps.execute("DELETE FROM closures")
    assert two_wraps.execute("SELECT * FROM closures").fetchall() == [("t1", "t2", "w2", 3)]


def test_an_item_closes_at_most_once(two_wraps: sqlite3.Connection) -> None:
    insert_closure(two_wraps, "t1")
    insert_wrap(two_wraps, "w3", session_id="sess-c", created_ms=4)
    insert_task(two_wraps, "t3", wrap_id="w3", session_id="sess-c", created_ms=4)
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed: closures.task_id"):
        insert_closure(two_wraps, "t1", closed_by_task_id="t3", wrap_id="w3", created_ms=4)
    assert two_wraps.execute("SELECT closed_by_task_id FROM closures").fetchall() == [("t2",)]


@pytest.mark.parametrize("column", ["task_id", "closed_by_task_id", "wrap_id"])
def test_a_closure_needs_existing_tasks_and_wrap(two_wraps: sqlite3.Connection, column: str) -> None:
    row = {"task_id": "t1", column: "no-such-id"}
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
        insert_closure(two_wraps, row.pop("task_id"), **row)


@pytest.mark.parametrize("table", M2_TABLES)
def test_m2_tables_are_append_only(conn: sqlite3.Connection, table: str) -> None:
    insert_wrap(conn)
    insert_evidence(conn)
    insert_task(conn)
    with pytest.raises(sqlite3.IntegrityError, match=f"{table} is append-only"):
        conn.execute(f"UPDATE {table} SET created_ms = 99")
    with pytest.raises(sqlite3.IntegrityError, match=f"{table} is append-only"):
        conn.execute(f"DELETE FROM {table}")
    assert conn.execute(f"SELECT count(*), max(created_ms) FROM {table}").fetchone() == (1, 2)


@pytest.mark.parametrize(
    ("insert", "column", "bad"),
    [
        (insert_wrap, "checks_status", "present"),
        (insert_evidence, "kind", "file_deleted"),
        (insert_evidence, "result", "ok"),
        (insert_evidence, "attribution", "someone"),
        (insert_task, "label", "done"),
    ],
)
def test_check_constraints_reject_unknown_values(conn: sqlite3.Connection, insert, column: str, bad: str) -> None:
    if insert is not insert_wrap:
        insert_wrap(conn)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
        insert(conn, "x1", **{column: bad})


def test_one_task_per_claim_index_in_a_wrap(conn: sqlite3.Connection) -> None:
    insert_wrap(conn)
    insert_task(conn, "t1", claim_index=0)
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
        insert_task(conn, "t2", claim_index=0)
    insert_task(conn, "t3", claim_index=1)
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 2


@pytest.mark.parametrize("insert", [insert_evidence, insert_task])
def test_evidence_and_tasks_need_an_existing_wrap(conn: sqlite3.Connection, insert) -> None:
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
        insert(conn, "x1", wrap_id="no-such-wrap")
