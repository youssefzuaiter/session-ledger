"""T08–T11, T68: the `sessions` projection (docs/M1.md §3.4)."""

from __future__ import annotations

import functools
import random
import sqlite3
from typing import Any

import pytest
from helpers import event_id, make_event, session_row

from session_ledger import db
from session_ledger.schema import SESSION_COLUMNS

T = 1_796_000_000_000


def _status(conn: sqlite3.Connection, sid: str = "sess-0001") -> str:
    row = session_row(conn, sid)
    assert row is not None
    return row["lifecycle_status"]


def test_t08_start_end_and_older_reconcile(conn: sqlite3.Connection) -> None:
    db.insert_event(conn, make_event("a", "session_start", T))
    assert _status(conn, "a") == "started"
    db.insert_event(conn, make_event("a", "session_end", T + 2000))
    assert _status(conn, "a") == "ended"
    # A reconcile_discovered older than the session_end, inserted after it.
    db.insert_event(conn, make_event("a", "reconcile_discovered", T + 1000, capture_quality="partial"))
    assert _status(conn, "a") == "ended"
    # The same, inserted before the session_end.
    db.insert_event(conn, make_event("b", "session_start", T))
    db.insert_event(conn, make_event("b", "reconcile_discovered", T + 1000, capture_quality="partial"))
    assert _status(conn, "b") == "recovery_candidate"
    db.insert_event(conn, make_event("b", "session_end", T + 2000))
    assert _status(conn, "b") == "ended"


def test_t09_baseline_survives_resume_and_compact(conn: sqlite3.Connection) -> None:
    db.insert_event(conn, make_event(event_type="session_start", occurred_ms=T, key="startup", source="startup"))
    db.insert_event(conn, make_event(occurred_ms=T + 1000, key="resume", source="resume"))
    db.insert_event(conn, make_event(occurred_ms=T + 2000, key="compact", source="compact", capture_quality="partial"))
    row = session_row(conn, "sess-0001")
    assert row["baseline_event_id"] == event_id(conn, "startup")
    assert row["latest_start_event_id"] == event_id(conn, "compact")


def test_t10a_partial_first_start_stays_baseline(conn: sqlite3.Connection) -> None:
    db.insert_event(conn, make_event(occurred_ms=T, key="first", capture_quality="partial"))
    db.insert_event(conn, make_event(occurred_ms=T + 1000, key="resume", source="resume"))
    assert session_row(conn, "sess-0001")["baseline_event_id"] == event_id(conn, "first")


def test_t10b_spooled_earlier_startup_moves_baseline(conn: sqlite3.Connection) -> None:
    db.insert_event(conn, make_event(occurred_ms=T + 1000, key="resume", source="resume"))
    assert session_row(conn, "sess-0001")["baseline_event_id"] == event_id(conn, "resume")
    db.insert_event(conn, make_event(occurred_ms=T, key="startup", source="startup", ingested_from_spool=True))
    assert session_row(conn, "sess-0001")["baseline_event_id"] == event_id(conn, "startup")


@pytest.mark.parametrize("order", [("session_start", "session_end"), ("session_end", "session_start")])
def test_t68_equal_time_end_beats_start(conn: sqlite3.Connection, order: tuple[str, str]) -> None:
    for event_type in order:
        db.insert_event(conn, make_event(event_type=event_type, occurred_ms=T))
    assert _status(conn) == "ended"


@pytest.mark.parametrize("order", [("session_end", "reconcile_discovered"), ("reconcile_discovered", "session_end")])
def test_equal_time_end_beats_reconcile(conn: sqlite3.Connection, order: tuple[str, str]) -> None:
    """Spec diff 1 (CP-A): a session_end is later than any other type at equal occurred_ms."""
    db.insert_event(conn, make_event(event_type="session_start", occurred_ms=T - 1000))
    for event_type in order:
        db.insert_event(conn, make_event(event_type=event_type, occurred_ms=T))
    assert _status(conn) == "ended"


def test_columns_take_latest_non_null_and_end_fields(conn: sqlite3.Connection) -> None:
    db.insert_event(conn, make_event(occurred_ms=T, run_kind="interactive", project_dir="/p", repo_root="/r",
                                     cwd="/c1", transcript_path="/t.jsonl"))
    db.insert_event(conn, make_event(event_type="session_end", occurred_ms=T + 1000, key="end", end_reason="other",
                                     run_kind="headless", cwd="/c2"))
    db.insert_event(conn, make_event(event_type="reconcile_discovered", occurred_ms=T + 500, capture_quality="partial"))
    row = session_row(conn, "sess-0001")
    assert (row["project_dir"], row["repo_root"], row["last_cwd"], row["transcript_path"]) == ("/p", "/r", "/c2", "/t.jsonl")
    assert (row["ended_ms"], row["end_reason"], row["latest_end_event_id"]) == (T + 1000, "other", event_id(conn, "end"))
    assert (row["first_seen_ms"], row["last_event_ms"], row["event_count"]) == (T, T + 1000, 3)
    assert row["run_kind"] == "interactive"  # the first specific value is kept


def test_run_kind_conflict_is_logged(isolated, conn: sqlite3.Connection) -> None:
    from session_ledger import log

    log.configure(isolated.paths.log, "test")
    db.insert_event(conn, make_event(occurred_ms=T, run_kind="interactive"))
    db.insert_event(conn, make_event(occurred_ms=T + 1, run_kind="headless"))
    text = isolated.paths.log.read_text()
    assert "WARN test sess-000 run_kind_conflict kept=interactive seen=headless" in text


# ---------------------------------------------------------------- T11


TYPES = ("session_start", "session_start", "session_end", "reconcile_discovered")
KINDS = ("unknown", "unknown", "interactive", "headless")


def _reference(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """An independent model of §3.4, written from the spec text, not from db.py."""

    def cmp(a: dict[str, Any], b: dict[str, Any]) -> int:
        if a["occurred_ms"] != b["occurred_ms"]:
            return -1 if a["occurred_ms"] < b["occurred_ms"] else 1
        a_end, b_end = a["event_type"] == "session_end", b["event_type"] == "session_end"
        if a_end != b_end:
            return 1 if a_end else -1
        return (a["id"] > b["id"]) - (a["id"] < b["id"])

    out: dict[str, dict[str, Any]] = {}
    for sid in {r["session_id"] for r in rows}:
        evs = sorted((r for r in rows if r["session_id"] == sid), key=functools.cmp_to_key(cmp))
        latest = evs[-1]
        starts = sorted((e for e in evs if e["event_type"] == "session_start"), key=lambda e: (e["occurred_ms"], e["id"]))
        ends = sorted((e for e in evs if e["event_type"] == "session_end"), key=lambda e: (e["occurred_ms"], e["id"]))

        def latest_value(col: str) -> Any:
            vals = [e[col] for e in evs if e[col] is not None]
            return vals[-1] if vals else None

        specific = [e["run_kind"] for e in evs if e["run_kind"] in ("interactive", "headless")]
        out[sid] = {
            "session_id": sid,
            "lifecycle_status": {"session_start": "started", "session_end": "ended"}.get(
                latest["event_type"], "recovery_candidate"),
            "first_seen_ms": min(e["occurred_ms"] for e in evs),
            "last_event_ms": max(e["occurred_ms"] for e in evs),
            "ended_ms": ends[-1]["occurred_ms"] if ends else None,
            "end_reason": ends[-1]["end_reason"] if ends else None,
            "baseline_event_id": starts[0]["id"] if starts else None,
            "latest_start_event_id": starts[-1]["id"] if starts else None,
            "latest_end_event_id": ends[-1]["id"] if ends else None,
            "project_dir": latest_value("project_dir"),
            "repo_root": latest_value("repo_root"),
            "last_cwd": latest_value("cwd"),
            "transcript_path": latest_value("transcript_path"),
            "run_kind": specific[0] if specific else "unknown",
            "event_count": len(evs),
        }
    return out


def _sessions(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    cols = [c for c in SESSION_COLUMNS if c != "updated_ms"]
    return {r[0]: dict(zip(cols, r)) for r in conn.execute(f"SELECT {', '.join(cols)} FROM sessions")}


def _maybe(rng: random.Random, value: str) -> str | None:
    return value if rng.random() < 0.6 else None


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_t11_rebuild_equals_incremental_equals_reference(conn: sqlite3.Connection, seed: int) -> None:
    rng = random.Random(seed)
    keys: list[str] = []
    for n in range(200):
        sid = f"s{rng.randrange(8)}"
        event_type = rng.choice(TYPES)
        if keys and rng.random() < 0.1:
            key = rng.choice(keys)  # a duplicate: must be ignored
        else:
            key = f"seed{seed}-k{n}"
            keys.append(key)
        ev = make_event(
            sid, event_type, T + rng.randrange(40) * 1000,  # few distinct times: many ties
            key=key,
            capture_quality=rng.choice(("complete", "partial")),
            run_kind=rng.choice(KINDS),
            end_reason=rng.choice(("other", "clear", "prompt_input_exit")) if event_type == "session_end" else None,
            project_dir=_maybe(rng, f"/p/{rng.randrange(3)}"),
            repo_root=_maybe(rng, f"/r/{rng.randrange(3)}"),
            cwd=_maybe(rng, f"/c/{rng.randrange(3)}"),
            transcript_path=_maybe(rng, f"/t/{rng.randrange(3)}.jsonl"),
        )
        db.insert_event(conn, ev, now=T + n)

    incremental = _sessions(conn)
    cur = conn.execute("SELECT * FROM events")
    names = [d[0] for d in cur.description]
    reference = _reference([dict(zip(names, r)) for r in cur.fetchall()])
    db.rebuild_sessions(conn, now=T + 999_999)
    rebuilt = _sessions(conn)

    assert len(incremental) > 1
    assert incremental == rebuilt == reference
