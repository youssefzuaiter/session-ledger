"""Synthetic Claude Code transcripts for reconcile tests (no real content).

Records carry only the keys reconcile reads (`sessionId`, `timestamp`, `cwd`,
`gitBranch`) plus a `type` and a filler `message`, shaped after CP0's
observations: untimestamped head and tail lines, timestamps out of file order.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

PROJECT = "-Users-USER-proj"
CONTENT_MARKER = "TRANSCRIPT-CONTENT-MARKER-do-not-log"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS


def iso(ms: int) -> str:
    """Epoch ms → `2026-12-02T14:28:41.686Z`, as Claude Code writes it."""
    return (_EPOCH + timedelta(milliseconds=ms)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def record(session_id: str | None, ts_ms: int | None = None, **extra: Any) -> dict[str, Any]:
    rec: dict[str, Any] = {"type": "assistant"}
    if session_id is not None:
        rec["sessionId"] = session_id
    if ts_ms is not None:
        rec["timestamp"] = iso(ts_ms)
    rec["message"] = {"content": CONTENT_MARKER}
    rec.update(extra)
    return rec


def write_transcript(
    projects_dir: Path,
    name: str,
    records: Sequence[dict[str, Any] | str | bytes],
    *,
    project: str = PROJECT,
    mtime_ms: int | None = None,
) -> Path:
    """Write `<projects>/<project>/<name>.jsonl`; str/bytes items are written as raw lines."""
    folder = projects_dir / project
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.jsonl"
    lines = []
    for item in records:
        if isinstance(item, bytes):
            lines.append(item)
        elif isinstance(item, str):
            lines.append(item.encode())
        else:
            lines.append(json.dumps(item).encode())
    path.write_bytes(b"".join(line + b"\n" for line in lines))
    if mtime_ms is not None:
        set_mtime(path, mtime_ms)
    return path


def set_mtime(path: Path, ms: int) -> None:
    os.utime(path, ns=(ms * 1_000_000, ms * 1_000_000))


def session_transcript(
    projects_dir: Path,
    session_id: str,
    *,
    last_ms: int,
    first_ms: int | None = None,
    mtime_ms: int | None = None,
    cwd: str = "/Users/USER/proj",
    branch: str = "main",
    name: str | None = None,
    project: str = PROJECT,
) -> Path:
    """A CP0-shaped transcript whose greatest record timestamp is `last_ms`.

    Two untimestamped head lines, timestamped records out of file order (the
    greatest is not last), then two untimestamped trailing lines. The mtime is
    `mtime_ms` (default `last_ms + 100`).
    """
    first = last_ms - 60_000 if first_ms is None else first_ms
    records = [
        record(session_id, type="meta"),
        record(session_id, type="meta"),
        record(session_id, first, type="user", cwd=cwd, gitBranch=branch),
        record(session_id, first + 2_000),
        record(session_id, last_ms),
        record(session_id, first + 1_000),  # out of file order
        record(session_id, type="system"),
        {"type": "meta"},  # no sessionId, no timestamp
    ]
    return write_transcript(
        projects_dir,
        name or session_id,
        records,
        project=project,
        mtime_ms=last_ms + 100 if mtime_ms is None else mtime_ms,
    )


def untimestamped_transcript(projects_dir: Path, session_id: str, *, mtime_ms: int, name: str | None = None) -> Path:
    """A transcript with no `timestamp` anywhere: reconcile falls back to the mtime."""
    records = [record(session_id, type="meta", cwd="/Users/USER/proj"), record(session_id), record(session_id)]
    return write_transcript(projects_dir, name or session_id, records, mtime_ms=mtime_ms)
