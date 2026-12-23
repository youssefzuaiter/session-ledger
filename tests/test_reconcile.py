"""CP-D: reconcile decisions and events (docs/M1.md §4.3; T42–T47, T59–T60, T63–T67, T70–T71)."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from helpers import counts, make_event, session_row
from transcripts import CONTENT_MARKER, DAY_MS, HOUR_MS, record, session_transcript, untimestamped_transcript, write_transcript

from session_ledger import db, log, reconcile, spool
from session_ledger.config import INACTIVITY_THRESHOLD_MS as INACT
from session_ledger.config import TRANSCRIPT_GRACE_MS as GRACE
from session_ledger.db import SessionState
from session_ledger.reconcile import AFTER_END, NO_END, Decision, decide
from session_ledger.transcript import read_transcript

NOW = 1_796_400_000_000
OLD = NOW - 2 * DAY_MS  # comfortably past the 6 h threshold
SID = "8d908865-92b1-4233-9bbc-6b7d84ce4c24"


@pytest.fixture
def projects(isolated) -> Path:
    path = isolated.paths.projects_dir
    path.mkdir()
    return path


def _run(conn: sqlite3.Connection, isolated, now: int = NOW) -> reconcile.ReconcileReport:
    return reconcile.run(conn, isolated.paths.projects_dir, isolated.paths.spool_dir, now=now)


def _events(conn: sqlite3.Connection, session_id: str = SID) -> list[dict[str, Any]]:
    cur = conn.execute("SELECT * FROM events WHERE session_id = ? ORDER BY occurred_ms, id", (session_id,))
    names = [d[0] for d in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def _candidates(conn: sqlite3.Connection, session_id: str = SID) -> list[dict[str, Any]]:
    return [e for e in _events(conn, session_id) if e["event_type"] == "reconcile_discovered"]


def _hook(conn: sqlite3.Connection, event_type: str, occurred_ms: int, session_id: str = SID) -> None:
    assert db.insert_event(conn, make_event(session_id, event_type, occurred_ms))


def _status(conn: sqlite3.Connection, session_id: str = SID) -> str:
    row = session_row(conn, session_id)
    assert row is not None
    return str(row["lifecycle_status"])


def _bucket_of(report: reconcile.ReconcileReport) -> dict[str, int]:
    return {k: v for k, v in report.counts().items() if v and k != "scanned"}


# ------------------------------------------------------------------ decide


def _state(last_event: int, lifecycle: str | None, lifecycle_ms: int | None = None) -> SessionState:
    return SessionState(last_event, lifecycle, last_event if lifecycle_ms is None and lifecycle else lifecycle_ms)


@pytest.mark.parametrize(
    ("activity", "state", "expected"),
    [
        # unknown session: only the inactivity threshold matters (== threshold is inactive)
        (NOW - INACT, None, Decision("candidate", NO_END)),
        (NOW - INACT + 1, None, Decision("possibly_active")),
        # latest lifecycle is a session_end: grace boundary
        (OLD + GRACE, _state(OLD, "session_end"), Decision("skipped_known")),
        (OLD + GRACE + 1, _state(OLD, "session_end"), Decision("candidate", AFTER_END, OLD, GRACE + 1)),
        # a recent recorded end still wins first (T71 order), even with recent activity before it
        (NOW - 10, _state(NOW - 5, "session_end"), Decision("skipped_known")),
        # activity after the end, but recent → possibly_active
        (NOW - HOUR_MS, _state(OLD, "session_end"), Decision("possibly_active")),
        # latest lifecycle is a start: never skipped_known; protected only by the threshold
        (OLD - DAY_MS, _state(NOW - INACT + 1, "session_start"), Decision("possibly_active")),
        (OLD - DAY_MS, _state(NOW - INACT, "session_start"), Decision("candidate", NO_END)),
        (OLD + GRACE * 100, _state(OLD, "session_start"), Decision("candidate", NO_END)),
        # only reconcile events so far (no lifecycle event)
        (OLD, _state(OLD + 1, None), Decision("candidate", NO_END)),
        (OLD, _state(NOW - 1, None), Decision("possibly_active")),
        # an end whose last_event_ms is a later reconcile event: grace counts from last_event_ms
        (OLD + 10 * GRACE, SessionState(OLD + 10 * GRACE - GRACE, "session_end", OLD), Decision("skipped_known")),
    ],
)
def test_decide(activity: int, state: SessionState | None, expected: Decision) -> None:
    assert decide(activity, state, now=NOW, inactivity_ms=INACT, grace_ms=GRACE) == expected


def test_session_state_tie_counts_the_end_as_latest(conn: sqlite3.Connection) -> None:
    _hook(conn, "session_end", OLD)
    _hook(conn, "session_start", OLD)
    state = db.session_state(conn, SID)
    assert state == SessionState(OLD, "session_end", OLD)
    assert db.session_state(conn, "unknown-session") is None


def test_session_state_ignores_reconcile_events_for_the_lifecycle(conn: sqlite3.Connection) -> None:
    _hook(conn, "session_start", OLD)
    _hook(conn, "session_end", OLD + 1000)
    _hook(conn, "reconcile_discovered", OLD + 5000)
    assert db.session_state(conn, SID) == SessionState(OLD + 5000, "session_end", OLD + 1000)


def test_insert_event_locked_needs_a_transaction(conn: sqlite3.Connection) -> None:
    with pytest.raises(db.LedgerDBError):
        db.insert_event_locked(conn, make_event(SID))
    assert counts(conn) == (0, 0)


# ------------------------------------------------------------------ T42–T47


def test_t42_unknown_session_inactive_becomes_an_unconfirmed_candidate(isolated, projects, conn) -> None:
    path = session_transcript(projects, SID, first_ms=OLD - 60_000, last_ms=OLD, cwd="/Users/USER/proj", branch="main")
    report = _run(conn, isolated)
    assert _bucket_of(report) == {"new_candidates": 1}
    (ev,) = _events(conn)
    assert ev["event_type"] == "reconcile_discovered"
    assert (ev["occurred_ms"], ev["capture_quality"], json.loads(ev["missing_fields_json"])) == (NOW, "partial", ["git_snapshot"])
    assert (ev["is_git_repo"], ev["head_sha"], ev["branch"], ev["dirty_count"], ev["repo_root"]) == (None,) * 5
    assert (ev["run_kind"], ev["run_kind_basis"], ev["ingested_from_spool"]) == ("unknown", None, 0)
    assert (ev["cwd"], ev["transcript_path"]) == (os.path.realpath("/Users/USER/proj"), os.path.abspath(path))
    assert ev["idempotency_key"] == db.reconcile_idempotency_key(SID, OLD)
    assert json.loads(ev["payload_json"]) == {
        "confidence": "unconfirmed",
        "reason": "no_session_end_recorded",
        "known_to_ledger": False,
        "last_transcript_activity_ms": OLD,
        "inactive_for_ms": NOW - OLD,
        "activity_source": "record",
        "filename_mismatch": False,
        "first_transcript_activity_ms": OLD - 60_000,
        "transcript_git_branch": "main",
    }
    assert _status(conn) == "recovery_candidate"


def test_t43_filename_mismatch_uses_the_record_session_id(isolated, projects, conn) -> None:
    session_transcript(projects, SID, last_ms=OLD, name="0000-other-name")
    _run(conn, isolated)
    (ev,) = _candidates(conn)
    assert json.loads(ev["payload_json"])["filename_mismatch"] is True
    assert counts(conn) == (1, 1)


def test_t44_recently_active_transcript_writes_nothing(isolated, projects, conn) -> None:
    session_transcript(projects, SID, last_ms=NOW - HOUR_MS)
    report = _run(conn, isolated)
    assert _bucket_of(report) == {"possibly_active": 1}
    assert counts(conn) == (0, 0)


def test_t45_recorded_end_newer_than_activity_is_skipped_known(isolated, projects, conn) -> None:
    _hook(conn, "session_start", OLD - 100_000)
    _hook(conn, "session_end", OLD + 1000)
    session_transcript(projects, SID, last_ms=OLD)
    assert _bucket_of(_run(conn, isolated)) == {"skipped_known": 1}
    assert _candidates(conn) == [] and _status(conn) == "ended"


def test_t46_rerun_writes_nothing_and_new_activity_gives_one_more(isolated, projects, conn) -> None:
    session_transcript(projects, SID, last_ms=OLD)
    assert _bucket_of(_run(conn, isolated)) == {"new_candidates": 1}
    assert _bucket_of(_run(conn, isolated)) == {"possibly_active": 1}  # its own event is recent
    assert _bucket_of(_run(conn, isolated, NOW + 7 * HOUR_MS)) == {"already_recorded": 1}
    assert len(_candidates(conn)) == 1
    later = NOW + HOUR_MS
    session_transcript(projects, SID, last_ms=later)  # new activity, appended later
    assert _bucket_of(_run(conn, isolated, later + INACT + HOUR_MS)) == {"new_candidates": 1}
    assert _bucket_of(_run(conn, isolated, later + INACT + 8 * HOUR_MS)) == {"already_recorded": 1}
    assert [json.loads(e["payload_json"])["last_transcript_activity_ms"] for e in _candidates(conn)] == [OLD, later]


def test_t47_ended_then_resumed_is_started_and_not_skipped(isolated, projects, conn) -> None:
    _hook(conn, "session_start", OLD - 100_000)
    _hook(conn, "session_end", OLD)
    _hook(conn, "session_start", NOW - HOUR_MS)  # resume
    assert _status(conn) == "started"
    session_transcript(projects, SID, last_ms=OLD - 10)
    assert _bucket_of(_run(conn, isolated)) == {"possibly_active": 1}
    assert _candidates(conn) == [] and _status(conn) == "started"


# ------------------------------------------------------------------ T59, T60, T63–T67


def test_t59_resume_race_is_possibly_active(isolated, projects, conn) -> None:
    _hook(conn, "session_start", OLD - DAY_MS)  # startup long ago, no session_end
    session_transcript(projects, SID, last_ms=OLD)  # last activity 2 days ago
    _hook(conn, "session_start", NOW - 1000)  # resume recorded now; transcript not yet appended
    assert _bucket_of(_run(conn, isolated)) == {"possibly_active": 1}
    assert _candidates(conn) == [] and _status(conn) == "started"


def test_t60_empty_transcript_among_valid_ones(isolated, projects, conn) -> None:
    session_transcript(projects, SID, last_ms=OLD)
    write_transcript(projects, "e2231ede-1565-444f-94ae-9c23ac4b5abe", [])
    report = _run(conn, isolated)
    assert _bucket_of(report) == {"new_candidates": 1, "empty": 1}
    assert report.scanned == 2


@pytest.mark.parametrize("via", ["record", "mtime"])
def test_t63_clean_end_with_late_transcript_write_is_skipped_known(isolated, projects, conn, via: str) -> None:
    t = OLD
    _hook(conn, "session_start", t - 60_000)
    _hook(conn, "session_end", t)
    if via == "record":
        path = session_transcript(projects, SID, last_ms=t + 149)
    else:
        path = untimestamped_transcript(projects, SID, mtime_ms=t + 149)
    info = read_transcript(path)
    assert info is not None and (info.last_activity_ms, info.activity_source) == (t + 149, via)
    assert _bucket_of(_run(conn, isolated)) == {"skipped_known": 1}
    assert _candidates(conn) == [] and _status(conn) == "ended"


@pytest.mark.parametrize(("offset", "bucket"), [(GRACE, "skipped_known"), (GRACE + 1, "new_candidates")])
def test_t64_grace_boundary(isolated, projects, conn, offset: int, bucket: str) -> None:
    _hook(conn, "session_start", OLD - 60_000)
    _hook(conn, "session_end", OLD)
    session_transcript(projects, SID, last_ms=OLD + offset)
    assert _bucket_of(_run(conn, isolated)) == {bucket: 1}
    if bucket == "new_candidates":
        (ev,) = _candidates(conn)
        assert json.loads(ev["payload_json"])["reason"] == "activity_after_recorded_end"


@pytest.mark.parametrize("earlier_candidate", [False, True])
def test_t66_activity_after_recorded_end(isolated, projects, conn, earlier_candidate: bool) -> None:
    t = OLD - DAY_MS
    _hook(conn, "session_start", t - 60_000)
    _hook(conn, "session_end", t)
    if earlier_candidate:  # an earlier reconcile_discovered between the end and the new activity
        _hook(conn, "reconcile_discovered", t + 60_000)
    activity = t + GRACE + 3_600_000
    session_transcript(projects, SID, last_ms=activity)
    assert _bucket_of(_run(conn, isolated)) == {"new_candidates": 1}
    ev = _candidates(conn)[-1]
    payload = json.loads(ev["payload_json"])
    assert (payload["confidence"], payload["reason"]) == ("unconfirmed", "activity_after_recorded_end")
    assert (payload["ended_ms"], payload["gap_ms"]) == (t, activity - t)
    assert payload["known_to_ledger"] is True
    assert _status(conn) == "recovery_candidate"


def test_t67_ended_resumed_then_quiet(isolated, projects, conn) -> None:
    t0, t1, t2 = OLD - DAY_MS, OLD - DAY_MS + 60_000, OLD - DAY_MS + 120_000
    _hook(conn, "session_start", t0)
    _hook(conn, "session_end", t1)
    _hook(conn, "session_start", t2)  # resume, no later end
    session_transcript(projects, SID, last_ms=t2 + GRACE + 60_000)
    assert _bucket_of(_run(conn, isolated)) == {"new_candidates": 1}
    (ev,) = _candidates(conn)
    payload = json.loads(ev["payload_json"])
    assert (payload["confidence"], payload["reason"]) == ("unconfirmed", "no_session_end_recorded")
    assert "ended_ms" not in payload and "gap_ms" not in payload
    assert _status(conn) == "recovery_candidate"


# ------------------------------------------------------------------ T70, T71


def _killed_silent_resume(conn: sqlite3.Connection, projects: Path) -> int:
    """T70 setup: start t0, end t1, resume start t2; every record is older than t1. Returns t2."""
    t0, t1, t2 = OLD - DAY_MS, OLD - DAY_MS + 60_000, OLD
    _hook(conn, "session_start", t0)
    _hook(conn, "session_end", t1)
    _hook(conn, "session_start", t2)
    session_transcript(projects, SID, last_ms=t1 - 5_000, mtime_ms=t2 + 500)  # mtime moved, records did not
    return t2


def test_t70_killed_silent_resume(isolated, projects, conn) -> None:
    t2 = _killed_silent_resume(conn, projects)
    assert _bucket_of(_run(conn, isolated, t2 + INACT - 1)) == {"possibly_active": 1}
    assert _candidates(conn) == [] and _status(conn) == "started"
    assert _bucket_of(_run(conn, isolated, t2 + INACT + 1)) == {"new_candidates": 1}
    (ev,) = _candidates(conn)
    payload = json.loads(ev["payload_json"])
    assert (payload["confidence"], payload["reason"]) == ("unconfirmed", "no_session_end_recorded")
    assert _status(conn) == "recovery_candidate"


def test_t71_late_end_after_a_candidate(isolated, projects, conn) -> None:
    t2 = _killed_silent_resume(conn, projects)
    discovered = t2 + INACT + 1
    _run(conn, isolated, discovered)
    _hook(conn, "session_end", discovered + 1000)  # the session's SessionEnd finally arrives
    assert _status(conn) == "ended"
    assert len(_candidates(conn)) == 1  # the candidate stays in events
    for later in (discovered + 2000, discovered + 8 * HOUR_MS):
        assert _bucket_of(_run(conn, isolated, later)) == {"skipped_known": 1}
    assert len(_candidates(conn)) == 1 and _status(conn) == "ended"


# ------------------------------------------------------------------ write safety


def test_a_hook_event_committed_during_the_check_wins(isolated, projects, conn, monkeypatch) -> None:
    session_transcript(projects, SID, last_ms=OLD)
    real = db.session_state
    calls: list[SessionState | None] = []

    def racing_state(c: sqlite3.Connection, sid: str) -> SessionState | None:
        state = real(c, sid)
        if not calls:  # after the unlocked read: a resume's SessionStart commits
            other = db.connect(isolated.paths.db, busy_timeout_ms=5000)
            try:
                db.insert_event(other, make_event(sid, "session_start", NOW - 10))
            finally:
                other.close()
        calls.append(state)
        return state

    monkeypatch.setattr(db, "session_state", racing_state)
    report = _run(conn, isolated)
    assert calls[0] is None and calls[1] is not None  # re-read under BEGIN IMMEDIATE
    assert _bucket_of(report) == {"possibly_active": 1}
    assert _candidates(conn) == [] and _status(conn) == "started"


def test_skips_take_no_write_lock(isolated, projects, conn) -> None:
    session_transcript(projects, SID, last_ms=NOW - HOUR_MS)  # possibly_active
    _hook(conn, "session_start", OLD - 1000, session_id="other-session")
    _hook(conn, "session_end", OLD, session_id="other-session")
    session_transcript(projects, "other-session", last_ms=OLD - 10)  # skipped_known
    holder = db.connect(isolated.paths.db, busy_timeout_ms=5000)
    holder.execute("BEGIN IMMEDIATE")
    try:
        quick = db.connect(isolated.paths.db, busy_timeout_ms=50)
        try:
            report = _run(quick, isolated)
        finally:
            quick.close()
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert _bucket_of(report) == {"possibly_active": 1, "skipped_known": 1}


def test_spool_is_ingested_first_and_once(isolated, projects, conn) -> None:
    spool.write_spool(isolated.paths.spool_dir, make_event(SID, "session_end", OLD + 10_000))
    _hook(conn, "session_start", OLD - 1000)
    session_transcript(projects, SID, last_ms=OLD)
    first = _run(conn, isolated)
    # the spooled end was ingested before the scan, so the session is up to date
    assert (first.spool_ingested, _bucket_of(first)) == (1, {"skipped_known": 1, "spool_ingested": 1})
    assert _run(conn, isolated).spool_ingested == 0
    assert [e["event_type"] for e in _events(conn)] == ["session_start", "session_end"]
    assert _events(conn)[1]["ingested_from_spool"] == 1


def test_scanned_is_the_sum_of_the_buckets_and_the_log_has_no_content(isolated, projects, conn) -> None:
    log.configure(isolated.paths.log, "reconcile")  # the fixture leaves logging off; main() configures it
    session_transcript(projects, SID, last_ms=OLD)  # new candidate
    session_transcript(projects, "aaaaaaaa-0000-4000-8000-000000000001", last_ms=NOW - HOUR_MS)  # possibly active
    write_transcript(projects, "bbbbbbbb-0000-4000-8000-000000000002", [])  # empty
    bad = write_transcript(projects, "cccccccc-0000-4000-8000-000000000003", [record("x y", OLD)])  # no valid id
    locked_file = session_transcript(projects, "dddddddd-0000-4000-8000-000000000004", last_ms=OLD)
    locked_dir = projects / "-Users-USER-locked"
    locked_dir.mkdir()
    locked_file.chmod(0)
    locked_dir.chmod(0)
    try:
        report = _run(conn, isolated)
    finally:
        locked_file.chmod(0o600)
        locked_dir.chmod(0o700)
    assert bad.exists()
    assert _bucket_of(report) == {"new_candidates": 1, "possibly_active": 1, "empty": 1, "unreadable": 3}
    assert report.scanned == sum(getattr(report, b) for b in reconcile.BUCKETS) == 6
    text = isolated.paths.log.read_text()
    assert CONTENT_MARKER not in text and "/Users/USER/proj" not in text and "-Users-USER-" not in text
    assert "recovery_candidate reason=no_session_end_recorded source=record" in text
    assert text.count("transcript_unreadable code=") == 2 and "project_dir_unlistable" in text
    assert "scanned=6 new_candidates=1" in text


def test_text_summary_never_implies_completion(isolated, projects, conn) -> None:
    session_transcript(projects, SID, last_ms=OLD)
    report = _run(conn, isolated)
    for verbose in (False, True):
        text = reconcile.format_text(report, verbose=verbose).lower()
        for word in ("crash", "abandon", "done", "complete", "finish", "success"):
            assert word not in text, word
    assert "recovery candidates (unconfirmed): 1 new" in reconcile.format_text(report, verbose=False)
    assert f"{SID[:8]}  new_candidates  no_session_end_recorded" in reconcile.format_text(report, verbose=True)
