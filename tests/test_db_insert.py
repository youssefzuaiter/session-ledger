"""T05, T06, T07: atomic insert + projection, idempotency, dedup window."""

from __future__ import annotations

import sqlite3
import time

import pytest
from helpers import counts, make_event, session_row

from session_ledger import __version__, db

BASE = 1_796_000_000_000  # a multiple of DEDUP_WINDOW_MS


def test_t05_projection_fault_rolls_back_the_event(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args, **kwargs):
        raise RuntimeError("injected projection fault")

    monkeypatch.setattr(db, "_project_session", broken)
    with pytest.raises(RuntimeError, match="injected"):
        db.insert_event(conn, make_event())
    assert counts(conn) == (0, 0)
    assert not conn.in_transaction
    monkeypatch.undo()
    assert db.insert_event(conn, make_event()) is True
    assert counts(conn) == (1, 1)


def test_t06_duplicate_key_is_a_successful_no_op(conn: sqlite3.Connection) -> None:
    assert db.insert_event(conn, make_event(key="K", occurred_ms=BASE)) is True
    before = session_row(conn, "sess-0001")
    assert db.insert_event(conn, make_event(key="K", occurred_ms=BASE + 999, source="resume")) is False
    assert counts(conn) == (1, 1)
    assert session_row(conn, "sess-0001") == before


def test_t07_dedup_window(conn: sqlite3.Connection) -> None:
    payload = {"session_id": "sess-0001", "hook_event_name": "SessionEnd", "reason": "other", "cwd": "/w"}

    def end_at(ms: int):
        key = db.hook_idempotency_key("session_end", payload, ms)
        return make_event(event_type="session_end", occurred_ms=ms, key=key, payload=payload)

    assert db.insert_event(conn, end_at(BASE)) is True
    assert db.insert_event(conn, end_at(BASE + 1000)) is False  # 1 s apart, same window
    assert counts(conn)[0] == 1
    assert db.insert_event(conn, end_at(BASE + 6000)) is True  # 6 s apart
    assert counts(conn)[0] == 2


def test_idempotency_keys_depend_on_type_payload_and_window() -> None:
    p = {"session_id": "s", "source": "startup"}
    k = db.hook_idempotency_key("session_start", p, BASE)
    assert k == db.hook_idempotency_key("session_start", dict(reversed(list(p.items()))), BASE + 4999)
    assert k != db.hook_idempotency_key("session_end", p, BASE)
    assert k != db.hook_idempotency_key("session_start", {**p, "source": "resume"}, BASE)
    assert k != db.hook_idempotency_key("session_start", p, BASE + 5000)
    r = db.reconcile_idempotency_key("s", BASE)
    assert r == db.reconcile_idempotency_key("s", BASE) != db.reconcile_idempotency_key("s", BASE + 1)


def test_constraint_violations_are_not_swallowed(conn: sqlite3.Connection) -> None:
    with pytest.raises(db.LedgerDBError):
        db.insert_event(conn, make_event(event_type="session_paused"))
    with pytest.raises(db.LedgerDBError):
        db.insert_event(conn, make_event(capture_quality="mostly"))
    assert counts(conn) == (0, 0)
    assert not conn.in_transaction


def test_busy_beyond_timeout_raises_typed_error(isolated, conn: sqlite3.Connection) -> None:
    holder = sqlite3.connect(str(isolated.paths.db), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        short = db.connect(isolated.paths.db, busy_timeout_ms=100)
        try:
            t0 = time.monotonic()
            with pytest.raises(db.DatabaseBusyError):
                db.insert_event(short, make_event())
            assert time.monotonic() - t0 < 2.0
            assert not short.in_transaction
        finally:
            short.close()
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert counts(conn) == (0, 0)


def test_event_columns_are_stored_as_given(conn: sqlite3.Connection) -> None:
    ev = make_event(
        source="startup", missing_fields=["git_status"], is_git_repo=True, cwd="/w",
        dirty_count=1, dirty_files=[{"xy": "M.", "path": "a.py", "orig": None}],
        timings={"total": 5}, payload={"session_id": "sess-0001"}, ingested_from_spool=True,
        capture_quality="partial",
    )
    db.insert_event(conn, ev, now=BASE + 7)
    row = conn.execute(
        "SELECT missing_fields_json, is_git_repo, dirty_files_json, timings_json, payload_json,"
        " ingested_from_spool, tool_version, created_ms, length(id) FROM events"
    ).fetchone()
    assert row == (
        '["git_status"]', 1, '[{"orig":null,"path":"a.py","xy":"M."}]', '{"total":5}',
        '{"session_id":"sess-0001"}', 1, __version__, BASE + 7, 32,
    )
