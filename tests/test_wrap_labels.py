"""The §3.1 label rules: every row of the table, allowed and refused (docs/M2.md §3.1, MD6)."""

from __future__ import annotations

import pytest

from session_ledger.wrap import LABELS, allowed_labels, label_problem


def ev(kind: str, result: str = "pass", attribution: str = "this_session") -> dict[str, str]:
    if kind in ("file_exists", "user_answer"):
        attribution = "n/a"
    return {"kind": kind, "result": result, "attribution": attribution}


GIT_KINDS = ("file_created", "file_changed", "commit", "check_command")


@pytest.mark.parametrize("kind", GIT_KINDS)
def test_verified_needs_a_passing_this_session_row(kind: str) -> None:
    assert label_problem("verified", [ev(kind)]) is None


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [ev("file_exists")],  # a file existing says nothing about who made it (§3.4)
        [ev("user_answer")],
        *[[ev(kind, attribution="mixed")] for kind in GIT_KINDS],
        *[[ev(kind, attribution="unknown")] for kind in GIT_KINDS],
        *[[ev(kind, result=r)] for kind in GIT_KINDS for r in ("skipped", "error", "timeout")],
        [ev("commit"), ev("check_command", result="fail")],  # any failure blocks it
        [ev("commit"), ev("file_exists", result="fail")],
    ],
)
def test_verified_is_refused(rows) -> None:
    assert label_problem("verified", rows) is not None
    assert "verified" not in allowed_labels(rows)


def test_mixed_and_this_session_rows_together_allow_verified() -> None:
    assert label_problem("verified", [ev("file_changed", attribution="mixed"), ev("commit")]) is None


def test_confirmed_by_user() -> None:
    assert label_problem("confirmed_by_user", [ev("user_answer")]) is None
    assert label_problem("confirmed_by_user", [ev("user_answer", result="fail")]) is not None
    assert label_problem("confirmed_by_user", [ev("commit")]) is not None
    assert label_problem("confirmed_by_user", []) is not None


@pytest.mark.parametrize("kind", (*GIT_KINDS, "file_exists", "user_answer"))
def test_failed_needs_any_failing_row(kind: str) -> None:
    assert label_problem("failed", [ev(kind, result="fail")]) is None
    assert label_problem("failed", [ev(kind)]) is not None


@pytest.mark.parametrize("result", ["skipped", "error", "timeout"])
def test_a_row_that_could_not_settle_anything_does_not_allow_failed(result: str) -> None:
    assert label_problem("failed", [ev("check_command", result=result)]) is not None


def test_dropped_needs_an_answer_of_any_result() -> None:
    assert label_problem("dropped", [ev("user_answer")]) is None
    assert label_problem("dropped", [ev("user_answer", result="fail")]) is None
    assert label_problem("dropped", [ev("commit", result="fail")]) is not None
    assert label_problem("dropped", []) is not None


@pytest.mark.parametrize("label", ["claimed_only", "open"])
def test_claimed_only_and_open_need_nothing(label: str) -> None:
    assert label_problem(label, []) is None
    assert label_problem(label, [ev("commit", result="fail")]) is None


@pytest.mark.parametrize("label", ["done", "complete", "Verified", ""])
def test_unknown_labels_are_refused(label: str) -> None:
    assert label_problem(label, [ev("commit")]) is not None


def test_allowed_labels_keep_the_table_order() -> None:
    assert LABELS == ("verified", "confirmed_by_user", "claimed_only", "failed", "open", "dropped")
    assert allowed_labels([ev("commit")]) == ["verified", "claimed_only", "open"]
    assert allowed_labels([ev("commit", result="fail")]) == ["claimed_only", "failed", "open"]
    assert allowed_labels([]) == ["claimed_only", "open"]
    assert allowed_labels([ev("user_answer"), ev("commit")]) == [*LABELS[:3], "open", "dropped"]
