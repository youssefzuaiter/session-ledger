"""Hook commands `capture-start` / `capture-end` (docs/M1.md §4.1, §4.2, §5.5, §5.8).

`cli` has already pointed fd 1 and fd 2 at /dev/null before importing this
module. `hook_main` is the outermost boundary: it catches everything, logs it,
and always ends with `os._exit(0)`. Everything `run` opens (DB connection,
spool file) is finished inside `run`, because `os._exit` skips cleanup.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import NoReturn

from session_ledger import db, gitsnap, hookio, log, runkind, spool
from session_ledger.config import (
    GIT_BUDGET_END_MS,
    GIT_BUDGET_START_MS,
    HOOK_BUDGET_END_MS,
    HOOK_BUDGET_START_MS,
    HOOK_INGEST_LIMIT,
    HOOK_INGEST_MIN_REMAINING_MS,
    Paths,
    apply_hook_umask,
    ensure_private_dir,
    resolve_paths,
)
from session_ledger.db import NewEvent
from session_ledger.deadline import Deadline, now_ms

EVENT_TYPES: Mapping[str, str] = {"capture-start": "session_start", "capture-end": "session_end"}
HOOK_EVENT_NAMES: Mapping[str, str] = {"session_start": "SessionStart", "session_end": "SessionEnd"}
HOOK_BUDGETS: Mapping[str, int] = {"session_start": HOOK_BUDGET_START_MS, "session_end": HOOK_BUDGET_END_MS}
GIT_BUDGETS: Mapping[str, int] = {"session_start": GIT_BUDGET_START_MS, "session_end": GIT_BUDGET_END_MS}
DISABLE_ENV = "SESSION_LEDGER_DISABLE"
PROJECT_DIR_ENV = "CLAUDE_PROJECT_DIR"
_PLAIN_NAME = re.compile(r"[A-Za-z]{1,40}")


@dataclass(frozen=True)
class HookArgs:
    command: str
    data_dir: str | None = None
    db: str | None = None
    verbose: bool = False  # accepted for parity with other commands; hooks never print
    unknown: int = 0


def parse_hook_args(args: Sequence[str], commands: Collection[str] = tuple(EVENT_TYPES)) -> HookArgs:
    """Hand-rolled parser: never writes anything, never raises on bad input."""
    command: str | None = None
    values: dict[str, str | None] = {"--data-dir": None, "--db": None}
    verbose = False
    unknown = 0
    i = 0
    while i < len(args):
        arg = args[i]
        name, eq, inline = arg.partition("=")
        if command is None and arg in commands:
            command = arg
        elif name in values:
            if eq:
                value: str | None = inline
            elif i + 1 < len(args):
                i += 1
                value = args[i]
            else:
                value = None
            if value:
                values[name] = value
            else:
                unknown += 1
        elif arg == "--verbose":
            verbose = True
        else:
            unknown += 1
        i += 1
    if command is None:
        raise ValueError("no hook command in arguments")
    return HookArgs(command, values["--data-dir"], values["--db"], verbose, unknown)


def build_event(
    event_type: str,
    inp: hookio.HookInput,
    stdin_status: str,
    snap: gitsnap.GitSnapshot,
    rk: runkind.RunKind,
    *,
    occurred_ms: int,
    project_dir: str | None,
    timings: Mapping[str, int],
) -> NewEvent:
    """Assemble the event (pure). `stdin_eof` is missing when stdin didn't reach EOF."""
    missing = (() if stdin_status == "eof" else ("stdin_eof",)) + tuple(snap.missing_fields)
    is_start = event_type == "session_start"
    return NewEvent(
        session_id=inp.session_id,
        event_type=event_type,
        occurred_ms=occurred_ms,
        capture_quality="partial" if missing else "complete",
        run_kind=rk.kind,
        run_kind_basis=rk.basis,
        idempotency_key=db.hook_idempotency_key(event_type, inp.stored_payload, occurred_ms),
        source=inp.source if is_start else None,
        end_reason=None if is_start else inp.reason,
        missing_fields=missing,
        is_git_repo=snap.is_git_repo,
        cwd=gitsnap.resolve_dir(inp.cwd),
        project_dir=gitsnap.resolve_dir(project_dir),
        worktree_path=snap.worktree_path,
        repo_root=snap.repo_root,
        git_common_dir=snap.git_common_dir,
        head_sha=snap.head_sha,
        branch=snap.branch,
        head_state=snap.head_state,
        dirty_count=snap.dirty_count,
        dirty_files=snap.dirty_files,
        dirty_truncated=snap.dirty_truncated,
        transcript_path=inp.transcript_path,
        timings=dict(timings),
        payload=dict(inp.stored_payload),
    )


def _elapsed_ms(start_ns: int) -> int:
    return (time.monotonic_ns() - start_ns) // 1_000_000


def _spool(ev: NewEvent, paths: Paths, deadline: Deadline) -> str:
    try:
        path = spool.write_spool(paths.spool_dir, ev)
    except spool.SpoolError as exc:
        log.error("spool_write_failed", str(exc))
        return "lost"
    log.info("spooled", f"{ev.event_type} file={path.name} total={deadline.elapsed_ms()}ms")
    return "spool"


def _insert_in_busy_slices(
    ev: NewEvent, paths: Paths, deadline: Deadline, started_ns: int
) -> tuple[sqlite3.Connection, NewEvent, bool]:
    """Connect and insert, waiting for SQLite locks in deadline-checked slices (§5.3).

    Returns (open connection, event as stored, inserted). A busy attempt is retried
    while `deadline.busy_slice_ms()` allows; then the last `DatabaseBusyError` is
    raised. Any other error is raised at once. No connection is left open on error.
    """
    conn: sqlite3.Connection | None = None
    slice_ms: int | None = deadline.busy_slice_ms(first=True)
    attempts = 0
    try:
        while True:
            attempts += 1
            try:
                if conn is None:
                    conn = db.connect(paths.db, busy_timeout_ms=slice_ms)
                else:
                    db.set_busy_timeout(conn, slice_ms)
                timings = {**ev.timings, "db": _elapsed_ms(started_ns), "total": deadline.elapsed_ms()}
                stored = replace(ev, timings=timings)
                inserted = db.insert_event(conn, stored)
            except db.DatabaseBusyError:
                slice_ms = deadline.busy_slice_ms()
                if slice_ms is None:
                    log.debug("db_busy_gave_up", f"attempts={attempts}")
                    raise
                continue
            if attempts > 1:
                log.debug("db_busy_waited", f"attempts={attempts}")
            return conn, stored, inserted
    except BaseException:
        if conn is not None:
            conn.close()
        raise


def persist(ev: NewEvent, paths: Paths, deadline: Deadline) -> str:
    """Insert the event (one transaction), or spool it. Closes the DB before returning.

    Returns "db", "duplicate", "spool" or "lost".
    """
    conn = None
    started = time.monotonic_ns()
    try:
        try:
            conn, ev, inserted = _insert_in_busy_slices(ev, paths, deadline, started)
        except Exception as exc:  # busy, schema refused, I/O, or a bug: never drop a built event
            log.warn("db_unavailable", log.describe_exception(exc))
            ev = replace(ev, timings={**ev.timings, "db": _elapsed_ms(started), "total": deadline.elapsed_ms()})
            return _spool(ev, paths, deadline)
        log.info(
            "captured" if inserted else "duplicate",
            f"{ev.event_type} quality={ev.capture_quality} total={ev.timings['total']}ms",
        )
        if deadline.remaining_ms() > HOOK_INGEST_MIN_REMAINING_MS:
            try:
                spool.ingest_pending(
                    conn,
                    paths.spool_dir,
                    limit=HOOK_INGEST_LIMIT,
                    keep_going=lambda: deadline.remaining_ms() > HOOK_INGEST_MIN_REMAINING_MS,
                )
            except Exception as exc:
                log.warn("spool_ingest_error", log.describe_exception(exc))
        return "db" if inserted else "duplicate"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception as exc:
                log.warn("db_close_failed", log.describe_exception(exc))


def _prepare_dirs(paths: Paths) -> None:
    for directory in (paths.data_dir, paths.log.parent):
        try:
            ensure_private_dir(directory)
        except OSError:
            pass  # logging is best effort; persistence reports its own errors


def run(args: Sequence[str], start_ns: int, *, env: Mapping[str, str] | None = None, stdin_fd: int = 0) -> None:
    """One hook invocation. Writes nothing to stdout/stderr; diagnostics go to the log."""
    env = os.environ if env is None else env
    opts = parse_hook_args(args)
    apply_hook_umask()
    paths = resolve_paths(env, data_dir=opts.data_dir, db=opts.db)
    _prepare_dirs(paths)
    log.configure(paths.log, opts.command)
    if opts.unknown:
        log.warn("hook_unknown_args", f"count={opts.unknown}")

    disable = env.get(DISABLE_ENV)
    if disable == "1":
        log.debug("disabled")
        return
    if disable:
        log.warn("disable_value_ignored", "only SESSION_LEDGER_DISABLE=1 disables")

    event_type = EVENT_TYPES[opts.command]
    deadline = Deadline(HOOK_BUDGETS[event_type], start_ns=start_ns)
    occurred = now_ms()

    inp, raw = hookio.read_hook_input(stdin_fd, deadline)
    if inp is None:
        return
    log.set_session(inp.session_id)
    expected = HOOK_EVENT_NAMES[event_type]
    if inp.hook_event_name != expected:
        got = inp.hook_event_name if inp.hook_event_name and _PLAIN_NAME.fullmatch(inp.hook_event_name) else "other"
        log.warn("hook_event_mismatch", f"got={got} expected={expected}")

    project_dir = env.get(PROJECT_DIR_ENV)
    workdir = gitsnap.choose_workdir(project_dir, inp.cwd)
    snap = gitsnap.snapshot(workdir, deadline, GIT_BUDGETS[event_type], env=env, sid=inp.session_id)
    rk_started = time.monotonic_ns()
    rk = runkind.detect_run_kind(env)
    timings = {"stdin": raw.elapsed_ms, "git": snap.elapsed_ms, "run_kind": _elapsed_ms(rk_started)}

    ev = build_event(event_type, inp, raw.status, snap, rk, occurred_ms=occurred, project_dir=project_dir, timings=timings)
    persist(ev, paths, deadline)


def log_safely(exc: BaseException) -> None:
    try:
        log.error("hook_crash", log.describe_exception(exc))
    except BaseException:
        pass


def hook_main(args: Sequence[str], start_ns: int) -> NoReturn:
    """§5.8 boundary: run, log anything that escapes, always exit 0."""
    try:
        run(args, start_ns)
    except BaseException as exc:
        log_safely(exc)
    finally:
        os._exit(0)

