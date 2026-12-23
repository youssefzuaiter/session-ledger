"""Diagnostic log (docs/M1.md §5.7, D18).

Every entry is one complete line written with a single unbuffered `os.write`
on an `O_APPEND` fd that is opened and closed for that entry alone, so no
handle outlives a call and rotation is respected. Logging never raises.

This module holds the only global mutable state in the package.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from session_ledger.config import LOG_MAX_BYTES

LEVELS = ("DEBUG", "INFO", "WARN", "ERROR")
MAX_MESSAGE_CHARS = 300


@dataclass
class _State:
    path: Path | None = None
    cmd: str = "-"
    sid: str | None = None


_state = _State()


def configure(path: Path | None, cmd: str) -> None:
    _state.path = path
    _state.cmd = cmd or "-"
    _state.sid = None


def set_session(sid: str | None) -> None:
    """Default session id for later lines that don't pass one."""
    _state.sid = sid


# Secrets that must never reach the log, even inside an exception's first line.
_SECRET_KEY = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(token|secret|password|passwd|pwd|api[_-]?key|access[_-]?key|client[_-]?secret|authorization|cookie)"
    r"([\"']?\s*[=:]\s*)((?:bearer|basic)\s+\S+|\"[^\"]*\"|'[^']*'|\S+)"
)
_BEARER = re.compile(r"(?i)(?<![A-Za-z0-9])(bearer)\s+\S+")
_TOKEN_SHAPES = re.compile(
    r"(?<![A-Za-z0-9])("
    r"sk-[A-Za-z0-9_-]{8,}"
    r"|gh[pousr]_[A-Za-z0-9]{16,}"
    r"|xox[abprs]-[A-Za-z0-9-]{8,}"
    r"|AKIA[0-9A-Z]{16}"
    r")"
)
REDACTED = "<redacted>"


def redact(text: str) -> str:
    """Replace `key=value` secrets and well-known token shapes with `<redacted>`."""
    text = _SECRET_KEY.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
    text = _BEARER.sub(lambda m: f"{m.group(1)} {REDACTED}", text)
    return _TOKEN_SHAPES.sub(REDACTED, text)


def shorten_home(text: str) -> str:
    """Replace the home directory with `~` where it starts a path."""
    home = os.environ.get("HOME") or str(Path.home())
    home = home.rstrip("/")
    if not home:
        return text
    return re.sub(re.escape(home) + r"(?=/|$|[\s'\":,;)\]}])", "~", text)


def describe_exception(exc: BaseException) -> str:
    """Exception type plus the first line of its message, home-shortened."""
    lines = str(exc).splitlines()
    first = lines[0] if lines else ""
    return shorten_home(f"{type(exc).__name__}: {first}" if first else type(exc).__name__)


def format_line(level: str, code: str, message: str, sid: str | None, cmd: str, now_ns: int) -> bytes:
    ms_total = now_ns // 1_000_000
    secs, ms = divmod(ms_total, 1000)
    ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(secs)) + f".{ms:03d}Z"
    clean = redact(shorten_home(" ".join(message.splitlines())))[:MAX_MESSAGE_CHARS]
    sid8 = sid[:8] if sid else "-"
    parts = [ts, level, cmd or "-", sid8, code or "-"]
    if clean:
        parts.append(clean)
    return (" ".join(parts) + "\n").encode("utf-8", "replace")


def _rotate_if_needed(path: Path) -> None:
    try:
        size = os.stat(path).st_size
    except FileNotFoundError:
        return
    if size >= LOG_MAX_BYTES:
        os.replace(path, f"{path}.1")


def log(level: str, code: str, message: str = "", *, sid: str | None = None) -> None:
    """Append one line to the configured log. Never raises an Exception."""
    try:
        path = _state.path
        if path is None:
            return
        line = format_line(level, code, message, sid if sid is not None else _state.sid, _state.cmd, time.time_ns())
        _rotate_if_needed(path)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except Exception:
        pass


def debug(code: str, message: str = "", *, sid: str | None = None) -> None:
    log("DEBUG", code, message, sid=sid)


def info(code: str, message: str = "", *, sid: str | None = None) -> None:
    log("INFO", code, message, sid=sid)


def warn(code: str, message: str = "", *, sid: str | None = None) -> None:
    log("WARN", code, message, sid=sid)


def error(code: str, message: str = "", *, sid: str | None = None) -> None:
    log("ERROR", code, message, sid=sid)
