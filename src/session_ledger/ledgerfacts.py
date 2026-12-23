"""What the ledger adds to a readable file: git, commits and `/wrap` (docs/M4.md §4.3).

Only reads. A missing, busy, damaged, older or newer ledger never stops the archive: its
lines then say `not available`, and the file is made again once the ledger can be read.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import unicodedata
from collections.abc import Sequence
from pathlib import Path
from types import TracebackType
from typing import NamedTuple

from session_ledger import db, gitsnap, log
from session_ledger.deadline import now_ms
from session_ledger.listing import LABEL_SHOWN, SHORT_SHA
from session_ledger.readable import escape_tags, moment, one_line
from session_ledger.schema import SCHEMA_VERSION
from session_ledger.tasks import TaskFilters, evidence_counts_text, query_tasks
from session_ledger.wrapctx import usable_sha

BUSY_TIMEOUT_MS = 2000
GIT_TIMEOUT_S = 10.0
COMMITS_SHOWN = 50
CLAIMS_MAX = 1000  # `/wrap` allows far fewer
CLAIM_CHARS = 1000

GIT, WRAP = "- **Git:** ", "- **/wrap:** "
COMMITS = "- **Commits in this repository during the conversation"
NOT_AVAILABLE, NOT_RECORDED = "not available", "not recorded by the ledger"
STAYED_OUT = (f"{COMMITS}:** not looked up by the hourly job (macOS protects this folder; "
              "`session-ledger archive` adds them)")
_INCOMPLETE = "*"  # ends the mark of a file made without its commits

# macOS asks the user before a background job may open files here, and the job would wait for the answer.
_PROTECTED = ("Desktop", "Documents", "Downloads", "Library")


def _name(path: str) -> str:
    """Two paths with the same name are one path on the Mac's disk."""
    return unicodedata.normalize("NFC", os.path.normpath(path)).casefold()


def protected_places(home: Path) -> tuple[str, ...]:
    """Where the hourly job never opens a repository (§4.3)."""
    return (*(f"{h}/{name}" for h in (home, os.path.realpath(home)) for name in _PROTECTED), "/Volumes")


def is_protected(path: str, places: Sequence[str]) -> bool:
    """By name only: even looking at the folder could make macOS ask."""
    return any(_name(path) == _name(place) or _name(path).startswith(f"{_name(place)}/") for place in places)


class _Snapshot(NamedTuple):
    event_type: str
    occurred_ms: int
    id: str
    is_git_repo: int | None
    branch: str | None
    head_state: str | None
    head_sha: str | None
    worktree_path: str | None
    repo_root: str | None
    git_common_dir: str | None


class Ledger:
    """The ledger during one run. After a failure it isn't asked again, so a busy one costs one wait.

    `stay_out_of`: places whose repositories aren't opened. The hourly job passes `protected_places`.
    """

    def __init__(self, path: Path, *, stay_out_of: Sequence[str] = ()) -> None:
        self._path = path
        self._stay_out_of = stay_out_of
        self._incomplete: set[str] = set()
        self._conn: sqlite3.Connection | None = None
        self._marks: dict[str, str] = {}

    def __enter__(self) -> Ledger:
        try:
            self._conn = db.open_query_only(self._path, busy_timeout_ms=BUSY_TIMEOUT_MS)
            if db.user_version(self._conn) != SCHEMA_VERSION:
                self._give_up("code=version")
            else:
                self._marks = self._read_marks(self._conn)
        except db.LedgerDBError as exc:
            self._give_up(f"type={type(exc).__name__}")
        return self

    def __exit__(self, kind: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        self._close()

    def _close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _give_up(self, detail: str) -> None:
        log.warn("ledger_unavailable", detail)
        self._close()

    @staticmethod
    def _read_marks(conn: sqlite3.Connection) -> dict[str, str]:
        counts: dict[str, list[int]] = {}
        with db.mapped():
            for index, table in enumerate(("events", "wraps")):  # append-only, so a count shows any news
                for sid, count in conn.execute(f"SELECT session_id, COUNT(*) FROM {table} GROUP BY session_id"):
                    counts.setdefault(sid, [0, 0])[index] = count
        return {sid: f"{events}.{wraps}" for sid, (events, wraps) in counts.items()}

    def mark(self, sid: str) -> str | None:
        """Changes when the ledger has recorded something new for the session. None: not available.

        After `lines`, it also tells whether the commits are missing because of `stay_out_of`.
        """
        if self._conn is None:
            return None
        return self._marks.get(sid, "0.0") + (_INCOMPLETE if sid in self._incomplete else "")

    def has_news(self, sid: str, seen: str | None) -> bool:
        """Whether a file made when the mark was `seen` would now say more."""
        if self._conn is None:
            return False
        mark = self._marks.get(sid, "0.0")
        return seen != mark and not (self._stay_out_of and seen == mark + _INCOMPLETE)

    def lines(self, sid: str) -> tuple[str, ...]:
        """The finished Markdown lines for the file's header."""
        if self._conn is not None:
            try:
                lines = _lines(self._conn, sid, self._stay_out_of)
                if STAYED_OUT in lines:
                    self._incomplete.add(sid)
                return lines
            except db.LedgerDBError as exc:
                self._give_up(f"type={type(exc).__name__}")
        return GIT + NOT_AVAILABLE, WRAP + NOT_AVAILABLE


def _lines(conn: sqlite3.Connection, sid: str, stay_out_of: Sequence[str]) -> tuple[str, ...]:
    with db.mapped():
        rows = conn.execute(f"SELECT {', '.join(_Snapshot._fields)} FROM events WHERE session_id = ?", (sid,)).fetchall()
    events = sorted((_Snapshot(*r) for r in rows), key=lambda e: db.event_order_key(e.event_type, e.occurred_ms, e.id))
    if not events:
        return GIT + NOT_RECORDED, WRAP + NOT_RECORDED
    return *_git_lines(events, sid, stay_out_of), *_wrap_lines(conn, sid)


def _git_lines(events: list[_Snapshot], sid: str, stay_out_of: Sequence[str]) -> list[str]:
    found = [e for e in events if e.is_git_repo and e.head_state]
    if not found:
        outside = any(e.is_git_repo == 0 for e in events) and not any(e.is_git_repo for e in events)
        return [GIT + ("no git repository" if outside else NOT_AVAILABLE)]
    first, last = found[0], found[-1]
    if (first.git_common_dir, first.repo_root) != (last.git_common_dir, last.repo_root):
        return [f"{GIT}{_branch(last)}, {_head(last)}, after a move from another repository", f"{COMMITS}:** {NOT_AVAILABLE}"]
    branch = _branch(last) if _branch(first) == _branch(last) else f"{_branch(first)} to {_branch(last)}"
    if first.head_sha == last.head_sha:
        unchanged = " (unchanged)" if last.head_sha else ""
        return [f"{GIT}{branch}, {_head(last)}{unchanged}", f"{COMMITS}:** none"]
    git = f"{GIT}{branch}, {_head(first)} to {_head(last)}"
    if any(is_protected(p, stay_out_of) for p in (last.worktree_path, last.repo_root, last.git_common_dir) if p):
        return [git, STAYED_OUT]
    return [git, *_commit_lines(first, last, sid)]


def _branch(event: _Snapshot) -> str:
    return escape_tags(one_line(event.branch)) if event.branch else "no branch"


def _head(event: _Snapshot) -> str:
    return escape_tags(one_line(event.head_sha)[:SHORT_SHA]) if event.head_sha else "no commits yet"


def _commit_lines(first: _Snapshot, last: _Snapshot, sid: str) -> list[str]:
    commits = _commits(first, last, sid)
    if commits is None:
        return [f"{COMMITS}:** {NOT_AVAILABLE}"]
    if not commits:
        return [f"{COMMITS}:** none"]
    more = ["  - and more"] if len(commits) > COMMITS_SHOWN else []
    return [f"{COMMITS}** (other sessions' may be among them):", *commits[:COMMITS_SHOWN], *more]


def _commits(first: _Snapshot, last: _Snapshot, sid: str) -> list[str] | None:
    """One read-only `git log`, newest first. None if the repository or a commit is gone, or git fails."""
    start, end = usable_sha(first.head_sha), usable_sha(last.head_sha)
    folder = next((f for f in (last.worktree_path, last.repo_root) if f and os.path.isdir(f)), None)
    if end is None or (first.head_sha and start is None) or folder is None:
        return None
    args = ["git", "-C", folder, "--no-optional-locks", "log", "-z", "--no-color", "--no-decorate",
            "--no-show-signature", "--format=%H%x1f%s", f"--max-count={COMMITS_SHOWN + 1}",
            f"{start}..{end}" if start else end, "--"]
    env = {**gitsnap.git_env(os.environ), "GIT_NO_LAZY_FETCH": "1"}  # never fetch a missing object
    try:
        done = subprocess.run(args, shell=False, timeout=GIT_TIMEOUT_S, capture_output=True, check=False, env=env,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warn("commits_failed", f"type={type(exc).__name__}", sid=sid)
        return None
    if done.returncode != 0:
        log.warn("commits_failed", f"code=exit{done.returncode}", sid=sid)
        return None
    found = []
    for record in done.stdout.decode("utf-8", "replace").split("\0"):
        sha, _, subject = record.strip("\n").partition("\x1f")
        if sha:
            found.append(f"  - {sha[:SHORT_SHA]} {escape_tags(one_line(subject))}".rstrip())
    return found


def _wrap_lines(conn: sqlite3.Connection, sid: str) -> list[str]:
    with db.mapped():
        latest = conn.execute("SELECT created_ms FROM wraps WHERE session_id = ? ORDER BY created_ms DESC, id DESC LIMIT 1",
                              (sid,)).fetchone()
    if latest is None:
        return [f"{WRAP}none saved"]
    tasks = query_tasks(conn, TaskFilters(session_prefix=sid, limit=CLAIMS_MAX), now_ms()).tasks
    lines = [
        f"  - {LABEL_SHOWN.get(t['label'], t['label'])}: {escape_tags(one_line(t['claim'], CLAIM_CHARS))} "
        f"({evidence_counts_text(t['evidence']).replace('none', 'no evidence')})"
        for t in tasks if t["session_id"] == sid
    ]
    return [f"{WRAP}{moment(latest[0])}", *(lines or ["  - no claims"])]
