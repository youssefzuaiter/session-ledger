"""M2-CP-A: baseline lookup (docs/M2.md §3.1, as changed by M2-CP0 D2)."""

from __future__ import annotations

import sqlite3

import pytest
from helpers import make_event

from session_ledger import db
from session_ledger.wrapctx import CONVERSATION_START_SOURCES, find_baseline

T0 = 1_796_000_000_000
MIN = 60_000
FAR = T0 + 1_000 * MIN
SID = "sess-wrapped"


def _start(conn: sqlite3.Connection, t: int, source: str | None, sid: str = SID, **fields) -> None:
    db.insert_event(conn, make_event(sid, "session_start", t, source=source, run_kind="interactive", **fields))


def _end(conn: sqlite3.Connection, t: int, sid: str = SID) -> None:
    db.insert_event(conn, make_event(sid, "session_end", t, end_reason="other", run_kind="interactive"))


def _source_and_time(conn: sqlite3.Connection, at_ms: int = FAR) -> tuple[str | None, int, int] | None:
    found = find_baseline(conn, SID, at_ms)
    return None if found is None else (found.source, found.occurred_ms, found.earlier_conversation_starts)


def test_conversation_starting_sources() -> None:
    assert frozenset({"startup", "clear", "fork"}) == CONVERSATION_START_SOURCES


def test_one_startup(conn: sqlite3.Connection) -> None:
    _start(conn, T0, "startup")
    _end(conn, T0 + MIN)
    assert _source_and_time(conn) == ("startup", T0, 0)


def test_startup_then_two_resumes_keeps_the_startup(conn: sqlite3.Connection) -> None:
    """M2-CP0 P3: a resumed session keeps its first start as baseline."""
    _start(conn, T0, "startup")
    _end(conn, T0 + MIN)
    _start(conn, T0 + 2 * MIN, "resume")
    _end(conn, T0 + 3 * MIN)
    _start(conn, T0 + 4 * MIN, "resume")
    assert _source_and_time(conn) == ("startup", T0, 0)


def test_three_startups_use_the_latest(conn: sqlite3.Connection) -> None:
    """M2-CP0 P7: Remote Control starts a new conversation under an id it used before."""
    for i in range(3):
        _start(conn, T0 + 10 * i * MIN, "startup")
        _end(conn, T0 + (10 * i + 5) * MIN)
    assert _source_and_time(conn) == ("startup", T0 + 20 * MIN, 2)


@pytest.mark.parametrize("source", ["clear", "fork"])
def test_only_a_clear_or_fork_start(conn: sqlite3.Connection, source: str) -> None:
    _start(conn, T0, source)
    assert _source_and_time(conn) == (source, T0, 0)


def test_only_resumes_use_the_earliest(conn: sqlite3.Connection) -> None:
    _start(conn, T0, "resume")
    _start(conn, T0 + MIN, "resume")
    _start(conn, T0 + 2 * MIN, "compact")
    assert _source_and_time(conn) == ("resume", T0, 0)


def test_resume_and_compact_never_move_it_and_the_count_covers_earlier_starts(conn: sqlite3.Connection) -> None:
    _start(conn, T0, "startup")
    _start(conn, T0 + MIN, "resume")
    _start(conn, T0 + 2 * MIN, "clear")
    _start(conn, T0 + 3 * MIN, "compact")
    _start(conn, T0 + 4 * MIN, "resume")
    assert _source_and_time(conn) == ("clear", T0 + 2 * MIN, 1)


def test_starts_after_the_wrap_are_ignored(conn: sqlite3.Connection) -> None:
    _start(conn, T0, "startup")
    _start(conn, T0 + 10 * MIN, "startup")
    assert _source_and_time(conn, at_ms=T0 + 5 * MIN) == ("startup", T0, 0)
    assert _source_and_time(conn, at_ms=T0 + 10 * MIN) == ("startup", T0 + 10 * MIN, 1)
    assert _source_and_time(conn, at_ms=T0 - 1) is None


def test_null_source_is_not_a_conversation_start(conn: sqlite3.Connection) -> None:
    _start(conn, T0, None)
    _start(conn, T0 + MIN, None)
    assert _source_and_time(conn) == (None, T0, 0)
    _start(conn, T0 + 2 * MIN, "startup")
    assert _source_and_time(conn) == ("startup", T0 + 2 * MIN, 0)


def test_no_start_means_no_baseline(conn: sqlite3.Connection) -> None:
    assert find_baseline(conn, SID, FAR) is None
    db.insert_event(conn, make_event(SID, "reconcile_discovered", T0, capture_quality="partial"))
    _end(conn, T0 + MIN)
    assert find_baseline(conn, SID, FAR) is None


def test_other_sessions_are_ignored(conn: sqlite3.Connection) -> None:
    _start(conn, T0, "resume")
    _start(conn, T0 + MIN, "startup", sid="someone-else")
    assert _source_and_time(conn) == ("resume", T0, 0)


def test_baseline_carries_the_snapshot_fields(conn: sqlite3.Connection) -> None:
    dirty = [
        {"xy": "??", "path": "notes.txt", "orig": None},
        {"xy": "R.", "path": "src/new.py", "orig": "src/old.py"},
        {"xy": ".M", "path": "README", "orig": None},
    ]
    _start(
        conn, T0, "startup", capture_quality="partial", is_git_repo=True, cwd="/r/sub", worktree_path="/r",
        repo_root="/r", git_common_dir="/r/.git", head_sha="a" * 40, branch="main", head_state="branch",
        dirty_count=3, dirty_files=dirty, dirty_truncated=True, transcript_path="/t/x.jsonl",
    )
    found = find_baseline(conn, SID, FAR)
    assert found is not None
    expected_id = conn.execute("SELECT id FROM events WHERE session_id = ?", (SID,)).fetchone()[0]
    assert found.id == expected_id
    assert (found.capture_quality, found.is_git_repo, found.cwd, found.worktree_path) == ("partial", True, "/r/sub", "/r")
    assert (found.repo_root, found.git_common_dir, found.head_sha) == ("/r", "/r/.git", "a" * 40)
    assert (found.branch, found.head_state, found.dirty_count, found.dirty_truncated) == ("main", "branch", 3, True)
    assert (found.transcript_path, found.run_kind) == ("/t/x.jsonl", "interactive")
    assert found.dirty_paths == frozenset({"notes.txt", "src/new.py", "src/old.py", "README"})


def test_a_start_without_git_facts(conn: sqlite3.Connection) -> None:
    _start(conn, T0, "startup", is_git_repo=False, cwd="/tmp/x")
    found = find_baseline(conn, SID, FAR)
    assert found is not None
    assert (found.is_git_repo, found.git_common_dir, found.head_sha, found.dirty_paths) == (False, None, None, frozenset())
