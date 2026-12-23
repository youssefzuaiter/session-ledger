"""Spool fallback (docs/M1.md §5.6, D12).

When a hook cannot persist, the fully built event is written atomically to
`<spool>/<occurred_ms>-<uuid32>.json` (0600). `ingest_pending` replays spool
files through the normal insert path, so the idempotency key makes replays
safe. A file is deleted only after a successful commit (or a duplicate). A
per-file failure is one attempt, counted in the file name (`.retry1`,
`.retry2`); the third moves it to `spool/failed/`. A busy DB or a too-new
schema stops the ingest without counting an attempt.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from session_ledger import db, log
from session_ledger.config import SESSION_ID_MAX_LEN, SPOOL_MAX_ATTEMPTS, ensure_private_dir
from session_ledger.db import NewEvent
from session_ledger.hookio import SESSION_ID_RE

SPOOL_VERSION = 1
FAILED_DIR = "failed"
TMP_PREFIX = ".tmp-"
_NAME_RE = re.compile(r"^(\d+-[0-9a-f]{32})(?:\.retry([0-9]+))?\.json$")

_EVENT_FIELDS = frozenset(f.name for f in dataclasses.fields(NewEvent))
_EVENT_TYPES = frozenset({"session_start", "session_end", "reconcile_discovered"})
_QUALITIES = frozenset({"complete", "partial"})
_RUN_KINDS = frozenset({"interactive", "headless", "unknown"})


class SpoolError(Exception):
    """A spool file could not be written."""


class SpoolFormatError(ValueError):
    """A spool file's content is not a valid spooled event."""


@dataclass
class IngestReport:
    ingested: int = 0
    duplicates: int = 0
    failed_attempts: int = 0
    moved_to_failed: int = 0
    stopped: str | None = None  # limit | budget | busy | schema


# ------------------------------------------------------------ encoding


def encode_event(ev: NewEvent) -> bytes:
    event = dataclasses.asdict(ev)
    event["ingested_from_spool"] = False
    doc = {"spool_version": SPOOL_VERSION, "event": event}
    return json.dumps(doc, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def _require(ok: bool, what: str) -> None:
    if not ok:
        raise SpoolFormatError(what)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def event_from_spool(data: bytes) -> NewEvent:
    """Decode and validate one spool file into a NewEvent marked as ingested."""
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise SpoolFormatError(f"not JSON: {type(exc).__name__}") from exc
    _require(isinstance(doc, dict) and set(doc) == {"spool_version", "event"}, "bad envelope")
    _require(doc["spool_version"] == SPOOL_VERSION, "unsupported spool_version")
    ev = doc["event"]
    _require(isinstance(ev, dict) and set(ev) == _EVENT_FIELDS, "event field set mismatch")
    sid = ev["session_id"]
    _require(
        isinstance(sid, str) and 0 < len(sid) <= SESSION_ID_MAX_LEN and SESSION_ID_RE.fullmatch(sid) is not None,
        "bad session_id",
    )
    _require(ev["event_type"] in _EVENT_TYPES, "bad event_type")
    _require(ev["capture_quality"] in _QUALITIES, "bad capture_quality")
    _require(ev["run_kind"] in _RUN_KINDS, "bad run_kind")
    _require(_is_int(ev["occurred_ms"]), "bad occurred_ms")
    _require(isinstance(ev["idempotency_key"], str) and bool(ev["idempotency_key"]), "bad idempotency_key")
    _require(isinstance(ev["tool_version"], str), "bad tool_version")
    missing = ev["missing_fields"]
    _require(isinstance(missing, list) and all(isinstance(m, str) for m in missing), "bad missing_fields")
    _require(isinstance(ev["timings"], dict) and isinstance(ev["payload"], dict), "bad timings/payload")
    dirty = ev["dirty_files"]
    _require(dirty is None or (isinstance(dirty, list) and all(isinstance(d, dict) for d in dirty)), "bad dirty_files")
    fields = dict(ev)
    fields["missing_fields"] = tuple(missing)
    fields["dirty_files"] = None if dirty is None else tuple(dirty)
    fields["ingested_from_spool"] = True
    return NewEvent(**fields)


# --------------------------------------------------------------- write


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_spool(spool_dir: Path, ev: NewEvent) -> Path:
    """Atomically write `ev` to the spool (temp → fsync → replace). Raises SpoolError."""
    spool_dir = Path(spool_dir)
    tmp: Path | None = None
    try:
        ensure_private_dir(spool_dir)
        data = encode_event(ev)
        final = spool_dir / f"{ev.occurred_ms}-{uuid.uuid4().hex}.json"
        candidate = spool_dir / f"{TMP_PREFIX}{uuid.uuid4().hex}"
        fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        tmp = candidate
        try:
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, final)
        tmp = None
    except (OSError, TypeError, ValueError) as exc:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise SpoolError(log.describe_exception(exc)) from exc
    _fsync_dir(spool_dir)
    return final


# -------------------------------------------------------------- ingest


def pending(spool_dir: Path) -> list[Path]:
    """Spool files waiting to be ingested, oldest first (temp files and failed/ excluded)."""
    try:
        names = os.listdir(spool_dir)
    except (FileNotFoundError, NotADirectoryError):
        return []
    found = [n for n in names if _NAME_RE.match(n)]
    found.sort(key=lambda n: (int(n.split("-", 1)[0]), n))
    return [Path(spool_dir) / n for n in found]


def _record_failure(path: Path, exc: BaseException, report: IngestReport) -> None:
    match = _NAME_RE.match(path.name)
    assert match is not None
    base, done = match.group(1), int(match.group(2) or 0)
    attempts = done + 1
    try:
        if attempts >= SPOOL_MAX_ATTEMPTS:
            failed = path.parent / FAILED_DIR
            ensure_private_dir(failed)
            os.replace(path, failed / f"{base}.json")
            report.moved_to_failed += 1
        else:
            os.replace(path, path.parent / f"{base}.retry{attempts}.json")
    except FileNotFoundError:
        return  # another process handled it
    except OSError as move_exc:
        log.error("spool_move_failed", f"{base} {log.describe_exception(move_exc)}")
        return
    report.failed_attempts += 1
    log.warn("spool_ingest_failed", f"{base} attempt={attempts} {log.describe_exception(exc)}")


def ingest_pending(
    conn: sqlite3.Connection,
    spool_dir: Path,
    *,
    limit: int | None = None,
    keep_going: Callable[[], bool] | None = None,
) -> IngestReport:
    """Replay spool files into the DB through `db.insert_event` (idempotent)."""
    report = IngestReport()
    processed = 0
    for path in pending(spool_dir):
        if limit is not None and processed >= limit:
            report.stopped = "limit"
            break
        if keep_going is not None and not keep_going():
            report.stopped = "budget"
            break
        processed += 1
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            continue  # another process took it
        except OSError as exc:
            _record_failure(path, exc, report)
            continue
        try:
            inserted = db.insert_event(conn, event_from_spool(data))
        except db.DatabaseBusyError:
            report.stopped = "busy"
            break
        except db.SchemaTooNewError:
            report.stopped = "schema"
            break
        except (SpoolFormatError, db.LedgerDBError, TypeError, ValueError) as exc:
            _record_failure(path, exc, report)
            continue
        if inserted:
            report.ingested += 1
        else:
            report.duplicates += 1
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as exc:  # stays pending; its replay is a harmless duplicate
            log.warn("spool_unlink_failed", f"{path.name} {log.describe_exception(exc)}")
    if report.ingested or report.duplicates or report.failed_attempts or report.stopped in ("busy", "schema"):
        log.info(
            "spool_ingest",
            f"ingested={report.ingested} duplicates={report.duplicates} failed={report.failed_attempts} "
            f"moved={report.moved_to_failed} stopped={report.stopped or '-'}",
        )
    return report
