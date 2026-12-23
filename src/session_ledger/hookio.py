"""Hook stdin (docs/M1.md §5.1).

`read_stdin` reads a raw fd with `select` + `os.read` until EOF, the size cap
or the budget; it never calls a blocking `sys.stdin.read()`. `parse_payload`
validates and whitelists the payload. Nothing here writes to stdout or
stderr: diagnostics go to the log, and never include payload values.
"""

from __future__ import annotations

import json
import os
import re
import select
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from session_ledger import log
from session_ledger.config import MAX_STDIN_BYTES, PAYLOAD_JSON_MAX_BYTES, SESSION_ID_MAX_LEN, STDIN_BUDGET_MS
from session_ledger.db import canonical_json
from session_ledger.deadline import Deadline

READ_CHUNK = 64 * 1024

WHITELIST: tuple[str, ...] = (
    "session_id",
    "transcript_path",
    "cwd",
    "hook_event_name",
    "source",
    "reason",
    "permission_mode",
    "model",
)
# Dropped first-to-last when the stored payload exceeds PAYLOAD_JSON_MAX_BYTES.
CAP_DROP_ORDER: tuple[str, ...] = (
    "permission_mode",
    "model",
    "transcript_path",
    "cwd",
    "source",
    "reason",
    "hook_event_name",
)

SESSION_ID_RE = re.compile(r"[A-Za-z0-9._-]+")
_UNSAFE_NAME_CHARS = re.compile(r"[^A-Za-z0-9_.-]")
MAX_LOGGED_NAMES = 20
MAX_LOGGED_NAME_CHARS = 64


@dataclass(frozen=True)
class RawStdin:
    data: bytes
    status: str  # eof | timeout | oversize | tty | closed
    elapsed_ms: int


@dataclass(frozen=True)
class Rejected:
    code: str
    detail: str = ""


@dataclass(frozen=True)
class HookInput:
    session_id: str
    transcript_path: str | None = None
    cwd: str | None = None
    hook_event_name: str | None = None
    source: str | None = None
    reason: str | None = None
    permission_mode: str | None = None
    model: str | None = None
    stored_payload: Mapping[str, str] = field(default_factory=dict)
    unknown_fields: tuple[str, ...] = ()


def _elapsed_ms(start_ns: int) -> int:
    return (time.monotonic_ns() - start_ns) // 1_000_000


def read_stdin(fd: int, budget_ms: int, max_bytes: int = MAX_STDIN_BYTES) -> RawStdin:
    """Read `fd` until EOF, more than `max_bytes`, or `budget_ms` elapses."""
    start = time.monotonic_ns()
    try:
        if os.isatty(fd):
            return RawStdin(b"", "tty", _elapsed_ms(start))
    except OSError:
        return RawStdin(b"", "closed", _elapsed_ms(start))
    give_up = start + max(0, budget_ms) * 1_000_000
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining_s = (give_up - time.monotonic_ns()) / 1e9
        if remaining_s <= 0:
            return RawStdin(b"".join(chunks), "timeout", _elapsed_ms(start))
        try:
            ready, _, _ = select.select([fd], [], [], remaining_s)
            if not ready:
                continue
            chunk = os.read(fd, min(READ_CHUNK, max_bytes + 1 - total))
        except InterruptedError:
            continue
        except (OSError, ValueError):
            return RawStdin(b"".join(chunks), "closed", _elapsed_ms(start))
        if not chunk:
            return RawStdin(b"".join(chunks), "eof", _elapsed_ms(start))
        chunks.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            return RawStdin(b"", "oversize", _elapsed_ms(start))


def _safe_names(names: list[str]) -> str:
    cleaned = sorted(_UNSAFE_NAME_CHARS.sub("?", n)[:MAX_LOGGED_NAME_CHARS] for n in names)
    shown = cleaned[:MAX_LOGGED_NAMES]
    more = len(cleaned) - len(shown)
    return ",".join(shown) + (f",+{more} more" if more > 0 else "")


def _session_id_problem(obj: Mapping[str, Any]) -> str | None:
    if "session_id" not in obj:
        return "missing"
    value = obj["session_id"]
    if not isinstance(value, str):
        return "not_string"
    if not value:
        return "empty"
    if len(value) > SESSION_ID_MAX_LEN:
        return "too_long"
    if not SESSION_ID_RE.fullmatch(value):
        return "bad_chars"
    return None


def _payload_size(payload: Mapping[str, str]) -> int:
    """Bytes of the stored `payload_json` (ASCII, so chars == bytes)."""
    return len(canonical_json(dict(payload)))


def _cap(payload: dict[str, str]) -> list[str]:
    dropped: list[str] = []
    for name in CAP_DROP_ORDER:
        if _payload_size(payload) <= PAYLOAD_JSON_MAX_BYTES:
            break
        if name in payload:
            del payload[name]
            dropped.append(name)
    return dropped


def parse_payload(data: bytes) -> HookInput | Rejected:
    """Validate and whitelist one hook payload (§5.1). Logs codes, never values."""
    if not data.strip():
        return Rejected("stdin_empty")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return Rejected("stdin_invalid_utf8")
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError) as exc:
        return Rejected("stdin_malformed_json", type(exc).__name__)
    if not isinstance(obj, dict):
        return Rejected("stdin_not_object", type(obj).__name__)
    problem = _session_id_problem(obj)
    if problem is not None:
        return Rejected("invalid_session_id", problem)
    session_id: str = obj["session_id"]

    unknown = [k for k in obj if k not in WHITELIST]
    if unknown:
        log.debug("payload_unknown_fields", _safe_names(unknown), sid=session_id)
    kept: dict[str, str] = {}
    bad_type: list[str] = []
    for name in WHITELIST:
        if name not in obj:
            continue
        value = obj[name]
        if isinstance(value, str):
            kept[name] = value
        else:
            bad_type.append(name)
    if bad_type:
        log.warn("payload_bad_type", _safe_names(bad_type), sid=session_id)
    stored = dict(kept)
    dropped = _cap(stored)
    if dropped:
        log.warn("payload_capped", _safe_names(dropped), sid=session_id)
    return HookInput(
        session_id=session_id,
        transcript_path=kept.get("transcript_path"),
        cwd=kept.get("cwd"),
        hook_event_name=kept.get("hook_event_name"),
        source=kept.get("source"),
        reason=kept.get("reason"),
        permission_mode=kept.get("permission_mode"),
        model=kept.get("model"),
        stored_payload=stored,
        unknown_fields=tuple(sorted(unknown)),
    )


def read_hook_input(fd: int, deadline: Deadline) -> tuple[HookInput | None, RawStdin]:
    """Read and parse the hook payload within `deadline`; None means no event."""
    raw = read_stdin(fd, deadline.budget_ms(STDIN_BUDGET_MS))
    if raw.status in ("tty", "closed", "oversize"):
        log.warn(f"stdin_{raw.status}", f"read={len(raw.data)}B elapsed={raw.elapsed_ms}ms")
        if raw.status == "oversize" or not raw.data:
            return None, raw
    elif raw.status == "timeout":
        log.warn("stdin_timeout", f"read={len(raw.data)}B elapsed={raw.elapsed_ms}ms")
    result = parse_payload(raw.data)
    if isinstance(result, Rejected):
        log.warn(result.code, result.detail)
        return None, raw
    return result, raw
