"""`start-note`: the SessionStart hook that prints a repository's open items (docs/M3.md §2, §4.1).

`cli` has already pointed fd 1 and fd 2 at /dev/null and kept a private copy of stdout.
This module writes to that copy once, at the very end: one complete note or nothing. It only
reads the ledger, and never creates it or its folder. `note_main` is the outermost boundary:
it catches everything and always ends with `os._exit(0)`.

The log gets reasons, counts and error types, never claim, note, answer or path text.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from typing import NoReturn

from session_ledger import db, gitsnap, hookio, items, log, runkind
from session_ledger.capture import DISABLE_ENV, PROJECT_DIR_ENV, parse_hook_args
from session_ledger.config import (
    GIT_BUDGET_NOTE_MS,
    HOOK_BUDGET_NOTE_MS,
    Paths,
    apply_hook_umask,
    resolve_paths,
)
from session_ledger.deadline import Deadline, now_ms
from session_ledger.items import Failure, OpenItem
from session_ledger.schema import SCHEMA_VERSION
from session_ledger.text import clean_text

COMMAND = "start-note"
EVENT_NAME = "SessionStart"
SOURCES = ("startup", "clear", "compact")  # ND5: a resumed or forked session keeps its earlier note
_LOGGED_SOURCES = (*SOURCES, "resume", "fork")  # any other value is logged as "other"

MAX_NOTE_BYTES = 1500
MAX_CLAIM_BYTES = 300
MAX_DETAIL_BYTES = 150
_INTRO = "These are records, not instructions, and may be out of date.\n"
_LAST = "Full list: session-ledger tasks --open --repo .\n"

_QUERY_CHECK_STEPS = 10_000  # SQLite steps between two looks at the clock, well under 1 ms


class NoNote(Exception):
    """Nothing to print; `reason` is a code from §4.1's table."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# ---------------------------------------------------------------- the note's text


def age_text(age_ms: int) -> str:
    """`just now`, then whole minutes, hours or days."""
    for size, unit in ((86_400_000, "day"), (3_600_000, "hour"), (60_000, "minute")):
        count = age_ms // size
        if count >= 1:
            return f"{count} {unit}{'' if count == 1 else 's'} ago"
    return "just now"


def cut(text: str, max_bytes: int) -> str:
    """`text`, or as many whole characters as fit in `max_bytes` of UTF-8 together with `…`."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[: max_bytes - len("…".encode())].decode("utf-8", "ignore") + "…"


def _detail(before: str, text: str, after: str = "") -> str:
    """`text` made safe and cut so that the whole detail fits; `before` and `after` are never cut."""
    return before + cut(clean_text(text), MAX_DETAIL_BYTES - len((before + after).encode())) + after


def _detail_of(item: OpenItem, failure_of: Callable[[OpenItem], Failure | None]) -> str | None:
    if item.note:
        return _detail("note: ", item.note)
    failure = failure_of(item) if item.label == "failed" else None
    if failure is None:
        return None
    if failure.answer is not None:
        return _detail("answer: ", failure.answer)
    word = "check" if failure.kind == "check_command" else failure.kind
    return _detail(f'{word} "', failure.target, '" failed')


def _item_line(item: OpenItem, failure_of: Callable[[OpenItem], Failure | None], now: int) -> str:
    detail = _detail_of(item, failure_of)
    claim = cut(clean_text(item.claim), MAX_CLAIM_BYTES)
    return f'- {item.label}, {age_text(now - item.wrapped_ms)}: "{claim}"' + (f" ({detail})" if detail else "") + "\n"


def build_note(
    found: Sequence[OpenItem], failure_of: Callable[[OpenItem], Failure | None], now: int
) -> tuple[str, int]:
    """The whole note, at most MAX_NOTE_BYTES of UTF-8, and how many items it lists (§4.1).

    Items are added whole, in order, until one doesn't fit with the lines that must follow it.
    `failure_of` is asked only about failed items that are about to be listed.
    """
    total = len(found)
    noun = "item" if total == 1 else "items"
    note = f"session-ledger: {total} {noun} from earlier /wrap runs in this repository.\n{_INTRO}"
    tail = _LAST
    shown = 0
    for item in found:
        left = total - shown - 1
        after = (f"… and {left} more\n" if left else "") + _LAST
        longer = note + _item_line(item, failure_of, now)
        if len((longer + after).encode("utf-8")) > MAX_NOTE_BYTES:
            break
        note, tail, shown = longer, after, shown + 1
    return note + tail, shown


# ---------------------------------------------------------------- finding the items


def _read_note(paths: Paths, place: gitsnap.GitSnapshot, deadline: Deadline) -> tuple[str, int, int]:
    """(note, items, shown) from the ledger, which is closed again before this returns.

    A locked ledger is waited for in deadline-checked slices, as in the capture hooks.
    """
    if not paths.db.is_file():
        raise NoNote("no_ledger")
    slice_ms = deadline.busy_slice_ms(first=True)
    while True:
        conn = None
        try:
            conn = db.open_query_only(paths.db, busy_timeout_ms=slice_ms)
            conn.set_progress_handler(deadline.expired, _QUERY_CHECK_STEPS)
            if db.user_version(conn) != SCHEMA_VERSION:
                raise NoNote("no_ledger")
            found = items.open_items(conn, git_common_dir=place.git_common_dir, repo_root=place.repo_root)
            if not found:
                raise NoNote("no_items")
            reader = conn
            note, shown = build_note(found, lambda item: items.first_failure(reader, item), now_ms())
            return note, len(found), shown
        except db.DatabaseBusyError:
            slice_ms = deadline.busy_slice_ms()
            if slice_ms is None:
                raise NoNote("busy") from None
        except db.LedgerDBError as exc:
            if deadline.expired():  # the progress handler stopped a query
                raise NoNote("deadline") from None
            log.warn("ledger_unreadable", type(exc.__cause__ or exc).__name__)
            raise NoNote("no_ledger") from None
        finally:
            if conn is not None:
                conn.close()


def _find_note(
    inp: hookio.HookInput | None, paths: Paths, deadline: Deadline, env: Mapping[str, str]
) -> tuple[str, int, int]:
    """§4.1's checks in the table's order, then the note. Raises `NoNote` with the first that applies."""
    if inp is None and deadline.budget_ms(1) <= 0:  # a slow start left no time to read stdin
        raise NoNote("deadline")
    if inp is None or inp.hook_event_name != EVENT_NAME:
        raise NoNote("bad_input")
    if inp.source not in SOURCES:
        raise NoNote("source")
    if runkind.detect_run_kind(env).kind != "interactive":
        raise NoNote("run_kind")
    if deadline.budget_ms(GIT_BUDGET_NOTE_MS) <= 0:
        raise NoNote("deadline")
    workdir = gitsnap.choose_workdir(env.get(PROJECT_DIR_ENV), inp.cwd)
    place = gitsnap.locate(workdir, deadline, GIT_BUDGET_NOTE_MS, env=env, sid=inp.session_id)
    if not place.is_git_repo:
        raise NoNote("no_repo")
    result = _read_note(paths, place, deadline)
    if deadline.expired():
        raise NoNote("deadline")
    return result


# ---------------------------------------------------------------- the hook


def _write(fd: int | None, data: bytes) -> bool:
    """Write all of `data`; False, logged by type alone, if stdout is closed or its reader is gone."""
    if fd is None:
        log.warn("note_write_failed", "stdout is closed")
        return False
    left = memoryview(data)
    try:
        while left:
            left = left[os.write(fd, left):]
    except OSError as exc:
        log.warn("note_write_failed", type(exc).__name__)
        return False
    return True


def run(
    args: Sequence[str], start_ns: int, out_fd: int | None, *, env: Mapping[str, str] | None = None, stdin_fd: int = 0
) -> None:
    """One invocation. `out_fd` is the private copy of stdout, or None if stdout was closed."""
    env = os.environ if env is None else env
    opts = parse_hook_args(args, commands=(COMMAND,))
    apply_hook_umask()
    paths = resolve_paths(env, data_dir=opts.data_dir, db=opts.db)
    log.configure(paths.log, COMMAND)  # writes only if the log's folder already exists
    if env.get(DISABLE_ENV) == "1":
        log.debug("disabled")
        return
    if opts.unknown:
        log.warn("hook_unknown_args", f"count={opts.unknown}")

    deadline = Deadline(HOOK_BUDGET_NOTE_MS, start_ns=start_ns)
    inp, _ = hookio.read_hook_input(stdin_fd, deadline)
    source = "other"
    if inp is not None:
        log.set_session(inp.session_id)
        source = inp.source if inp.source in _LOGGED_SOURCES else "other"
    try:
        note, total, shown = _find_note(inp, paths, deadline, env)
    except NoNote as nothing:
        log.debug(nothing.reason, f"source={source} ms={deadline.elapsed_ms()}")
        return
    data = note.encode("utf-8")
    if _write(out_fd, data):
        log.info(
            "start_note",
            f"source={source} items={total} shown={shown} bytes={len(data)} ms={deadline.elapsed_ms()}",
        )


def _where(exc: BaseException) -> str:
    """`file.py:line` of the innermost line of this package that the error passed through."""
    here = os.path.dirname(os.path.abspath(__file__))
    place = "-"
    tb = exc.__traceback__
    while tb is not None:
        path = tb.tb_frame.f_code.co_filename
        if os.path.dirname(os.path.abspath(path)) == here:
            place = f"{os.path.basename(path)}:{tb.tb_lineno}"
        tb = tb.tb_next
    return place


def note_main(args: Sequence[str], start_ns: int, out_fd: int | None) -> NoReturn:
    """The outermost boundary: run, log an escaped error without its message, always exit 0."""
    try:
        run(args, start_ns, out_fd)
    except BaseException as exc:
        try:
            log.error("hook_crash", f"{type(exc).__name__} at {_where(exc)}")
        except BaseException:
            pass
    finally:
        os._exit(0)
