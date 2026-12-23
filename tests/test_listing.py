"""CP-E: `list` rows, filters, timeline and output (docs/M1.md §4.4; T52–T54 in-process)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
from helpers import make_event

from session_ledger import db, listing
from session_ledger.listing import (
    EVENT_KEYS,
    ROW_KEYS,
    Filters,
    SessionLookupError,
    branch_text,
    head_text,
    load_timeline,
    parse_since,
    query_sessions,
    relative,
    resolve_session,
)

NOW = 1_796_400_000_000
HOUR = 3_600_000
DAY = 24 * HOUR
A = "a" * 40
B = "b" * 40
SID = "8d908865-92b1-4233-9bbc-6b7d84ce4c24"


def _git(sha: str = A, *, branch: str | None = "main", head_state: str = "branch", dirty: int = 0) -> dict[str, Any]:
    return {"is_git_repo": True, "head_sha": sha, "branch": branch, "head_state": head_state, "dirty_count": dirty}


def _ev(conn: sqlite3.Connection, sid: str, event_type: str, ms: int, **kw: Any) -> None:
    assert db.insert_event(conn, make_event(sid, event_type, ms, **kw))


def _start(conn, sid: str, ms: int, project: str | None = None, **kw: Any) -> None:
    fields = {"source": "startup", "project_dir": project, "cwd": project, **_git(), **kw}
    _ev(conn, sid, "session_start", ms, **fields)


def _end(conn, sid: str, ms: int, **kw: Any) -> None:
    _ev(conn, sid, "session_end", ms, **{"end_reason": "prompt_input_exit", **_git(), **kw})


def _reconcile(conn, sid: str, ms: int, reason: str = "no_session_end_recorded") -> None:
    payload = {"confidence": "unconfirmed", "reason": reason}
    _ev(conn, sid, "reconcile_discovered", ms, capture_quality="partial", missing_fields=("git_snapshot",),
        payload=payload)


def _rows(conn, f: Filters | None = None, now: int = NOW) -> list[dict[str, Any]]:
    return [v.row for v in query_sessions(conn, f or Filters(), now).views]


def _one(conn) -> listing.View:
    (view,) = query_sessions(conn, Filters(), NOW).views
    return view


# ------------------------------------------------------------------ rows


def test_row_for_a_session_that_moved_head(conn, isolated) -> None:
    proj = str(isolated.home / "proj")
    _start(conn, SID, NOW - 2 * HOUR, proj, **_git(A, dirty=0))
    _end(conn, SID, NOW - HOUR, **_git(B, dirty=2))
    view = _one(conn)
    row = view.row
    assert tuple(row) == ROW_KEYS
    assert (row["lifecycle_status"], row["ended_ms"], row["end_reason"]) == ("ended", NOW - HOUR, "prompt_input_exit")
    assert (row["head_baseline"], row["head_latest"], row["dirty_count"], row["branch"]) == (A, B, 2, "main")
    assert (row["is_git_repo"], row["partial"], row["project"], row["cwd"]) == (True, False, proj, proj)
    assert row["last_event_iso"] == listing.iso_utc(NOW - HOUR)
    cells = listing._cells(view, NOW, verbose=False)
    assert cells[0] == SID[:8] and cells[1].startswith("1h ago  ")
    assert cells[3:8] == ("~/proj", "main", "aaaaaaa→bbbbbbb", "2", "")


@pytest.mark.parametrize(
    ("is_git_repo", "head_state", "branch", "has_snapshot", "expected"),
    [
        (True, "branch", "main", True, "main"),
        (True, "detached", None, True, "(detached)"),
        (True, "unborn", "main", True, "main (unborn)"),
        (True, "unborn", None, True, "(unborn)"),
        (False, None, None, True, "no git"),
        (None, None, None, True, "?"),  # git step skipped
        (True, None, None, True, "?"),  # status step failed
        (None, None, None, False, "-"),  # only reconcile events
    ],
)
def test_branch_text(is_git_repo, head_state, branch, has_snapshot, expected) -> None:
    assert branch_text(is_git_repo, head_state, branch, has_snapshot=has_snapshot) == expected


@pytest.mark.parametrize(
    ("baseline", "latest", "expected"),
    [(A, A, "aaaaaaa"), (A, B, "aaaaaaa→bbbbbbb"), (None, B, "-→bbbbbbb"), (A, None, "aaaaaaa→-"), (None, None, "-")],
)
def test_head_text(baseline, latest, expected) -> None:
    assert head_text(baseline, latest) == expected


def test_detached_session_end_to_end(conn) -> None:
    _start(conn, SID, NOW - HOUR, "/p", **_git(A, branch=None, head_state="detached"))
    view = _one(conn)
    assert listing._cells(view, NOW, verbose=False)[4:6] == ("(detached)", "aaaaaaa")


def test_baseline_is_kept_after_a_resume(conn) -> None:
    _start(conn, SID, NOW - 3 * HOUR, "/p", **_git(A))
    _start(conn, SID, NOW - HOUR, "/p", source="resume", **_git(B, dirty=4))
    row = _one(conn).row
    assert (row["head_baseline"], row["head_latest"], row["dirty_count"]) == (A, B, 4)


def test_latest_snapshot_ignores_a_later_reconcile_event(conn) -> None:
    _start(conn, SID, NOW - 3 * DAY, "/p", **_git(A, dirty=3))
    _reconcile(conn, SID, NOW - DAY)
    view = _one(conn)
    assert (view.row["lifecycle_status"], view.row["dirty_count"], view.row["branch"]) == ("recovery_candidate", 3, "main")
    assert view.row["partial"] is True  # the reconcile event is partial
    assert listing._cells(view, NOW, verbose=False)[7] == "partial"


def test_only_reconcile_events_show_no_snapshot(conn) -> None:
    _reconcile(conn, SID, NOW - DAY)
    view = _one(conn)
    assert not view.has_snapshot
    assert listing._cells(view, NOW, verbose=False)[3:7] == ("-", "-", "-", "-")


def test_non_git_session(conn) -> None:
    _start(conn, SID, NOW - HOUR, "/p", is_git_repo=False, head_sha=None, branch=None, head_state=None,
           dirty_count=None)
    view = _one(conn)
    assert view.row["is_git_repo"] is False
    assert listing._cells(view, NOW, verbose=False)[4:7] == ("no git", "-", "-")


def test_project_falls_back_to_repo_root_then_cwd(conn) -> None:
    _start(conn, "s1", NOW - 1, None, repo_root="/repo", cwd="/repo/sub")
    _start(conn, "s2", NOW - 2, None, cwd="/only/cwd")
    rows = {r["session_id"]: r for r in _rows(conn)}
    assert (rows["s1"]["project"], rows["s2"]["project"]) == ("/repo", "/only/cwd")


# ------------------------------------------------------------------ ordering and filters


def _population(conn) -> None:
    _start(conn, "new-interactive", NOW - HOUR, "/w/alpha", run_kind="interactive")
    _start(conn, "old-interactive", NOW - 10 * DAY, "/w/beta", run_kind="interactive")
    _start(conn, "headless-run", NOW - 2 * HOUR, "/w/alpha", run_kind="headless")
    _start(conn, "unknown-kind", NOW - 3 * HOUR, "/w/gamma")
    _end(conn, "unknown-kind", NOW - 3 * HOUR + 1000)
    _reconcile(conn, "candidate", NOW - 5 * DAY)


def test_newest_first_and_headless_hidden(conn) -> None:
    _population(conn)
    result = query_sessions(conn, Filters(), NOW)
    assert [v.row["session_id"] for v in result.views] == [
        "new-interactive", "unknown-kind", "candidate", "old-interactive"
    ]
    assert (result.headless_hidden, result.more) == (1, False)
    shown = query_sessions(conn, Filters(include_headless=True), NOW)
    assert "headless-run" in [v.row["session_id"] for v in shown.views] and shown.headless_hidden == 0


@pytest.mark.parametrize(
    ("f", "expected", "hidden"),
    [
        (Filters(since_ms=DAY), ["new-interactive", "unknown-kind"], 1),
        (Filters(since_ms=7 * DAY), ["new-interactive", "unknown-kind", "candidate"], 1),
        (Filters(status="ended"), ["unknown-kind"], 0),
        (Filters(status="recovery_candidate"), ["candidate"], 0),
        (Filters(project="alpha"), ["new-interactive"], 1),
        (Filters(project="alpha", include_headless=True), ["new-interactive", "headless-run"], 0),
        (Filters(project="nowhere"), [], 0),
    ],
)
def test_filters(conn, f: Filters, expected: list[str], hidden: int) -> None:
    _population(conn)
    result = query_sessions(conn, f, NOW)
    assert ([v.row["session_id"] for v in result.views], result.headless_hidden) == (expected, hidden)


def test_project_filter_matches_repo_root_and_cwd(conn) -> None:
    _start(conn, "by-root", NOW - 1, None, repo_root="/code/needle-repo", cwd="/elsewhere")
    _start(conn, "by-cwd", NOW - 2, None, cwd="/tmp/needle-cwd")
    _start(conn, "no-match", NOW - 3, "/code/other")
    assert [r["session_id"] for r in _rows(conn, Filters(project="needle"))] == ["by-root", "by-cwd"]


def test_limit_reports_more(conn) -> None:
    for i in range(5):
        _start(conn, f"s{i}", NOW - i * HOUR, "/p")
    result = query_sessions(conn, Filters(limit=3), NOW)
    assert ([v.row["session_id"] for v in result.views], result.more) == (["s0", "s1", "s2"], True)
    assert query_sessions(conn, Filters(limit=5), NOW).more is False
    text = listing.format_text(result, NOW, spool_ingested=0, verbose=False)
    assert "more sessions match; showing the newest 3 (--limit)" in text


@pytest.mark.parametrize(("text", "ms"), [("30m", 30 * 60_000), ("12h", 12 * HOUR), ("7d", 7 * DAY), ("2w", 14 * DAY)])
def test_parse_since(text: str, ms: int) -> None:
    assert parse_since(text) == ms


@pytest.mark.parametrize("bad", ["7", "0d", "-1h", "3y", "d", "1.5h", "", "7 d"])
def test_parse_since_rejects(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_since(bad)


@pytest.mark.parametrize(
    ("age", "text"), [(0, "just now"), (59_999, "just now"), (60_000, "1m ago"), (2 * HOUR + 5, "2h ago"),
                      (3 * DAY, "3d ago"), (-5000, "just now")]
)
def test_relative(age: int, text: str) -> None:
    assert relative(NOW, NOW - age) == text


# ------------------------------------------------------------------ timeline (T54)


def test_t54_timeline_in_order_with_tie_reconcile_and_baseline(conn) -> None:
    t = NOW - 2 * DAY
    _start(conn, SID, t - HOUR, "/p", **_git(A))
    _end(conn, SID, t, **_git(B, dirty=1))
    _start(conn, SID, t, "/p", source="resume", **_git(B, dirty=1))  # equal ms: the end still counts as later
    _reconcile(conn, SID, t + DAY, reason="activity_after_recorded_end")
    tl = load_timeline(conn, SID)
    assert [(e["event_type"], e["occurred_ms"]) for e in tl.events] == [
        ("session_start", t - HOUR), ("session_start", t), ("session_end", t), ("reconcile_discovered", t + DAY)
    ]
    assert [e["baseline"] for e in tl.events] == [True, False, False, False]
    assert all(tuple(e) == EVENT_KEYS for e in tl.events)
    assert tl.events[3]["reconcile"]["reason"] == "activity_after_recorded_end"
    assert tl.events[0]["reconcile"] is None and tl.events[3]["missing_fields"] == ["git_snapshot"]
    assert tl.view.row["lifecycle_status"] == "recovery_candidate"
    text = listing.format_timeline_text(tl, NOW, verbose=False)
    lines = text.splitlines()
    assert lines[1].startswith(SID)  # the header row shows the full id
    assert "events, oldest first (4):" in lines
    assert "source=startup  full snapshot  main aaaaaaa dirty 0  unknown  [baseline]" in text
    assert "reason=prompt_input_exit  full snapshot  main bbbbbbb dirty 1" in text
    assert "unconfirmed: activity_after_recorded_end  partial snapshot: git_snapshot" in text


@pytest.mark.parametrize(("gap", "hidden"), [(4_900, 1), (5_100, 0)])
def test_display_dedupe_across_a_window_boundary(conn, gap: int, hidden: int) -> None:
    t = 1_796_000_002_600  # 2.6 s into a 5 s window: t + 4.9 s lands in the next window
    payload = {"session_id": SID, "source": "startup"}
    _start(conn, SID, t, "/p", payload=payload)
    _start(conn, SID, t + gap, "/p", payload=payload)
    _start(conn, SID, t + gap + 1, "/p", payload={"session_id": SID, "source": "resume"})  # differs: kept
    tl = load_timeline(conn, SID)
    assert tl.duplicates_hidden == hidden
    assert len(tl.events) == 3 - hidden
    assert tl.view.row["event_count"] == 3  # the raw count
    text = listing.format_timeline_text(tl, NOW, verbose=False)
    assert ("1 duplicate event(s) hidden" in text) is bool(hidden)


def test_reconcile_events_are_never_deduped(conn) -> None:
    _reconcile(conn, SID, NOW - DAY)
    _reconcile(conn, SID, NOW - DAY + 1000)
    assert load_timeline(conn, SID).duplicates_hidden == 0


def test_resolve_session(conn) -> None:
    for sid in ("abcd1234-one", "abcd5678-two", "zz"):
        _start(conn, sid, NOW - HOUR, "/p")
    assert resolve_session(conn, "abcd1234-one") == "abcd1234-one"
    assert resolve_session(conn, "abcd1") == "abcd1234-one"
    assert resolve_session(conn, "zz") == "zz"  # exact match, shorter than a prefix may be
    for text, fragment in (("abcd", "more than one"), ("abc", "at least 4"), ("nope-none", "no session")):
        with pytest.raises(SessionLookupError, match=fragment):
            resolve_session(conn, text)


# ------------------------------------------------------------------ output


def test_t53_json_keys_are_stable(conn) -> None:
    _population(conn)
    result = query_sessions(conn, Filters(), NOW)
    out = json.loads(listing.format_json(result, NOW, spool_ingested=2))
    assert list(out) == ["generated_ms", "spool_ingested", "headless_hidden", "sessions"]
    assert (out["generated_ms"], out["spool_ingested"], out["headless_hidden"]) == (NOW, 2, 1)
    assert all(list(row) == list(ROW_KEYS) for row in out["sessions"])
    tl = json.loads(listing.format_timeline_json(load_timeline(conn, "unknown-kind")))
    assert list(tl) == ["session", "events", "duplicates_hidden"]
    assert all(list(e) == list(EVENT_KEYS) for e in tl["events"])


def test_empty_ledger_text(conn) -> None:
    result = query_sessions(conn, Filters(), NOW)
    assert listing.format_text(result, NOW, spool_ingested=0, verbose=False) == "no sessions match\n"


def test_text_never_implies_work_completion(conn, isolated) -> None:
    proj = str(isolated.home / "proj")
    _start(conn, SID, NOW - 3 * DAY, proj)
    _end(conn, SID, NOW - 2 * DAY, capture_quality="partial", missing_fields=("git_status",))
    _reconcile(conn, SID, NOW - DAY, reason="activity_after_recorded_end")
    _start(conn, "other", NOW - HOUR, proj, run_kind="headless")
    texts = [
        listing.format_text(query_sessions(conn, Filters(include_headless=True), NOW), NOW, spool_ingested=1,
                            verbose=v)
        for v in (False, True)
    ]
    texts += [listing.format_timeline_text(load_timeline(conn, s), NOW, verbose=False) for s in (SID, "other")]
    for text in texts:
        lowered = text.lower()
        for word in ("complete", "done", "finish", "success", "crash", "abandon"):
            assert word not in lowered, (word, text)
