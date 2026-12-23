"""Persistence (docs/M1.md §3, §5.5, D13, D17).

Connections use `isolation_level=None`; every write runs inside an explicit
`BEGIN IMMEDIATE` ... `COMMIT`/`ROLLBACK` (see `transaction`). Errors leave this
module as typed `LedgerDBError`s; nothing is swallowed here.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from session_ledger import __version__, log
from session_ledger.config import DEDUP_WINDOW_MS, ensure_private_dir
from session_ledger.deadline import now_ms
from session_ledger.schema import EVENT_COLUMNS, MIGRATIONS, SCHEMA_VERSION, SESSION_COLUMNS

SQLITE_BUSY = 5
SQLITE_LOCKED = 6
WAL_RETRY_SLEEP_S = 0.01


class LedgerDBError(Exception):
    """Any failure in the database layer."""


class SchemaTooNewError(LedgerDBError):
    """The DB's user_version is newer than this tool supports; refuse to write."""


class DatabaseBusyError(LedgerDBError):
    """SQLite stayed busy or locked beyond the busy timeout."""


def _is_busy(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    return isinstance(code, int) and (code & 0xFF) in (SQLITE_BUSY, SQLITE_LOCKED)


def _wrap(exc: sqlite3.Error) -> LedgerDBError:
    if _is_busy(exc):
        return DatabaseBusyError(str(exc))
    return LedgerDBError(f"{type(exc).__name__}: {exc}")


@contextmanager
def mapped() -> Iterator[None]:
    try:
        yield
    except sqlite3.Error as exc:
        raise _wrap(exc) from exc


def _rollback(conn: sqlite3.Connection, primary: BaseException) -> None:
    if not conn.in_transaction:
        return
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error as rb:
        primary.add_note(f"ROLLBACK also failed: {type(rb).__name__}: {rb}")


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """`BEGIN IMMEDIATE` ... `COMMIT`; `ROLLBACK` on any exception, then re-raise."""
    with mapped():
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException as exc:
        _rollback(conn, exc)
        if isinstance(exc, sqlite3.Error):
            raise _wrap(exc) from exc
        raise
    try:
        conn.execute("COMMIT")
    except sqlite3.Error as exc:
        wrapped = _wrap(exc)
        _rollback(conn, wrapped)
        raise wrapped from exc


def user_version(conn: sqlite3.Connection) -> int:
    with mapped():
        return int(conn.execute("PRAGMA user_version").fetchone()[0])


def journal_mode(conn: sqlite3.Connection) -> str:
    """The current journal mode, read without changing it."""
    with mapped():
        return str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()


def _too_new(version: int) -> SchemaTooNewError:
    return SchemaTooNewError(f"user_version {version} > supported {SCHEMA_VERSION}")


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create or migrate the schema. Safe when several processes race to init."""
    with mapped():
        current = user_version(conn)
    if current == SCHEMA_VERSION:
        return
    if current > SCHEMA_VERSION:
        raise _too_new(current)
    with transaction(conn):
        current = user_version(conn)  # a process that lost the init race sees the new version
        if current > SCHEMA_VERSION:
            raise _too_new(current)
        for version, statements in MIGRATIONS:
            if version > current:
                for statement in statements:
                    conn.execute(statement)
        if current < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def secure_db_files(path: Path) -> None:
    """chmod 0600 the DB and its -wal/-shm files (best effort; failures are logged)."""
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        try:
            os.chmod(candidate, 0o600)
        except FileNotFoundError:
            continue
        except OSError as exc:
            log.warn("chmod_failed", log.describe_exception(exc))


def _enable_wal(conn: sqlite3.Connection, timeout_ms: int) -> str:
    """Switch to WAL unless already in it; returns the resulting journal mode.

    Switching a rollback-journal DB to WAL needs an exclusive lock, and SQLite
    can return BUSY for it without calling the busy handler when several
    connections contend (concurrent first-time init, T02). So the switch is
    retried on BUSY until this connection's busy timeout is used up.
    """
    mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    if mode == "wal":
        return mode
    give_up = time.monotonic() + timeout_ms / 1000
    while True:
        try:
            return str(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower()
        except sqlite3.OperationalError as exc:
            if not _is_busy(exc) or time.monotonic() >= give_up:
                raise
            time.sleep(WAL_RETRY_SLEEP_S)


def set_busy_timeout(conn: sqlite3.Connection, busy_timeout_ms: int) -> None:
    """Change an open connection's busy timeout (hooks set one per lock attempt, §5.3)."""
    with mapped():
        conn.execute(f"PRAGMA busy_timeout = {max(0, int(busy_timeout_ms))}")


def connect(path: Path, *, busy_timeout_ms: int) -> sqlite3.Connection:
    """Open the ledger DB, refuse a too-new schema, apply pragmas, ensure the schema."""
    path = Path(path)
    try:
        ensure_private_dir(path.parent)
    except OSError as exc:
        raise LedgerDBError(f"cannot create data dir: {log.describe_exception(exc)}") from exc
    timeout_ms = max(0, int(busy_timeout_ms))
    try:
        conn = sqlite3.connect(str(path), isolation_level=None, timeout=timeout_ms / 1000)
    except sqlite3.Error as exc:
        raise _wrap(exc) from exc
    try:
        with mapped():
            conn.execute(f"PRAGMA busy_timeout = {timeout_ms}")
            version = user_version(conn)
            if version > SCHEMA_VERSION:
                raise _too_new(version)
            mode = _enable_wal(conn, timeout_ms)
            if mode != "wal":
                log.warn("journal_mode_not_wal", f"journal_mode={mode}")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=NORMAL")
        ensure_schema(conn)
        secure_db_files(path)
    except BaseException:
        conn.close()
        raise
    return conn


def open_readonly(path: Path, *, busy_timeout_ms: int) -> sqlite3.Connection:
    """Open an existing ledger DB read-only (`mode=ro`): no schema, pragma or file changes.

    Used by `doctor`, which must not create or alter the DB. Raises
    `LedgerDBError` if the file is missing or cannot be opened; a file that is
    not a database fails on its first query, also as `LedgerDBError`.
    """
    return _open_existing(path, "ro", busy_timeout_ms)


def open_query_only(path: Path, *, busy_timeout_ms: int) -> sqlite3.Connection:
    """Open an existing ledger DB for reading beside a running hook (docs/M3.md ND7).

    Every write is refused (`PRAGMA query_only`). Unlike a `mode=ro` connection, one that closes
    last still moves events already committed from `ledger.db-wal` into the main file. Errors are
    those of `open_readonly`.
    """
    conn = _open_existing(path, "rw", busy_timeout_ms)
    try:
        with mapped():
            conn.execute("PRAGMA query_only = ON")
    except BaseException:
        conn.close()
        raise
    return conn


def _open_existing(path: Path, mode: str, busy_timeout_ms: int) -> sqlite3.Connection:
    """Connect with `mode=ro` or `mode=rw`; neither creates a missing file."""
    path = Path(path)
    if not path.is_file():
        raise LedgerDBError(f"database not found: {log.shorten_home(str(path))}")
    timeout_ms = max(0, int(busy_timeout_ms))
    uri = f"{path.resolve().as_uri()}?mode={mode}"
    try:
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=timeout_ms / 1000)
    except sqlite3.Error as exc:
        raise _wrap(exc) from exc
    try:
        with mapped():
            conn.execute(f"PRAGMA busy_timeout = {timeout_ms}")
    except BaseException:
        conn.close()
        raise
    return conn


def latest_event_ms(conn: sqlite3.Connection, event_type: str) -> int | None:
    """The greatest `occurred_ms` among events of `event_type`, or None."""
    with mapped():
        row = conn.execute("SELECT max(occurred_ms) FROM events WHERE event_type = ?", (event_type,)).fetchone()
    return None if row is None or row[0] is None else int(row[0])


# ---------------------------------------------------------------- events


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def hook_idempotency_key(event_type: str, whitelisted_payload: Mapping[str, Any], occurred_ms: int) -> str:
    """§3.3: sha256(event_type ‖ canonical_json(payload) ‖ floor(occurred_ms / DEDUP_WINDOW_MS))."""
    return _digest(event_type, canonical_json(dict(whitelisted_payload)), str(occurred_ms // DEDUP_WINDOW_MS))


def reconcile_idempotency_key(session_id: str, last_transcript_activity_ms: int) -> str:
    """§3.3: sha256("reconcile" ‖ session_id ‖ last_transcript_activity_ms)."""
    return _digest("reconcile", session_id, str(last_transcript_activity_ms))


@dataclass(frozen=True)
class NewEvent:
    """An event to insert. `id` and `created_ms` are assigned by `insert_event`."""

    session_id: str
    event_type: str
    occurred_ms: int
    capture_quality: str
    run_kind: str
    idempotency_key: str
    source: str | None = None
    end_reason: str | None = None
    missing_fields: Sequence[str] = ()
    is_git_repo: bool | None = None
    cwd: str | None = None
    project_dir: str | None = None
    worktree_path: str | None = None
    repo_root: str | None = None
    git_common_dir: str | None = None
    head_sha: str | None = None
    branch: str | None = None
    head_state: str | None = None
    dirty_count: int | None = None
    dirty_files: Sequence[Mapping[str, Any]] | None = None
    dirty_truncated: bool = False
    transcript_path: str | None = None
    run_kind_basis: str | None = None
    timings: Mapping[str, int] = field(default_factory=dict)
    payload: Mapping[str, Any] = field(default_factory=dict)
    ingested_from_spool: bool = False
    tool_version: str = __version__


def _event_row(ev: NewEvent, event_id: str, created_ms: int) -> dict[str, Any]:
    return {
        "id": event_id,
        "session_id": ev.session_id,
        "event_type": ev.event_type,
        "source": ev.source,
        "end_reason": ev.end_reason,
        "occurred_ms": ev.occurred_ms,
        "capture_quality": ev.capture_quality,
        "missing_fields_json": canonical_json(list(ev.missing_fields)),
        "is_git_repo": None if ev.is_git_repo is None else int(bool(ev.is_git_repo)),
        "cwd": ev.cwd,
        "project_dir": ev.project_dir,
        "worktree_path": ev.worktree_path,
        "repo_root": ev.repo_root,
        "git_common_dir": ev.git_common_dir,
        "head_sha": ev.head_sha,
        "branch": ev.branch,
        "head_state": ev.head_state,
        "dirty_count": ev.dirty_count,
        "dirty_files_json": None if ev.dirty_files is None else canonical_json([dict(f) for f in ev.dirty_files]),
        "dirty_truncated": int(bool(ev.dirty_truncated)),
        "transcript_path": ev.transcript_path,
        "run_kind": ev.run_kind,
        "run_kind_basis": ev.run_kind_basis,
        "timings_json": canonical_json(dict(ev.timings)),
        "payload_json": canonical_json(dict(ev.payload)),
        "idempotency_key": ev.idempotency_key,
        "ingested_from_spool": int(bool(ev.ingested_from_spool)),
        "tool_version": ev.tool_version,
        "created_ms": created_ms,
    }


_INSERT_EVENT_SQL = (
    f"INSERT INTO events ({', '.join(EVENT_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in EVENT_COLUMNS)}) "
    "ON CONFLICT(idempotency_key) DO NOTHING"
)


def insert_event(conn: sqlite3.Connection, ev: NewEvent, *, now: int | None = None) -> bool:
    """Insert one event and update its session's projection in one transaction.

    Returns True if inserted, False if the idempotency key already existed
    (a successful no-op).
    """
    with transaction(conn):
        return insert_event_locked(conn, ev, now=now)


def insert_event_locked(conn: sqlite3.Connection, ev: NewEvent, *, now: int | None = None) -> bool:
    """`insert_event` for a caller that already holds `BEGIN IMMEDIATE` (see `transaction`).

    Inserts the event and updates the projection; the caller's transaction commits
    or rolls back both. Returns False for an existing idempotency key.
    """
    if not conn.in_transaction:
        raise LedgerDBError("insert_event_locked needs an open transaction")
    created = now_ms() if now is None else now
    row = _event_row(ev, uuid.uuid4().hex, created)
    with mapped():
        cur = conn.execute(_INSERT_EVENT_SQL, [row[c] for c in EVENT_COLUMNS])
        if cur.rowcount != 1:
            return False
        prior = conn.execute("SELECT run_kind FROM sessions WHERE session_id = ?", (ev.session_id,)).fetchone()
        projected = _project_session(conn, ev.session_id, created)
    prior_kind = prior[0] if prior else "unknown"
    if ev.run_kind != "unknown" and prior_kind != "unknown" and ev.run_kind != prior_kind:
        log.warn("run_kind_conflict", f"kept={projected['run_kind']} seen={ev.run_kind}", sid=ev.session_id)
    return True


# ------------------------------------------------------------ projection


class _EventView(NamedTuple):
    id: str
    event_type: str
    occurred_ms: int
    end_reason: str | None
    run_kind: str
    project_dir: str | None
    repo_root: str | None
    cwd: str | None
    transcript_path: str | None


_STATUS_BY_TYPE = {
    "session_start": "started",
    "session_end": "ended",
    "reconcile_discovered": "recovery_candidate",
}


def event_order_key(event_type: str, occurred_ms: int, event_id: str) -> tuple[int, int, str]:
    """§3.4 order: occurred_ms; on a tie a session_end is later than any other type; then id."""
    return (occurred_ms, 1 if event_type == "session_end" else 0, event_id)


def _latest_non_null(ordered: Sequence[_EventView], attr: str) -> Any:
    for ev in reversed(ordered):
        value = getattr(ev, attr)
        if value is not None:
            return value
    return None


def project_events(session_id: str, events: Sequence[_EventView], updated_ms: int) -> dict[str, Any]:
    """Pure §3.4 projection of one session's events into a `sessions` row."""
    ordered = sorted(events, key=lambda e: event_order_key(e.event_type, e.occurred_ms, e.id))
    starts = [e for e in ordered if e.event_type == "session_start"]
    ends = [e for e in ordered if e.event_type == "session_end"]
    latest_end = ends[-1] if ends else None
    run_kind = next((e.run_kind for e in ordered if e.run_kind != "unknown"), "unknown")
    return {
        "session_id": session_id,
        "lifecycle_status": _STATUS_BY_TYPE[ordered[-1].event_type],
        "first_seen_ms": ordered[0].occurred_ms,
        "last_event_ms": ordered[-1].occurred_ms,
        "ended_ms": latest_end.occurred_ms if latest_end else None,
        "end_reason": latest_end.end_reason if latest_end else None,
        "baseline_event_id": starts[0].id if starts else None,
        "latest_start_event_id": starts[-1].id if starts else None,
        "latest_end_event_id": latest_end.id if latest_end else None,
        "project_dir": _latest_non_null(ordered, "project_dir"),
        "repo_root": _latest_non_null(ordered, "repo_root"),
        "last_cwd": _latest_non_null(ordered, "cwd"),
        "transcript_path": _latest_non_null(ordered, "transcript_path"),
        "run_kind": run_kind,
        "event_count": len(ordered),
        "updated_ms": updated_ms,
    }


_SELECT_VIEW_SQL = (
    f"SELECT {', '.join(_EventView._fields)} FROM events WHERE session_id = ?"
)

_UPSERT_SESSION_SQL = (
    f"INSERT INTO sessions ({', '.join(SESSION_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in SESSION_COLUMNS)}) "
    "ON CONFLICT(session_id) DO UPDATE SET "
    + ", ".join(f"{c} = excluded.{c}" for c in SESSION_COLUMNS if c != "session_id")
)


def _project_session(conn: sqlite3.Connection, session_id: str, updated_ms: int) -> dict[str, Any]:
    """Recompute and store one session's projection. Must run inside a transaction."""
    events = [_EventView(*r) for r in conn.execute(_SELECT_VIEW_SQL, (session_id,)).fetchall()]
    if not events:
        raise LedgerDBError(f"no events for session {session_id[:8]}")
    row = project_events(session_id, events, updated_ms)
    conn.execute(_UPSERT_SESSION_SQL, [row[c] for c in SESSION_COLUMNS])
    return row


@dataclass(frozen=True)
class SessionState:
    """What `reconcile` needs to know about a session already in the ledger (§4.3)."""

    last_event_ms: int  # sessions.last_event_ms: the latest event of any type
    latest_lifecycle_type: str | None  # "session_start" | "session_end" | None (only reconcile events)
    latest_lifecycle_ms: int | None


def session_state(conn: sqlite3.Connection, session_id: str) -> SessionState | None:
    """The session's projection time and latest lifecycle event, or None if unknown.

    The latest lifecycle event is its latest `session_start`/`session_end` in the
    §3.4 order (a `session_end` wins a tie). Works in autocommit or inside a
    transaction.
    """
    with mapped():
        row = conn.execute("SELECT last_event_ms FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if row is None:
            return None
        lifecycle = conn.execute(
            "SELECT event_type, occurred_ms, id FROM events "
            "WHERE session_id = ? AND event_type IN ('session_start', 'session_end')",
            (session_id,),
        ).fetchall()
    latest = max(lifecycle, key=lambda r: event_order_key(r[0], r[1], r[2]), default=None)
    return SessionState(
        last_event_ms=int(row[0]),
        latest_lifecycle_type=latest[0] if latest else None,
        latest_lifecycle_ms=int(latest[1]) if latest else None,
    )


def rebuild_sessions(conn: sqlite3.Connection, *, now: int | None = None) -> int:
    """Rebuild the whole `sessions` projection from `events`. Returns the session count."""
    updated = now_ms() if now is None else now
    with transaction(conn):
        conn.execute("DELETE FROM sessions")
        ids = [r[0] for r in conn.execute("SELECT DISTINCT session_id FROM events ORDER BY session_id")]
        for session_id in ids:
            _project_session(conn, session_id, updated)
    return len(ids)
