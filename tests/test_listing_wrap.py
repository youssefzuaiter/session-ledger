"""M2-CP-D: the `WRAP` column of `list` (docs/M2.md §4.5, D-D6)."""

from __future__ import annotations

import json
from typing import Any

from helpers import make_event
from hookrun import run_cli
from wrapdata import T_VERIFY, ev, saved_wrap

from session_ledger import db, listing, wrap
from session_ledger.listing import Filters, iso_utc, label_counts_text, load_timeline, query_sessions

SID = "8d908865-92b1-4233-9bbc-6b7d84ce4c24"
OTHER = "0c1ef3a2-1111-4222-8333-944455556666"
NOW = T_VERIFY + 3_600_000


def _start(conn, sid: str, ms: int, **kw: Any) -> None:
    fields = {"source": "startup", "project_dir": "/r", "cwd": "/r", "is_git_repo": True, "head_sha": "a" * 40,
              "branch": "main", "head_state": "branch", "dirty_count": 0, **kw}
    assert db.insert_event(conn, make_event(sid, "session_start", ms, **fields))


def _rows(conn) -> dict[str, dict[str, Any]]:
    return {v.row["session_id"]: v.row for v in query_sessions(conn, Filters(include_headless=True), NOW).views}


def test_labels_are_shown_in_the_order_of_the_spec() -> None:
    assert tuple(listing.LABEL_SHOWN) == wrap.LABELS
    assert label_counts_text({}) == "no claims"
    assert label_counts_text({"open": 1, "verified": 2, "dropped": 0}) == "2 verified, 1 open"


def test_a_session_never_wrapped(conn) -> None:
    _start(conn, SID, T_VERIFY - 60_000)
    row = _rows(conn)[SID]
    assert list(row)[-1] == "wrap" and row["wrap"] is None
    text = listing.format_text(query_sessions(conn, Filters(), NOW), NOW, spool_ingested=0, verbose=False)
    header, line = text.splitlines()[:2]
    assert header.split()[-1] == "WRAP" and line.split()[-1] == "-"


def test_the_latest_wrap_counts(conn) -> None:
    _start(conn, SID, T_VERIFY - 60_000)
    _start(conn, OTHER, T_VERIFY - 50_000)
    saved_wrap(conn, [("A", [ev()]), ("B", [])], ["verified", "open"], session_id=SID, created_ms=T_VERIFY)
    latest = saved_wrap(conn, [("A", [ev()]), ("B", [ev()]), ("C", [])], ["verified", "verified", "claimed_only"],
                        session_id=SID, created_ms=T_VERIFY + 10_000)
    saved_wrap(conn, [], [], session_id=OTHER, created_ms=T_VERIFY + 20_000)
    rows = _rows(conn)
    assert rows[SID]["wrap"] == {"id": latest.wrap_row["id"], "created_ms": T_VERIFY + 10_000,
                                 "created_iso": iso_utc(T_VERIFY + 10_000),
                                 "counts": {"verified": 2, "claimed_only": 1}}
    assert rows[OTHER]["wrap"]["counts"] == {}
    text = listing.format_text(query_sessions(conn, Filters(), NOW), NOW, spool_ingested=0, verbose=False)
    by_sid = {line.split()[0]: line for line in text.splitlines()[1:]}
    assert by_sid[SID[:8]].endswith("  2 verified, 1 claimed only")
    assert by_sid[OTHER[:8]].endswith("  no claims")


def test_a_tie_in_time_is_broken_by_the_wrap_id(conn) -> None:
    _start(conn, SID, T_VERIFY - 60_000)
    plans = [saved_wrap(conn, [("A", [])], [label], session_id=SID, created_ms=T_VERIFY)
             for label in ("open", "claimed_only")]
    winner = max(plans, key=lambda p: p.wrap_row["id"])
    assert _rows(conn)[SID]["wrap"]["id"] == winner.wrap_row["id"]


def test_the_session_timeline_and_json(conn) -> None:
    _start(conn, SID, T_VERIFY - 60_000)
    plan = saved_wrap(conn, [("A", [ev(result="fail")])], ["failed"], session_id=SID)
    timeline = load_timeline(conn, SID)
    assert timeline.view.row["wrap"]["id"] == plan.wrap_row["id"]
    assert listing.format_timeline_text(timeline, NOW, verbose=False).splitlines()[1].endswith("  1 failed")
    out = json.loads(listing.format_timeline_json(timeline))
    assert out["session"]["wrap"]["counts"] == {"failed": 1}
    listed = json.loads(listing.format_json(query_sessions(conn, Filters(), NOW), NOW, spool_ingested=0))
    assert listed["sessions"][0]["wrap"]["created_iso"] == iso_utc(plan.wrap_row["created_ms"])


def test_list_json_from_the_cli(isolated) -> None:
    conn = db.connect(isolated.paths.db, busy_timeout_ms=1000)
    try:
        _start(conn, SID, T_VERIFY - 60_000)
        _start(conn, OTHER, T_VERIFY - 50_000)
        plan = saved_wrap(conn, [("A", [])], ["open"], session_id=SID)
    finally:
        conn.close()
    cp = run_cli(["list", "--json"], cwd=isolated.root)
    assert cp.returncode == 0, cp.stderr
    wraps = {s["session_id"]: s["wrap"] for s in json.loads(cp.stdout)["sessions"]}
    assert wraps[OTHER] is None and wraps[SID]["id"] == plan.wrap_row["id"]
    text = run_cli(["list"], cwd=isolated.root).stdout
    assert "WRAP" in text.splitlines()[0] and "1 open" in text
