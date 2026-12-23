"""`checks.toml`: load, validate, guard, match and run (docs/M2.md §3.5, MD1, D-C1, D-C2, D-C6, D-C7).

The file is written by the user only; the ledger never writes it. Its commands run
only from `wrap verify`, never from a hook (CLAUDE.md rule 5). Never imported by
the hook path.
"""

from __future__ import annotations

import errno
import hashlib
import os
import selectors
import signal
import stat
import subprocess
import time
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from session_ledger import log

CHECK_TIMEOUT_DEFAULT_S = 300
CHECK_TIMEOUT_MAX_S = 540
CHECKS_BUDGET_S = 570  # §2: all check commands of one verify, counted from its start (D-C6)
MAX_REPOS = 50
MAX_CHECKS_PER_REPO = 10
NAME_MAX = 60
FILE_MAX_BYTES = 256 * 1024
TAIL_LINES = 40
TAIL_BYTES = 4096
KEEP_BYTES = 64 * 1024
DRAIN_AFTER_EXIT_S = 2.0
DRAIN_AFTER_KILL_S = 1.0
_POLL_S = 0.05

FILE_STATUSES = ("absent", "ignored_changed", "invalid", "valid")
NOT_OWNED = "checks.toml is not owned by you"
UNSAFE_MODE = "checks.toml is writable by group or others"
UNSAFE_PROBLEMS = (NOT_OWNED, UNSAFE_MODE)  # doctor shows these as WARN, the rest as FAIL (D-E2)
VIEW_STATUSES = ("absent", "no_entry", "used", "ignored_changed", "invalid")  # wraps.checks_status


@dataclass(frozen=True)
class CheckSpec:
    name: str
    argv: tuple[str, ...]
    timeout_s: int = CHECK_TIMEOUT_DEFAULT_S


@dataclass(frozen=True)
class RepoChecks:
    root: str
    checks: tuple[CheckSpec, ...]


@dataclass(frozen=True)
class ChecksFile:
    """What `checks.toml` says, before matching it to a repository."""

    status: str  # absent | ignored_changed | invalid | valid
    sha256: str | None = None
    problem: str | None = None  # why invalid or ignored; one line
    repos: tuple[RepoChecks, ...] = ()


@dataclass(frozen=True)
class ChecksView:
    """`checks.toml` for one repository: the status saved with the wrap and the checks available."""

    status: str  # absent | no_entry | used | ignored_changed | invalid
    sha256: str | None = None
    problem: str | None = None
    checks: tuple[CheckSpec, ...] = ()

    def find(self, name: str) -> CheckSpec | None:
        return next((c for c in self.checks if c.name == name), None)


class _Invalid(Exception):
    pass


# ---------------------------------------------------------------- load and guard


def _read_bounded(fd: int, limit: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while size <= limit:
        chunk = os.read(fd, min(1 << 16, limit + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def load_checks(
    path: Path | str, baseline_ms: int | None, *, owner_uid: int | None = None, time_guard: bool = True
) -> ChecksFile:
    """Load `checks.toml` with its guards (§3.5). Never raises: a failure is `invalid`.

    Order: type (no symlinks, regular files only) → read and hash → owner and
    permissions → size → time against the baseline (the later of mtime and ctime,
    D-C2; no baseline means ignored, D-C1) → TOML → validation. `doctor` has no
    session, so it passes `time_guard=False` to skip the time step (D-E2).
    """
    uid = os.getuid() if owner_uid is None else owner_uid
    try:
        try:
            lst = os.lstat(path)
        except FileNotFoundError:
            return ChecksFile("absent")
        if stat.S_ISLNK(lst.st_mode):
            return ChecksFile("invalid", problem="checks.toml is a symbolic link")
        if not stat.S_ISREG(lst.st_mode):
            return ChecksFile("invalid", problem="checks.toml is not a regular file")
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return ChecksFile("invalid", problem="checks.toml is a symbolic link")
            raise
        try:
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) != (lst.st_dev, lst.st_ino) or not stat.S_ISREG(st.st_mode):
                return ChecksFile("invalid", problem="checks.toml changed while it was read")
            data = _read_bounded(fd, FILE_MAX_BYTES)
        finally:
            os.close(fd)
        digest = hashlib.sha256(data).hexdigest() if len(data) <= FILE_MAX_BYTES else None
        if st.st_uid != uid:
            return ChecksFile("invalid", digest, NOT_OWNED)
        if st.st_mode & 0o022:
            return ChecksFile("invalid", digest, UNSAFE_MODE)
        if digest is None:
            return ChecksFile("invalid", None, "checks.toml is larger than 256 KiB")
        if time_guard and baseline_ms is None:
            return ChecksFile("ignored_changed", digest, "no baseline to compare its time with")
        if time_guard and max(st.st_mtime_ns, st.st_ctime_ns) // 1_000_000 >= baseline_ms:
            return ChecksFile("ignored_changed", digest, "changed after the baseline")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return ChecksFile("invalid", digest, "not UTF-8 text")
        try:
            doc = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            first = (str(exc).splitlines() or [""])[0]
            return ChecksFile("invalid", digest, f"not valid TOML: {first}")
        try:
            repos = _validate(doc)
        except _Invalid as exc:
            return ChecksFile("invalid", digest, str(exc))
        return ChecksFile("valid", digest, None, repos)
    except (OSError, ValueError) as exc:
        return ChecksFile("invalid", problem=f"cannot read checks.toml: {log.describe_exception(exc)}")


def _keys(table: Mapping[str, Any], allowed: Sequence[str], where: str) -> None:
    for key in table:
        if key not in allowed:
            raise _Invalid(f"{where}unknown key {key!r}")


def _table_list(value: Any, what: str, where: str) -> list[Mapping[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise _Invalid(f"{where}{what} must be a list of [[{what}]] tables")
    return value


def _has_control(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _check(item: Mapping[str, Any], where: str) -> CheckSpec:
    _keys(item, ("name", "argv", "timeout_s"), where)
    name = item.get("name")
    if not isinstance(name, str) or not name.strip():
        raise _Invalid(f"{where}name must be a non-empty string")
    if len(name) > NAME_MAX:
        raise _Invalid(f"{where}name is longer than {NAME_MAX} characters")
    if _has_control(name):
        raise _Invalid(f"{where}name has control characters")
    argv = item.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv) or not argv[0]:
        raise _Invalid(f"{where}argv must be a non-empty list of strings, starting with the program")
    if any("\x00" in a for a in argv):
        raise _Invalid(f"{where}argv has a NUL character")
    timeout = item.get("timeout_s", CHECK_TIMEOUT_DEFAULT_S)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= CHECK_TIMEOUT_MAX_S:
        raise _Invalid(f"{where}timeout_s must be a whole number of seconds from 1 to {CHECK_TIMEOUT_MAX_S}")
    return CheckSpec(name, tuple(argv), timeout)


def _validate(doc: Mapping[str, Any]) -> tuple[RepoChecks, ...]:
    """§3.5 and D-C7; raises `_Invalid` with the first problem, naming its entry."""
    for key in doc:
        if key != "repo":
            raise _Invalid(f"unknown key {key!r} at the top level")
    items = _table_list(doc.get("repo", []), "repo", "")
    if len(items) > MAX_REPOS:
        raise _Invalid(f"more than {MAX_REPOS} [[repo]] entries")
    repos: list[RepoChecks] = []
    roots: set[str] = set()
    for i, item in enumerate(items, 1):
        where = f"repo {i}: "
        _keys(item, ("root", "check"), where)
        root = item.get("root")
        if not isinstance(root, str):
            raise _Invalid(f"{where}root must be a string")
        if "\x00" in root or not os.path.isabs(root):
            raise _Invalid(f"{where}root must be an absolute path")
        norm = os.path.normpath(root)
        if norm in roots:
            raise _Invalid(f"{where}another entry has the same root")
        roots.add(norm)
        check_items = _table_list(item.get("check", []), "repo.check", where)
        if len(check_items) > MAX_CHECKS_PER_REPO:
            raise _Invalid(f"{where}more than {MAX_CHECKS_PER_REPO} checks")
        specs: list[CheckSpec] = []
        for j, check_item in enumerate(check_items, 1):
            spec = _check(check_item, f"repo {i}, check {j}: ")
            if any(s.name == spec.name for s in specs):
                raise _Invalid(f"repo {i}, check {j}: duplicate name {spec.name!r}")
            specs.append(spec)
        repos.append(RepoChecks(root, tuple(specs)))
    return tuple(repos)


def checks_for(cf: ChecksFile, worktree: str | None, repo_root: str | None) -> ChecksView:
    """The checks for this repository (§3.5 Matching): an entry whose root is the worktree root,
    or the main worktree of the same repository. Outside git no entry applies (D-C7)."""
    if cf.status != "valid":
        return ChecksView(cf.status, cf.sha256, cf.problem)
    wanted = {p for p in (worktree, repo_root) if p}
    if wanted:
        for repo in cf.repos:
            try:
                real = os.path.realpath(repo.root)
            except (OSError, ValueError):
                continue
            if real in wanted:
                return ChecksView("used", cf.sha256, None, repo.checks)
    return ChecksView("no_entry", cf.sha256, None)


def unavailable_reason(view: ChecksView) -> str | None:
    """Why no check command can run for this repository, or None when its checks are `used`."""
    if view.status == "used":
        return None
    if view.status == "absent":
        return "there is no checks.toml"
    if view.status == "no_entry":
        return "checks.toml has no entry for this repository"
    if view.status == "ignored_changed":
        if view.problem == "changed after the baseline":
            return "checks.toml was changed after the baseline"
        return f"checks.toml can't be used: {view.problem}"
    return f"checks.toml is invalid: {view.problem}"


# ---------------------------------------------------------------- run (D-C6)


@dataclass(frozen=True)
class CheckResult:
    exit_code: int | None  # None on timeout or when it couldn't start
    duration_ms: int
    timed_out: bool
    output_tail: str
    error: str | None = None  # why it couldn't start
    budget_cut: bool = False  # the time budget, not timeout_s, set its limit


def tail_text(data: bytes, lines: int = TAIL_LINES, max_bytes: int = TAIL_BYTES) -> str:
    """The last `lines` lines of the output, then at most `max_bytes` bytes, cut between characters."""
    text = data.decode("utf-8", "replace")
    if text.endswith("\n"):
        text = text[:-1]
    text = "\n".join(text.split("\n")[-lines:])
    raw = text.encode("utf-8")
    if len(raw) > max_bytes:
        text = raw[-max_bytes:].decode("utf-8", "ignore")
    return text


def _kill(proc: subprocess.Popen[bytes]) -> None:
    """SIGKILL the command's process group, and the command itself should the group be gone."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    if proc.returncode is None:
        try:
            proc.kill()
        except (ProcessLookupError, PermissionError):
            pass


def run_check(spec: CheckSpec, cwd: str, deadline: float, *, env: Mapping[str, str] | None = None) -> CheckResult:
    """Run one check command (§3.5 Running, D-C6).

    `deadline` is a `time.monotonic()` value: the end of the verify's time budget. The command
    gets min(timeout_s, what is left). It runs in a new session, so in its own process group,
    with stdin from /dev/null and both output pipes read as output arrives, keeping only the
    last KEEP_BYTES. On timeout the whole group is killed; after a normal exit, the pipes are
    drained for at most DRAIN_AFTER_EXIT_S and anything left in the group is killed.
    """
    started = time.monotonic()
    left = deadline - started
    limit = min(float(spec.timeout_s), left)
    budget_cut = left < spec.timeout_s
    try:
        proc = subprocess.Popen(
            list(spec.argv),
            shell=False,
            cwd=cwd,
            env=None if env is None else dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return CheckResult(None, int((time.monotonic() - started) * 1000), False, "", log.describe_exception(exc))

    kept = bytearray()
    timed_out = False
    ended: float | None = None  # when the command exited or was killed
    sel = selectors.DefaultSelector()
    try:
        for pipe in (proc.stdout, proc.stderr):
            assert pipe is not None
            os.set_blocking(pipe.fileno(), False)
            sel.register(pipe, selectors.EVENT_READ)
        end_at = started + limit
        while sel.get_map():
            now = time.monotonic()
            if ended is None:
                if proc.poll() is not None:
                    ended = now
                elif now >= end_at:
                    timed_out = True
                    _kill(proc)
                    ended = now
            if ended is None:
                wait = min(_POLL_S, end_at - now)
            else:
                left_to_drain = ended + (DRAIN_AFTER_KILL_S if timed_out else DRAIN_AFTER_EXIT_S) - now
                if left_to_drain <= 0:
                    break
                wait = min(_POLL_S, left_to_drain)
            for key, _ in sel.select(max(0.0, wait)):
                try:
                    chunk = os.read(key.fd, 1 << 16)
                except BlockingIOError:
                    continue
                except OSError:
                    chunk = b""
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                kept += chunk
                if len(kept) > KEEP_BYTES:
                    del kept[: len(kept) - KEEP_BYTES]
        if ended is None:  # both pipes closed; the command may still be running
            try:
                proc.wait(timeout=max(0.0, end_at - time.monotonic()))
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill(proc)
            ended = time.monotonic()
        proc.wait()
    finally:
        _kill(proc)  # anything left in the group (D-C6)
        sel.close()
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
        if proc.returncode is None:
            _kill(proc)
            proc.wait()
    duration_ms = int(((ended or time.monotonic()) - started) * 1000)
    return CheckResult(
        exit_code=None if timed_out else proc.returncode,
        duration_ms=duration_ms,
        timed_out=timed_out,
        output_tail=tail_text(bytes(kept)),
        budget_cut=budget_cut and timed_out,
    )
