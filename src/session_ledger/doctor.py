"""`session-ledger doctor` (docs/M1.md §4.5; the /wrap checks, docs/M2.md §4.7; the archive, docs/M4.md §4.4;
the backup, docs/M5.md §4.4).

Read-only by default: it never creates the data dir or the DB, and opens the
DB with `mode=ro`. Only `--fix-spool` writes, by ingesting pending spool files
(§5.6) before the checks run. Every check is a function of explicit inputs so
it can be tested on its own; a check that raises is reported as a FAIL.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from session_ledger import agefile, archive, archivejob, backup, db, log, spool, wrap
from session_ledger import checks as checks_toml
from session_ledger.cli import START_NOTE, hook_command
from session_ledger.config import (
    CLI_BUSY_TIMEOUT_MS,
    DOCTOR_ARCHIVE_MS,
    DOCTOR_BACKUP_CHECK_MS,
    DOCTOR_BACKUP_MS,
    DOCTOR_BUSY_TIMEOUT_MS,
    DOCTOR_ERROR_WINDOW_MS,
    DOCTOR_FRESHNESS_MS,
    WRAP_PENDING_MAX_AGE_MS,
    Paths,
    resolve_paths,
)
from session_ledger.deadline import now_ms
from session_ledger.listing import relative
from session_ledger.schema import SCHEMA_VERSION

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"
EXIT_OK, EXIT_FAILURE = 0, 1
MIN_PYTHON = (3, 11)
EXECUTABLE_NAME = "session-ledger"
EXPECTED_HOOKS = {"SessionStart": "capture-start", "SessionEnd": "capture-end"}
START_NOTE_EVENT = "SessionStart"  # `start-note` is optional, so it is not an expected hook
DIR_MODE, FILE_MODE = 0o700, 0o600
SKILL_NAME = "wrap"
SKILL_READ_MAX = 1024 * 1024
JOB_READ_MAX = 64 * 1024
DRIVE_APP = "Google Drive"  # the exact name: its helpers have longer ones and keep running after it has quit
PGREP, PGREP_TIMEOUT_S = "/usr/bin/pgrep", 2.0
DAY_MS = 24 * 60 * 60 * 1000
_LOG_LINE = re.compile(r"^(\S+) (DEBUG|INFO|WARN|ERROR) \S+ \S+ (\S+)")
_NAME_WIDTH = 19


@dataclass(frozen=True)
class Check:
    status: str  # PASS | WARN | FAIL
    name: str
    message: str


@dataclass(frozen=True)
class Registration:
    """One `type: command` hook whose command runs `session-ledger`."""

    file: Path
    event: str  # the settings key, e.g. SessionStart
    executable: str  # the `session-ledger` token as written
    subcommand: str | None  # capture-start | capture-end | start-note | None
    has_timeout: bool


@dataclass
class SettingsScan:
    files: list[Path] = field(default_factory=list)  # every file looked at
    found: list[Path] = field(default_factory=list)  # those that exist and parsed
    problems: list[str] = field(default_factory=list)
    registrations: list[Registration] = field(default_factory=list)

    def for_event(self, event: str) -> list[Registration]:
        sub = EXPECTED_HOOKS[event]
        return [r for r in self.registrations if r.event == event and r.subcommand == sub]

    def start_notes(self) -> list[Registration]:
        """Every `start-note` registration, under whichever event."""
        return [r for r in self.registrations if r.subcommand == START_NOTE]


@dataclass(frozen=True)
class DbInfo:
    check: Check
    readable: bool
    latest_start_ms: int | None


def _short(path: Path | str) -> str:
    return log.shorten_home(str(path))


# ------------------------------------------------------------ settings


def settings_files(claude_settings: Path, cwd: Path | None) -> list[Path]:
    """The user settings file plus the project's two files in `cwd`, deduped by real path."""
    candidates = [Path(claude_settings)]
    if cwd is not None:
        candidates += [cwd / ".claude" / "settings.json", cwd / ".claude" / "settings.local.json"]
    seen: set[str] = set()
    out = []
    for path in candidates:
        real = os.path.realpath(path)
        if real not in seen:
            seen.add(real)
            out.append(path)
    return out


def parse_command(command: str) -> tuple[str, str | None] | None:
    """(the `session-ledger` token, its hook subcommand) if `command` runs session-ledger."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    for i, token in enumerate(tokens):
        if os.path.basename(token) == EXECUTABLE_NAME:
            return token, hook_command(tokens[i + 1 :])
    return None


def _registrations(path: Path, data: Mapping[str, Any]) -> list[Registration]:
    hooks = data.get("hooks")
    if not isinstance(hooks, Mapping):
        return []
    out = []
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            continue
        for group in groups:
            entries = group.get("hooks") if isinstance(group, Mapping) else None
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, Mapping) or entry.get("type") != "command":
                    continue
                command = entry.get("command")
                parsed = parse_command(command) if isinstance(command, str) else None
                if parsed is not None:
                    out.append(Registration(path, str(event), parsed[0], parsed[1], "timeout" in entry))
    return out


def scan_settings(files: Sequence[Path]) -> SettingsScan:
    scan = SettingsScan(files=list(files))
    for path in files:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            scan.problems.append(f"cannot read {_short(path)} ({type(exc).__name__})")
            continue
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            scan.problems.append(f"cannot parse {_short(path)} ({type(exc).__name__})")
            continue
        if not isinstance(data, Mapping):
            scan.problems.append(f"cannot parse {_short(path)} (not a JSON object)")
            continue
        scan.found.append(path)
        scan.registrations.extend(_registrations(path, data))
    return scan


def _is_executable_file(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _path_problem(r: Registration) -> str:
    """Why the registered command can't be relied on to run, or "" if it can."""
    if not os.path.isabs(r.executable):
        return f"command path is not absolute: {r.executable} (in {_short(r.file)})"
    if not _is_executable_file(r.executable):
        return f"{_short(r.executable)} is not an executable file (in {_short(r.file)})"
    return ""


# ------------------------------------------------------------ checks


def check_python(version_info: Sequence[int]) -> Check:
    shown = ".".join(str(v) for v in version_info[:3])
    if tuple(version_info[:2]) < MIN_PYTHON:
        return Check(FAIL, "python", f"Python {shown}; {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer is required")
    return Check(PASS, "python", f"Python {shown}")


def check_executable(argv0: str, scan: SettingsScan) -> Check:
    hooks = [*(r for event in EXPECTED_HOOKS for r in scan.for_event(event)), *scan.start_notes()]
    registered = sorted({r.executable for r in hooks if os.path.isabs(r.executable)})
    running = os.path.realpath(argv0)
    if not registered:
        return Check(WARN, "executable", f"running {_short(argv0)}; no registered hook path to compare with")
    others = [p for p in registered if os.path.realpath(p) != running]
    if others:
        return Check(
            WARN, "executable",
            f"running {_short(argv0)}, but the hooks run {', '.join(_short(p) for p in others)}",
        )
    return Check(PASS, "executable", f"running the registered {_short(registered[0])}")


def check_permissions(paths: Paths) -> Check:
    if not paths.data_dir.is_dir():
        return Check(WARN, "permissions", f"data dir does not exist yet: {_short(paths.data_dir)}")
    problems = []
    dir_mode = stat.S_IMODE(os.stat(paths.data_dir).st_mode)
    if dir_mode != DIR_MODE:
        problems.append(f"{_short(paths.data_dir)} is {dir_mode:04o}, expected {DIR_MODE:04o}")
    files = [paths.db, Path(f"{paths.db}-wal"), Path(f"{paths.db}-shm"), paths.log, Path(f"{paths.log}.1")]
    checked = 0
    for path in files:
        try:
            mode = stat.S_IMODE(os.stat(path).st_mode)
        except FileNotFoundError:
            continue
        checked += 1
        if mode != FILE_MODE:
            problems.append(f"{_short(path)} is {mode:04o}, expected {FILE_MODE:04o}")
    if problems:
        return Check(FAIL, "permissions", "; ".join(problems))
    return Check(PASS, "permissions", f"data dir {DIR_MODE:04o}, {checked} file(s) {FILE_MODE:04o}")


def inspect_database(path: Path, *, busy_timeout_ms: int = DOCTOR_BUSY_TIMEOUT_MS) -> DbInfo:
    """Open the DB read-only: schema version, journal mode, latest session_start."""
    if not Path(path).exists():
        return DbInfo(Check(WARN, "database", f"no database yet: {_short(path)}"), False, None)
    try:
        conn = db.open_readonly(path, busy_timeout_ms=busy_timeout_ms)
    except db.DatabaseBusyError:
        return DbInfo(Check(WARN, "database", "database is busy; run doctor again"), False, None)
    except db.LedgerDBError as exc:
        return DbInfo(Check(FAIL, "database", f"cannot open {_short(path)}: {exc}"), False, None)
    try:
        version = db.user_version(conn)
        if version > SCHEMA_VERSION:
            return DbInfo(
                Check(FAIL, "database", f"schema too new: user_version {version} > supported {SCHEMA_VERSION} (refused)"),
                False, None,
            )
        mode = db.journal_mode(conn)
        if version < 1:
            return DbInfo(Check(WARN, "database", f"schema not initialized (user_version {version})"), False, None)
        latest = db.latest_event_ms(conn, "session_start")
    except db.DatabaseBusyError:
        return DbInfo(Check(WARN, "database", "database is busy; run doctor again"), False, None)
    except db.LedgerDBError as exc:
        return DbInfo(Check(FAIL, "database", f"cannot read {_short(path)}: {exc}"), False, None)
    finally:
        conn.close()
    if mode != "wal":
        return DbInfo(Check(FAIL, "database", f"journal_mode is {mode}, expected wal"), True, latest)
    # docs/M2.md §4.7: an older schema is migrated by the next command that writes; doctor never writes.
    pending = f" (migrates to {SCHEMA_VERSION} on the next write)" if version < SCHEMA_VERSION else ""
    return DbInfo(Check(PASS, "database", f"schema {version}{pending}, wal, {_short(path)}"), True, latest)


def check_hooks(scan: SettingsScan) -> list[Check]:
    checks = []
    for event, sub in EXPECTED_HOOKS.items():
        name = f"hooks {event}"
        regs = scan.for_event(event)
        if not regs:
            elsewhere = sorted({r.event for r in scan.registrations if r.subcommand == sub})
            note = f" ({sub} is registered under {', '.join(elsewhere)})" if elsewhere else ""
            checks.append(Check(FAIL, name, f"`{EXECUTABLE_NAME} {sub}` is not registered{note}"))
            continue
        relative = [r for r in regs if not os.path.isabs(r.executable)]
        missing = [r for r in regs if os.path.isabs(r.executable) and not _is_executable_file(r.executable)]
        if relative or missing:
            checks.append(Check(FAIL, name, _path_problem((relative or missing)[0])))
        else:
            r = regs[0]
            checks.append(Check(PASS, name, f"{_short(r.executable)} {sub} (in {_short(r.file)})"))
        if event == "SessionEnd":
            for r in regs:
                if r.has_timeout:
                    checks.append(
                        Check(WARN, name, f"a timeout is set (in {_short(r.file)}); remove it, it slows every quit")
                    )
        if len(regs) > 1:
            where = ", ".join(_short(r.file) for r in regs)
            checks.append(Check(WARN, name, f"registered {len(regs)} times: {where}"))
    for problem in scan.problems:
        checks.append(Check(WARN, "settings", problem))
    return checks


def check_start_note(scan: SettingsScan) -> list[Check]:
    """docs/M3.md §4.6: optional, but if it is registered it must be able to run."""
    name = "start note"
    regs = scan.start_notes()
    if not regs:
        return [Check(PASS, name, "not registered (optional: new sessions get no note)")]
    checks: list[Check] = []
    for r in regs:
        where = f"(in {_short(r.file)})"
        if r.event != START_NOTE_EVENT:
            problem = f"{START_NOTE} is registered under {r.event}; it belongs under {START_NOTE_EVENT} {where}"
        else:
            problem = _path_problem(r)
        if problem:
            checks.append(Check(FAIL, name, problem))
    if not checks:
        checks.append(Check(PASS, name, f"{_short(regs[0].executable)} {START_NOTE} (in {_short(regs[0].file)})"))
    if len(regs) > 1:
        where = ", ".join(_short(r.file) for r in regs)
        checks.append(Check(WARN, name, f"registered {len(regs)} times: {where}"))
    return checks


def check_freshness(hooks_registered: bool, info: DbInfo, now: int) -> Check:
    if not hooks_registered:
        return Check(PASS, "freshness", "not applicable: the hooks are not registered")
    if not info.readable:
        return Check(WARN, "freshness", "no session_start can be read (see the database check)")
    if info.latest_start_ms is None:
        return Check(WARN, "freshness", "no session_start recorded yet")
    age_h = max(0, now - info.latest_start_ms) // 3_600_000
    if now - info.latest_start_ms > DOCTOR_FRESHNESS_MS:
        return Check(WARN, "freshness", f"no session_start in the last 7 days (latest {age_h // 24}d ago)")
    return Check(PASS, "freshness", f"latest session_start {age_h}h ago")


def _ts_ms(text: str) -> int | None:
    try:
        return int(datetime.fromisoformat(text).timestamp() * 1000)
    except ValueError:
        return None


def check_errors(log_path: Path, now: int) -> Check:
    codes: list[str] = []
    since = now - DOCTOR_ERROR_WINDOW_MS
    read_any = False
    for path in (Path(f"{log_path}.1"), Path(log_path)):
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            return Check(WARN, "errors", f"cannot read {_short(path)} ({type(exc).__name__})")
        read_any = True
        for line in data.decode("utf-8", "replace").splitlines():
            match = _LOG_LINE.match(line)
            if match and match.group(2) == "ERROR":
                ts = _ts_ms(match.group(1))
                if ts is not None and ts >= since:
                    codes.append(match.group(3))
    if codes:
        return Check(
            WARN, "errors", f"{len(codes)} ERROR line(s) in the last 24 h; latest codes: {', '.join(codes[-3:])}"
        )
    return Check(PASS, "errors", "no ERROR lines in the last 24 h" if read_any else "no log yet")


def check_spool(spool_dir: Path) -> Check:
    pending = spool.pending(spool_dir)
    try:
        failed = [n for n in os.listdir(Path(spool_dir) / spool.FAILED_DIR) if n.endswith(".json")]
    except (FileNotFoundError, NotADirectoryError):
        failed = []
    if not pending and not failed:
        return Check(PASS, "spool", "empty")
    parts = []
    if pending:
        parts.append(f"{len(pending)} pending spool file(s); run `{EXECUTABLE_NAME} doctor --fix-spool`")
    if failed:
        parts.append(f"{len(failed)} file(s) in {_short(Path(spool_dir) / spool.FAILED_DIR)} need a look")
    return Check(WARN, "spool", "; ".join(parts))


def fix_spool(paths: Paths) -> Check:
    if not spool.pending(paths.spool_dir):
        return Check(PASS, "fix-spool", "nothing to ingest")
    try:
        conn = db.connect(paths.db, busy_timeout_ms=CLI_BUSY_TIMEOUT_MS)
    except db.LedgerDBError as exc:
        return Check(WARN, "fix-spool", f"cannot open the database: {exc}")
    try:
        report = spool.ingest_pending(conn, paths.spool_dir)
    finally:
        conn.close()
    status = WARN if report.failed_attempts or report.stopped else PASS
    return Check(
        status, "fix-spool",
        f"ingested {report.ingested}, duplicates {report.duplicates}, failed {report.failed_attempts}"
        + (f", stopped ({report.stopped})" if report.stopped else ""),
    )


def check_env(env: Mapping[str, str]) -> Check:
    if env.get("SESSION_LEDGER_DISABLE") == "1":
        return Check(WARN, "env", "SESSION_LEDGER_DISABLE=1 is set: hooks run from this environment record nothing")
    return Check(PASS, "env", "SESSION_LEDGER_DISABLE is not set")


def check_git(env: Mapping[str, str]) -> Check:
    found = shutil.which("git", path=env.get("PATH", os.defpath))
    if found is None:
        return Check(FAIL, "git", "git not found on PATH")
    return Check(PASS, "git", f"found {_short(found)}")


# ------------------------------------------------------------ /wrap (docs/M2.md §4.7, D-E1–D-E3)


def skill_places(skills_dir: Path, cwd: Path | None) -> list[Path]:
    """The user's copy of the skill, then the current folder's, deduped by real path (D-E1)."""
    candidates = [Path(skills_dir) / SKILL_NAME / "SKILL.md"]
    if cwd is not None:
        candidates.append(cwd / ".claude" / "skills" / SKILL_NAME / "SKILL.md")
    seen: set[str] = set()
    out = []
    for path in candidates:
        real = os.path.realpath(path)
        if real not in seen:
            seen.add(real)
            out.append(path)
    return out


def _read_small(path: Path, limit: int) -> bytes | None:
    """Up to `limit` + 1 bytes of a regular file; None if there is nothing there.

    Raises `ValueError` for something that isn't a regular file. Opened with O_NONBLOCK and
    checked with fstat, so a FIFO can't block doctor.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except IsADirectoryError:
        raise ValueError("not a regular file") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
        chunks: list[bytes] = []
        size = 0
        while size <= limit and (chunk := os.read(fd, min(1 << 16, limit + 1 - size))):
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def check_skill(expected: bytes | None, places: Sequence[Path]) -> Check:
    if expected is None:
        return Check(FAIL, "skill", "the packaged SKILL.md can't be read; reinstall session-ledger")
    found: list[Path] = []
    problems: list[str] = []
    for path in places:
        try:
            data = _read_small(path, max(SKILL_READ_MAX, len(expected)))
        except ValueError as exc:
            problems.append(f"cannot read {_short(path)} ({exc})")
            continue
        except OSError as exc:
            problems.append(f"cannot read {_short(path)} ({type(exc).__name__})")
            continue
        if data is None:
            continue
        found.append(path)
        if data != expected:
            problems.append(f"{_short(path)} differs from this version's skill; update it with: "
                            f"{EXECUTABLE_NAME} skill-text > {_short(path)}")
    if problems:
        return Check(WARN, "skill", "; ".join(problems))
    if not found:
        target = places[0]
        return Check(WARN, "skill", f"not installed; install it with: mkdir -p {_short(target.parent)} && "
                                    f"{EXECUTABLE_NAME} skill-text > {_short(target)}")
    return Check(PASS, "skill", "installed and current: " + ", ".join(_short(p) for p in found))


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def check_checks_file(path: Path, owner_uid: int | None = None) -> Check:
    cf = checks_toml.load_checks(path, None, owner_uid=owner_uid, time_guard=False)
    if cf.status == "absent":
        return Check(PASS, "checks file", "none (optional: without it /wrap runs no check commands)")
    if cf.status == "valid":
        n_checks = sum(len(r.checks) for r in cf.repos)
        return Check(PASS, "checks file", f"valid: {_count(len(cf.repos), 'repository', 'repositories')}, "
                                          f"{_count(n_checks, 'check', 'checks')} ({_short(path)})")
    problem = cf.problem or "invalid"
    if problem in checks_toml.UNSAFE_PROBLEMS:
        return Check(WARN, "checks file", f"{problem}: /wrap runs none of its checks until only you own and can "
                                          f"write it (chmod 600 {_short(path)})")
    return Check(FAIL, "checks file", f"invalid: {problem}; /wrap runs none of its checks ({_short(path)})")


def check_pending(pending_dir: Path, now: int) -> Check:
    try:
        ages = wrap.stale_pending(pending_dir, now, WRAP_PENDING_MAX_AGE_MS)
    except wrap.PendingError as exc:
        cause = exc.__cause__
        why = type(cause).__name__ if cause is not None else str(exc)
        return Check(WARN, "pending wraps", f"cannot list {_short(pending_dir)} ({why})")
    if ages.stale:
        return Check(WARN, "pending wraps", f"{ages.stale} of {ages.total} pending file(s) older than 24 hours in "
                                            f"{_short(pending_dir)}: a /wrap verified but never saved; "
                                            "the next wrap verify removes them")
    if ages.total:
        return Check(PASS, "pending wraps", f"{ages.total} pending, none older than 24 hours")
    return Check(PASS, "pending wraps", "none")


# ------------------------------------------------------------ the archive (docs/M4.md §4.4)


def _whole_number(doc: Mapping[str, Any], key: str) -> int | None:
    """The state file may have been edited, so nothing in it is taken for granted."""
    value = doc.get(key)
    return value if type(value) is int else None


def _job_problem(file: Path, env: Mapping[str, str], argv0: str, job: archivejob.Job) -> tuple[bool, str | None]:
    """(whether a job's file is there, what is wrong with it)."""
    try:
        data = _read_small(file, JOB_READ_MAX)
    except (OSError, ValueError) as exc:
        return True, f"cannot read {_short(file)} ({type(exc).__name__})"
    if data is None:
        return False, None
    problem = archivejob.difference(data, argv0, env, job)
    return True, f"{_short(problem)}; install it again (docs/INSTALL.md)" if problem else None


def check_archive(paths: Paths, env: Mapping[str, str], argv0: str, now: int) -> Check:
    name = "archive"
    has_job, job_problem = _job_problem(paths.job_file, env, argv0, archivejob.ARCHIVE)
    if not has_job and not os.path.lexists(paths.archive_dir / archive.STATE_NAME):
        return Check(PASS, name, "not set up (optional)")
    try:
        folder = archive.check_folder(paths, Path(env.get("HOME") or Path.home()))
        state = archive.read_state(folder) or archive.State()
    except archive.ArchiveError as exc:
        return Check(FAIL, name, _short(str(exc)))
    except archive.DamagedState:
        return Check(FAIL, name, "the archive's state file can't be read; the next run makes it again from the exact copies")
    except OSError as exc:
        return Check(FAIL, name, f"cannot read {_short(paths.archive_dir)} ({type(exc).__name__})")

    last = state.last_run or {}
    ran_ms = state.last_job_ms if has_job else _whole_number(last, "finished_ms")
    problems = [job_problem] if job_problem else []
    if has_job:
        ran = f"the hourly job last ran {relative(now, ran_ms)}" if ran_ms is not None else (
            f"the hourly job is installed but hasn't run yet; load it with: launchctl bootstrap gui/$(id -u) {_short(paths.job_file)}")
    else:
        ran = f"last run {relative(now, ran_ms)}" if ran_ms is not None else "no run has finished yet"
        ran += ", and no hourly job is installed" if _is_old(now, ran_ms) else ", no hourly job is installed"
    if _is_old(now, ran_ms):
        problems.append(ran)
    if failed := _whole_number(last, "failed"):
        problems.append(f"{_count(failed, 'conversation', 'conversations')} failed in the last run; "
                        f"`{EXECUTABLE_NAME} archive` says why")
    unreadable = sum(1 for e in state.conversations.values() if e.readable is not None and not e.readable.ok)
    if unreadable:
        problems.append(f"{_count(unreadable, 'readable file', 'readable files')} couldn't be made; "
                        f"{'its exact copy isn' if unreadable == 1 else 'their exact copies aren'}'t affected")
    if last.get("stopped"):
        problems.append("the last run stopped: less than 1 GB would stay free on the disk")
    if problems:
        return Check(WARN, name, "; ".join(problems))
    total = _count(len(state.conversations), "conversation", "conversations")
    return Check(PASS, name, f"{total}, {ran} ({_short(folder)})")


def _is_old(now: int, ran_ms: int | None) -> bool:
    return ran_ms is None or now - ran_ms > DOCTOR_ARCHIVE_MS


# ------------------------------------------------------------ the backup (docs/M5.md §4.4)


def drive_runs() -> bool | None:
    """Whether this user has a process with exactly the app's name. None if macOS doesn't say."""
    try:
        done = subprocess.run([PGREP, "-x", "-u", str(os.getuid()), DRIVE_APP], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=PGREP_TIMEOUT_S, shell=False, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return {0: True, 1: False}.get(done.returncode)


def _key_problem(file: str, key: str | agefile.AgeError, used: str | None) -> str | None:
    """What is wrong with `backup.pub`: `key` is what it holds, `used` is the public key used so far."""
    if isinstance(key, agefile.AgeError):
        if used is None:
            return _short(str(key))
        what = "is missing" if key.code == "no_key" else "isn't a public key"
        return f"{file} {what}; it should hold the key used so far, {used}"
    if used not in (None, key):
        return (f"{file} isn't the key used so far; if you did change the key, keep the old secret key too and run: "
                f"{EXECUTABLE_NAME} backup --all")
    return None


def _test_problem(now: int, last: Mapping[str, Any]) -> str | None:
    """What is wrong with the last test with the secret key. Files with an earlier key don't count against it."""
    how = f"in the Terminal app, run: {EXECUTABLE_NAME} restore --check"
    tested_ms = _whole_number(last, "finished_ms")
    if tested_ms is None:
        return f"not tested with your key yet; {how}"
    test = f"the last test with your key, {relative(now, tested_ms)},"
    kinds = last.get("problems")
    bad = sum(number for kind, number in kinds.items() if kind != "other_key" and type(number) is int) if (
        isinstance(kinds, dict)) else 0
    if bad or last.get("list") is not True:
        what = _count(bad, "file", "files") if bad else "the list of names"
        return f"{test} found a problem with {what}; to see which, {how}"
    if last.get("stopped"):
        return f"{test} didn't get through everything; {how}"
    if now - tested_ms > DOCTOR_BACKUP_CHECK_MS:
        return f"last tested with your key {relative(now, tested_ms)}; {how}"
    return None


def _run_problems(now: int, last: Mapping[str, Any], ok_ms: int | None, hint: str) -> list[str]:
    problems = []
    if ok_ms is None:
        problems.append("no successful run yet")
    elif now - ok_ms > DOCTOR_BACKUP_MS:
        problems.append(f"no successful run for {(now - ok_ms) // DAY_MS} days{hint}")
    if failed := _whole_number(last, "failed"):
        problems.append(f"{_count(failed, 'file', 'files')} failed in the last run; `{EXECUTABLE_NAME} backup` says why")
    if last.get("stopped"):
        problems.append("the last run stopped: less than 1 GB would stay free on the disk")
    return problems


def check_backup(paths: Paths, env: Mapping[str, str], argv0: str, now: int,
                 app_runs: Callable[[], bool | None] = drive_runs) -> Check:
    name = "backup"
    has_job, job_problem = _job_problem(paths.backup_job_file, env, argv0, archivejob.BACKUP)
    if not has_job and not os.path.lexists(paths.backup_key) and backup.mark_version(paths.backup_dir) is None:
        return Check(PASS, name, "not set up (optional)")
    key: str | agefile.AgeError
    try:
        key = agefile.read_public_key(paths.backup_key)
    except agefile.AgeError as exc:
        if exc.code == "secret_key":
            return Check(FAIL, name, _short(str(exc)))
        key = exc
    try:
        folder = backup.check_folder(paths, Path(env.get("HOME") or Path.home()))
        state, inode = backup.read_state(paths) or backup.State(), backup.folder_inode(folder)
    except backup.BackupError as exc:
        return Check(FAIL, name, _short(str(exc)))
    except archive.DamagedState:
        return Check(FAIL, name, "the backup's state file can't be read; the next run encrypts everything again "
                                 "and keeps what is there")
    except OSError as exc:
        return Check(FAIL, name, f"cannot read {_short(paths.backup_dir)} ({type(exc).__name__})")

    blocked = [p for p in (
        _key_problem(_short(paths.backup_key), key, state.key),
        "the program age isn't installed; install it with: brew install age" if agefile.find() is None else None) if p]
    problems = [*blocked, *([job_problem] if job_problem else [])]
    never = has_job and state.last_job_ms is None  # it writes nothing until it makes a backup
    if inode is None or inode != state.folder or not state.last_run:
        problems.append(f"nothing has been backed up to {_short(folder)} yet; run: {EXECUTABLE_NAME} backup")
    else:
        hint = "" if has_job else ", and no daily job is installed"
        if never and not blocked:
            hint = ("; the daily job has never made a backup, load it with: launchctl bootstrap gui/$(id -u) "
                    f"{_short(paths.backup_job_file)}")
        problems += _run_problems(now, state.last_run, state.last_ok_ms, hint)
        if problem := _test_problem(now, state.last_check or {}):
            problems.append(problem)
    if app_runs() is False:
        problems.append(f"the {DRIVE_APP} app isn't running, so new files wait on this Mac")
    if problems:
        return Check(WARN, name, "; ".join(problems))
    job = ", the daily job hasn't made a backup yet" if never else "" if has_job else ", no daily job is installed"
    tested_ms = _whole_number(state.last_check or {}, "finished_ms")
    return Check(PASS, name, f"{_count(len(state.files), 'file', 'files')}, last run {relative(now, state.last_ok_ms or now)}, "
                             f"tested with your key {relative(now, tested_ms or now)}{job} ({_short(folder)})")


def _packaged_skill() -> bytes | None:
    try:
        return wrap.skill_bytes()
    except (OSError, ValueError):
        return None


# ------------------------------------------------------------ run


def _guarded(name: str, fn: Callable[[], Check | list[Check]]) -> list[Check]:
    try:
        result = fn()
    except Exception as exc:
        return [Check(FAIL, name, f"check crashed ({log.describe_exception(exc)})")]
    return result if isinstance(result, list) else [result]


def run_checks(
    paths: Paths,
    *,
    cwd: Path | None,
    env: Mapping[str, str],
    argv0: str,
    version_info: Sequence[int],
    now: int,
    fix: bool = False,
) -> list[Check]:
    checks: list[Check] = []
    if fix:
        checks += _guarded("fix-spool", lambda: fix_spool(paths))
    scan = scan_settings(settings_files(paths.claude_settings, cwd))
    info_box: list[DbInfo] = []

    def database() -> Check:
        info_box.append(inspect_database(paths.db))
        return info_box[0].check

    checks += _guarded("python", lambda: check_python(version_info))
    checks += _guarded("executable", lambda: check_executable(argv0, scan))
    checks += _guarded("permissions", lambda: check_permissions(paths))
    checks += _guarded("database", database)
    checks += _guarded("hooks", lambda: check_hooks(scan))
    checks += _guarded("start note", lambda: check_start_note(scan))
    info = info_box[0] if info_box else DbInfo(Check(FAIL, "database", "-"), False, None)
    checks += _guarded("freshness", lambda: check_freshness(bool(scan.for_event("SessionStart")), info, now))
    checks += _guarded("errors", lambda: check_errors(paths.log, now))
    checks += _guarded("spool", lambda: check_spool(paths.spool_dir))
    checks += _guarded("env", lambda: check_env(env))
    checks += _guarded("git", lambda: check_git(env))
    checks += _guarded("skill", lambda: check_skill(_packaged_skill(), skill_places(paths.skills_dir, cwd)))
    checks += _guarded("checks file", lambda: check_checks_file(paths.checks_file))
    checks += _guarded("pending wraps", lambda: check_pending(paths.pending_dir, now))
    checks += _guarded("archive", lambda: check_archive(paths, env, argv0, now))
    checks += _guarded("backup", lambda: check_backup(paths, env, argv0, now))
    return checks


def format_checks(checks: Sequence[Check], *, details: Sequence[str] = ()) -> str:
    lines = [f"{c.status}  {c.name.ljust(_NAME_WIDTH)}{c.message}" for c in checks]
    counts = {s: sum(1 for c in checks if c.status == s) for s in (PASS, WARN, FAIL)}
    lines.extend(details)
    lines.append(f"doctor: {counts[PASS]} pass, {counts[WARN]} warn, {counts[FAIL]} fail")
    return "\n".join(lines) + "\n"


def _missing(path: Path) -> str:
    return "" if os.path.lexists(path) else " (missing)"


def _details(paths: Paths, cwd: Path | None) -> list[str]:
    files = settings_files(paths.claude_settings, cwd)
    shown = ", ".join(f"{_short(p)}{'' if p.exists() else ' (missing)'}" for p in files)
    skills = ", ".join(f"{_short(p)}{_missing(p)}" for p in skill_places(paths.skills_dir, cwd))
    return [
        f"paths: data {_short(paths.data_dir)}, db {_short(paths.db)}, log {_short(paths.log)}, "
        f"spool {_short(paths.spool_dir)}",
        f"settings read: {shown}",
        f"skill files read: {skills}",
        f"archive: {_short(paths.archive_dir)}, job {_short(paths.job_file)}"
        f"{_missing(paths.job_file)}",
        f"backup: {_short(paths.backup_dir)}, key {_short(paths.backup_key)}{_missing(paths.backup_key)}, "
        f"job {_short(paths.backup_job_file)}{_missing(paths.backup_job_file)}",
    ]


def _cwd() -> Path | None:
    try:
        return Path.cwd()
    except OSError:
        return None


def main(opts: Any) -> int:
    """`session-ledger doctor` (parsed by cli.build_parser). Exit 1 if any check FAILs, else 0."""
    os.umask(0o077)
    paths = resolve_paths(data_dir=opts.data_dir, db=opts.db, claude_settings=opts.claude_settings)
    log.configure(paths.log, "doctor")  # writes only if the data dir already exists
    cwd = _cwd()
    checks = run_checks(
        paths, cwd=cwd, env=os.environ, argv0=sys.argv[0], version_info=sys.version_info, now=now_ms(),
        fix=opts.fix_spool,
    )
    counts = {s: sum(1 for c in checks if c.status == s) for s in (PASS, WARN, FAIL)}
    log.info("doctor", f"pass={counts[PASS]} warn={counts[WARN]} fail={counts[FAIL]}")
    sys.stdout.write(format_checks(checks, details=_details(paths, cwd) if opts.verbose else ()))
    return EXIT_FAILURE if counts[FAIL] else EXIT_OK
