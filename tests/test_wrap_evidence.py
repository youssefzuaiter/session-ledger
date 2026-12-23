"""Evidence per check kind, with its attribution (docs/M2.md §3.3, §3.4, §4.2, D-C3, D-C4).

Real repositories under tmp_path; the git shim where calls are inspected. Check commands are
only `sys.executable -c …`.
"""

from __future__ import annotations

import dataclasses
import os
import sys
import time
from pathlib import Path

import pytest
from gitrepo import GitShim, commit_all, git, git_out
from wrapbase import baseline_from_repo

from session_ledger import wrapctx
from session_ledger.checks import CheckSpec, ChecksView
from session_ledger.deadline import now_ms
from session_ledger.wrap import CheckRequest, Claim, Row, VerifyInputs, evaluate
from session_ledger.wrapctx import Commit, Overlap, attribution_basis, collect_git_facts

SID = "6a1175e6-5dda-42a6-bbc2-eb269d8f4ef0"
OTHER = "845ead76-8138-4144-b2a7-8661f58db9f3"
VERIFY_SUBCOMMANDS = {"rev-parse", "status", "cat-file", "diff", "log", "merge-base"}


def _write(repo: Path, name: str, text: str = "x\n") -> Path:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _baseline(repo: Path, **over):
    """The baseline M1 records now; its time is now, so files written later are born after it."""
    time.sleep(0.005)
    base = baseline_from_repo(repo, occurred_ms=over.pop("occurred_ms", now_ms()), **over)
    time.sleep(0.005)
    return base


def _vi(workdir: Path, baseline, *, overlaps=(), view: ChecksView | None = None, budget_s: float = 300.0,
        facts=None) -> VerifyInputs:
    facts = collect_git_facts(workdir, baseline) if facts is None else facts
    basis = attribution_basis(baseline, facts, overlaps)
    return VerifyInputs(SID, baseline, facts, tuple(overlaps), basis, view or ChecksView("absent"),
                        time.monotonic() + budget_s)


def _rows(vi: VerifyInputs, *claims: list[tuple[str, str]]) -> tuple[list[Row], list[list[str]], int]:
    return evaluate([Claim(f"claim {i}", tuple(CheckRequest(k, v) for k, v in c)) for i, c in enumerate(claims)], vi)


def _one(vi: VerifyInputs, kind: str, value: str) -> Row:
    rows, _, _ = _rows(vi, [(kind, value)])
    (row,) = rows
    return row


def _overlap() -> Overlap:
    return Overlap(OTHER, "headless", "/r", now_ms(), now_ms())


def _py(code: str, name: str = "t", timeout_s: int = 60) -> CheckSpec:
    return CheckSpec(name, (sys.executable, "-c", code), timeout_s)


def _used(*specs: CheckSpec) -> ChecksView:
    return ChecksView("used", "ab" * 32, None, specs)


BIRTHTIME = hasattr(os.stat_result, "st_birthtime")


# ---------------------------------------------------------------- paths


def test_file_exists(repo: Path) -> None:
    vi = _vi(repo, _baseline(repo))
    row = _one(vi, "file_exists", "README")
    assert (row.result, row.attribution, row.detail, row.summary) == ("pass", "n/a", {"exists": True}, "exists")
    row = _one(vi, "file_exists", "missing.txt")
    assert (row.result, row.detail, row.summary) == ("fail", {"exists": False}, "does not exist")


@pytest.mark.parametrize("raw", ["README", "./README", "sub/../README", "README/"])
def test_relative_paths_are_normalised(repo: Path, raw: str) -> None:
    row = _one(_vi(repo, _baseline(repo)), "file_exists", raw)
    assert (row.target, row.result) == ("README", "pass")


def test_an_absolute_path_inside_the_worktree_is_made_relative(repo: Path, isolated) -> None:
    vi = _vi(repo, _baseline(repo))
    assert _one(vi, "file_exists", str(repo / "README")).target == "README"
    link = isolated.root / "link"
    link.symlink_to(repo)
    assert _one(vi, "file_exists", str(link / "README")).target == "README"


@pytest.mark.parametrize("raw", ["../outside.txt", "a/../../outside.txt", "/etc/hosts", "..", ".", "/"])
def test_paths_outside_the_worktree_are_skipped(repo: Path, raw: str) -> None:
    for kind in ("file_exists", "file_created", "file_changed"):
        row = _one(_vi(repo, _baseline(repo)), kind, raw)
        assert row.result == "skipped" and row.target == raw
        assert "outside the worktree" in row.summary or "worktree root" in row.summary


def test_outside_git_the_working_folder_is_the_base(isolated) -> None:
    folder = isolated.root / "plain"
    folder.mkdir()
    (folder / "notes.md").write_text("n\n")
    vi = _vi(folder, None)
    assert _one(vi, "file_exists", "notes.md").result == "pass"
    created = _one(vi, "file_created", "notes.md")
    assert (created.result, created.attribution) == ("skipped", "unknown")
    assert created.summary == "not checked: no baseline recorded for this session"


# ---------------------------------------------------------------- file_created


def test_a_new_file_is_created(repo: Path) -> None:
    vi_base = _baseline(repo)
    _write(repo, "new.txt")
    _write(repo, "committed.txt")
    git(repo, "add", "committed.txt")
    git(repo, "commit", "-q", "-m", "c")
    vi = _vi(repo, vi_base)
    for name in ("new.txt", "committed.txt"):
        row = _one(vi, "file_created", name)
        assert (row.result, row.attribution, row.summary) == ("pass", "this_session", "created since the baseline")
        assert row.detail == {"in_baseline_commit": False, "dirty_at_baseline": False, "exists_now": True,
                              "born_before_baseline": False if BIRTHTIME else None}


def test_a_file_in_the_baseline_commit_was_not_created(repo: Path) -> None:
    row = _one(_vi(repo, _baseline(repo)), "file_created", "README")
    assert (row.result, row.summary) == ("fail", "was already in the baseline's commit")
    assert row.detail["in_baseline_commit"] is True


def test_a_missing_file_was_not_created(repo: Path) -> None:
    row = _one(_vi(repo, _baseline(repo)), "file_created", "ghost.txt")
    assert (row.result, row.summary, row.detail["exists_now"]) == ("fail", "does not exist now", False)


def test_an_ignored_file_created_after_the_baseline(repo: Path) -> None:
    _write(repo, ".gitignore", "*.local\n")
    commit_all(repo, "ignore")
    base = _baseline(repo)
    _write(repo, "settings.local")
    row = _one(_vi(repo, base), "file_created", "settings.local")
    assert (row.result, row.attribution) == ("pass", "this_session")


@pytest.mark.skipif(not BIRTHTIME, reason="this OS reports no file birth time (D-C3 records null)")
def test_an_ignored_file_that_existed_before_the_baseline_was_not_created(repo: Path) -> None:
    """D-C3: git never saw it, but it is older than the session."""
    _write(repo, ".gitignore", "*.local\n")
    commit_all(repo, "ignore")
    _write(repo, "settings.local")
    base = _baseline(repo)
    _write(repo, "settings.local", "edited by the session\n")  # still the same file
    row = _one(_vi(repo, base), "file_created", "settings.local")
    assert (row.result, row.summary) == ("fail", "existed before the baseline (git doesn't track it)")
    assert row.detail["born_before_baseline"] is True and row.detail["in_baseline_commit"] is False


def test_a_file_already_untracked_at_the_baseline_is_mixed(repo: Path) -> None:
    _write(repo, "draft.md")
    base = _baseline(repo)
    row = _one(_vi(repo, base), "file_created", "draft.md")
    assert row.attribution == "mixed" and "the file was already modified at start" in row.reasons
    assert row.detail["dirty_at_baseline"] is True
    assert row.result == ("fail" if BIRTHTIME else "pass")


def test_inside_a_folder_untracked_at_the_baseline_is_mixed(repo: Path) -> None:
    _write(repo, "new-dir/first.txt")
    base = _baseline(repo)
    _write(repo, "new-dir/second.txt")
    row = _one(_vi(repo, base), "file_created", "new-dir/second.txt")
    assert (row.result, row.attribution) == ("pass", "mixed")


def test_an_overlapping_session_makes_it_mixed(repo: Path) -> None:
    base = _baseline(repo)
    _write(repo, "new.txt")
    row = _one(_vi(repo, base, overlaps=[_overlap()]), "file_created", "new.txt")
    assert (row.result, row.attribution, row.reasons) == ("pass", "mixed", ("1 overlapping session",))


def test_with_the_baseline_head_gone_it_is_skipped_and_unknown(repo: Path) -> None:
    base = _baseline(repo, head_sha="0123456789abcdef0123456789abcdef01234567")
    _write(repo, "new.txt")
    row = _one(_vi(repo, base), "file_created", "new.txt")
    assert (row.result, row.attribution) == ("skipped", "unknown")
    assert row.summary == "not checked: the baseline's HEAD commit is no longer in the repository"


# ---------------------------------------------------------------- file_changed


def test_changed_files_by_status(repo: Path) -> None:
    _write(repo, "keep.txt")
    _write(repo, "old-name.txt", "rename me\n" * 20)
    _write(repo, "gone.txt")
    commit_all(repo, "files")
    base = _baseline(repo)
    _write(repo, "README", "changed\n")
    (repo / "gone.txt").unlink()
    git(repo, "mv", "old-name.txt", "new-name.txt")
    _write(repo, "brand-new.txt")
    vi = _vi(repo, base, overlaps=[_overlap()])
    expected = {
        "README": ("M", "changed since the baseline (modified)"),
        "gone.txt": ("D", "changed since the baseline (deleted)"),
        "new-name.txt": ("R", "changed since the baseline (renamed from old-name.txt)"),
        "old-name.txt": ("R", "changed since the baseline (renamed to new-name.txt)"),
        "brand-new.txt": ("untracked", "changed since the baseline (new, not added to git)"),
    }
    for path, (status, summary) in expected.items():
        row = _one(vi, "file_changed", path)
        assert (row.result, row.summary, row.detail["status"]) == ("pass", summary, status), path
        assert row.detail["overlapping"] == [OTHER] and row.attribution == "mixed"
    row = _one(vi, "file_changed", "keep.txt")
    assert (row.result, row.summary, row.detail["status"]) == ("fail", "no change since the baseline", None)
    assert _one(vi, "file_changed", "never-existed.txt").result == "fail"


def test_a_rename_from_a_file_dirty_at_the_baseline_is_mixed(repo: Path) -> None:
    _write(repo, "a.txt", "content\n" * 20)
    commit_all(repo, "a")
    _write(repo, "a.txt", "content\n" * 20 + "edit\n")
    base = _baseline(repo)
    git(repo, "mv", "a.txt", "b.txt")
    row = _one(_vi(repo, base), "file_changed", "b.txt")
    assert (row.result, row.attribution) == ("pass", "mixed")
    assert row.reasons == ("the file was already modified at start",)
    assert row.detail["dirty_at_baseline"] is True


def test_an_ignored_file_is_skipped_not_failed(repo: Path) -> None:
    _write(repo, ".gitignore", "*.log\n")
    commit_all(repo, "ignore")
    base = _baseline(repo)
    _write(repo, "build.log")
    row = _one(_vi(repo, base), "file_changed", "build.log")
    assert (row.result, row.summary) == ("skipped", "not checked: git ignores this file, so it can't show a change")


def test_changes_unavailable_without_a_baseline(repo: Path) -> None:
    row = _one(_vi(repo, None), "file_changed", "README")
    assert (row.result, row.attribution) == ("skipped", "unknown")
    assert row.summary == "not checked: no baseline recorded for this session"


def test_a_this_session_change(repo: Path) -> None:
    base = _baseline(repo)
    _write(repo, "README", "changed\n")
    row = _one(_vi(repo, base), "file_changed", "README")
    assert (row.result, row.attribution, row.reasons, row.detail["overlapping"]) == ("pass", "this_session", (), [])


# ---------------------------------------------------------------- commit


def test_commits_since_the_baseline(repo: Path) -> None:
    base = _baseline(repo)
    _write(repo, "a.txt")
    commit_all(repo, "Add a")
    sha = git_out(repo, "rev-parse", "HEAD")
    vi = _vi(repo, base)
    for given in (sha, sha[:12], sha[:7]):
        row = _one(vi, "commit", given)
        assert (row.result, row.attribution, row.target) == ("pass", "this_session", sha)
        assert row.detail == {"sha": sha, "subject": "Add a", "after_baseline": True}
        assert row.summary == "committed since the baseline: Add a"


def test_a_commit_from_before_the_baseline(repo: Path) -> None:
    old = git_out(repo, "rev-parse", "HEAD")
    base = _baseline(repo)
    row = _one(_vi(repo, base), "commit", old[:10])
    assert (row.result, row.target, row.summary) == ("fail", old, "already in the baseline's history")
    assert row.detail == {"sha": old, "subject": "init", "after_baseline": False}


def test_a_commit_on_another_branch(repo: Path) -> None:
    base = _baseline(repo)
    git(repo, "checkout", "-q", "-b", "side")
    _write(repo, "side.txt")
    commit_all(repo, "On side")
    side = git_out(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    row = _one(_vi(repo, base), "commit", side)
    assert (row.result, row.summary) == ("fail", "not on the current branch since the baseline")
    assert row.detail["subject"] == "On side"


def test_no_commit_matches(repo: Path) -> None:
    row = _one(_vi(repo, _baseline(repo)), "commit", "deadbeef00")
    assert (row.result, row.summary, row.target) == ("fail", "no single commit matches this sha", "deadbeef00")
    assert row.detail == {"sha": None, "subject": None, "after_baseline": False}


def test_a_prefix_matching_several_session_commits_is_an_error(repo: Path) -> None:
    base = _baseline(repo)
    vi = _vi(repo, base)
    twins = (Commit("abcdef1" + "0" * 33, "one"), Commit("abcdef1" + "1" * 33, "two"))
    facts = dataclasses.replace(vi.facts, commits=twins, commits_total=2)
    row = _one(_vi(repo, base, facts=facts), "commit", "abcdef1")
    assert (row.result, row.summary) == ("error", "the prefix matches several of the session's commits")


def test_beyond_the_scan_cap_merge_base_places_the_commit(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = git_out(repo, "rev-parse", "HEAD")
    base = _baseline(repo)
    shas = []
    for i in range(3):
        _write(repo, f"f{i}.txt")
        commit_all(repo, f"c{i}")
        shas.append(git_out(repo, "rev-parse", "HEAD"))
    monkeypatch.setattr(wrapctx, "COMMITS_SCAN_MAX", 1)
    vi = _vi(repo, base)
    assert vi.facts.commits_capped and shas[0] not in [c.sha for c in vi.facts.commits]
    row = _one(vi, "commit", shas[0])
    assert (row.result, row.detail["after_baseline"], row.detail["subject"]) == ("pass", True, "c0")
    assert _one(vi, "commit", old).result == "fail"


def test_commits_unavailable_without_a_baseline(repo: Path) -> None:
    row = _one(_vi(repo, None), "commit", git_out(repo, "rev-parse", "HEAD"))
    assert (row.result, row.attribution) == ("skipped", "unknown")


# ---------------------------------------------------------------- check_command


@pytest.mark.parametrize(
    ("view", "summary"),
    [
        (ChecksView("absent"), "not run: there is no checks.toml"),
        (ChecksView("no_entry"), "not run: checks.toml has no entry for this repository"),
        (ChecksView("ignored_changed", None, "changed after the baseline"),
         "not run: checks.toml was changed after the baseline"),
        (ChecksView("ignored_changed", None, "no baseline to compare its time with"),
         "not run: checks.toml can't be used: no baseline to compare its time with"),
        (ChecksView("invalid", None, "repo 1: root must be a string"),
         "not run: checks.toml is invalid: repo 1: root must be a string"),
        (ChecksView("used", None, None, (CheckSpec("other", ("x",), 1),)),
         "not run: checks.toml has no check with this name for this repository"),
    ],
)
def test_check_commands_that_cannot_run_are_skipped(repo: Path, view: ChecksView, summary: str) -> None:
    row = _one(_vi(repo, _baseline(repo), view=view), "check_command", "unit tests")
    assert (row.result, row.summary, row.detail["argv"]) == ("skipped", summary, None)


def test_a_passing_and_a_failing_check(repo: Path) -> None:
    ok = _py("import os; print(os.getcwd())", "ok")
    bad = _py("import sys; print('first', flush=True); print('2 tests failed', file=sys.stderr); sys.exit(1)", "bad")
    vi = _vi(repo, _baseline(repo), view=_used(ok, bad))
    rows, _, ran = _rows(vi, [("check_command", "ok"), ("check_command", "bad")])
    assert ran == 2
    passed, failed = rows
    assert (passed.result, passed.attribution) == ("pass", "this_session")
    assert passed.detail["argv"] == list(ok.argv) and passed.detail["exit_code"] == 0
    assert passed.detail["output_tail"] == os.path.realpath(repo)  # it ran in the worktree root
    assert passed.summary.startswith("exit 0 in ")
    assert failed.result == "fail" and failed.detail["exit_code"] == 1
    assert failed.summary.startswith("exit 1 in ") and failed.summary.endswith(": 2 tests failed")
    assert set(failed.detail) == {"argv", "exit_code", "duration_ms", "timed_out", "output_tail"}


def test_a_timeout_and_a_program_that_cannot_start(repo: Path) -> None:
    slow = _py("import time; time.sleep(30)", "slow", timeout_s=1)
    missing = CheckSpec("missing", (str(repo / "no-such-program"),), 30)
    rows, _, _ = _rows(_vi(repo, _baseline(repo), view=_used(slow, missing)),
                       [("check_command", "slow"), ("check_command", "missing")])
    assert rows[0].result == "timeout" and rows[0].detail["timed_out"] and rows[0].detail["exit_code"] is None
    assert rows[0].summary.endswith("(its timeout is 1 s)")
    assert rows[1].result == "error" and rows[1].summary.startswith("could not start: FileNotFoundError")


def test_files_modified_at_start_make_a_check_mixed(repo: Path) -> None:
    _write(repo, "README", "dirty at start\n")
    row = _one(_vi(repo, _baseline(repo), view=_used(_py("pass"))), "check_command", "t")
    assert (row.result, row.attribution, row.reasons) == ("pass", "mixed", ("1 file already modified at start",))


def test_one_check_cited_by_three_claims_runs_once(repo: Path, isolated) -> None:
    counter = isolated.root / "runs.txt"
    spec = _py(f"open({str(counter)!r}, 'a').write('run\\n')")
    rows, ids, ran = _rows(_vi(repo, _baseline(repo), view=_used(spec)),
                           [("check_command", "t")], [("check_command", "t"), ("file_exists", "README")],
                           [("check_command", "t")])
    assert ran == 1 and counter.read_text() == "run\n"
    command = next(r for r in rows if r.kind == "check_command")
    assert command.claims == [0, 1, 2] and command.as_pending()["claim_index"] is None
    assert all(command.id in claim_ids for claim_ids in ids)
    readme = next(r for r in rows if r.kind == "file_exists")
    assert readme.as_pending()["claim_index"] == 1


def test_check_commands_run_after_every_file_and_git_check(repo: Path) -> None:
    spec = _py("open('made-by-the-check.txt', 'w').write('x')")
    rows, _, _ = _rows(_vi(repo, _baseline(repo), view=_used(spec)),
                       [("check_command", "t"), ("file_exists", "made-by-the-check.txt")])
    assert [r.kind for r in rows] == ["check_command", "file_exists"]
    assert rows[1].result == "fail"  # evaluated before the command ran


def test_when_the_budget_is_used_up_the_rest_are_skipped(repo: Path) -> None:
    vi = _vi(repo, _baseline(repo), view=_used(_py("pass")), budget_s=0.5)
    row = _one(vi, "check_command", "t")
    assert (row.result, row.summary) == ("skipped", "not run: the time budget for check commands is used up")
    assert row.detail["argv"] == [sys.executable, "-c", "pass"]


def test_the_budget_cuts_a_long_check(repo: Path) -> None:
    vi = _vi(repo, _baseline(repo), view=_used(_py("import time; time.sleep(30)", timeout_s=300)), budget_s=2.0)
    row = _one(vi, "check_command", "t")
    assert row.result == "timeout"
    assert row.summary.endswith("(the time budget for check commands ran out)")


# ---------------------------------------------------------------- shared rows and git calls


def test_the_same_check_in_two_claims_is_one_row(repo: Path) -> None:
    rows, ids, _ = _rows(_vi(repo, _baseline(repo)), [("file_exists", "README")], [("file_exists", "./README")])
    (row,) = rows
    assert row.claims == [0, 1] and ids == [[row.id], [row.id]]
    assert row.as_pending()["claim_index"] is None


def test_rows_keep_the_order_of_first_citation(repo: Path) -> None:
    rows, _, _ = _rows(_vi(repo, _baseline(repo)), [("file_exists", "b"), ("file_exists", "a")],
                       [("file_exists", "a"), ("file_changed", "a")])
    assert [(r.kind, r.target) for r in rows] == [("file_exists", "b"), ("file_exists", "a"), ("file_changed", "a")]
    assert all(r.created_ms > 0 and len(r.id) == 32 for r in rows)


def test_git_calls_are_read_only_with_the_safe_flags(repo: Path, git_shim: GitShim) -> None:
    base = _baseline(repo)
    _write(repo, "new.txt")
    _write(repo, ".gitignore", "*.log\n")
    _write(repo, "x.log")
    vi = _vi(repo, base)
    first = len(git_shim.calls())
    _rows(vi, [("file_created", "new.txt"), ("file_changed", "x.log"), ("commit", "deadbeef00"),
               ("commit", git_out(repo, "rev-parse", "HEAD"))])
    calls = git_shim.calls()[first:]
    assert calls, "the checks should have called git"
    for call in calls:
        assert call.argv[:3] == ("-C", os.path.realpath(repo), "--no-optional-locks")
        assert call.argv[3] in VERIFY_SUBCOMMANDS
        assert (call.env["GIT_OPTIONAL_LOCKS"], call.env["GIT_TERMINAL_PROMPT"]) == ("0", "0")
    assert not (repo / ".git" / "index.lock").exists()


def test_after_a_git_timeout_no_more_git_calls_are_made(
    repo: Path, git_shim: GitShim, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _baseline(repo)
    for name in ("a.txt", "b.txt", "c.txt"):
        _write(repo, name)
    vi = _vi(repo, base)
    monkeypatch.setattr(wrapctx, "GIT_TIMEOUT_S", 1)
    monkeypatch.setenv("SHIM_SLEEP_ON", "--verify")
    monkeypatch.setenv("SHIM_SLEEP_S", "20")
    first = len(git_shim.calls())
    started = time.monotonic()
    rows, _, _ = _rows(vi, [("file_created", "a.txt"), ("file_created", "b.txt"), ("file_created", "c.txt")])
    assert time.monotonic() - started < 5
    assert [r.result for r in rows] == ["error", "error", "error"]
    assert all("git rev-parse timed out" in r.summary for r in rows)
    assert len(git_shim.calls()) - first == 1


def test_a_failing_git_call_errors_only_that_check(repo: Path, git_shim: GitShim, monkeypatch) -> None:
    base = _baseline(repo)
    _write(repo, "a.txt")
    vi = _vi(repo, base)
    monkeypatch.setenv("SHIM_FAIL_ON", "--verify")
    rows, _, _ = _rows(vi, [("file_created", "a.txt"), ("file_changed", "a.txt"), ("file_exists", "a.txt")])
    assert [r.result for r in rows] == ["error", "pass", "pass"]
    assert rows[0].summary == "git could not check the baseline's commit (git could not answer)"
