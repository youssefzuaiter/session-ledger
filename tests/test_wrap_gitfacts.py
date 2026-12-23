"""M2-CP-B: git facts since the baseline (docs/M2.md §2, §4.1). Real repositories under tmp_path."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from gitrepo import GitShim, commit_all, git, git_out, make_repo, make_worktree
from wrapbase import baseline_from_repo, make_baseline

from session_ledger import wrapctx
from session_ledger.wrapctx import GIT_TIMEOUT_S, Change, collect_git_facts

ALLOWED_SUBCOMMANDS = {"rev-parse", "status", "cat-file", "diff", "log"}


def _write(repo: Path, name: str, text: str = "x\n") -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _changes(facts) -> list[tuple[str, str, str | None]]:
    assert facts.changes is not None, facts.problems
    return [(c.status, c.path, c.orig) for c in facts.changes]


def test_git_timeout_is_ten_seconds() -> None:
    assert GIT_TIMEOUT_S == 10
    assert collect_git_facts.__kwdefaults__["timeout_s"] == GIT_TIMEOUT_S


# ----------------------------------------------------------------- what it reports


def test_clean_repository(repo: Path) -> None:
    base = baseline_from_repo(repo)
    facts = collect_git_facts(repo, base)
    assert (facts.is_git_repo, facts.same_repository, facts.same_worktree, facts.baseline_head_present) == (
        True, True, True, True,
    )
    assert (facts.head_sha, facts.branch, facts.head_state) == (base.head_sha, "main", "branch")
    assert (facts.commits, facts.commits_total, facts.changes, facts.problems) == ((), 0, (), ())


def test_commits_after_the_baseline_newest_first(repo: Path) -> None:
    base = baseline_from_repo(repo)
    for i in range(3):
        _write(repo, f"f{i}.txt", f"{i}\n")
        commit_all(repo, f"commit {i}")
    facts = collect_git_facts(repo, base)
    assert [c.subject for c in facts.commits] == ["commit 2", "commit 1", "commit 0"]
    assert facts.commits[0].sha == git_out(repo, "rev-parse", "HEAD")
    assert (facts.commits_total, facts.commits_capped) == (3, False)


def test_commits_before_the_baseline_are_not_listed(repo: Path) -> None:
    _write(repo, "early.txt")
    commit_all(repo, "before")
    base = baseline_from_repo(repo)
    git(repo, "commit", "-q", "--allow-empty", "-m", "after")
    assert [c.subject for c in collect_git_facts(repo, base).commits] == ["after"]


def test_commit_scan_is_capped(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wrapctx, "COMMITS_SCAN_MAX", 3)
    base = baseline_from_repo(repo)
    for i in range(5):
        git(repo, "commit", "-q", "--allow-empty", "-m", f"c{i}")
    facts = collect_git_facts(repo, base)
    assert ([c.subject for c in facts.commits], facts.commits_total, facts.commits_capped) == (["c4", "c3", "c2"], 3, True)


def test_long_subjects_are_cut_to_200_characters(repo: Path) -> None:
    base = baseline_from_repo(repo)
    git(repo, "commit", "-q", "--allow-empty", "-m", "s" * 300)
    (commit,) = collect_git_facts(repo, base).commits
    assert commit.subject == "s" * 200


def test_change_statuses(repo: Path) -> None:
    for name in ("a.txt", "b.txt", "c.txt"):
        _write(repo, name, f"content of {name}, long enough to be recognised after a rename\n")
    commit_all(repo, "three files")
    base = baseline_from_repo(repo)
    _write(repo, "a.txt", "changed\n")
    (repo / "b.txt").unlink()
    git(repo, "mv", "c.txt", "c2.txt")
    _write(repo, "d.txt")
    git(repo, "add", "d.txt")
    git(repo, "commit", "-q", "-m", "add d")
    _write(repo, "e.txt")
    git(repo, "add", "e.txt")
    _write(repo, "f.txt")
    assert _changes(collect_git_facts(repo, base)) == [
        ("M", "a.txt", None),
        ("D", "b.txt", None),
        ("R", "c2.txt", "c.txt"),
        ("A", "d.txt", None),
        ("A", "e.txt", None),
        ("untracked", "f.txt", None),
    ]


def test_untracked_files_in_a_new_folder_are_listed_one_by_one(repo: Path) -> None:
    base = baseline_from_repo(repo)
    _write(repo, "newdir/a.txt")
    _write(repo, "newdir/deeper/b.txt")
    assert _changes(collect_git_facts(repo, base)) == [
        ("untracked", "newdir/a.txt", None),
        ("untracked", "newdir/deeper/b.txt", None),
    ]


def test_unusual_paths(repo: Path) -> None:
    base = baseline_from_repo(repo)
    names = ["with space.txt", "ünïcode.txt", "new\nline.txt", "-dash.txt"]
    for name in names:
        _write(repo, name)
    assert [c.path for c in collect_git_facts(repo, base).changes or ()] == sorted(names)


def test_more_than_200_changes_are_all_collected(repo: Path) -> None:
    base = baseline_from_repo(repo)
    for i in range(250):
        _write(repo, f"many/{i:03d}.txt")
    assert len(collect_git_facts(repo, base).changes or ()) == 250


# ----------------------------------------------------------------- the baseline HEAD


def test_baseline_head_gone(repo: Path) -> None:
    base = baseline_from_repo(repo, head_sha="0123456789abcdef0123456789abcdef01234567")
    facts = collect_git_facts(repo, base)
    assert (facts.baseline_head_present, facts.commits, facts.changes, facts.problems) == (False, None, None, ())


@pytest.mark.parametrize("bad", ["--output=/tmp/x", "HEAD", "abc123", ""])
def test_a_baseline_head_that_is_not_a_full_sha_is_never_passed_to_git(repo: Path, git_shim: GitShim, bad: str) -> None:
    base = baseline_from_repo(repo, head_sha=bad)
    git_shim.record_path.unlink(missing_ok=True)
    facts = collect_git_facts(repo, base)
    assert (facts.baseline_head_present, facts.commits, facts.changes) == (None, None, None)
    assert {call.argv[3] for call in git_shim.calls()} == {"rev-parse", "status"}


def test_unborn_at_the_baseline(isolated) -> None:
    repo = make_repo(isolated.root / "fresh", commit=False)
    base = baseline_from_repo(repo)
    assert base.head_sha is None
    _write(repo, "first.txt")
    commit_all(repo, "first")
    facts = collect_git_facts(repo, base)
    assert (facts.baseline_head_present, facts.commits, facts.changes, facts.head_state) == (None, None, None, "branch")


def test_unborn_now_skips_the_log(repo: Path, git_shim: GitShim) -> None:
    base = baseline_from_repo(repo)
    git(repo, "checkout", "-q", "--orphan", "fresh")
    git_shim.record_path.unlink(missing_ok=True)
    facts = collect_git_facts(repo, base)
    assert (facts.head_state, facts.baseline_head_present, facts.commits) == ("unborn", True, ())
    assert "log" not in {call.argv[3] for call in git_shim.calls()}


# ----------------------------------------------------------------- where it runs


def test_not_a_git_repository(isolated, repo: Path) -> None:
    base = baseline_from_repo(repo)
    plain = isolated.root / "plain"
    plain.mkdir()
    facts = collect_git_facts(plain, base)
    assert (facts.is_git_repo, facts.same_repository, facts.baseline_head_present) == (False, False, None)
    assert (facts.commits, facts.changes, facts.problems) == (None, None, ())


def test_a_different_repository(isolated, repo: Path, git_shim: GitShim) -> None:
    base = baseline_from_repo(repo)
    other = make_repo(isolated.root / "other")
    git_shim.record_path.unlink(missing_ok=True)
    facts = collect_git_facts(other, base)
    assert (facts.is_git_repo, facts.same_repository, facts.baseline_head_present) == (True, False, None)
    assert (facts.commits, facts.changes) == (None, None)
    assert {call.argv[3] for call in git_shim.calls()} == {"rev-parse", "status"}


def test_another_worktree_of_the_same_repository(isolated, repo: Path) -> None:
    base = baseline_from_repo(repo)
    wt = make_worktree(repo, isolated.root / "wt")
    _write(wt, "side.txt")
    facts = collect_git_facts(wt, base)
    assert (facts.same_repository, facts.same_worktree, facts.baseline_head_present) == (True, False, True)
    assert facts.worktree == os.path.realpath(wt)
    assert _changes(facts) == [("untracked", "side.txt", None)]


def test_no_workdir() -> None:
    facts = collect_git_facts(None, make_baseline())
    assert (facts.is_git_repo, facts.same_repository, facts.problems) == (None, None, ("workdir:missing",))


def test_a_subfolder_reports_the_whole_repository(repo: Path) -> None:
    base = baseline_from_repo(repo)
    _write(repo, "sub/inner.txt")
    _write(repo, "top.txt")
    facts = collect_git_facts(repo / "sub", base)
    assert facts.worktree == os.path.realpath(repo)
    assert [c.path for c in facts.changes or ()] == ["sub/inner.txt", "top.txt"]


def test_user_git_config_does_not_change_the_facts(repo: Path) -> None:
    _write(repo, "keep.txt", "keep me, I am long enough for rename detection to notice\n")
    commit_all(repo, "keep")
    for key, value in (
        ("color.ui", "always"),
        ("color.diff", "always"),
        ("color.status", "always"),
        ("diff.relative", "true"),
        ("diff.renames", "false"),
        ("diff.external", "/usr/bin/false"),
        ("status.showUntrackedFiles", "no"),
        ("log.decorate", "full"),
        ("format.pretty", "oneline"),
        ("core.quotePath", "true"),
    ):
        git(repo, "config", key, value)
    base = baseline_from_repo(repo)
    git(repo, "mv", "keep.txt", "kept.txt")
    _write(repo, "sub/ünï.txt")
    git(repo, "add", "sub/ünï.txt")
    git(repo, "commit", "-q", "-m", "moved")
    _write(repo, "sub/new.txt")
    facts = collect_git_facts(repo / "sub", base)
    assert _changes(facts) == [
        ("R", "kept.txt", "keep.txt"),
        ("untracked", "sub/new.txt", None),
        ("A", "sub/ünï.txt", None),
    ]
    assert [c.subject for c in facts.commits or ()] == ["moved"]


# ----------------------------------------------------------------- read-only, bounded git


def test_git_calls_are_read_only_and_locked_down(repo: Path, git_shim: GitShim, monkeypatch: pytest.MonkeyPatch) -> None:
    base = baseline_from_repo(repo)
    _write(repo, "a.txt")
    commit_all(repo, "a")
    _write(repo, "b.txt")
    index = repo / ".git" / "index"
    before = (index.read_bytes(), index.stat().st_mtime_ns)
    monkeypatch.setenv("GIT_DIR", str(repo / "elsewhere"))
    git_shim.record_path.unlink(missing_ok=True)
    collect_git_facts(repo, base)
    calls = git_shim.calls()
    assert {call.argv[3] for call in calls} == ALLOWED_SUBCOMMANDS
    for call in calls:
        assert call.argv[:3] == ("-C", str(repo), "--no-optional-locks")
        assert (call.env["GIT_OPTIONAL_LOCKS"], call.env["GIT_TERMINAL_PROMPT"], call.env["GIT_DIR"]) == ("0", "0", "<unset>")
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before
    assert not (repo / ".git" / "index.lock").exists()


def test_slow_git_times_out_and_keeps_the_rest(repo: Path, git_shim: GitShim, monkeypatch: pytest.MonkeyPatch) -> None:
    base = baseline_from_repo(repo)
    git(repo, "commit", "-q", "--allow-empty", "-m", "later")
    monkeypatch.setenv("SHIM_SLEEP_ON", "diff")
    monkeypatch.setenv("SHIM_SLEEP_S", "5")
    started = time.monotonic()
    facts = collect_git_facts(repo, base, timeout_s=1)
    assert time.monotonic() - started < 3
    assert facts.problems == ("diff:timeout",)
    assert (facts.changes, facts.baseline_head_present) == (None, True)
    assert [c.subject for c in facts.commits or ()] == ["later"]


@pytest.mark.parametrize(
    ("step", "expected"),
    [
        ("rev-parse", dict(is_git_repo=None, same_repository=None, commits=None, changes=None)),
        ("status", dict(head_sha=None, branch=None, changes=None, commits=())),
        ("cat-file", dict(baseline_head_present=None, commits=None, changes=None)),
        ("diff", dict(baseline_head_present=True, changes=None, commits=())),
        ("log", dict(baseline_head_present=True, commits=None, changes=())),
    ],
)
def test_a_failing_step_is_recorded_and_its_facts_left_unknown(
    repo: Path, git_shim: GitShim, monkeypatch: pytest.MonkeyPatch, step: str, expected: dict
) -> None:
    base = baseline_from_repo(repo)
    monkeypatch.setenv("SHIM_FAIL_ON", step)
    facts = collect_git_facts(repo, base)
    assert facts.problems == (f"{step}:failed",)
    assert {k: getattr(facts, k) for k in expected} == expected


def test_git_missing_from_path(repo: Path, isolated, monkeypatch: pytest.MonkeyPatch) -> None:
    base = baseline_from_repo(repo)
    empty = isolated.root / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    facts = collect_git_facts(repo, base)
    assert (facts.is_git_repo, facts.problems) == (None, ("rev-parse:unavailable",))


def test_change_is_a_plain_value() -> None:
    assert Change("M", "a.txt") == Change("M", "a.txt", None)
