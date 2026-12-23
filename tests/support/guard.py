"""Test isolation guard (CLAUDE.md testing rules; docs/M1.md §7).

An audit hook that raises *before* any audited filesystem or SQLite access to
the real ledger data dir, the real `~/.claude`, the real `~/Claude archive` and
`~/Claude backup`, `~/Library/LaunchAgents` or `~/Library/CloudStorage`
(docs/M4.md §7, docs/M5.md §7), and before a connection to the user's own
Ollama or to another computer (docs/M7.md §7). Every violation is recorded in memory and, if SESSION_LEDGER_TEST_GUARD_REPORT is set, appended to that
file, so violations in subprocesses (or ones swallowed by code under test, such
as the logger) still fail the run. Real paths come from the password database,
not $HOME, because tests redirect $HOME.
"""

from __future__ import annotations

import os
import pwd
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

REPORT_ENV = "SESSION_LEDGER_TEST_GUARD_REPORT"

OLLAMA_PORT = 11434  # where the user's own Ollama listens

REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
REAL_CLAUDE_DIR = REAL_HOME / ".claude"
REAL_DATA_DIRS = (
    REAL_HOME / "Library" / "Application Support" / "session-ledger",
    REAL_HOME / ".local" / "share" / "session-ledger",
)
REAL_ARCHIVE_DIR = REAL_HOME / "Claude archive"
REAL_LAUNCH_AGENTS = REAL_HOME / "Library" / "LaunchAgents"
REAL_BACKUP_DIR = REAL_HOME / "Claude backup"
REAL_CLOUD_STORAGE = REAL_HOME / "Library" / "CloudStorage"
FORBIDDEN = (
    REAL_CLAUDE_DIR, *REAL_DATA_DIRS, REAL_ARCHIVE_DIR, REAL_LAUNCH_AGENTS, REAL_BACKUP_DIR, REAL_CLOUD_STORAGE,
)

# Audit event -> indexes of the path arguments to check.
_PATH_ARGS: dict[str, tuple[int, ...]] = {
    "open": (0,),
    "os.mkdir": (0,),
    "os.rename": (0, 1),
    "os.remove": (0,),
    "os.rmdir": (0,),
    "os.chmod": (0,),
    "os.chown": (0,),
    "os.chflags": (0,),
    "os.listdir": (0,),
    "os.scandir": (0,),
    "os.utime": (0,),
    "os.truncate": (0,),
    "os.symlink": (0, 1),
    "os.link": (0, 1),
    "shutil.rmtree": (0,),
    "shutil.copyfile": (0, 1),
    "shutil.move": (0, 1),
    "sqlite3.connect": (0,),
}

# Audit events of the network. The address is the last argument, or the host is the first.
_ADDRESS_EVENTS = ("socket.connect", "socket.sendto")
_HOST_EVENTS = ("socket.getaddrinfo", "socket.gethostbyname")
_THIS_MAC = ("127.0.0.1", "::1", "localhost", None)

_CASEFOLD = sys.platform == "darwin"  # APFS is case-insensitive by default


class GuardViolation(RuntimeError):
    """A test tried to touch a real path, the user's Ollama or another computer."""


violations: list[str] = []
_installed = False
_suspended = False


def _norm(path: str) -> str:
    full = os.path.normpath(os.path.join(os.getcwd(), path))
    return full.casefold() if _CASEFOLD else full


_FORBIDDEN_NORM = tuple(_norm(str(p)) for p in FORBIDDEN)


def is_forbidden(path: str | os.PathLike[str] | bytes) -> bool:
    try:
        text = os.fsdecode(path)
    except (TypeError, ValueError):
        return False
    norm = _norm(text)
    return any(norm == f or norm.startswith(f + os.sep) for f in _FORBIDDEN_NORM)


def _shorten(text: str) -> str:
    home = str(REAL_HOME)
    return "~" + text[len(home):] if text.startswith(home) else text


def _record(message: str) -> None:
    violations.append(message)
    report = os.environ.get(REPORT_ENV)
    if report:
        fd = os.open(report, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (message + "\n").encode("utf-8", "replace"))
        finally:
            os.close(fd)


def _check_network(event: str, args: tuple[object, ...]) -> None:
    host, port = args[0], None
    if event in _ADDRESS_EVENTS:
        if not isinstance(args[-1], tuple):
            return  # a socket file
        host, port = args[-1][:2]
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host not in _THIS_MAC or port == OLLAMA_PORT:
        message = f"{event}: {host}:{port}"
        _record(message)
        raise GuardViolation(f"test tried to connect ({message})")


def _hook(event: str, args: tuple[object, ...]) -> None:
    if _suspended:
        return
    if event in _ADDRESS_EVENTS or event in _HOST_EVENTS:
        _check_network(event, args)
        return
    indexes = _PATH_ARGS.get(event)
    if indexes is None:
        return
    for i in indexes:
        if i >= len(args):
            continue
        value = args[i]
        if value is None or isinstance(value, int):
            continue
        if isinstance(value, (str, bytes, os.PathLike)) and is_forbidden(value):
            message = f"{event}: {_shorten(os.fsdecode(value))}"
            _record(message)
            raise GuardViolation(f"test touched a real path ({message})")


def install() -> None:
    """Install the audit hook once per process. It cannot be removed."""
    global _installed
    if not _installed:
        sys.addaudithook(_hook)
        _installed = True


@contextmanager
def suspended() -> Iterator[None]:
    """Let the guard itself snapshot the real data dir (read-only listing)."""
    global _suspended
    _suspended = True
    try:
        yield
    finally:
        _suspended = False


def snapshot_real_data_dirs() -> dict[str, list[tuple[str, int]] | None]:
    """Read-only listing (relative name, mtime_ns) of each real data dir, or None if absent."""
    result: dict[str, list[tuple[str, int]] | None] = {}
    with suspended():
        for base in REAL_DATA_DIRS:
            if not base.exists():
                result[str(base)] = None
                continue
            entries: list[tuple[str, int]] = []
            for root, dirs, files in os.walk(base):
                for name in sorted(dirs + files):
                    p = Path(root) / name
                    entries.append((str(p.relative_to(base)), p.lstat().st_mtime_ns))
            result[str(base)] = sorted(entries)
    return result
