"""Read-only git snapshot within a budget (docs/M1.md §5.2, D10).

Two git calls: `rev-parse` (worktree and common dir) and `status --porcelain=v2
--branch -z` (HEAD, branch, dirty entries). Both run with
`--no-optional-locks` and `GIT_OPTIONAL_LOCKS=0`, so the ledger never takes
`index.lock`, and without git's repo-locating env vars, so the snapshot
describes the working dir. A step that fails or runs out of budget is listed
in `missing_fields`; what was collected before it is kept.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from session_ledger import log
from session_ledger.config import DIRTY_FILES_CAP
from session_ledger.deadline import Deadline

GIT_ENV_OVERRIDES: Mapping[str, str] = {
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0",
    "LC_ALL": "C",
}
# `git rev-parse --local-env-vars` (git 2.54): removed so that an exported
# GIT_DIR or GIT_WORK_TREE cannot point the snapshot at another repository.
GIT_LOCAL_ENV_VARS: tuple[str, ...] = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_OBJECT_DIRECTORY",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_REPLACE_REF_BASE",
    "GIT_PREFIX",
    "GIT_SHALLOW_FILE",
    "GIT_COMMON_DIR",
)

MISSING_SNAPSHOT = "git_snapshot"
MISSING_REV_PARSE = "git_rev_parse"
MISSING_STATUS = "git_status"

NOT_A_REPO_MARKER = b"not a git repository"


class GitStatusParseError(ValueError):
    """`git status --porcelain=v2 -z` output could not be parsed."""


@dataclass(frozen=True)
class StatusInfo:
    head_sha: str | None
    branch: str | None
    head_state: str | None  # branch | detached | unborn
    dirty_count: int
    dirty_files: tuple[dict[str, str | None], ...]
    dirty_truncated: bool


@dataclass(frozen=True)
class GitSnapshot:
    is_git_repo: bool | None = None
    worktree_path: str | None = None
    repo_root: str | None = None
    git_common_dir: str | None = None
    head_sha: str | None = None
    branch: str | None = None
    head_state: str | None = None
    dirty_count: int | None = None
    dirty_files: tuple[dict[str, str | None], ...] | None = None
    dirty_truncated: bool = False
    missing_fields: tuple[str, ...] = ()
    elapsed_ms: int = 0

    @property
    def quality(self) -> str:
        return "partial" if self.missing_fields else "complete"


# ---------------------------------------------------------------- workdir


def resolve_dir(value: str | None) -> str | None:
    """Resolve a directory path (symlinks, `..`); empty or None stays None."""
    if not value:
        return None
    return os.path.realpath(value)


def choose_workdir(project_dir: str | None, cwd: str | None) -> Path | None:
    """§5.2: `$CLAUDE_PROJECT_DIR` if set, else payload `cwd`; never the other as fallback.

    Returns None if the chosen directory doesn't exist or neither is set.
    """
    chosen = resolve_dir(project_dir) or resolve_dir(cwd)
    if chosen is None or not os.path.isdir(chosen):
        return None
    return Path(chosen)


# ------------------------------------------------------------------ parse


def _decode(raw: bytes) -> str:
    return os.fsdecode(raw)


def _fields(record: bytes, count: int) -> list[bytes]:
    parts = record.split(b" ", count - 1)
    if len(parts) != count or not parts[-1]:
        raise GitStatusParseError(f"short record of type {record[:1]!r}")
    return parts


def parse_porcelain_v2(out: bytes, cap: int = DIRTY_FILES_CAP) -> StatusInfo:
    """Parse `git status --porcelain=v2 --branch -z` output."""
    records = out.split(b"\0")
    if records and records[-1] == b"":
        records.pop()
    oid: bytes | None = None
    head: bytes | None = None
    entries: list[dict[str, str | None]] = []
    count = 0
    i = 0
    while i < len(records):
        rec = records[i]
        i += 1
        kind = rec[:2]
        if rec.startswith(b"# "):
            key, _, value = rec[2:].partition(b" ")
            if key == b"branch.oid":
                oid = value
            elif key == b"branch.head":
                head = value
            continue
        if kind == b"1 ":
            parts = _fields(rec, 9)
            xy, path, orig = parts[1], parts[8], None
        elif kind == b"2 ":
            parts = _fields(rec, 10)
            if i >= len(records):
                raise GitStatusParseError("rename record without its original path")
            xy, path, orig = parts[1], parts[9], records[i]
            i += 1
        elif kind == b"u ":
            parts = _fields(rec, 11)
            xy, path, orig = parts[1], parts[10], None
        elif kind == b"? ":
            if len(rec) < 3:
                raise GitStatusParseError("untracked record without a path")
            xy, path, orig = b"??", rec[2:], None
        elif kind == b"! ":
            continue  # ignored files are not dirty (and not requested)
        else:
            raise GitStatusParseError(f"unknown record type {rec[:1]!r}")
        count += 1
        if len(entries) < cap:
            entries.append({"xy": _decode(xy), "path": _decode(path), "orig": None if orig is None else _decode(orig)})
    if oid is None or head is None:
        raise GitStatusParseError("missing branch headers")
    unborn = oid == b"(initial)"
    detached = head == b"(detached)"
    return StatusInfo(
        head_sha=None if unborn else _decode(oid),
        branch=None if detached else _decode(head),
        head_state="unborn" if unborn else ("detached" if detached else "branch"),
        dirty_count=count,
        dirty_files=tuple(entries),
        dirty_truncated=count > len(entries),
    )


# --------------------------------------------------------------- snapshot


def git_env(base: Mapping[str, str]) -> dict[str, str]:
    env = {k: v for k, v in base.items() if k not in GIT_LOCAL_ENV_VARS}
    env.update(GIT_ENV_OVERRIDES)
    return env


class _StepFailed(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


def _run_git(args: list[str], budget: Deadline, env: Mapping[str, str]) -> subprocess.CompletedProcess[bytes]:
    remaining = budget.remaining_ms()
    if remaining <= 0:
        raise _StepFailed("git_skipped_no_budget")
    try:
        return subprocess.run(
            ["git", *args],
            shell=False,
            timeout=remaining / 1000,
            capture_output=True,
            check=False,
            env=dict(env),
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        raise _StepFailed("git_timeout", f"after {remaining}ms") from exc
    except OSError as exc:
        raise _StepFailed("git_unavailable", log.describe_exception(exc)) from exc


def _first_line(data: bytes) -> str:
    lines = data.decode("utf-8", "replace").strip().splitlines()
    return lines[0] if lines else ""


def _repo_root(common_dir: str, sid: str | None) -> str:
    if os.path.basename(common_dir) == ".git":
        return os.path.dirname(common_dir)
    log.info("nonstandard_common_dir", "common dir does not end in .git", sid=sid)
    return common_dir


def _find_repo(wd: str, budget: Deadline, env: Mapping[str, str], sid: str | None) -> dict[str, Any]:
    """One `rev-parse`: `is_git_repo`, and the repository's paths if it is one. Raises `_StepFailed`."""
    try:
        rp = _run_git(["-C", wd, "--no-optional-locks", "rev-parse", "--show-toplevel", "--git-common-dir"], budget, env)
    except _StepFailed as exc:
        raise _StepFailed(exc.code, f"rev-parse {exc.detail}".strip()) from exc
    if rp.returncode != 0:
        if NOT_A_REPO_MARKER in rp.stderr:
            return {"is_git_repo": False}
        raise _StepFailed("git_rev_parse_failed", f"exit={rp.returncode} {_first_line(rp.stderr)}")
    lines = rp.stdout.split(b"\n")
    if len(lines) < 2 or not lines[0] or not lines[1]:
        raise _StepFailed("git_rev_parse_failed", "unexpected output")
    common = os.path.realpath(os.path.join(wd, _decode(lines[1])))
    return {
        "is_git_repo": True,
        "worktree_path": os.path.realpath(_decode(lines[0])),
        "git_common_dir": common,
        "repo_root": _repo_root(common, sid),
    }


def locate(
    workdir: Path | None,
    deadline: Deadline,
    step_budget_ms: int,
    *,
    env: Mapping[str, str] | None = None,
    sid: str | None = None,
) -> GitSnapshot:
    """Only which repository `workdir` is in: `snapshot` without `git status` (docs/M3.md §2).

    A failure is logged by its code alone, because git's own message can name a folder.
    """
    start = time.monotonic_ns()
    if workdir is None:
        return GitSnapshot(missing_fields=(MISSING_SNAPSHOT,))
    budget = Deadline(deadline.budget_ms(step_budget_ms))
    try:
        found = _find_repo(str(workdir), budget, git_env(os.environ if env is None else env), sid)
    except _StepFailed as exc:
        log.warn(exc.code, sid=sid)
        found = {"missing_fields": (MISSING_REV_PARSE,)}
    return GitSnapshot(elapsed_ms=(time.monotonic_ns() - start) // 1_000_000, **found)


def snapshot(
    workdir: Path | None,
    deadline: Deadline,
    step_budget_ms: int,
    *,
    env: Mapping[str, str] | None = None,
    sid: str | None = None,
) -> GitSnapshot:
    """Take the §5.2 snapshot of `workdir` within `min(step budget, remaining - reserve)`."""
    start = time.monotonic_ns()

    def done(**fields: Any) -> GitSnapshot:
        return GitSnapshot(elapsed_ms=(time.monotonic_ns() - start) // 1_000_000, **fields)

    if workdir is None:
        return done(missing_fields=(MISSING_SNAPSHOT,))
    budget = Deadline(deadline.budget_ms(step_budget_ms))
    run_env = git_env(os.environ if env is None else env)
    wd = str(workdir)

    try:
        found = _find_repo(wd, budget, run_env, sid)
    except _StepFailed as exc:
        log.warn(exc.code, exc.detail, sid=sid)
        return done(missing_fields=(MISSING_REV_PARSE, MISSING_STATUS))
    if not found["is_git_repo"]:
        return done(**found)

    try:
        st = _run_git(
            ["-C", wd, "--no-optional-locks", "status", "--porcelain=v2", "--branch", "-z", "--untracked-files=normal"],
            budget,
            run_env,
        )
    except _StepFailed as exc:
        log.warn(exc.code, f"status {exc.detail}".strip(), sid=sid)
        return done(missing_fields=(MISSING_STATUS,), **found)
    if st.returncode != 0:
        log.warn("git_status_failed", f"exit={st.returncode} {_first_line(st.stderr)}", sid=sid)
        return done(missing_fields=(MISSING_STATUS,), **found)
    try:
        info = parse_porcelain_v2(st.stdout)
    except GitStatusParseError as exc:
        log.warn("git_status_parse_error", str(exc), sid=sid)
        return done(missing_fields=(MISSING_STATUS,), **found)
    return done(
        head_sha=info.head_sha,
        branch=info.branch,
        head_state=info.head_state,
        dirty_count=info.dirty_count,
        dirty_files=info.dirty_files,
        dirty_truncated=info.dirty_truncated,
        **found,
    )
