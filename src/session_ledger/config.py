"""Paths and constants (docs/M1.md §2, §3.3, §5.3, §5.7; docs/M2.md §4.2 for /wrap; docs/M4.md §2 for the archive;
docs/M5.md §4.1 for the backup).

`resolve_paths` is pure: it reads only the mapping it is given and never
touches the filesystem.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEDUP_WINDOW_MS = 5000
RESERVE_MS = 150
CLI_BUSY_TIMEOUT_MS = 5000
LOG_MAX_BYTES = 1_000_000
HOOK_UMASK = 0o077

# Hook input (§5.1)
STDIN_BUDGET_MS = 300
MAX_STDIN_BYTES = 256 * 1024
SESSION_ID_MAX_LEN = 128
PAYLOAD_JSON_MAX_BYTES = 8192

# Git snapshot (§4.1, §4.2, §5.2)
GIT_BUDGET_START_MS = 400
GIT_BUDGET_END_MS = 600
DIRTY_FILES_CAP = 500

# Hook commands (§4.1, §4.2) and spool (§5.6)
HOOK_BUDGET_START_MS = 800
HOOK_BUDGET_END_MS = 1100
SPOOL_MAX_ATTEMPTS = 3
HOOK_INGEST_LIMIT = 5
HOOK_INGEST_MIN_REMAINING_MS = 300

# start-note (docs/M3.md §2)
HOOK_BUDGET_NOTE_MS = 600
GIT_BUDGET_NOTE_MS = 300

# Reconcile (§4.3)
INACTIVITY_THRESHOLD_MS = 6 * 60 * 60 * 1000
TRANSCRIPT_GRACE_MS = 5000
HEAD_MAX_RECORDS = 64
HEAD_MAX_BYTES = 256 * 1024
TAIL_MAX_BYTES = 256 * 1024

# list and doctor (§4.4, §4.5)
LIST_DEFAULT_LIMIT = 30
DOCTOR_FRESHNESS_MS = 7 * 24 * 60 * 60 * 1000
DOCTOR_ERROR_WINDOW_MS = 24 * 60 * 60 * 1000
DOCTOR_BUSY_TIMEOUT_MS = 2000

# /wrap (docs/M2.md §4.2): pending files between verify and save
WRAP_PENDING_MAX_AGE_MS = 24 * 60 * 60 * 1000

# archive (docs/M4.md §2): stays free on the disk after each copy
ARCHIVE_RESERVE_BYTES = 1_000_000_000
# the hourly job (docs/M4.md §4.2, §4.4)
JOB_LABEL = "com.session-ledger.archive"
DOCTOR_ARCHIVE_MS = 24 * 60 * 60 * 1000
# the daily backup (docs/M5.md §4.1, §4.3, §4.4)
BACKUP_JOB_LABEL = "com.session-ledger.backup"
BACKUP_DUE_MS = 20 * 60 * 60 * 1000
DOCTOR_BACKUP_MS = 48 * 60 * 60 * 1000
DOCTOR_BACKUP_CHECK_MS = 90 * 24 * 60 * 60 * 1000

APP_NAME = "session-ledger"
ARCHIVE_NAME = "Claude archive"
BACKUP_NAME = "Claude backup"


@dataclass(frozen=True)
class Paths:
    data_dir: Path
    db: Path
    log: Path
    spool_dir: Path
    projects_dir: Path
    claude_settings: Path
    pending_dir: Path  # /wrap's pending files; always inside the data dir
    checks_file: Path  # checks.toml (docs/M2.md §3.5); written by the user only, always inside the data dir
    skills_dir: Path  # the user's Claude Code skills; doctor only reads it (docs/M2.md §4.7)
    archive_dir: Path  # one zip and one readable file per conversation (docs/M4.md §3.1)
    job_file: Path  # the hourly job, written by the user only (docs/M4.md §4.2)
    backup_dir: Path  # the encrypted copy of the archive (docs/M5.md §3.1)
    backup_key: Path  # backup.pub, the public key; written by the user only, always inside the data dir
    backup_state: Path  # what was encrypted and when (docs/M5.md §3.5); always inside the data dir
    backup_tmp: Path  # the lock and unfinished encrypted files; always inside the data dir
    backup_job_file: Path  # the daily job, written by the user only (docs/M5.md §4.3)


def _home(env: Mapping[str, str]) -> Path:
    home = env.get("HOME")
    return Path(home) if home else Path.home()


def expand_home(value: str, env: Mapping[str, str]) -> Path:
    """`~` and `~/…` from the home folder; other paths unchanged."""
    if value == "~" or value.startswith("~/"):
        return _home(env) / value[2:]
    return Path(value)


def _pick(flag: str | os.PathLike[str] | None, env: Mapping[str, str], var: str | None) -> Path | None:
    if flag is not None:
        return expand_home(os.fspath(flag), env)
    value = env.get(var) if var else None
    if value:
        return expand_home(value, env)
    return None


def default_data_dir(env: Mapping[str, str], platform: str) -> Path:
    home = _home(env)
    if platform == "darwin":
        return home / "Library" / "Application Support" / APP_NAME
    xdg = env.get("XDG_DATA_HOME")
    base = expand_home(xdg, env) if xdg else home / ".local" / "share"
    return base / APP_NAME


def claude_config_dir(env: Mapping[str, str]) -> Path:
    value = env.get("CLAUDE_CONFIG_DIR")
    return expand_home(value, env) if value else _home(env) / ".claude"


def resolve_paths(
    env: Mapping[str, str] | None = None,
    *,
    data_dir: str | os.PathLike[str] | None = None,
    db: str | os.PathLike[str] | None = None,
    projects_dir: str | os.PathLike[str] | None = None,
    claude_settings: str | os.PathLike[str] | None = None,
    archive_dir: str | os.PathLike[str] | None = None,
    backup_dir: str | os.PathLike[str] | None = None,
    platform: str = sys.platform,
) -> Paths:
    """Resolve every path: flag, then env var, then the §2 default."""
    env = os.environ if env is None else env
    data = _pick(data_dir, env, "SESSION_LEDGER_HOME") or default_data_dir(env, platform)
    claude_dir = claude_config_dir(env)
    return Paths(
        data_dir=data,
        db=_pick(db, env, "SESSION_LEDGER_DB") or data / "ledger.db",
        log=_pick(None, env, "SESSION_LEDGER_LOG") or data / "ledger.log",
        spool_dir=_pick(None, env, "SESSION_LEDGER_SPOOL") or data / "spool",
        projects_dir=_pick(projects_dir, env, "SESSION_LEDGER_PROJECTS_DIR") or claude_dir / "projects",
        claude_settings=_pick(claude_settings, env, None) or claude_dir / "settings.json",
        pending_dir=data / "wraps-pending",
        checks_file=data / "checks.toml",
        skills_dir=claude_dir / "skills",
        archive_dir=_pick(archive_dir, env, "SESSION_LEDGER_ARCHIVE") or _home(env) / ARCHIVE_NAME,
        job_file=_home(env) / "Library" / "LaunchAgents" / f"{JOB_LABEL}.plist",
        backup_dir=_pick(backup_dir, env, "SESSION_LEDGER_BACKUP") or _home(env) / BACKUP_NAME,
        backup_key=data / "backup.pub",
        backup_state=data / "backup-state.json",
        backup_tmp=data / "backup-tmp",
        backup_job_file=_home(env) / "Library" / "LaunchAgents" / f"{BACKUP_JOB_LABEL}.plist",
    )


def ensure_private_dir(path: Path) -> None:
    """Create `path` (and parents) if missing; a directory created here is chmod 0700."""
    if path.is_dir():
        return
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def apply_hook_umask() -> int:
    """Set the hook umask (§5.5); returns the previous umask."""
    return os.umask(HOOK_UMASK)
