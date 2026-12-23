"""What `/wrap` needs to know about the wrapped session (docs/M2.md §3.1, §3.4, §4.1).

M2-CP-A: the session check (MD3), the baseline and the overlapping sessions.
M2-CP-B: git facts since the baseline, attribution (§3.4), and `wrap context`.
M2-CP-C: the context's Checks section (§4.1 item 7); checks.toml is only read here.
Never imported by the hook path.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from session_ledger import checks, db, gitsnap, log, spool
from session_ledger.config import CLI_BUSY_TIMEOUT_MS, resolve_paths
from session_ledger.deadline import now_ms
from session_ledger.config import SESSION_ID_MAX_LEN
from session_ledger.hookio import SESSION_ID_RE
from session_ledger.listing import branch_text, iso_local
from session_ledger.items import OpenItem, open_items, session_items
from session_ledger.text import clean_text

SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
CONVERSATION_START_SOURCES = frozenset({"startup", "clear", "fork"})


# ---------------------------------------------------------------- session check (MD3)


class SessionCheckError(Exception):
    """`/wrap` can't be sure which session it runs in; it must stop."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _valid_id(value: str) -> bool:
    return len(value) <= SESSION_ID_MAX_LEN and SESSION_ID_RE.fullmatch(value) is not None


def check_session(arg: str | None, env: Mapping[str, str]) -> str:
    """The session id, if `--session` (the skill's `${CLAUDE_SESSION_ID}`) equals the
    `CLAUDE_CODE_SESSION_ID` that Claude Code put in this process's environment.

    Never guesses: any doubt raises `SessionCheckError`.
    """
    claimed = arg or ""
    if not claimed.strip() or "{" in claimed or "$" in claimed or "CLAUDE_SESSION_ID" in claimed:
        raise SessionCheckError(
            "substitution_missing", "--session was not filled in by Claude Code (expected ${CLAUDE_SESSION_ID})"
        )
    actual = env.get(SESSION_ENV, "")
    if not actual.strip():
        raise SessionCheckError(
            "environment_missing", f"{SESSION_ENV} is not set: /wrap must run inside the session it wraps"
        )
    if not _valid_id(claimed):
        raise SessionCheckError("invalid", "--session is not a valid session id")
    if not _valid_id(actual):
        raise SessionCheckError("invalid", f"{SESSION_ENV} is not a valid session id")
    if claimed != actual:
        raise SessionCheckError(
            "mismatch", f"--session {claimed[:8]}... is not this session ({SESSION_ENV} {actual[:8]}...)"
        )
    return actual


# ---------------------------------------------------------------- baseline (§3.1)


@dataclass(frozen=True)
class Baseline:
    """The wrapped session's baseline: one `session_start` event and its snapshot."""

    id: str
    occurred_ms: int
    source: str | None
    capture_quality: str
    is_git_repo: bool | None
    cwd: str | None
    worktree_path: str | None
    repo_root: str | None
    git_common_dir: str | None
    head_sha: str | None
    branch: str | None
    head_state: str | None
    dirty_count: int | None
    dirty_truncated: bool
    dirty_paths: frozenset[str]
    transcript_path: str | None
    run_kind: str
    earlier_conversation_starts: int


_BASELINE_COLUMNS = (
    "id", "occurred_ms", "source", "capture_quality", "is_git_repo", "cwd", "worktree_path", "repo_root",
    "git_common_dir", "head_sha", "branch", "head_state", "dirty_count", "dirty_truncated", "dirty_files_json",
    "transcript_path", "run_kind",
)


def _start_order(row: Mapping[str, Any]) -> tuple[int, int, str]:
    return db.event_order_key("session_start", int(row["occurred_ms"]), str(row["id"]))


def choose_baseline(starts: Sequence[Mapping[str, Any]]) -> tuple[Mapping[str, Any], int] | None:
    """§3.1: the latest start whose source begins a conversation, else the earliest start.

    Returns the chosen start and how many conversation-starting starts came before
    it, or None when there is no start. A start with no source begins nothing.
    """
    ordered = sorted(starts, key=_start_order)
    if not ordered:
        return None
    beginnings = [s for s in ordered if s["source"] in CONVERSATION_START_SOURCES]
    if not beginnings:
        return ordered[0], 0
    return beginnings[-1], len(beginnings) - 1


def dirty_paths_from(entries: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """Every `path` and `orig` of M1's dirty-file entries `{xy, path, orig}`."""
    paths: set[str] = set()
    for entry in entries:
        for key in ("path", "orig"):
            value = entry.get(key)
            if value:
                paths.add(str(value))
    return frozenset(paths)


def _dirty_paths(dirty_files_json: str | None) -> frozenset[str]:
    return dirty_paths_from(json.loads(dirty_files_json)) if dirty_files_json else frozenset()


def find_baseline(conn: sqlite3.Connection, session_id: str, at_ms: int) -> Baseline | None:
    """The baseline of `session_id` among its starts at or before `at_ms`, or None."""
    with db.mapped():
        cur = conn.execute(
            f"SELECT {', '.join(_BASELINE_COLUMNS)} FROM events "
            "WHERE session_id = ? AND event_type = 'session_start' AND occurred_ms <= ?",
            (session_id, at_ms),
        )
        rows = [dict(zip(_BASELINE_COLUMNS, r)) for r in cur.fetchall()]
    chosen = choose_baseline(rows)
    if chosen is None:
        return None
    row, earlier = chosen
    return Baseline(
        id=row["id"],
        occurred_ms=int(row["occurred_ms"]),
        source=row["source"],
        capture_quality=row["capture_quality"],
        is_git_repo=None if row["is_git_repo"] is None else bool(row["is_git_repo"]),
        cwd=row["cwd"],
        worktree_path=row["worktree_path"],
        repo_root=row["repo_root"],
        git_common_dir=row["git_common_dir"],
        head_sha=row["head_sha"],
        branch=row["branch"],
        head_state=row["head_state"],
        dirty_count=row["dirty_count"],
        dirty_truncated=bool(row["dirty_truncated"]),
        dirty_paths=_dirty_paths(row["dirty_files_json"]),
        transcript_path=row["transcript_path"],
        run_kind=row["run_kind"],
        earlier_conversation_starts=earlier,
    )


# ---------------------------------------------------------------- overlapping sessions (§3.1)


@dataclass(frozen=True)
class Overlap:
    """Another session that may have changed the same repository during the wrapped one."""

    session_id: str
    run_kind: str
    folder: str | None
    first_ms: int  # its first and last event in this repository, up to the wrap
    last_ms: int


@dataclass(frozen=True)
class _Ev:
    id: str
    event_type: str
    occurred_ms: int
    cwd: str | None
    project_dir: str | None
    repo_root: str | None
    git_common_dir: str | None
    transcript_path: str | None


def same_repository(gcd_a: str | None, root_a: str | None, gcd_b: str | None, root_b: str | None) -> bool:
    """§3.1: equal `git_common_dir`; when either side's is NULL, equal non-NULL `repo_root`."""
    if gcd_a is not None and gcd_b is not None:
        return gcd_a == gcd_b
    return root_a is not None and root_a == root_b


def _same_repo(ev: _Ev, base: Baseline) -> bool:
    return same_repository(ev.git_common_dir, ev.repo_root, base.git_common_dir, base.repo_root)


def _active_since(path: str | None, since_ms: int, stat: Callable[[str], os.stat_result]) -> bool:
    """False only when the transcript's mtime proves no activity at or after `since_ms`.

    Only `stat` is used: the transcript is never opened (docs/M2.md §3.1).
    """
    if not path:
        return True
    try:
        mtime_ms = stat(path).st_mtime_ns // 1_000_000
    except OSError:
        return True
    return mtime_ms >= since_ms


def _overlaps(events: Sequence[_Ev], base: Baseline, at_ms: int, stat: Callable[[str], os.stat_result]) -> bool:
    in_repo = [e for e in events if _same_repo(e, base)]
    if any(base.occurred_ms < e.occurred_ms <= at_ms for e in in_repo):
        return True
    lifecycle = [
        e for e in events
        if e.event_type in ("session_start", "session_end") and e.occurred_ms <= base.occurred_ms
    ]
    if not lifecycle:
        return False
    latest = max(lifecycle, key=lambda e: db.event_order_key(e.event_type, e.occurred_ms, e.id))
    if latest.event_type != "session_start" or not _same_repo(latest, base):
        return False
    return _active_since(latest.transcript_path, base.occurred_ms, stat)


_EV_COLUMNS = ("id", "event_type", "occurred_ms", "cwd", "project_dir", "repo_root", "git_common_dir", "transcript_path")


def find_overlapping(
    conn: sqlite3.Connection,
    baseline: Baseline,
    session_id: str,
    at_ms: int,
    *,
    stat: Callable[[str], os.stat_result] = os.stat,
) -> list[Overlap]:
    """§3.1: other sessions in the same repository that were active after the baseline (up to
    `at_ms`), or open across it with a transcript changed since. Sorted by first activity."""
    if baseline.git_common_dir is None and baseline.repo_root is None:
        return []
    with db.mapped():
        candidates = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT session_id FROM events WHERE session_id != ? AND occurred_ms <= ? "
                "AND (git_common_dir = ? OR repo_root = ?)",
                (session_id, at_ms, baseline.git_common_dir, baseline.repo_root),
            )
        ]
    found: list[Overlap] = []
    for other in candidates:
        with db.mapped():
            events = [
                _Ev(*r)
                for r in conn.execute(
                    f"SELECT {', '.join(_EV_COLUMNS)} FROM events WHERE session_id = ? AND occurred_ms <= ?",
                    (other, at_ms),
                )
            ]
            kind_row = conn.execute("SELECT run_kind FROM sessions WHERE session_id = ?", (other,)).fetchone()
        if not _overlaps(events, baseline, at_ms, stat):
            continue
        in_repo = sorted((e for e in events if _same_repo(e, baseline)), key=lambda e: e.occurred_ms)
        folder = next((e.cwd or e.project_dir for e in reversed(in_repo) if e.cwd or e.project_dir), None)
        found.append(
            Overlap(
                session_id=other,
                run_kind=kind_row[0] if kind_row else "unknown",
                folder=folder,
                first_ms=in_repo[0].occurred_ms,
                last_ms=in_repo[-1].occurred_ms,
            )
        )
    return sorted(found, key=lambda o: (o.first_ms, o.session_id))


# ---------------------------------------------------------------- git facts since the baseline (§2, §4.1)

GIT_TIMEOUT_S = 10  # §2: each git subprocess
COMMITS_SHOWN = 50  # §4.1 item 4
CHANGES_SHOWN = 200  # §4.1 item 5
ITEMS_SHOWN = 20  # docs/M3.md §4.2
SUBJECT_MAX = 200  # §3.3
COMMITS_SCAN_MAX = 10_000  # commits read from `git log`; more are reported as "more than"
_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


@dataclass(frozen=True)
class Commit:
    sha: str
    subject: str


@dataclass(frozen=True)
class Change:
    status: str  # M, A, D, R or untracked
    path: str  # relative to the worktree root
    orig: str | None = None  # the old path of a rename


@dataclass(frozen=True)
class GitFacts:
    """What git says now, compared with the baseline. None means not known."""

    workdir: str | None = None
    is_git_repo: bool | None = None
    worktree: str | None = None
    git_common_dir: str | None = None
    repo_root: str | None = None
    same_repository: bool | None = None
    same_worktree: bool | None = None
    head_sha: str | None = None
    branch: str | None = None
    head_state: str | None = None
    baseline_head_present: bool | None = None
    commits: tuple[Commit, ...] | None = None  # newest first
    commits_total: int = 0
    commits_capped: bool = False
    changes: tuple[Change, ...] | None = None  # sorted by path
    problems: tuple[str, ...] = ()  # "<step>:<timeout|failed|unavailable|parse>"


class _GitStepError(Exception):
    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(kind)
        self.kind = kind
        self.detail = detail


def _first_line(data: bytes) -> str:
    lines = data.decode("utf-8", "replace").strip().splitlines()
    return lines[0] if lines else ""


def usable_sha(value: str | None) -> str | None:
    """A full lowercase hex object id, or None: anything else is never passed to git."""
    return value if value and _FULL_SHA_RE.fullmatch(value) else None


def _parse_name_status(out: bytes) -> list[Change]:
    """`git diff --name-status -z -M` output."""
    tokens = out.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    changes: list[Change] = []
    i = 0
    while i < len(tokens):
        code = tokens[i].decode("ascii", "replace")
        i += 1
        if not code:
            raise ValueError("empty status")
        if code[0] in "RC":
            if i + 1 >= len(tokens):
                raise ValueError("rename without both paths")
            orig, path = os.fsdecode(tokens[i]), os.fsdecode(tokens[i + 1])
            i += 2
            changes.append(Change("R", path, orig) if code[0] == "R" else Change("A", path))
            continue
        if i >= len(tokens):
            raise ValueError("status without a path")
        path = os.fsdecode(tokens[i])
        i += 1
        changes.append(Change({"A": "A", "D": "D"}.get(code[0], "M"), path))
    return changes


def _parse_log(out: bytes, scan_max: int) -> tuple[tuple[Commit, ...], bool]:
    commits: list[Commit] = []
    for record in out.split(b"\0"):
        record = record.strip(b"\n")
        if not record:
            continue
        sha, sep, subject = record.partition(b"\x1f")
        if not sep or not usable_sha(sha.decode("ascii", "replace")):
            raise ValueError("unexpected log record")
        commits.append(Commit(sha.decode("ascii"), subject.decode("utf-8", "replace")[:SUBJECT_MAX]))
    return tuple(commits[:scan_max]), len(commits) > scan_max


def collect_git_facts(
    workdir: Path | str | None,
    baseline: Baseline | None,
    *,
    env: Mapping[str, str] | None = None,
    timeout_s: float = GIT_TIMEOUT_S,
) -> GitFacts:
    """The repository now and what changed since the baseline's HEAD (§4.1 items 3-5).

    At most five read-only git calls, each bounded by `timeout_s`. A step that fails
    is listed in `problems`; the facts that depend on it stay None, the rest are kept.
    """
    if workdir is None:
        return GitFacts(problems=("workdir:missing",))
    wd = str(workdir)
    run_env = gitsnap.git_env(os.environ if env is None else env)
    problems: list[str] = []
    found: dict[str, Any] = {"workdir": wd}

    def done() -> GitFacts:
        return GitFacts(problems=tuple(problems), **found)

    def note(step: str, kind: str, detail: str = "") -> None:
        problems.append(f"{step}:{kind}")
        log.warn(f"wrap_git_{kind}", f"{step} {detail}".strip())

    def run(step: str, args: list[str]) -> subprocess.CompletedProcess[bytes] | None:
        try:
            return subprocess.run(
                ["git", "-C", wd, "--no-optional-locks", *args],
                shell=False,
                timeout=timeout_s,
                capture_output=True,
                check=False,
                env=run_env,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            note(step, "timeout", f"after {timeout_s}s")
        except OSError as exc:
            note(step, "unavailable", log.describe_exception(exc))
        return None

    def failed(step: str, cp: subprocess.CompletedProcess[bytes]) -> None:
        note(step, "failed", f"exit={cp.returncode} {_first_line(cp.stderr)}")

    # 1. Which repository and worktree are we in now?
    rp = run("rev-parse", ["rev-parse", "--show-toplevel", "--git-common-dir"])
    if rp is None:
        return done()
    if rp.returncode != 0:
        if gitsnap.NOT_A_REPO_MARKER in rp.stderr:
            found.update(is_git_repo=False, same_repository=False)
        else:
            failed("rev-parse", rp)
        return done()
    lines = rp.stdout.split(b"\n")
    if len(lines) < 2 or not lines[0] or not lines[1]:
        note("rev-parse", "parse")
        return done()
    worktree = os.path.realpath(os.fsdecode(lines[0]))
    common = os.path.realpath(os.path.join(wd, os.fsdecode(lines[1])))
    root = os.path.dirname(common) if os.path.basename(common) == ".git" else common
    found.update(is_git_repo=True, worktree=worktree, git_common_dir=common, repo_root=root)
    if baseline is not None:
        found["same_repository"] = same_repository(common, root, baseline.git_common_dir, baseline.repo_root)
        if baseline.worktree_path:
            found["same_worktree"] = os.path.realpath(baseline.worktree_path) == worktree

    # 2. HEAD, branch and untracked files.
    untracked: list[Change] | None = None
    st = run("status", ["status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all"])
    if st is not None and st.returncode != 0:
        failed("status", st)
    elif st is not None:
        try:
            info = gitsnap.parse_porcelain_v2(st.stdout, cap=sys.maxsize)
        except gitsnap.GitStatusParseError as exc:
            note("status", "parse", str(exc))
        else:
            found.update(head_sha=info.head_sha, branch=info.branch, head_state=info.head_state)
            untracked = [Change("untracked", str(e["path"])) for e in info.dirty_files if e["xy"] == "??"]

    base_head = usable_sha(baseline.head_sha) if baseline is not None else None
    if not found.get("same_repository") or base_head is None:
        return done()

    # 3. Is the baseline's HEAD still in the repository? (exit 1, silent: it is not)
    ce = run("cat-file", ["cat-file", "-e", base_head])
    if ce is None:
        return done()
    if ce.returncode == 1 and not ce.stderr.strip():
        found["baseline_head_present"] = False
        return done()
    if ce.returncode != 0:
        failed("cat-file", ce)
        return done()
    found["baseline_head_present"] = True

    # 4. Tracked changes from the baseline's HEAD to the working tree.
    diff = run(
        "diff",
        ["diff", "--name-status", "-z", "-M", "--no-color", "--no-ext-diff", "--no-relative", base_head, "--"],
    )
    if diff is not None and diff.returncode != 0:
        failed("diff", diff)
    elif diff is not None:
        try:
            tracked = _parse_name_status(diff.stdout)
        except ValueError as exc:
            note("diff", "parse", str(exc))
        else:
            if untracked is not None:
                merged = {c.path: c for c in untracked}
                merged.update({c.path: c for c in tracked})
                found["changes"] = tuple(sorted(merged.values(), key=lambda c: c.path))

    # 5. Commits reachable from HEAD and not from the baseline's HEAD.
    if found.get("head_state") == "unborn":
        found["commits"] = ()
        return done()
    scan_max = COMMITS_SCAN_MAX
    lg = run(
        "log",
        ["log", "-z", "--no-color", "--no-decorate", "--no-show-signature", "--format=%H%x1f%s",
         f"--max-count={scan_max + 1}", f"{base_head}..HEAD", "--"],
    )
    if lg is not None and lg.returncode != 0:
        failed("log", lg)
    elif lg is not None:
        try:
            commits, capped = _parse_log(lg.stdout, scan_max)
        except ValueError as exc:
            note("log", "parse", str(exc))
        else:
            found.update(commits=commits, commits_total=len(commits), commits_capped=capped)
    return done()


# ---------------------------------------------------------------- attribution (§3.4, with D-B1 and D-B2)

ATTRIBUTED_KINDS = frozenset({"file_created", "file_changed", "commit", "check_command"})
UNATTRIBUTED_KINDS = frozenset({"file_exists", "user_answer"})
_FILE_KINDS = frozenset({"file_created", "file_changed"})


@dataclass(frozen=True)
class AttributionBasis:
    """The session-wide part of §3.4 for one wrap; `attribute` adds the per-path part."""

    unknown_reason: str | None  # rule 1
    mixed_reasons: tuple[str, ...]  # rule 2, session-wide (empty when rule 1 applies)
    dirty_paths: frozenset[str]
    dirty_count: int


@dataclass(frozen=True)
class Attribution:
    value: str  # this_session | mixed | unknown | n/a
    reasons: tuple[str, ...] = ()


def dirty_at_baseline(path: str, dirty_paths: frozenset[str]) -> bool:
    """In the baseline's dirty list, or inside a folder listed there as untracked (`dir/`)."""
    if path in dirty_paths:
        return True
    return any(entry.endswith("/") and path.startswith(entry) for entry in dirty_paths)


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _unknown_reason(baseline: Baseline | None, facts: GitFacts) -> str | None:
    if baseline is None:
        return "no baseline recorded for this session"
    if usable_sha(baseline.head_sha) is None:
        return "the baseline has no HEAD commit"
    if baseline.git_common_dir is None:
        return "the baseline has no repository facts"
    if facts.same_repository is None:
        return "git could not tell which repository this wrap runs in"
    if not facts.same_repository:
        return "this wrap runs in a different repository from the baseline"
    if facts.baseline_head_present is None:
        return "git could not check the baseline's HEAD commit"
    if not facts.baseline_head_present:
        return "the baseline's HEAD commit is no longer in the repository"
    return None


def attribution_basis(baseline: Baseline | None, facts: GitFacts, overlaps: Sequence[Overlap]) -> AttributionBasis:
    unknown = _unknown_reason(baseline, facts)
    mixed: list[str] = []
    if unknown is None and baseline is not None:
        if overlaps:
            mixed.append(_plural(len(overlaps), "overlapping session"))
        if baseline.dirty_truncated:
            mixed.append("the baseline's list of modified files was cut short")
        if facts.same_worktree is False:
            mixed.append("this wrap runs in another worktree of the same repository")
    return AttributionBasis(
        unknown_reason=unknown,
        mixed_reasons=tuple(mixed),
        dirty_paths=baseline.dirty_paths if baseline is not None else frozenset(),
        dirty_count=(baseline.dirty_count or 0) if baseline is not None else 0,
    )


def attribute(basis: AttributionBasis, kind: str, path: str | None = None) -> Attribution:
    """§3.4 for one evidence row: rule 1 `unknown`, then rule 2 `mixed`, else `this_session`."""
    if kind in UNATTRIBUTED_KINDS:
        return Attribution("n/a")
    if kind not in ATTRIBUTED_KINDS:
        raise ValueError(f"unknown evidence kind: {kind!r}")
    if basis.unknown_reason is not None:
        return Attribution("unknown", (basis.unknown_reason,))
    reasons = list(basis.mixed_reasons)
    if kind in _FILE_KINDS and path is not None and dirty_at_baseline(path, basis.dirty_paths):
        reasons.append("the file was already modified at start")
    if kind == "check_command" and basis.dirty_count > 0:
        reasons.append(f"{_plural(basis.dirty_count, 'file')} already modified at start")
    return Attribution("mixed", tuple(reasons)) if reasons else Attribution("this_session")


# ---------------------------------------------------------------- the context text (§4.1, with D-B3 and D-B4)

SHORT_SHA = 12
_PROBLEM_VERBS = {"timeout": "timed out", "failed": "failed", "unavailable": "could not run", "parse": "gave unexpected output"}


@dataclass(frozen=True)
class WrapContext:
    session_id: str
    baseline: Baseline | None
    facts: GitFacts
    overlaps: tuple[Overlap, ...]
    basis: AttributionBasis
    earlier_wraps: int = 0
    latest_wrap_ms: int | None = None
    checks: checks.ChecksView | None = None
    earlier_items: tuple[OpenItem, ...] = ()  # left open by other sessions in this repository
    own_items: tuple[OpenItem, ...] = ()  # left open by this session's current wrap


def _shown_path(path: str | None) -> str:
    return clean_text(log.shorten_home(path)) if path else "-"


def _time(ms: int) -> str:
    return iso_local(ms)


def _problem_text(code: str) -> str:
    step, _, kind = code.partition(":")
    if step == "workdir":
        return "no working folder"
    return f"git {step} {_PROBLEM_VERBS.get(kind, kind)}"


def unavailable_reason(facts: GitFacts, basis: AttributionBasis, steps: Sequence[str]) -> str:
    """Why a git fact is missing: its own step's problem, else rule 1's reason, else any problem."""
    own = [p for p in facts.problems if p.partition(":")[0] in steps]
    if own:
        return _problem_text(own[0])
    if basis.unknown_reason is not None:
        return basis.unknown_reason
    if facts.problems:
        return _problem_text(facts.problems[0])
    return "not collected"


def _unavailable(ctx: WrapContext, steps: Sequence[str]) -> str:
    return unavailable_reason(ctx.facts, ctx.basis, steps)


def _branch(is_git_repo: bool | None, head_state: str | None, branch: str | None) -> str:
    return clean_text(branch_text(is_git_repo, head_state, branch, has_snapshot=True))


def _head(sha: str | None) -> str:
    return clean_text(sha[:SHORT_SHA]) if sha else "none"


def _dirty_text(count: int | None) -> str:
    if count is None:
        return "files modified at start unknown"
    if count == 0:
        return "no files modified at start"
    return f"{_plural(count, 'file')} modified at start"


def _baseline_lines(ctx: WrapContext) -> list[str]:
    base = ctx.baseline
    if base is None:
        return ["Baseline: none recorded. Only file_exists checks and the user's answers are possible; "
                "no claim can be verified."]
    snapshot = "partial snapshot" if base.capture_quality == "partial" else "full snapshot"
    lines = [f"Baseline: {_time(base.occurred_ms)}, {clean_text(base.source or 'unknown source')}, {snapshot}"]
    if base.is_git_repo:
        lines.append(f"  branch {_branch(True, base.head_state, base.branch)}, HEAD {_head(base.head_sha)}, "
                     f"{_dirty_text(base.dirty_count)}")
    elif base.is_git_repo is False:
        lines.append("  not a git repository")
    else:
        lines.append("  git facts not recorded")
    if base.earlier_conversation_starts:
        starts = _plural(base.earlier_conversation_starts, "earlier conversation start")
        lines.append(f"  This session id had {starts}; only the latest counts.")
    basis = ctx.basis
    if basis.unknown_reason is not None:
        lines.append(f"  Git evidence: unknown ({basis.unknown_reason}). No claim can be verified; "
                     "file_exists checks and the user's answers still work.")
    elif basis.mixed_reasons:
        lines.append(f"  Git evidence: mixed ({'; '.join(basis.mixed_reasons)}). Mixed evidence alone can't verify a claim.")
    elif basis.dirty_count > 0:
        lines.append("  Git evidence: this_session, but mixed for files marked (already modified at start) "
                     "and for check commands.")
    else:
        lines.append("  Git evidence: this_session.")
    return lines


def _now_lines(ctx: WrapContext) -> list[str]:
    f = ctx.facts
    if f.is_git_repo is False:
        return [f"Now: not a git repository ({_shown_path(f.workdir)})"]
    if f.is_git_repo is None:
        return [f"Now: unknown ({_unavailable(ctx, ('workdir', 'rev-parse'))})"]
    if f.head_state is None:
        return [f"Now: branch and HEAD unknown ({_unavailable(ctx, ('status',))})"]
    line = f"Now: branch {_branch(True, f.head_state, f.branch)}, HEAD {_head(f.head_sha)}"
    if f.same_worktree is False:
        line += f", worktree {_shown_path(f.worktree)}"
    return [line]


def _commit_lines(ctx: WrapContext) -> list[str]:
    f = ctx.facts
    header = "Commits since the baseline:"
    if f.commits is None:
        return [f"{header} not available ({_unavailable(ctx, ('log',))})"]
    if not f.commits:
        return [f"{header} none"]
    total = f"more than {f.commits_total}" if f.commits_capped else str(f.commits_total)
    lines = [f"{header} {total}"]
    lines += [f"  {c.sha[:SHORT_SHA]}  {clean_text(c.subject)}" for c in f.commits[:COMMITS_SHOWN]]
    rest = f.commits_total - COMMITS_SHOWN
    if rest > 0:
        lines.append(f"  … and more than {rest} more" if f.commits_capped else f"  … and {rest} more")
    return lines


def _change_lines(ctx: WrapContext) -> list[str]:
    f = ctx.facts
    header = "Changed files since the baseline:"
    if f.changes is None:
        return [f"{header} not available ({_unavailable(ctx, ('diff', 'status'))})"]
    if not f.changes:
        return [f"{header} none"]
    dirty = ctx.basis.dirty_paths
    lines = [f"{header} {len(f.changes)}"]
    for c in f.changes[:CHANGES_SHOWN]:
        line = f"  {c.status:<9}  {clean_text(c.path)}"
        if c.orig:
            line += f" (from {clean_text(c.orig)})"
        if dirty_at_baseline(c.path, dirty) or (c.orig is not None and dirty_at_baseline(c.orig, dirty)):
            line += "  (already modified at start)"
        lines.append(line)
    rest = len(f.changes) - CHANGES_SHOWN
    if rest > 0:
        lines.append(f"  … and {rest} more")
    return lines


def _overlap_lines(ctx: WrapContext) -> list[str]:
    header = "Overlapping sessions:"
    if ctx.baseline is None:
        return [f"{header} not available (no baseline)"]
    if not ctx.overlaps:
        return [f"{header} none"]
    lines = [f"{header} {len(ctx.overlaps)}"]
    for o in ctx.overlaps:
        lines.append(f"  {clean_text(o.session_id[:8])}  {clean_text(o.run_kind)}  {_shown_path(o.folder)}  "
                     f"{_time(o.first_ms)} to {_time(o.last_ms)}")
    return lines


def _checks_lines(ctx: WrapContext) -> list[str]:
    """§4.1 item 7: what checks.toml offers this repository; nothing here runs a command."""
    view = ctx.checks
    if view is None:
        return ["Checks: not available (not collected)"]
    why = checks.unavailable_reason(view)
    if why is not None:
        if view.status in ("absent", "no_entry"):
            return [f"Checks: none ({why})"]
        return [f"Checks: not available ({clean_text(why)}); no check commands will run in this wrap"]
    if not view.checks:
        return ["Checks: none (the entry for this repository in checks.toml lists no checks)"]
    lines = [f"Checks: {len(view.checks)} from checks.toml"]
    lines += [f"  {clean_text(c.name)} (timeout {c.timeout_s} s)" for c in view.checks]
    return lines


def no_repository_reason(facts: GitFacts, basis: AttributionBasis) -> str | None:
    """Why this folder's open items can't be looked up, or None if they can (docs/M3.md §4.2)."""
    if facts.is_git_repo is False:
        return "not a git repository"
    if facts.git_common_dir is None and facts.repo_root is None:
        return unavailable_reason(facts, basis, ("workdir", "rev-parse"))
    return None


def _item_text(item: OpenItem) -> str:
    return clean_text(item.claim) + (f" (note: {clean_text(item.note)})" if item.note else "")


def _earlier_item_lines(ctx: WrapContext) -> list[str]:
    header = "Open items from earlier sessions in this repository:"
    why = no_repository_reason(ctx.facts, ctx.basis)
    if why is not None:
        return [f"{header} not available ({why})"]
    if not ctx.earlier_items:
        return [f"{header} none"]
    lines = [f"{header} {len(ctx.earlier_items)}"]
    lines += [f"  {i.item_id}  {i.label:<6}  {_time(i.wrapped_ms)}  {_item_text(i)}" for i in ctx.earlier_items[:ITEMS_SHOWN]]
    rest = len(ctx.earlier_items) - ITEMS_SHOWN
    if rest > 0:
        lines.append(f"  … and {rest} more: session-ledger tasks --open --repo .")
    return lines


def _own_item_lines(ctx: WrapContext) -> list[str]:
    """No ids here: this session can't close its own items, only state them again."""
    if not ctx.own_items:
        return []
    return [
        f"Items this session's current wrap left open or failed: {len(ctx.own_items)}",
        *(f"  {i.label:<6}  {_item_text(i)}" for i in ctx.own_items),
        "  Saving a new wrap replaces that wrap: state again any of these that still holds.",
    ]


def format_context(ctx: WrapContext) -> str:
    """The text `wrap context` prints (§4.1 items 1-8, then docs/M3.md §4.2's open items)."""
    lines = [f"Session: {ctx.session_id} (matches this session)"]
    lines += _baseline_lines(ctx)
    lines += _now_lines(ctx)
    lines += _commit_lines(ctx)
    lines += _change_lines(ctx)
    lines += _overlap_lines(ctx)
    lines += _checks_lines(ctx)
    if ctx.earlier_wraps and ctx.latest_wrap_ms is not None:
        lines.append(f"Earlier wraps of this session: {ctx.earlier_wraps}, latest {_time(ctx.latest_wrap_ms)}")
    else:
        lines.append("Earlier wraps of this session: none")
    lines += _earlier_item_lines(ctx)
    lines += _own_item_lines(ctx)
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- the `wrap context` command (§4.1, §2)

STOP_IDENTIFY = "Stop: /wrap can't identify this session."
STOP_LEDGER = "Stop: /wrap can't read the ledger; tell the user."
STOP_FAILED = "Stop: /wrap failed; tell the user."


class _UsageError(Exception):
    pass


class _HelpShown(Exception):
    pass


def _context_parser():  # -> argparse.ArgumentParser
    import argparse

    from session_ledger.cli import WRAP_CONTEXT_HELP, add_wrap_session_arguments

    class Parser(argparse.ArgumentParser):
        """Never exits and never writes to stderr: `wrap context` must exit 0 (§2)."""

        def error(self, message: str):  # type: ignore[override]
            raise _UsageError(message)

        def exit(self, status: int = 0, message: str | None = None):  # type: ignore[override]
            if message:
                raise _UsageError(message.strip())
            raise _HelpShown()

    parser = Parser(prog="session-ledger wrap context", description=WRAP_CONTEXT_HELP)
    add_wrap_session_arguments(parser)
    return parser


def error_line(message: str, stop: str) -> str:
    """The one line `wrap context` prints on failure; the skill stops when it sees it."""
    text = clean_text(" ".join(message.split()))
    if text and text[-1] not in ".!?":
        text += "."
    return f"wrap-context-error: {text} {stop}\n"


def _write(text: str) -> None:
    """Write UTF-8 to stdout whatever the locale; a closed stdout is not an error."""
    try:
        sys.stdout.flush()
        sys.stdout.buffer.write(text.encode("utf-8", "backslashreplace"))
        sys.stdout.flush()
    except (OSError, ValueError, AttributeError):
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, 1)
            os.close(devnull)
        except OSError:
            pass


def _earlier_wraps(conn: sqlite3.Connection, session_id: str) -> tuple[int, int | None]:
    with db.mapped():
        row = conn.execute("SELECT count(*), max(created_ms) FROM wraps WHERE session_id = ?", (session_id,)).fetchone()
    return int(row[0]), None if row[1] is None else int(row[1])


def _cwd() -> str | None:
    try:
        return os.getcwd()
    except OSError:
        return None


def build_context(session_id: str, conn: sqlite3.Connection, at_ms: int) -> tuple[Baseline | None, tuple[Overlap, ...], int, int | None]:
    baseline = find_baseline(conn, session_id, at_ms)
    overlaps = tuple(find_overlapping(conn, baseline, session_id, at_ms)) if baseline is not None else ()
    wraps, latest = _earlier_wraps(conn, session_id)
    return baseline, overlaps, wraps, latest


def read_items(db_path: Path, facts: GitFacts, session_id: str) -> tuple[list[OpenItem], list[OpenItem]]:
    """The repository's open items, and those of this session's current wrap.

    It opens the ledger again for a moment, so that it isn't held open while git runs.
    """
    conn = db.open_query_only(db_path, busy_timeout_ms=CLI_BUSY_TIMEOUT_MS)
    try:
        found = open_items(conn, git_common_dir=facts.git_common_dir, repo_root=facts.repo_root)
        return found, session_items(conn, session_id)
    finally:
        conn.close()


def context_main(argv: Sequence[str]) -> int:
    """`session-ledger wrap context --session ID`: always exit 0, never write to stderr (§2, M2-CP0 B7)."""
    started = time.monotonic_ns()
    try:
        log.configure(resolve_paths().log, "wrap-context")
        try:
            opts = _context_parser().parse_args(list(argv))
        except _HelpShown:
            return 0
        except _UsageError as exc:
            raise SessionCheckError("usage", f"invalid arguments ({exc})") from None
        paths = resolve_paths(data_dir=opts.data_dir, db=opts.db)
        log.configure(paths.log, "wrap-context")
        session_id = check_session(opts.session, os.environ)
        log.set_session(session_id)
        at_ms = now_ms()
        conn = db.connect(paths.db, busy_timeout_ms=CLI_BUSY_TIMEOUT_MS)
        try:
            spool.ingest_pending(conn, paths.spool_dir)
            baseline, overlaps, wraps, latest = build_context(session_id, conn, at_ms)
        finally:
            conn.close()
        workdir = gitsnap.choose_workdir(os.environ.get("CLAUDE_PROJECT_DIR"), _cwd())
        facts = collect_git_facts(workdir, baseline)
        basis = attribution_basis(baseline, facts, overlaps)
        found = checks.load_checks(paths.checks_file, baseline.occurred_ms if baseline is not None else None)
        view = checks.checks_for(found, facts.worktree, facts.repo_root)
        found, own = read_items(paths.db, facts, session_id)
        earlier = tuple(i for i in found if i.session_id != session_id)
        _write(format_context(WrapContext(session_id, baseline, facts, overlaps, basis, wraps, latest, view,
                                          earlier, tuple(own))))
        commits = "-" if facts.commits is None else facts.commits_total
        changes = "-" if facts.changes is None else len(facts.changes)
        log.info(
            "wrap_context",
            f"baseline={'yes' if baseline else 'no'} commits={commits} changes={changes} overlaps={len(overlaps)} "
            f"problems={','.join(facts.problems) or '-'} checks={view.status} "
            f"earlier_items={len(earlier)} own_items={len(own)} "
            f"ms={(time.monotonic_ns() - started) // 1_000_000}",
        )
    except SessionCheckError as exc:
        log.warn("wrap_context_refused", exc.code)
        _write(error_line(str(exc), STOP_IDENTIFY))
    except db.SchemaTooNewError as exc:
        log.error("wrap_context_failed", log.describe_exception(exc))
        _write(error_line(f"the ledger database is newer than this session-ledger (schema too new: {exc})", STOP_LEDGER))
    except db.LedgerDBError as exc:
        log.error("wrap_context_failed", log.describe_exception(exc))
        _write(error_line(f"cannot open the ledger database: {log.shorten_home(str(exc))}", STOP_LEDGER))
    except BaseException as exc:  # the outermost boundary of a command that must exit 0
        log.error("wrap_context_failed", log.describe_exception(exc))
        _write(error_line(log.describe_exception(exc), STOP_FAILED))
    return 0
