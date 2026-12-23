"""`session-ledger list` (docs/M1.md §4.4; the WRAP column, docs/M2.md §4.5).

Opens the ledger like `reconcile`, ingests pending spool files (§5.6), then only
reads. Text output never prints `capture_quality` as a bare word ("full
snapshot" / "partial snapshot" instead), so no line can read as work being
done (§3.1, CLAUDE.md rule 4). JSON keeps the schema's values.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from session_ledger import db, log, spool
from session_ledger.config import CLI_BUSY_TIMEOUT_MS, DEDUP_WINDOW_MS, LIST_DEFAULT_LIMIT, resolve_paths
from session_ledger.deadline import now_ms

EXIT_OK = 0
EXIT_FAILURE = 1
STATUSES = ("started", "ended", "recovery_candidate")
LIFECYCLE_TYPES = ("session_start", "session_end")
SESSION_PREFIX_MIN = 4
SHORT_SHA = 7
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_SINCE_RE = re.compile(r"^([1-9][0-9]{0,6})([mhdw])$")
_UNIT_MS = {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}

ROW_KEYS = (
    "session_id",
    "lifecycle_status",
    "first_seen_ms",
    "last_event_ms",
    "last_event_iso",
    "ended_ms",
    "end_reason",
    "project",
    "cwd",
    "repo_root",
    "branch",
    "head_state",
    "is_git_repo",
    "head_baseline",
    "head_latest",
    "dirty_count",
    "partial",
    "run_kind",
    "event_count",
    "transcript_path",
    "wrap",
)
EVENT_KEYS = (
    "event_id",
    "event_type",
    "occurred_ms",
    "occurred_iso",
    "source",
    "end_reason",
    "capture_quality",
    "missing_fields",
    "is_git_repo",
    "cwd",
    "project_dir",
    "worktree_path",
    "branch",
    "head_state",
    "head_sha",
    "dirty_count",
    "dirty_truncated",
    "run_kind",
    "run_kind_basis",
    "ingested_from_spool",
    "baseline",
    "reconcile",
)

_SESSION_COLS = (
    "session_id, lifecycle_status, first_seen_ms, last_event_ms, ended_ms, end_reason, baseline_event_id, "
    "project_dir, repo_root, last_cwd, transcript_path, run_kind, event_count"
)
_EVENT_COLS = (
    "id, session_id, event_type, source, end_reason, occurred_ms, capture_quality, missing_fields_json, "
    "is_git_repo, cwd, project_dir, worktree_path, head_sha, branch, head_state, dirty_count, dirty_truncated, "
    "run_kind, run_kind_basis, payload_json, ingested_from_spool"
)


# /wrap's labels in §3.1's order, as they are shown (docs/M2.md §3.1, §4.5)
LABEL_SHOWN = {
    "verified": "verified",
    "confirmed_by_user": "confirmed by user",
    "claimed_only": "claimed only",
    "failed": "failed",
    "open": "open",
    "dropped": "dropped",
}


def label_counts_text(counts: Mapping[str, int]) -> str:
    """`2 verified, 1 claimed only`, in §3.1's order; `no claims` when there are none."""
    parts = [f"{counts[label]} {shown}" for label, shown in LABEL_SHOWN.items() if counts.get(label)]
    return ", ".join(parts) if parts else "no claims"


class SessionLookupError(Exception):
    """`--session` names no session, or a prefix matches more than one."""


@dataclass(frozen=True)
class Filters:
    since_ms: int | None = None  # a duration: only sessions with activity in the last `since_ms`
    project: str | None = None
    status: str | None = None
    include_headless: bool = False
    limit: int = LIST_DEFAULT_LIMIT


@dataclass(frozen=True)
class View:
    """One session's display row; `has_snapshot` is False when it has no start/end event."""

    row: dict[str, Any]
    has_snapshot: bool


@dataclass(frozen=True)
class Listing:
    views: list[View]
    headless_hidden: int
    more: bool  # more sessions match than `limit`


@dataclass(frozen=True)
class Timeline:
    view: View
    events: list[dict[str, Any]]
    duplicates_hidden: int


# ------------------------------------------------------------ formatting helpers


def parse_since(text: str) -> int:
    """`7d` → milliseconds. Units: m, h, d, w. Raises ValueError."""
    match = _SINCE_RE.match(text.strip())
    if not match:
        raise ValueError(f"not a duration like 30m, 12h, 7d or 2w: {text!r}")
    return int(match.group(1)) * _UNIT_MS[match.group(2)]


def iso_utc(ms: int) -> str:
    return (_EPOCH + timedelta(milliseconds=ms)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def iso_local(ms: int) -> str:
    return datetime.fromtimestamp(ms // 1000, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def relative(now: int, ms: int) -> str:
    age = now - ms
    if age < 60_000:
        return "just now"
    if age < 3_600_000:
        return f"{age // 60_000}m ago"
    if age < 86_400_000:
        return f"{age // 3_600_000}h ago"
    return f"{age // 86_400_000}d ago"


def _short(sha: str | None) -> str | None:
    return sha[:SHORT_SHA] if sha else None


def _bool(value: Any) -> bool | None:
    return None if value is None else bool(value)


def _order(ev: Mapping[str, Any]) -> tuple[int, int, str]:
    return db.event_order_key(ev["event_type"], ev["occurred_ms"], ev["id"])


def branch_text(is_git_repo: bool | None, head_state: str | None, branch: str | None, *, has_snapshot: bool) -> str:
    if not has_snapshot:
        return "-"
    if is_git_repo is False:
        return "no git"
    if is_git_repo is None or head_state is None:
        return "?"  # the git step was skipped or failed
    if head_state == "detached":
        return "(detached)"
    if head_state == "unborn":
        return f"{branch} (unborn)" if branch else "(unborn)"
    return branch or "?"


def head_text(baseline: str | None, latest: str | None) -> str:
    b, l = _short(baseline), _short(latest)
    if not b and not l:
        return "-"
    if b == l:
        return str(b)
    return f"{b or '-'}→{l or '-'}"


def dirty_text(row: Mapping[str, Any], *, has_snapshot: bool) -> str:
    if row["dirty_count"] is not None:
        return str(row["dirty_count"])
    if not has_snapshot or row["is_git_repo"] is False:
        return "-"
    return "?"


def snapshot_text(capture_quality: str, missing: Sequence[str]) -> str:
    if capture_quality == "partial":
        return "partial snapshot: " + (", ".join(missing) if missing else "?")
    return "full snapshot"


# ------------------------------------------------------------ queries


def _dict_rows(conn: sqlite3.Connection, sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
    with db.mapped():
        cur = conn.execute(sql, params)
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]


def build_view(session: Mapping[str, Any], events: Sequence[Mapping[str, Any]],
               wrap: Mapping[str, Any] | None = None) -> View:
    lifecycle = [e for e in events if e["event_type"] in LIFECYCLE_TYPES]
    latest = max(lifecycle, key=_order) if lifecycle else None
    baseline = next((e for e in events if e["id"] == session["baseline_event_id"]), None)
    get = (lambda k: latest[k]) if latest is not None else (lambda k: None)
    row = {
        "session_id": session["session_id"],
        "lifecycle_status": session["lifecycle_status"],
        "first_seen_ms": session["first_seen_ms"],
        "last_event_ms": session["last_event_ms"],
        "last_event_iso": iso_utc(session["last_event_ms"]),
        "ended_ms": session["ended_ms"],
        "end_reason": session["end_reason"],
        "project": session["project_dir"] or session["repo_root"] or session["last_cwd"],
        "cwd": session["last_cwd"],
        "repo_root": session["repo_root"],
        "branch": get("branch"),
        "head_state": get("head_state"),
        "is_git_repo": _bool(get("is_git_repo")),
        "head_baseline": baseline["head_sha"] if baseline is not None else None,
        "head_latest": get("head_sha"),
        "dirty_count": get("dirty_count"),
        "partial": any(e["capture_quality"] == "partial" for e in events),
        "run_kind": session["run_kind"],
        "event_count": session["event_count"],
        "transcript_path": session["transcript_path"],
        "wrap": None if wrap is None else dict(wrap),
    }
    assert tuple(row) == ROW_KEYS
    return View(row, latest is not None)


def _filter_sql(f: Filters, now: int) -> tuple[list[str], list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if f.since_ms is not None:
        clauses.append("last_event_ms >= ?")
        params.append(now - f.since_ms)
    if f.status is not None:
        clauses.append("lifecycle_status = ?")
        params.append(f.status)
    if f.project:
        clauses.append(
            "(instr(coalesce(project_dir, ''), ?) > 0 OR instr(coalesce(repo_root, ''), ?) > 0"
            " OR instr(coalesce(last_cwd, ''), ?) > 0)"
        )
        params.extend([f.project] * 3)
    return clauses, params


def _events_for(conn: sqlite3.Connection, session_ids: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
    by_session: dict[str, list[dict[str, Any]]] = {sid: [] for sid in session_ids}
    if not session_ids:
        return by_session
    marks = ", ".join("?" for _ in session_ids)
    for ev in _dict_rows(conn, f"SELECT {_EVENT_COLS} FROM events WHERE session_id IN ({marks})", session_ids):
        by_session[ev["session_id"]].append(ev)
    return by_session


def latest_wraps(conn: sqlite3.Connection, session_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Each session's latest wrap by (created_ms, id) with its label counts (docs/M2.md §3.1, §4.5)."""
    if not session_ids:
        return {}
    marks = ", ".join("?" for _ in session_ids)
    latest: dict[str, dict[str, Any]] = {}
    for w in _dict_rows(conn, f"SELECT id, session_id, created_ms FROM wraps WHERE session_id IN ({marks})",
                        session_ids):
        best = latest.get(w["session_id"])
        if best is None or (w["created_ms"], w["id"]) > (best["created_ms"], best["id"]):
            latest[w["session_id"]] = w
    if not latest:
        return {}
    counts: dict[str, dict[str, int]] = {w["id"]: {} for w in latest.values()}
    marks = ", ".join("?" for _ in counts)
    for row in _dict_rows(conn, f"SELECT wrap_id, label, count(*) AS n FROM tasks WHERE wrap_id IN ({marks}) "
                                "GROUP BY wrap_id, label", list(counts)):
        counts[row["wrap_id"]][row["label"]] = int(row["n"])
    return {
        sid: {
            "id": w["id"],
            "created_ms": w["created_ms"],
            "created_iso": iso_utc(w["created_ms"]),
            "counts": {label: counts[w["id"]][label] for label in LABEL_SHOWN if label in counts[w["id"]]},
        }
        for sid, w in latest.items()
    }


def query_sessions(conn: sqlite3.Connection, f: Filters, now: int) -> Listing:
    clauses, params = _filter_sql(f, now)
    shown = clauses + ([] if f.include_headless else ["run_kind != 'headless'"])
    where = f" WHERE {' AND '.join(shown)}" if shown else ""
    sessions = _dict_rows(
        conn,
        f"SELECT {_SESSION_COLS} FROM sessions{where} ORDER BY last_event_ms DESC, session_id LIMIT ?",
        [*params, f.limit + 1],
    )
    more = len(sessions) > f.limit
    sessions = sessions[: f.limit]
    hidden = 0
    if not f.include_headless:
        hidden_where = " WHERE " + " AND ".join([*clauses, "run_kind = 'headless'"])
        hidden = int(_dict_rows(conn, f"SELECT count(*) AS n FROM sessions{hidden_where}", params)[0]["n"])
    ids = [s["session_id"] for s in sessions]
    events = _events_for(conn, ids)
    wraps = latest_wraps(conn, ids)
    return Listing([build_view(s, events[s["session_id"]], wraps.get(s["session_id"])) for s in sessions], hidden,
                   more)


def resolve_session(conn: sqlite3.Connection, text: str) -> str:
    """An exact session id, or a unique prefix of at least SESSION_PREFIX_MIN chars."""
    exact = _dict_rows(conn, "SELECT session_id FROM sessions WHERE session_id = ?", [text])
    if exact:
        return str(exact[0]["session_id"])
    if len(text) < SESSION_PREFIX_MIN:
        raise SessionLookupError(f"no session {text!r} (a prefix needs at least {SESSION_PREFIX_MIN} characters)")
    found = _dict_rows(
        conn, "SELECT session_id FROM sessions WHERE substr(session_id, 1, ?) = ? ORDER BY session_id LIMIT 3",
        [len(text), text],
    )
    if not found:
        raise SessionLookupError(f"no session {text!r}")
    if len(found) > 1:
        raise SessionLookupError(f"session prefix {text!r} matches more than one session; give more characters")
    return str(found[0]["session_id"])


def event_dict(ev: Mapping[str, Any], baseline_id: str | None) -> dict[str, Any]:
    is_reconcile = ev["event_type"] == "reconcile_discovered"
    out = {
        "event_id": ev["id"],
        "event_type": ev["event_type"],
        "occurred_ms": ev["occurred_ms"],
        "occurred_iso": iso_utc(ev["occurred_ms"]),
        "source": ev["source"],
        "end_reason": ev["end_reason"],
        "capture_quality": ev["capture_quality"],
        "missing_fields": json.loads(ev["missing_fields_json"] or "[]"),
        "is_git_repo": _bool(ev["is_git_repo"]),
        "cwd": ev["cwd"],
        "project_dir": ev["project_dir"],
        "worktree_path": ev["worktree_path"],
        "branch": ev["branch"],
        "head_state": ev["head_state"],
        "head_sha": ev["head_sha"],
        "dirty_count": ev["dirty_count"],
        "dirty_truncated": bool(ev["dirty_truncated"]),
        "run_kind": ev["run_kind"],
        "run_kind_basis": ev["run_kind_basis"],
        "ingested_from_spool": bool(ev["ingested_from_spool"]),
        "baseline": ev["id"] == baseline_id,
        "reconcile": json.loads(ev["payload_json"] or "{}") if is_reconcile else None,
    }
    assert tuple(out) == EVENT_KEYS
    return out


def dedupe_for_display(ordered: Sequence[Mapping[str, Any]]) -> tuple[list[Mapping[str, Any]], int]:
    """Hide a hook event repeating an earlier shown one (same type and payload) within DEDUP_WINDOW_MS.

    The idempotency key collapses such duplicates only inside one window; a pair
    that straddles a window boundary is stored twice (§3.3) and hidden here.
    """
    shown: list[Mapping[str, Any]] = []
    last_shown: dict[tuple[str, str], int] = {}
    hidden = 0
    for ev in ordered:
        if ev["event_type"] in LIFECYCLE_TYPES:
            key = (ev["event_type"], ev["payload_json"])
            previous = last_shown.get(key)
            if previous is not None and ev["occurred_ms"] - previous < DEDUP_WINDOW_MS:
                hidden += 1
                continue
            last_shown[key] = ev["occurred_ms"]
        shown.append(ev)
    return shown, hidden


def load_timeline(conn: sqlite3.Connection, session_id: str) -> Timeline:
    (session,) = _dict_rows(conn, f"SELECT {_SESSION_COLS} FROM sessions WHERE session_id = ?", [session_id])
    events = _events_for(conn, [session_id])[session_id]
    ordered = sorted(events, key=_order)
    shown, hidden = dedupe_for_display(ordered)
    baseline_id = session["baseline_event_id"]
    wrap = latest_wraps(conn, [session_id]).get(session_id)
    return Timeline(build_view(session, events, wrap), [event_dict(e, baseline_id) for e in shown], hidden)


# ------------------------------------------------------------ output


_TYPE_WIDTH = len("reconcile_discovered")
_HEADERS = ("SESSION", "LAST ACTIVITY", "STATUS", "PROJECT", "BRANCH", "HEAD", "DIRTY", "FLAGS", "RUN", "WRAP")


def _cells(view: View, now: int, *, verbose: bool) -> tuple[str, ...]:
    row = view.row
    sid = row["session_id"] if verbose else row["session_id"][:8]
    return (
        sid,
        f"{relative(now, row['last_event_ms'])}  {iso_local(row['last_event_ms'])}",
        row["lifecycle_status"],
        log.shorten_home(row["project"]) if row["project"] else "-",
        branch_text(row["is_git_repo"], row["head_state"], row["branch"], has_snapshot=view.has_snapshot),
        head_text(row["head_baseline"], row["head_latest"]),
        dirty_text(row, has_snapshot=view.has_snapshot),
        "partial" if row["partial"] else "",
        row["run_kind"],
        "-" if row["wrap"] is None else label_counts_text(row["wrap"]["counts"]),
    )


def _table(views: Sequence[View], now: int, *, verbose: bool) -> list[str]:
    rows = [_HEADERS, *(_cells(v, now, verbose=verbose) for v in views)]
    widths = [max(len(r[i]) for r in rows) for i in range(len(_HEADERS))]
    return ["  ".join(cell.ljust(w) for cell, w in zip(r, widths)).rstrip() for r in rows]


def format_text(listing: Listing, now: int, *, spool_ingested: int, verbose: bool) -> str:
    lines = _table(listing.views, now, verbose=verbose) if listing.views else ["no sessions match"]
    if listing.more:
        lines.append(f"more sessions match; showing the newest {len(listing.views)} (--limit)")
    if listing.headless_hidden:
        lines.append(f"{listing.headless_hidden} headless session(s) hidden (--include-headless)")
    if spool_ingested:
        lines.append(f"ingested {spool_ingested} spool file(s)")
    return "\n".join(lines) + "\n"


def format_json(listing: Listing, now: int, *, spool_ingested: int) -> str:
    out = {
        "generated_ms": now,
        "spool_ingested": spool_ingested,
        "headless_hidden": listing.headless_hidden,
        "sessions": [v.row for v in listing.views],
    }
    return json.dumps(out, indent=2) + "\n"


def _event_line(ev: Mapping[str, Any]) -> str:
    parts = [iso_local(ev["occurred_ms"]), ev["event_type"].ljust(_TYPE_WIDTH)]
    if ev["event_type"] == "reconcile_discovered":
        payload = ev["reconcile"] or {}
        parts.append(f"{payload.get('confidence', 'unconfirmed')}: {payload.get('reason', '?')}")
    elif ev["event_type"] == "session_start":
        parts.append(f"source={ev['source'] or '?'}")
    else:
        parts.append(f"reason={ev['end_reason'] or '?'}")
    parts.append(snapshot_text(ev["capture_quality"], ev["missing_fields"]))
    if ev["event_type"] in LIFECYCLE_TYPES:
        if ev["is_git_repo"] is False:
            parts.append("no git")
        else:
            branch = branch_text(ev["is_git_repo"], ev["head_state"], ev["branch"], has_snapshot=True)
            dirty = "?" if ev["dirty_count"] is None else str(ev["dirty_count"])
            parts.append(f"{branch} {_short(ev['head_sha']) or '-'} dirty {dirty}")
    parts.append(ev["run_kind"])
    if ev["ingested_from_spool"]:
        parts.append("from spool")
    if ev["baseline"]:
        parts.append("[baseline]")
    return "  " + "  ".join(parts)


def format_timeline_text(t: Timeline, now: int, *, verbose: bool) -> str:
    lines = _table([t.view], now, verbose=True)
    lines.append("")
    lines.append(f"events, oldest first ({len(t.events)}):")
    lines.extend(_event_line(ev) for ev in t.events)
    if t.duplicates_hidden:
        lines.append(f"{t.duplicates_hidden} duplicate event(s) hidden")
    return "\n".join(lines) + "\n"


def format_timeline_json(t: Timeline) -> str:
    out = {"session": t.view.row, "events": t.events, "duplicates_hidden": t.duplicates_hidden}
    return json.dumps(out, indent=2) + "\n"


# ------------------------------------------------------------ CLI


def _fail(message: str, *, log_error: bool = True) -> int:
    clean = log.shorten_home(message)
    if log_error:
        log.error("list_failed", clean)
    sys.stderr.write(f"session-ledger list: {clean}\n")
    return EXIT_FAILURE


def main(opts: Any) -> int:
    """`session-ledger list` (parsed by cli.build_parser). Exit 0, or 1 on failure (§4.4)."""
    paths = resolve_paths(data_dir=opts.data_dir, db=opts.db)
    log.configure(paths.log, "list")
    now = now_ms()
    try:
        conn = db.connect(paths.db, busy_timeout_ms=CLI_BUSY_TIMEOUT_MS)
    except db.SchemaTooNewError as exc:
        return _fail(f"database refused, schema too new ({exc}); nothing read")
    except db.LedgerDBError as exc:
        return _fail(f"cannot open database {paths.db}: {exc}")
    try:
        ingested = spool.ingest_pending(conn, paths.spool_dir).ingested
        if opts.session is not None:
            timeline = load_timeline(conn, resolve_session(conn, opts.session))
            output = format_timeline_json(timeline) if opts.json else format_timeline_text(
                timeline, now, verbose=opts.verbose
            )
        else:
            f = Filters(opts.since, opts.project, opts.status, opts.include_headless, opts.limit)
            listing = query_sessions(conn, f, now)
            if opts.json:
                output = format_json(listing, now, spool_ingested=ingested)
            else:
                output = format_text(listing, now, spool_ingested=ingested, verbose=opts.verbose)
    except SessionLookupError as exc:
        return _fail(str(exc), log_error=False)
    except db.LedgerDBError as exc:
        return _fail(f"database error: {exc}")
    finally:
        conn.close()
    sys.stdout.write(output)
    return EXIT_OK
