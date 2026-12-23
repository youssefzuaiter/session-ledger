"""M2-CP-B: attribution rules (docs/M2.md §3.4, with D-B1 and D-B2). One test per rule."""

from __future__ import annotations

import pytest
from wrapbase import make_baseline

from session_ledger.wrapctx import (
    GitFacts,
    Overlap,
    attribute,
    attribution_basis,
    dirty_at_baseline,
)

GIT_KINDS = ("file_created", "file_changed", "commit", "check_command")
FILE_KINDS = ("file_created", "file_changed")
HEAD = "a" * 40


def _facts(**over) -> GitFacts:
    fields = dict(
        is_git_repo=True, worktree="/r", git_common_dir="/r/.git", repo_root="/r", same_repository=True,
        same_worktree=True, head_sha="b" * 40, branch="main", head_state="branch", baseline_head_present=True,
        commits=(), changes=(),
    )
    fields.update(over)
    return GitFacts(**fields)


def _overlap(sid: str = "other", run_kind: str = "interactive") -> Overlap:
    return Overlap(session_id=sid, run_kind=run_kind, folder="/r", first_ms=1, last_ms=2)


def _value(kind: str, path: str | None = None, *, baseline=None, facts=None, overlaps=()) -> str:
    base = make_baseline() if baseline is None else baseline
    basis = attribution_basis(base, _facts() if facts is None else facts, overlaps)
    return attribute(basis, kind, path).value


# ----------------------------------------------------------------- rule 3 and n/a


@pytest.mark.parametrize("kind", GIT_KINDS)
def test_this_session_when_nothing_else_applies(kind: str) -> None:
    assert _value(kind, "src/x.py") == "this_session"


@pytest.mark.parametrize("kind", ["file_exists", "user_answer"])
def test_file_exists_and_user_answer_are_not_attributed(kind: str) -> None:
    assert _value(kind, "x", baseline=None, facts=_facts(same_repository=False), overlaps=[_overlap()]) == "n/a"
    basis = attribution_basis(None, _facts(), ())
    assert attribute(basis, kind, "x").value == "n/a"


def test_unknown_kind_is_refused() -> None:
    with pytest.raises(ValueError):
        attribute(attribution_basis(make_baseline(), _facts(), ()), "file_deleted", "x")


# ----------------------------------------------------------------- rule 1: unknown


@pytest.mark.parametrize(
    ("baseline_over", "facts_over", "reason"),
    [
        (None, {}, "no baseline"),
        ({"head_sha": None}, {}, "HEAD"),
        ({"head_sha": "not-a-sha"}, {}, "HEAD"),
        ({"git_common_dir": None}, {}, "repository"),
        ({}, {"baseline_head_present": False}, "no longer"),
        ({}, {"baseline_head_present": None}, "could not check"),
        ({}, {"same_repository": False}, "different repository"),
        ({}, {"same_repository": None}, "could not tell"),
    ],
)
@pytest.mark.parametrize("kind", GIT_KINDS)
def test_rule_1_unknown(kind: str, baseline_over, facts_over, reason: str) -> None:
    baseline = None if baseline_over is None else make_baseline(**baseline_over)
    basis = attribution_basis(baseline, _facts(**facts_over), ())
    if baseline is None:
        basis = attribution_basis(None, _facts(**facts_over), ())
    result = attribute(basis, kind, "src/x.py")
    assert result.value == "unknown"
    assert reason in " ".join(result.reasons)


def test_rule_1_wins_over_rule_2() -> None:
    base = make_baseline(dirty_count=3, dirty_truncated=True, dirty_paths=frozenset({"x"}))
    basis = attribution_basis(base, _facts(baseline_head_present=False, same_worktree=False), [_overlap()])
    assert attribute(basis, "file_changed", "x").value == "unknown"
    assert basis.unknown_reason is not None and basis.mixed_reasons == ()


# ----------------------------------------------------------------- rule 2: mixed


@pytest.mark.parametrize("kind", GIT_KINDS)
@pytest.mark.parametrize("run_kind", ["interactive", "headless", "unknown"])
def test_an_overlapping_session_makes_everything_mixed(kind: str, run_kind: str) -> None:
    result = attribute(attribution_basis(make_baseline(), _facts(), [_overlap(run_kind=run_kind)]), kind, "x")
    assert result.value == "mixed"
    assert "1 overlapping session" in " ".join(result.reasons)


@pytest.mark.parametrize("kind", GIT_KINDS)
def test_a_truncated_dirty_list_makes_everything_mixed(kind: str) -> None:
    base = make_baseline(dirty_count=600, dirty_truncated=True, dirty_paths=frozenset({"a"}))
    assert _value(kind, "elsewhere.py", baseline=base) == "mixed"


@pytest.mark.parametrize("kind", GIT_KINDS)
def test_another_worktree_makes_everything_mixed(kind: str) -> None:
    assert _value(kind, "x", facts=_facts(same_worktree=False)) == "mixed"


def test_an_unknown_worktree_is_not_another_worktree() -> None:
    assert _value("commit", facts=_facts(same_worktree=None)) == "this_session"


@pytest.mark.parametrize("kind", FILE_KINDS)
def test_a_file_dirty_at_the_baseline_is_mixed_for_file_kinds(kind: str) -> None:
    base = make_baseline(dirty_count=2, dirty_paths=frozenset({"src/a.py", "old/name.py"}))
    assert _value(kind, "src/a.py", baseline=base) == "mixed"
    assert _value(kind, "old/name.py", baseline=base) == "mixed"
    assert _value(kind, "src/b.py", baseline=base) == "this_session"


def test_a_dirty_file_does_not_make_a_commit_mixed() -> None:
    base = make_baseline(dirty_count=1, dirty_paths=frozenset({"src/a.py"}))
    assert _value("commit", "src/a.py", baseline=base) == "this_session"


def test_check_command_is_mixed_when_anything_was_dirty_at_the_baseline() -> None:
    assert _value("check_command", baseline=make_baseline(dirty_count=1, dirty_paths=frozenset({"z"}))) == "mixed"
    assert _value("check_command", baseline=make_baseline(dirty_count=0)) == "this_session"


@pytest.mark.parametrize(
    ("path", "dirty"),
    [
        ("newdir/a.py", True),
        ("newdir/deeper/b.py", True),
        ("newdir", False),
        ("newdirx/a.py", False),
        ("src/a.py", True),
        ("src/a.pyc", False),
        ("other.py", False),
    ],
)
def test_dirty_at_baseline_includes_files_in_untracked_folders(path: str, dirty: bool) -> None:
    assert dirty_at_baseline(path, frozenset({"newdir/", "src/a.py"})) is dirty


def test_reasons_are_listed_together() -> None:
    base = make_baseline(dirty_count=4, dirty_truncated=True, dirty_paths=frozenset({"x"}))
    result = attribute(attribution_basis(base, _facts(same_worktree=False), [_overlap("a"), _overlap("b")]), "file_changed", "x")
    text = " ".join(result.reasons)
    assert result.value == "mixed"
    for part in ("2 overlapping sessions", "cut short", "another worktree", "already modified at start"):
        assert part in text
