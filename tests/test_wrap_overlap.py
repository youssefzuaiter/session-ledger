"""M2-CP-A: overlapping-session lookup (docs/M2.md §3.1, with the transcript-mtime rule)."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest
from helpers import make_event

from session_ledger import db
from session_ledger.wrapctx import Baseline, find_baseline, find_overlapping

T0 = 1_796_000_000_000
MIN = 60_000
B = T0 + 100 * MIN  # the wrapped session's baseline
W = B + 100 * MIN  # the wrap
ME = "sess-wrapped"
REPO = {"repo_root": "/r", "git_common_dir": "/r/.git", "cwd": "/r"}


def _ev(conn, sid: str, kind: str, t: int, run_kind: str = "interactive", **fields) -> None:
    extra = {"source": "startup"} if kind == "session_start" else {"end_reason": "other"} if kind == "session_end" else {}
    extra.update(fields)
    db.insert_event(conn, make_event(sid, kind, t, run_kind=run_kind, **extra))


def _baseline(conn, **repo) -> Baseline:
    _ev(conn, ME, "session_start", B, **(repo or REPO))
    found = find_baseline(conn, ME, W)
    assert found is not None
    return found


def _ids(conn, baseline: Baseline, at_ms: int = W, **kw) -> list[str]:
    return [o.session_id for o in find_overlapping(conn, baseline, ME, at_ms, **kw)]


def _transcript(tmp: Path, name: str, mtime_ms: int) -> str:
    path = tmp / f"{name}.jsonl"
    path.write_text("{}\n")
    os.utime(path, ns=(mtime_ms * 1_000_000, mtime_ms * 1_000_000))
    return str(path)


# ----------------------------------------------------------------- clause 1: events in (B, W]


@pytest.mark.parametrize(
    ("t", "counted"),
    [(B + 1, True), (W, True), (W + 1, False)],
)
def test_clause_1_window_edges(conn: sqlite3.Connection, t: int, counted: bool) -> None:
    base = _baseline(conn)
    _ev(conn, "other", "session_start", t, **REPO)
    assert _ids(conn, base) == (["other"] if counted else [])


def test_an_end_exactly_at_the_baseline_is_not_inside_the_window(conn: sqlite3.Connection) -> None:
    base = _baseline(conn)
    _ev(conn, "other", "session_start", T0, **REPO)
    _ev(conn, "other", "session_end", B, **REPO)
    assert _ids(conn, base) == []


def test_a_session_closed_before_the_baseline_is_not_counted(conn: sqlite3.Connection) -> None:
    base = _baseline(conn)
    _ev(conn, "other", "session_start", T0, **REPO)
    _ev(conn, "other", "session_end", T0 + MIN, **REPO)
    assert _ids(conn, base) == []


def test_the_wrapped_session_itself_is_never_counted(conn: sqlite3.Connection) -> None:
    base = _baseline(conn)
    _ev(conn, ME, "session_end", B + MIN, **REPO)
    _ev(conn, ME, "session_start", B + 2 * MIN, source="resume", **REPO)
    assert _ids(conn, base) == []


# ----------------------------------------------------------------- same repository


def test_another_repository_is_not_counted(conn: sqlite3.Connection) -> None:
    base = _baseline(conn)
    _ev(conn, "other", "session_start", B + MIN, repo_root="/other", git_common_dir="/other/.git")
    _ev(conn, "nogit", "session_start", B + MIN, is_git_repo=False, cwd="/tmp")
    assert _ids(conn, base) == []


def test_another_worktree_of_the_same_repository_is_counted(conn: sqlite3.Connection) -> None:
    base = _baseline(conn)
    _ev(conn, "wt", "session_start", B + MIN, repo_root="/r-wt", git_common_dir="/r/.git", cwd="/r-wt")
    assert _ids(conn, base) == ["wt"]


def test_a_different_git_common_dir_at_the_same_root_is_another_repository(conn: sqlite3.Connection) -> None:
    base = _baseline(conn)
    _ev(conn, "reclone", "session_start", B + MIN, repo_root="/r", git_common_dir="/elsewhere/.git")
    assert _ids(conn, base) == []


def test_repo_root_decides_when_a_git_common_dir_is_null(conn: sqlite3.Connection) -> None:
    base = _baseline(conn)
    _ev(conn, "partial", "session_start", B + MIN, repo_root="/r", capture_quality="partial")
    _ev(conn, "partial-other", "session_start", B + MIN, repo_root="/other", capture_quality="partial")
    assert _ids(conn, base) == ["partial"]


def test_a_baseline_without_git_common_dir_matches_on_repo_root(conn: sqlite3.Connection) -> None:
    base = _baseline(conn, repo_root="/r", cwd="/r")
    assert base.git_common_dir is None
    _ev(conn, "full", "session_start", B + MIN, **REPO)
    assert _ids(conn, base) == ["full"]


def test_two_missing_repo_roots_are_not_the_same_repository(conn: sqlite3.Connection) -> None:
    """A session seen in the repo before the baseline, then later without any repository facts."""
    base = _baseline(conn, git_common_dir="/r/.git", cwd="/r", capture_quality="partial")
    assert base.repo_root is None
    _ev(conn, "later-nogit", "session_start", T0, git_common_dir="/r/.git", cwd="/r")
    _ev(conn, "later-nogit", "session_end", T0 + MIN, git_common_dir="/r/.git", cwd="/r")
    _ev(conn, "later-nogit", "session_start", B + MIN, source="resume", is_git_repo=False, cwd="/r")
    assert _ids(conn, base) == []


def test_the_same_folder_without_repository_facts_is_not_counted(conn: sqlite3.Connection) -> None:
    base = _baseline(conn)
    _ev(conn, "same-cwd", "session_start", T0, **REPO)
    _ev(conn, "same-cwd", "session_end", T0 + MIN, **REPO)
    _ev(conn, "same-cwd", "session_start", B + MIN, source="resume", cwd="/r", capture_quality="partial")
    assert _ids(conn, base) == []


def test_a_baseline_without_any_repository_has_no_overlap(conn: sqlite3.Connection) -> None:
    base = _baseline(conn, is_git_repo=False, cwd="/tmp")
    _ev(conn, "other", "session_start", B + MIN, is_git_repo=False, cwd="/tmp")
    assert _ids(conn, base) == []


# ----------------------------------------------------------------- run kinds and fields


def test_headless_and_recovery_candidate_sessions_count(conn: sqlite3.Connection) -> None:
    base = _baseline(conn)
    _ev(conn, "headless", "session_start", B + MIN, run_kind="headless", **REPO)
    _ev(conn, "recover", "session_start", T0, **REPO)
    _ev(conn, "recover", "reconcile_discovered", B + 2 * MIN, run_kind="unknown", capture_quality="partial", **REPO)
    found = {o.session_id: o for o in find_overlapping(conn, base, ME, W)}
    assert set(found) == {"headless", "recover"}
    assert found["headless"].run_kind == "headless"
    status = conn.execute("SELECT lifecycle_status FROM sessions WHERE session_id = 'recover'").fetchone()[0]
    assert status == "recovery_candidate"


def test_overlap_fields_and_order(conn: sqlite3.Connection) -> None:
    base = _baseline(conn)
    _ev(conn, "late", "session_start", B + 50 * MIN, cwd="/r/b", repo_root="/r", git_common_dir="/r/.git")
    _ev(conn, "early", "session_start", B + 10 * MIN, cwd="/r/a", repo_root="/r", git_common_dir="/r/.git")
    _ev(conn, "early", "session_end", B + 20 * MIN, cwd="/r/a2", repo_root="/r", git_common_dir="/r/.git")
    _ev(conn, "early", "session_start", B + 30 * MIN, source="resume", cwd="/tmp", is_git_repo=False)
    found = find_overlapping(conn, base, ME, W)
    assert [o.session_id for o in found] == ["early", "late"]
    early = found[0]
    assert (early.first_ms, early.last_ms, early.folder, early.run_kind) == (B + 10 * MIN, B + 20 * MIN, "/r/a2", "interactive")


# ----------------------------------------------------------------- clause 2: open across the baseline


def test_open_across_with_a_transcript_changed_since_the_baseline(conn: sqlite3.Connection, tmp_path: Path) -> None:
    base = _baseline(conn)
    _ev(conn, "busy", "session_start", T0, transcript_path=_transcript(tmp_path, "busy", B + MIN), **REPO)
    _ev(conn, "touched-at-b", "session_start", T0, transcript_path=_transcript(tmp_path, "at-b", B), **REPO)
    assert sorted(_ids(conn, base)) == ["busy", "touched-at-b"]


def test_open_across_but_idle_since_before_the_baseline_is_left_out(conn: sqlite3.Connection, tmp_path: Path) -> None:
    base = _baseline(conn)
    _ev(conn, "idle", "session_start", T0, transcript_path=_transcript(tmp_path, "idle", B - 1), **REPO)
    assert _ids(conn, base) == []


def test_open_across_with_an_unknown_or_missing_transcript_counts(conn: sqlite3.Connection, tmp_path: Path) -> None:
    base = _baseline(conn)
    _ev(conn, "no-path", "session_start", T0, **REPO)
    _ev(conn, "missing", "session_start", T0, transcript_path=str(tmp_path / "gone.jsonl"), **REPO)
    assert sorted(_ids(conn, base)) == ["missing", "no-path"]


def test_a_stat_error_counts_the_session(conn: sqlite3.Connection, tmp_path: Path) -> None:
    base = _baseline(conn)
    _ev(conn, "locked", "session_start", T0, transcript_path=_transcript(tmp_path, "locked", B - MIN), **REPO)

    def refuse(path: str) -> os.stat_result:
        raise PermissionError(13, "denied", path)

    assert _ids(conn, base, stat=refuse) == ["locked"]


def test_a_start_and_end_at_the_same_ms_is_closed(conn: sqlite3.Connection) -> None:
    base = _baseline(conn)
    _ev(conn, "tie", "session_start", T0, **REPO)
    _ev(conn, "tie", "session_end", T0, **REPO)
    assert _ids(conn, base) == []


def test_open_across_needs_its_start_in_the_same_repository(conn: sqlite3.Connection) -> None:
    base = _baseline(conn)
    _ev(conn, "moved", "session_start", T0, repo_root="/other", git_common_dir="/other/.git")
    _ev(conn, "moved", "session_end", T0 + MIN, **REPO)
    _ev(conn, "moved", "session_start", T0 + 2 * MIN, repo_root="/other", git_common_dir="/other/.git")
    assert _ids(conn, base) == []


def test_an_end_recorded_elsewhere_still_closes_it(conn: sqlite3.Connection) -> None:
    base = _baseline(conn)
    _ev(conn, "wandered", "session_start", T0, **REPO)
    _ev(conn, "wandered", "session_end", T0 + MIN, is_git_repo=False, cwd="/tmp")
    assert _ids(conn, base) == []


def test_a_start_at_the_baseline_ms_is_open_across(conn: sqlite3.Connection) -> None:
    base = _baseline(conn)
    _ev(conn, "same-ms", "session_start", B, **REPO)
    assert _ids(conn, base) == ["same-ms"]
