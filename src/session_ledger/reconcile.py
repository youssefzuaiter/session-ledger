"""`reconcile` (docs/M1.md §4.3, D16, CLAUDE.md rule 13).

Scans Claude Code transcripts read-only and records an unconfirmed
`reconcile_discovered` event for a session that went quiet with no end
recorded. It never overrides a recorded end or a recent event: `decide` skips
those, and a candidate is re-checked under `BEGIN IMMEDIATE` before it is
written, so a hook event committed meanwhile wins. A candidate says only that
no end was recorded; it never means crashed, abandoned or finished.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from session_ledger import db, log, spool, transcript
from session_ledger.config import (
    CLI_BUSY_TIMEOUT_MS,
    INACTIVITY_THRESHOLD_MS,
    TRANSCRIPT_GRACE_MS,
    resolve_paths,
)
from session_ledger.db import NewEvent, SessionState
from session_ledger.deadline import now_ms
from session_ledger.gitsnap import resolve_dir
from session_ledger.transcript import Pread, TranscriptError, TranscriptInfo

EVENT_TYPE = "reconcile_discovered"
NO_END = "no_session_end_recorded"
AFTER_END = "activity_after_recorded_end"
SKIPPED_KNOWN = "skipped_known"
POSSIBLY_ACTIVE = "possibly_active"
CANDIDATE = "candidate"
BUCKETS = ("new_candidates", "already_recorded", "possibly_active", "skipped_known", "empty", "unreadable")
EXIT_OK, EXIT_FAILURE, EXIT_UNREADABLE = 0, 1, 2


@dataclass(frozen=True)
class Decision:
    kind: str  # skipped_known | possibly_active | candidate
    reason: str | None = None  # for a candidate: no_session_end_recorded | activity_after_recorded_end
    ended_ms: int | None = None
    gap_ms: int | None = None


def decide(
    last_activity_ms: int,
    state: SessionState | None,
    *,
    now: int,
    inactivity_ms: int,
    grace_ms: int = TRANSCRIPT_GRACE_MS,
) -> Decision:
    """§4.3, in the spec's order: skipped_known, then possibly_active, then a candidate."""
    ended = state is not None and state.latest_lifecycle_type == "session_end"
    if state is not None and ended and state.last_event_ms + grace_ms >= last_activity_ms:
        return Decision(SKIPPED_KNOWN)
    if now - last_activity_ms < inactivity_ms or (state is not None and now - state.last_event_ms < inactivity_ms):
        return Decision(POSSIBLY_ACTIVE)
    if state is not None and ended and state.latest_lifecycle_ms is not None:
        return Decision(CANDIDATE, AFTER_END, state.latest_lifecycle_ms, last_activity_ms - state.latest_lifecycle_ms)
    return Decision(CANDIDATE, NO_END)


def build_candidate(info: TranscriptInfo, state: SessionState | None, decision: Decision, now: int) -> NewEvent:
    """The `reconcile_discovered` event (§4.3): no git snapshot, so always `partial`."""
    payload: dict[str, Any] = {
        "confidence": "unconfirmed",
        "reason": decision.reason,
        "known_to_ledger": state is not None,
        "last_transcript_activity_ms": info.last_activity_ms,
        "inactive_for_ms": now - info.last_activity_ms,
        "activity_source": info.activity_source,
        "filename_mismatch": info.filename_mismatch,
        "first_transcript_activity_ms": info.first_activity_ms,
        "transcript_git_branch": info.git_branch,
    }
    if decision.reason == AFTER_END:
        payload["ended_ms"] = decision.ended_ms
        payload["gap_ms"] = decision.gap_ms
    return NewEvent(
        session_id=info.session_id,
        event_type=EVENT_TYPE,
        occurred_ms=now,
        capture_quality="partial",
        run_kind="unknown",
        idempotency_key=db.reconcile_idempotency_key(info.session_id, info.last_activity_ms),
        missing_fields=("git_snapshot",),
        is_git_repo=None,
        cwd=resolve_dir(info.cwd),
        transcript_path=os.path.abspath(info.path),
        payload=payload,
    )


@dataclass
class ReconcileReport:
    scanned: int = 0
    new_candidates: int = 0
    already_recorded: int = 0
    possibly_active: int = 0
    skipped_known: int = 0
    empty: int = 0
    unreadable: int = 0
    spool_ingested: int = 0
    results: list[dict[str, Any]] = field(default_factory=list)

    def add(self, bucket: str, label: str, reason: str | None = None) -> None:
        setattr(self, bucket, getattr(self, bucket) + 1)
        self.scanned += 1
        self.results.append({"transcript": label, "result": bucket, "reason": reason})

    def counts(self) -> dict[str, int]:
        return {"scanned": self.scanned, **{b: getattr(self, b) for b in BUCKETS}, "spool_ingested": self.spool_ingested}


def _record_candidate(
    conn: sqlite3.Connection, info: TranscriptInfo, *, now: int, inactivity_ms: int, grace_ms: int
) -> tuple[str, Decision]:
    """Re-check under `BEGIN IMMEDIATE`, then insert. Returns (bucket, decision)."""
    with db.transaction(conn):
        state = db.session_state(conn, info.session_id)
        decision = decide(info.last_activity_ms, state, now=now, inactivity_ms=inactivity_ms, grace_ms=grace_ms)
        if decision.kind != CANDIDATE:
            return decision.kind, decision
        inserted = db.insert_event_locked(conn, build_candidate(info, state, decision, now))
    return ("new_candidates" if inserted else "already_recorded"), decision


def _scan_one(
    conn: sqlite3.Connection,
    path: Path,
    report: ReconcileReport,
    *,
    now: int,
    inactivity_ms: int,
    grace_ms: int,
    pread: Pread,
) -> None:
    label = path.name[: -len(transcript.SUFFIX)][:8]
    try:
        info = transcript.read_transcript(path, pread=pread)
    except TranscriptError as exc:
        if exc.code == "vanished":
            log.debug("transcript_vanished", f"file={label}")
            return
        log.warn("transcript_unreadable", f"code={exc.code} file={label}")
        report.add("unreadable", label)
        return
    if info is None:
        report.add("empty", label)
        return
    sid = info.session_id
    state = db.session_state(conn, sid)
    decision = decide(info.last_activity_ms, state, now=now, inactivity_ms=inactivity_ms, grace_ms=grace_ms)
    if decision.kind == CANDIDATE:
        bucket, decision = _record_candidate(conn, info, now=now, inactivity_ms=inactivity_ms, grace_ms=grace_ms)
        if bucket == "new_candidates":
            log.info("recovery_candidate", f"reason={decision.reason} source={info.activity_source}", sid=sid)
    else:
        bucket = decision.kind
    report.add(bucket, sid[:8], decision.reason)


def run(
    conn: sqlite3.Connection,
    projects_dir: Path,
    spool_dir: Path,
    *,
    now: int,
    inactivity_ms: int = INACTIVITY_THRESHOLD_MS,
    grace_ms: int = TRANSCRIPT_GRACE_MS,
    pread: Pread = os.pread,
) -> ReconcileReport:
    """Ingest the spool, then scan every transcript (§4.3). Raises OSError / LedgerDBError."""
    report = ReconcileReport()
    report.spool_ingested = spool.ingest_pending(conn, spool_dir).ingested
    listing = transcript.list_transcripts(projects_dir)
    for _ in listing.unlistable_dirs:
        log.warn("project_dir_unlistable")
        report.add("unreadable", "-")
    for path in listing.paths:
        _scan_one(conn, path, report, now=now, inactivity_ms=inactivity_ms, grace_ms=grace_ms, pread=pread)
    log.info("reconcile", " ".join(f"{k}={v}" for k, v in report.counts().items()))
    return report


# ------------------------------------------------------------------ CLI


def format_text(report: ReconcileReport, *, verbose: bool) -> str:
    lines = [
        f"reconcile: scanned {report.scanned} transcript(s)",
        f"  recovery candidates (unconfirmed): {report.new_candidates} new, {report.already_recorded} already recorded",
        f"  possibly active (nothing written): {report.possibly_active}",
        f"  skipped, ledger up to date: {report.skipped_known}",
        f"  empty: {report.empty}",
        f"  unreadable: {report.unreadable}",
        f"  spool files ingested: {report.spool_ingested}",
    ]
    if verbose:
        for item in report.results:
            reason = f"  {item['reason']}" if item["reason"] else ""
            lines.append(f"    {item['transcript']:8}  {item['result']}{reason}")
    return "\n".join(lines) + "\n"


def format_json(report: ReconcileReport, *, verbose: bool) -> str:
    data: dict[str, Any] = dict(report.counts())
    if verbose:
        data["transcripts"] = report.results
    return json.dumps(data) + "\n"


def _fail(message: str) -> int:
    clean = log.shorten_home(message)
    log.error("reconcile_failed", clean)
    sys.stderr.write(f"session-ledger reconcile: {clean}\n")
    return EXIT_FAILURE


def _check_projects_dir(path: Path) -> str | None:
    """None if `path` can be listed, else why not (nothing is written either way)."""
    try:
        with os.scandir(path):
            return None
    except FileNotFoundError:
        return f"projects dir not found: {path}"
    except NotADirectoryError:
        return f"projects dir is not a directory: {path}"
    except OSError as exc:
        return f"projects dir unreadable: {path} ({type(exc).__name__})"


def main(opts: Any) -> int:
    """`session-ledger reconcile` (parsed by cli.build_parser). Exit 0, 1 or 2 (§4.3)."""
    paths = resolve_paths(data_dir=opts.data_dir, db=opts.db, projects_dir=opts.projects_dir)
    log.configure(paths.log, "reconcile")
    problem = _check_projects_dir(paths.projects_dir)
    if problem:
        return _fail(problem)
    now = now_ms()
    inactivity_ms = round(opts.inactive_hours * 3_600_000)
    try:
        conn = db.connect(paths.db, busy_timeout_ms=CLI_BUSY_TIMEOUT_MS)
    except db.SchemaTooNewError as exc:
        return _fail(f"database refused, schema too new ({exc}); nothing written")
    except db.LedgerDBError as exc:
        return _fail(f"cannot open database {paths.db}: {exc}")
    try:
        report = run(conn, paths.projects_dir, paths.spool_dir, now=now, inactivity_ms=inactivity_ms)
    except db.LedgerDBError as exc:
        return _fail(f"database error: {exc}")
    except OSError as exc:
        return _fail(f"cannot scan projects dir: {log.describe_exception(exc)}")
    finally:
        conn.close()
    output = format_json if opts.json else format_text
    sys.stdout.write(output(report, verbose=opts.verbose))
    return EXIT_UNREADABLE if report.unreadable else EXIT_OK
