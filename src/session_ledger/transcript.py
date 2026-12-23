"""Read-only transcript scanning for `reconcile` (docs/M1.md §4.3).

Transcripts belong to Claude Code. A transcript is opened `O_RDONLY`, read with
`pread` in two windows (head and tail, never the whole file), and closed.
Nothing here writes, renames, touches or deletes a transcript, and no record
content leaves this module except the few fields `TranscriptInfo` carries.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from session_ledger.config import HEAD_MAX_BYTES, HEAD_MAX_RECORDS, SESSION_ID_MAX_LEN, TAIL_MAX_BYTES
from session_ledger.hookio import SESSION_ID_RE

SUFFIX = ".jsonl"
AGENT_PREFIX = "agent-"
MAX_FIELD_CHARS = 4096  # longer cwd / gitBranch values are ignored
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_ONE_MS = timedelta(milliseconds=1)

Pread = Callable[[int, int, int], bytes]  # os.pread(fd, n, offset)


class TranscriptError(Exception):
    """A transcript that can't be used. `code` is safe to log; it carries no content.

    Codes: `vanished` (deleted after listing), `io_error`, `not_a_file`, `no_session_id`.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


@dataclass(frozen=True)
class Listing:
    paths: list[Path]
    unlistable_dirs: list[Path]


@dataclass(frozen=True)
class TranscriptInfo:
    path: Path
    size: int
    session_id: str
    filename_mismatch: bool
    first_activity_ms: int | None  # least `timestamp` in the head window
    last_activity_ms: int  # greatest `timestamp` in the tail window, else the mtime
    activity_source: str  # "record" | "mtime"
    cwd: str | None
    git_branch: str | None


def _entry_is(entry: os.DirEntry[str], check: Callable[[os.DirEntry[str]], bool]) -> bool:
    try:
        return check(entry)
    except OSError:
        return False


def list_transcripts(projects_dir: Path) -> Listing:
    """`<projects>/*/*.jsonl` regular files, without `agent-*.jsonl` or nested directories.

    Raises OSError if `projects_dir` itself can't be listed. A project directory
    that can't be listed is returned in `unlistable_dirs`.
    """
    with os.scandir(projects_dir) as top:
        projects = sorted((e.path for e in top if _entry_is(e, os.DirEntry.is_dir)))
    paths: list[Path] = []
    unlistable: list[Path] = []
    for project in projects:
        try:
            with os.scandir(project) as entries:
                for entry in entries:
                    name = entry.name
                    if name.endswith(SUFFIX) and not name.startswith(AGENT_PREFIX) and _entry_is(entry, os.DirEntry.is_file):
                        paths.append(Path(entry.path))
        except OSError:
            unlistable.append(Path(project))
    return Listing(sorted(paths), unlistable)


def parse_timestamp(value: Any) -> int | None:
    """ISO 8601 (`Z` or an offset; naive is taken as UTC) → epoch ms. Anything else → None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return (parsed - _EPOCH) // _ONE_MS
    except (ValueError, OverflowError):
        return None


def _read(pread: Pread, fd: int, size: int, offset: int) -> bytes:
    chunks: list[bytes] = []
    while size > 0:
        chunk = pread(fd, size, offset)
        if not chunk:
            break
        chunks.append(chunk)
        size -= len(chunk)
        offset += len(chunk)
    return b"".join(chunks)


def _records(window: bytes, *, cut_start: bool, cut_end: bool, limit: int | None = None) -> list[dict[str, Any]]:
    """Parse the JSON-object lines of a byte window.

    `cut_start` / `cut_end` drop the first / last segment, which may be a cut
    record. `limit` caps how many non-empty lines are parsed. Lines that aren't
    JSON objects are ignored.
    """
    lines = window.split(b"\n")
    if cut_start:
        lines = lines[1:]
    if cut_end:
        lines = lines[:-1]
    records: list[dict[str, Any]] = []
    parsed = 0
    for line in lines:
        if not line.strip():
            continue
        if limit is not None and parsed >= limit:
            break
        parsed += 1
        try:
            value = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


def _session_id(records: Iterable[dict[str, Any]]) -> str | None:
    for record in records:
        value = record.get("sessionId")
        if isinstance(value, str) and 0 < len(value) <= SESSION_ID_MAX_LEN and SESSION_ID_RE.fullmatch(value):
            return value
    return None


def _first_text(records: Iterable[dict[str, Any]], key: str) -> str | None:
    for record in records:
        value = record.get(key)
        if isinstance(value, str) and value and len(value) <= MAX_FIELD_CHARS and "\x00" not in value:
            return value
    return None


def _timestamps(records: Iterable[dict[str, Any]]) -> list[int]:
    return [ms for ms in (parse_timestamp(r.get("timestamp")) for r in records) if ms is not None]


def _windows(pread: Pread, fd: int, size: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(head records, tail records) per §4.3. A small file is read once and is both."""
    if size <= max(HEAD_MAX_BYTES, TAIL_MAX_BYTES):
        data = _read(pread, fd, size, 0)
        return (
            _records(data, cut_start=False, cut_end=False, limit=HEAD_MAX_RECORDS),
            _records(data, cut_start=False, cut_end=False),
        )
    head = _records(_read(pread, fd, HEAD_MAX_BYTES, 0), cut_start=False, cut_end=True, limit=HEAD_MAX_RECORDS)
    # One byte before the window tells whether its first line is whole: the
    # first segment then ends at that byte or later, and is always dropped.
    start = size - TAIL_MAX_BYTES - 1
    tail = _records(_read(pread, fd, TAIL_MAX_BYTES + 1, start), cut_start=True, cut_end=False)
    return head, tail


def read_transcript(path: Path, *, pread: Pread = os.pread) -> TranscriptInfo | None:
    """Head and tail facts of one transcript; None if it is 0 bytes (`empty`).

    Raises TranscriptError. `pread` is injectable so tests can count the bytes read.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError as exc:
        raise TranscriptError("vanished") from exc
    except OSError as exc:
        raise TranscriptError("io_error", type(exc).__name__) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise TranscriptError("not_a_file")
        if st.st_size == 0:
            return None
        head, tail = _windows(pread, fd, st.st_size)
    except OSError as exc:
        raise TranscriptError("io_error", type(exc).__name__) from exc
    finally:
        os.close(fd)

    session_id = _session_id(head) or _session_id(tail)
    if session_id is None:
        raise TranscriptError("no_session_id")
    head_times = _timestamps(head)
    tail_times = _timestamps(tail)
    name = Path(path).name
    stem = name[: -len(SUFFIX)] if name.endswith(SUFFIX) else name
    return TranscriptInfo(
        path=Path(path),
        size=st.st_size,
        session_id=session_id,
        filename_mismatch=stem != session_id,
        first_activity_ms=min(head_times) if head_times else None,
        last_activity_ms=max(tail_times) if tail_times else st.st_mtime_ns // 1_000_000,
        activity_source="record" if tail_times else "mtime",
        cwd=_first_text(head, "cwd"),
        git_branch=_first_text(head, "gitBranch"),
    )
