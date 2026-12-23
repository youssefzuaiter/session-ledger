"""CP-B git snapshot tests (T20–T26, T69) on real temporary repositories."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from gitrepo import UNSET, GitShim, commit_all, git, git_out, make_repo, make_worktree
from helpers import ROOM

from session_ledger import log
from session_ledger.config import GIT_BUDGET_END_MS, GIT_BUDGET_NOTE_MS, GIT_BUDGET_START_MS
from session_ledger.deadline import Deadline
from session_ledger.gitsnap import (
    GitStatusParseError,
    choose_workdir,
    locate,
    parse_porcelain_v2,
    resolve_dir,
    snapshot,
)
from session_ledger.hookio import HookInput, parse_payload

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "payloads"
TIMING_SLACK_MS = 150


@pytest.fixture(autouse=True)
def _git_isolation(isolated, monkeypatch: pytest.MonkeyPatch) -> None:
    """The code under test inherits os.environ: keep it off the user's git config and any parent repo."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", os.path.realpath(isolated.root))
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(name, raising=False)


def _snap(workdir: Path | None, total_ms: int = 800, step_ms: int = GIT_BUDGET_START_MS):
    return snapshot(workdir, Deadline(total_ms), step_ms)


def _real(path: Path) -> str:
    return os.path.realpath(path)


# ------------------------------------------------------------------ test shim


def test_shim_warmup_records_no_call(git_shim: GitShim) -> None:
    """write_shim runs the new shim once, so macOS's first-run check is paid before any timed
    step; that warm-up run must leave no recorded call (and must not reach the real git)."""
    assert git_shim.calls() == []
    assert not git_shim.record_path.exists()


# ------------------------------------------------------------------ T20


def test_t20_non_git_directory_is_complete(isolated, git_shim: GitShim) -> None:
    plain = isolated.root / "plain"
    plain.mkdir()
    snap = _snap(plain)
    assert snap.is_git_repo is False
    assert (snap.quality, snap.missing_fields) == ("complete", ())
    assert (snap.worktree_path, snap.repo_root, snap.head_sha, snap.dirty_count) == (None, None, None, None)
    assert [c.argv[3] for c in git_shim.calls()] == ["rev-parse"]


# ------------------------------------------------------------------ T21


def test_t21_branch_head_and_all_entry_types(repo: Path) -> None:
    (repo / "a b.txt").write_text("one\n")
    (repo / "old name.txt").write_text("rename me\n")
    (repo / "conflict.txt").write_text("base\n")
    commit_all(repo, "base")
    git(repo, "checkout", "-q", "-b", "other")
    (repo / "conflict.txt").write_text("other side\n")
    commit_all(repo, "other")
    git(repo, "checkout", "-q", "main")
    (repo / "conflict.txt").write_text("main side\n")
    commit_all(repo, "main")
    assert git(repo, "merge", "-q", "other", check=False).returncode != 0  # leaves conflict.txt unmerged
    git(repo, "mv", "old name.txt", "new name.txt")
    (repo / "a b.txt").write_text("two\n")
    (repo / "new\nline.txt").write_text("untracked\n")

    snap = _snap(repo)
    assert (snap.quality, snap.is_git_repo) == ("complete", True)
    assert (snap.branch, snap.head_state) == ("main", "branch")
    assert snap.head_sha == git_out(repo, "rev-parse", "HEAD")
    assert snap.worktree_path == _real(repo)
    assert (snap.git_common_dir, snap.repo_root) == (_real(repo / ".git"), _real(repo))
    assert snap.dirty_count == 4 and snap.dirty_truncated is False
    assert sorted(snap.dirty_files, key=lambda e: e["path"]) == [
        {"xy": ".M", "path": "a b.txt", "orig": None},
        {"xy": "UU", "path": "conflict.txt", "orig": None},
        {"xy": "??", "path": "new\nline.txt", "orig": None},
        {"xy": "R.", "path": "new name.txt", "orig": "old name.txt"},
    ]


def test_t21_clean_repo_from_a_subdirectory(repo: Path) -> None:
    sub = repo / "pkg" / "deep"
    sub.mkdir(parents=True)
    (sub / "x.py").write_text("x = 1\n")
    commit_all(repo, "sub")
    snap = _snap(sub)
    assert snap.quality == "complete"
    assert (snap.worktree_path, snap.repo_root, snap.git_common_dir) == (_real(repo), _real(repo), _real(repo / ".git"))
    assert (snap.dirty_count, snap.dirty_files) == (0, ())


# ------------------------------------------------------------------ T22


def test_t22_detached_head(repo: Path) -> None:
    git(repo, "checkout", "-q", "--detach")
    snap = _snap(repo)
    assert (snap.head_state, snap.branch, snap.quality) == ("detached", None, "complete")
    assert snap.head_sha == git_out(repo, "rev-parse", "HEAD")


def test_t22_unborn_branch(isolated) -> None:
    fresh = make_repo(isolated.root / "fresh", commit=False)
    (fresh / "draft.txt").write_text("x\n")
    snap = _snap(fresh)
    assert (snap.head_state, snap.head_sha, snap.branch, snap.quality) == ("unborn", None, "main", "complete")
    assert snap.dirty_count == 1 and snap.dirty_files == ({"xy": "??", "path": "draft.txt", "orig": None},)


# ------------------------------------------------------------------ T23


def test_t23_two_worktrees_share_repo_root(repo: Path, isolated) -> None:
    wt = isolated.root / "wt"
    git(repo, "worktree", "add", "-q", "-b", "feat", str(wt))
    main_snap, wt_snap = _snap(repo), _snap(wt)
    assert main_snap.quality == wt_snap.quality == "complete"
    assert main_snap.repo_root == wt_snap.repo_root == _real(repo)
    assert main_snap.git_common_dir == wt_snap.git_common_dir == _real(repo / ".git")
    assert (main_snap.worktree_path, wt_snap.worktree_path) == (_real(repo), _real(wt))
    assert (main_snap.branch, wt_snap.branch) == ("main", "feat")


def test_nonstandard_common_dir_is_kept_and_logged(isolated) -> None:
    log_path = isolated.root / "git.log"
    log.configure(log_path, "capture-start")
    work, gitdir = isolated.root / "work", isolated.root / "separate-gitdir"
    work.mkdir()
    git(work, "init", "-q", "-b", "main", f"--separate-git-dir={gitdir}")
    snap = _snap(work)
    assert snap.quality == "complete"
    assert snap.git_common_dir == snap.repo_root == _real(gitdir)
    assert snap.worktree_path == _real(work)
    assert "nonstandard_common_dir" in log_path.read_text()


# ------------------------------------------------------------------ T24


def test_t24_slow_status_keeps_rev_parse_data(repo: Path, git_shim: GitShim, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHIM_SLEEP_ON", "status")
    started = time.monotonic()
    snap = _snap(repo, total_ms=800, step_ms=GIT_BUDGET_START_MS)
    elapsed_ms = (time.monotonic() - started) * 1000
    assert elapsed_ms <= (GIT_BUDGET_START_MS + TIMING_SLACK_MS) * ROOM, elapsed_ms
    assert (snap.quality, snap.missing_fields) == ("partial", ("git_status",))
    assert (snap.is_git_repo, snap.worktree_path, snap.repo_root) == (True, _real(repo), _real(repo))
    assert snap.git_common_dir == _real(repo / ".git")
    assert (snap.head_sha, snap.branch, snap.head_state, snap.dirty_count, snap.dirty_files) == (None,) * 5


def test_t24_slow_rev_parse(repo: Path, git_shim: GitShim, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHIM_SLEEP_ON", "rev-parse")
    started = time.monotonic()
    snap = _snap(repo, total_ms=1100, step_ms=GIT_BUDGET_END_MS)
    elapsed_ms = (time.monotonic() - started) * 1000
    assert elapsed_ms <= (GIT_BUDGET_END_MS + TIMING_SLACK_MS) * ROOM, elapsed_ms
    assert (snap.quality, snap.missing_fields, snap.is_git_repo) == ("partial", ("git_rev_parse", "git_status"), None)
    assert [c.argv[3] for c in git_shim.calls()] == ["rev-parse"]  # status never started


def test_t24_git_budget_is_capped_by_the_deadline(repo: Path, git_shim: GitShim, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHIM_SLEEP_ON", "status")
    started = time.monotonic()
    snap = snapshot(repo, Deadline(450), GIT_BUDGET_START_MS)  # min(400, 450 - 150) = 300
    elapsed_ms = (time.monotonic() - started) * 1000
    assert elapsed_ms <= (300 + TIMING_SLACK_MS) * ROOM, elapsed_ms
    assert snap.missing_fields == ("git_status",)


def test_t24_no_budget_left_skips_git(repo: Path, git_shim: GitShim) -> None:
    snap = snapshot(repo, Deadline(100), GIT_BUDGET_START_MS)  # 100 - 150 reserve -> 0
    assert (snap.quality, snap.missing_fields) == ("partial", ("git_rev_parse", "git_status"))
    assert git_shim.calls() == []


def test_failing_status_keeps_rev_parse_data(repo: Path, git_shim: GitShim, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHIM_FAIL_ON", "status")
    snap = _snap(repo)
    assert (snap.missing_fields, snap.worktree_path) == (("git_status",), _real(repo))


def test_rev_parse_failure_other_than_not_a_repo(repo: Path) -> None:
    snap = _snap(repo / ".git")  # inside the git dir: no work tree
    assert (snap.quality, snap.missing_fields, snap.is_git_repo) == ("partial", ("git_rev_parse", "git_status"), None)


def test_git_not_found(repo: Path, isolated) -> None:
    empty_bin = isolated.root / "empty-bin"
    empty_bin.mkdir()
    snap = snapshot(repo, Deadline(800), GIT_BUDGET_START_MS, env={"PATH": str(empty_bin)})
    assert (snap.missing_fields, snap.is_git_repo) == (("git_rev_parse", "git_status"), None)


# ------------------------------------------------------------------ T25


def test_t25_no_optional_locks_flag_and_env_on_every_call(repo: Path, git_shim: GitShim) -> None:
    snap = _snap(repo)
    assert snap.quality == "complete"
    calls = git_shim.calls()
    assert [c.argv for c in calls] == [
        ("-C", str(repo), "--no-optional-locks", "rev-parse", "--show-toplevel", "--git-common-dir"),
        ("-C", str(repo), "--no-optional-locks", "status", "--porcelain=v2", "--branch", "-z", "--untracked-files=normal"),
    ]
    for call in calls:
        assert call.env == {"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "GIT_DIR": UNSET,
                            "GIT_NO_LAZY_FETCH": UNSET}


def _make_index_stale(repo: Path) -> os.stat_result:
    (repo / "tracked.txt").write_text("same content\n")
    commit_all(repo, "tracked")
    os.utime(repo / "tracked.txt", (946_684_800, 946_684_800))  # same bytes, different stat
    return os.stat(repo / ".git" / "index")


def test_t25_snapshot_never_rewrites_the_index(repo: Path, isolated) -> None:
    before = _make_index_stale(repo)
    snap = _snap(repo)
    after = os.stat(repo / ".git" / "index")
    assert snap.quality == "complete" and snap.dirty_count == 0
    assert (after.st_ino, after.st_mtime_ns, after.st_size) == (before.st_ino, before.st_mtime_ns, before.st_size)
    assert not (repo / ".git" / "index.lock").exists()

    # Control: a plain `git status` in the same state does rewrite the index,
    # so the assertions above can fail.
    control = make_repo(isolated.root / "control")
    control_before = _make_index_stale(control)
    git(control, "status", "--porcelain")
    control_after = os.stat(control / ".git" / "index")
    assert (control_after.st_ino, control_after.st_mtime_ns) != (control_before.st_ino, control_before.st_mtime_ns)


def test_t25_exported_git_dir_does_not_redirect_the_snapshot(
    repo: Path, isolated, git_shim: GitShim, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = make_repo(isolated.root / "other")
    git(other, "checkout", "-q", "-b", "elsewhere")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    snap = _snap(repo)
    assert (snap.worktree_path, snap.branch, snap.repo_root) == (_real(repo), "main", _real(repo))
    assert all(c.env["GIT_DIR"] == UNSET for c in git_shim.calls())


# ------------------------------------------------------------------ T26


def test_t26_dirty_list_is_capped_with_true_count(repo: Path) -> None:
    for i in range(600):
        (repo / f"untracked-{i:04d}.txt").write_text("x")
    snap = _snap(repo, total_ms=5000, step_ms=4000)
    assert snap.quality == "complete"
    assert (snap.dirty_count, len(snap.dirty_files), snap.dirty_truncated) == (600, 500, True)
    assert json.dumps(snap.dirty_files[0]) == '{"xy": "??", "path": "untracked-0000.txt", "orig": null}'


# ------------------------------------------------------------------ T69


def _fixture_in_home(name: str, home: Path) -> HookInput:
    data = (FIXTURES / name).read_bytes().replace(b"/Users/USER", str(home).encode())
    got = parse_payload(data)
    assert isinstance(got, HookInput)
    return got


def _scratch_with_worktree(home: Path, worktree_cwd: str, *, keep: bool) -> Path:
    scratch = make_repo(home / "ledger-scratch")
    worktree = Path(worktree_cwd)
    git(scratch, "worktree", "add", "-q", "-b", f"worktree-{worktree.name}", str(worktree))
    if not keep:
        git(scratch, "worktree", "remove", str(worktree))
    return scratch


def test_t69_kept_worktree_is_snapshotted_not_the_end_cwd(isolated, git_shim: GitShim) -> None:
    start = _fixture_in_home("s11a2-start-startup-worktree.json", isolated.home)
    end = _fixture_in_home("s11a2-end-prompt-input-exit-worktree-kept.json", isolated.home)
    assert start.cwd != end.cwd
    scratch = _scratch_with_worktree(isolated.home, start.cwd, keep=True)
    assert end.cwd == str(scratch)
    project_dir = start.cwd  # $CLAUDE_PROJECT_DIR named the worktree at both events

    workdir = choose_workdir(project_dir, end.cwd)
    assert workdir == Path(_real(Path(project_dir)))
    snap = _snap(workdir, total_ms=1100, step_ms=GIT_BUDGET_END_MS)
    assert snap.quality == "complete"
    assert (snap.worktree_path, snap.branch) == (_real(Path(project_dir)), "worktree-s11k")
    assert snap.repo_root == _real(scratch)
    assert all(c.argv[1] == str(workdir) for c in git_shim.calls())


def test_t69_removed_worktree_skips_git(isolated, git_shim: GitShim) -> None:
    start = _fixture_in_home("s11a-start-startup-worktree.json", isolated.home)
    end = _fixture_in_home("s11a-end-prompt-input-exit-worktree-removed.json", isolated.home)
    scratch = _scratch_with_worktree(isolated.home, start.cwd, keep=False)
    assert end.cwd == str(scratch) and scratch.is_dir()
    assert not Path(start.cwd).exists()

    workdir = choose_workdir(start.cwd, end.cwd)  # no fallback to the existing main checkout
    assert workdir is None
    snap = _snap(workdir, total_ms=1100, step_ms=GIT_BUDGET_END_MS)
    assert (snap.quality, snap.missing_fields, snap.is_git_repo) == ("partial", ("git_snapshot",), None)
    assert git_shim.calls() == []


def test_choose_workdir_rules(isolated) -> None:
    a, b = isolated.root / "a", isolated.root / "b"
    a.mkdir()
    b.mkdir()
    link = isolated.root / "link-to-a"
    link.symlink_to(a)
    assert choose_workdir(str(a), str(b)) == Path(_real(a))
    assert choose_workdir(None, str(b)) == Path(_real(b))
    assert choose_workdir("", str(b)) == Path(_real(b))  # empty counts as unset
    assert choose_workdir(str(link), None) == Path(_real(a))
    assert choose_workdir(str(isolated.root / "gone"), str(b)) is None
    assert choose_workdir(None, None) is None
    assert choose_workdir(None, "") is None
    (isolated.root / "file").write_text("")
    assert choose_workdir(str(isolated.root / "file"), None) is None
    assert resolve_dir("") is None and resolve_dir(None) is None
    assert resolve_dir(str(link)) == _real(a)


def test_snapshot_without_workdir_runs_no_git(git_shim: GitShim) -> None:
    snap = _snap(None)
    assert (snap.quality, snap.missing_fields) == ("partial", ("git_snapshot",))
    assert git_shim.calls() == []


# ------------------------------------------------------------------ parser


OID = b"0123456789abcdef0123456789abcdef01234567"
TYPE1 = b"1 .M N... 100644 100644 100644 " + OID + b" " + OID + b" dir/a file.txt"
TYPE2 = b"2 R. N... 100644 100644 100644 " + OID + b" " + OID + b" R100 new name"
UNMERGED = b"u UU N... 100644 100644 100644 100644 " + OID + b" " + OID + b" " + OID + b" both.txt"


def _z(*records: bytes) -> bytes:
    return b"\0".join(records) + b"\0"


def test_parser_headers_in_any_order_and_unknown_headers_ignored() -> None:
    out = _z(b"# branch.head feature/x", b"# stash 2", b"# branch.upstream origin/x", b"# branch.ab +1 -2", b"# branch.oid " + OID)
    info = parse_porcelain_v2(out)
    assert (info.head_sha, info.branch, info.head_state, info.dirty_count) == (OID.decode(), "feature/x", "branch", 0)


def test_parser_all_record_types() -> None:
    out = _z(b"# branch.oid (initial)", b"# branch.head main", TYPE1, TYPE2, b"old\nname", UNMERGED, b"? new file", b"! ignored")
    info = parse_porcelain_v2(out)
    assert (info.head_state, info.head_sha, info.branch) == ("unborn", None, "main")
    assert info.dirty_files == (
        {"xy": ".M", "path": "dir/a file.txt", "orig": None},
        {"xy": "R.", "path": "new name", "orig": "old\nname"},
        {"xy": "UU", "path": "both.txt", "orig": None},
        {"xy": "??", "path": "new file", "orig": None},
    )
    assert info.dirty_count == 4


def test_parser_cap_and_detached() -> None:
    out = _z(b"# branch.oid " + OID, b"# branch.head (detached)", b"? a", b"? b", b"? c")
    info = parse_porcelain_v2(out, cap=2)
    assert (info.head_state, info.branch) == ("detached", None)
    assert (info.dirty_count, len(info.dirty_files), info.dirty_truncated) == (3, 2, True)


def test_parser_non_utf8_path_round_trips() -> None:
    raw = b"caf\xe9.txt"
    info = parse_porcelain_v2(_z(b"# branch.oid " + OID, b"# branch.head main", b"? " + raw))
    assert os.fsencode(info.dirty_files[0]["path"]) == raw


@pytest.mark.parametrize(
    "out",
    [
        _z(b"# branch.oid " + OID, b"# branch.head main", TYPE2),  # rename without its orig record
        _z(b"# branch.oid " + OID, b"# branch.head main", b"1 .M N... 100644"),  # short type 1
        _z(b"# branch.oid " + OID, b"# branch.head main", b"X what"),  # unknown type
        _z(b"# branch.oid " + OID, b"? a"),  # missing branch.head
        _z(b"# branch.oid " + OID, b"# branch.head main", b"? "),  # untracked without a path
    ],
    ids=["rename-no-orig", "short-type1", "unknown-type", "no-head-header", "empty-untracked"],
)
def test_parser_rejects_malformed_output(out: bytes) -> None:
    with pytest.raises(GitStatusParseError):
        parse_porcelain_v2(out)


def test_status_parse_error_marks_status_missing(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import session_ledger.gitsnap as gitsnap

    def broken(out: bytes, cap: int = 500):
        raise GitStatusParseError("injected")

    monkeypatch.setattr(gitsnap, "parse_porcelain_v2", broken)
    snap = _snap(repo)
    assert (snap.missing_fields, snap.worktree_path) == (("git_status",), _real(repo))


# ------------------------------------------------------------------ locate (docs/M3.md §2)


def _place(snap) -> tuple:
    return snap.is_git_repo, snap.worktree_path, snap.repo_root, snap.git_common_dir


def test_locate_finds_the_repository_with_one_rev_parse(repo: Path, isolated, git_shim: GitShim) -> None:
    side = make_worktree(repo, isolated.root / "side")
    (repo / "sub").mkdir()
    for folder in (repo, repo / "sub", side):
        before = len(git_shim.calls())
        got = locate(folder, Deadline(5000), 5000)
        assert _place(got) == _place(_snap(folder, total_ms=10_000, step_ms=9000))
        assert (got.missing_fields, got.head_sha, got.dirty_count) == ((), None, None)
        call = git_shim.calls()[before]
        assert call.argv == ("-C", str(folder), "--no-optional-locks", "rev-parse", "--show-toplevel", "--git-common-dir")
        assert (call.env["GIT_OPTIONAL_LOCKS"], call.env["LC_ALL"]) == ("0", "C")
        # locate's one call, then snapshot's rev-parse and status
        assert [c.argv[3] for c in git_shim.calls()[before:]] == ["rev-parse", "rev-parse", "status"]


def test_locate_outside_a_repository(isolated, git_shim: GitShim) -> None:
    plain = isolated.root / "plain"
    plain.mkdir()
    got = locate(plain, Deadline(5000), 5000)
    assert (_place(got), got.missing_fields) == ((False, None, None, None), ())
    assert _place(locate(None, Deadline(5000), 5000)) == (None, None, None, None)
    assert len(git_shim.calls()) == 1


def test_locate_stops_slow_git(repo: Path, git_shim: GitShim, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHIM_SLEEP_ON", "rev-parse")
    started = time.monotonic()
    got = locate(repo, Deadline(600), GIT_BUDGET_NOTE_MS)
    assert (time.monotonic() - started) * 1000 <= (GIT_BUDGET_NOTE_MS + TIMING_SLACK_MS) * ROOM
    assert (got.is_git_repo, got.missing_fields) == (None, ("git_rev_parse",))


def test_locate_logs_only_the_code(repo: Path, isolated, monkeypatch: pytest.MonkeyPatch, git_shim: GitShim) -> None:
    """snapshot logs git's first line, which can name a folder; locate must not (docs/M3.md §2, Privacy)."""
    monkeypatch.setenv("SHIM_FAIL_ON", "rev-parse")
    isolated.paths.data_dir.mkdir()
    log.configure(isolated.paths.log, "test")
    locate(repo, Deadline(5000), 5000)
    _snap(repo, total_ms=10_000, step_ms=9000)
    quiet, full = [line.split(" ", 4)[4] for line in isolated.paths.log.read_text().splitlines()]
    assert quiet == "git_rev_parse_failed"
    assert full == "git_rev_parse_failed exit=128 fatal: shim failure"
