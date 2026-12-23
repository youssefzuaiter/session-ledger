"""The text `wrap save` prints (docs/M2.md §4.3, D-D5): one line per claim, counts, overlaps, uncovered files."""

from __future__ import annotations

import re

from wrapdata import SID, T_VERIFY, decisions, ev, labels, make_pending, plan_for

from session_ledger.listing import iso_local
from session_ledger.wrap import SaveResult, format_summary

OTHER = "845ead76-8138-4144-b2a7-8661f58db9f3"
OUTSIDE = "Edits made outside Claude Code during the session can't be told apart from this session's work."


def _summary(claims, task_labels, *, answers=None, notes=None, **pending) -> tuple[str, dict]:
    doc = make_pending(claims, **pending)
    tasks = labels(*task_labels)
    for i, note in (notes or {}).items():
        tasks[i]["note"] = note
    return format_summary(plan_for(doc, decisions(tasks, answers)), SaveResult({}, open_now=3)), doc


def _lines(text: str) -> list[str]:
    assert text.endswith("\n") and not text.endswith("\n\n")
    return text.splitlines()


def test_the_whole_summary(isolated) -> None:
    sha = "1a2b3c4d5e6f" + "0" * 28
    shared = ev("check_command", target="unit tests", result="pass", attribution="mixed")
    claims = [
        ("Added the --since flag to list", [ev("file_created", target="src/listing.py"), ev("commit", target=sha),
                                            shared]),
        ("Updated the README", [ev("file_changed", target="README", result="fail")]),
        ("Kept the tests green", [shared]),
        ("Left the docs as a draft", []),
    ]
    answers = [{"question": "Are the tests green on your side?", "answer": "Yes", "result": "pass", "claims": [2]}]
    changes = [{"status": "A", "path": "src/listing.py", "orig": None},
               {"status": "M", "path": "src/cli.py", "orig": None},
               {"status": "R", "path": "docs/new.md", "orig": "docs/old.md"}]
    overlap = {"session_id": OTHER, "run_kind": "headless", "first_ms": T_VERIFY - 9_000, "last_ms": T_VERIFY - 1_000}
    text, doc = _summary(claims, ["verified", "failed", "confirmed_by_user", "open"], answers=answers,
                         notes={3: "the examples are missing"}, changes=changes, overlapping=[overlap],
                         attribution=("mixed", ["1 overlapping session"]))
    assert _lines(text) == [
        f"Wrap {doc['wrap_id'][:8]} saved for session {SID[:8]}: 4 claims.",
        "",
        "verified           Added the --since flag to list · file_created src/listing.py pass, "
        "commit 1a2b3c4d5e6f pass, check_command unit tests pass (mixed)",
        "failed             Updated the README · file_changed README fail",
        "confirmed by user  Kept the tests green · check_command unit tests pass (mixed), answer pass",
        "open               Left the docs as a draft · no evidence · note: the examples are missing",
        "",
        "Labels: 1 verified, 1 confirmed by user, 1 failed, 1 open",
        "Open items in this repository now: 3",
        "Git evidence: mixed (1 overlapping session)",
        "Overlapping sessions: 1",
        f"  845ead76  headless  {iso_local(overlap['first_ms'])} → {iso_local(overlap['last_ms'])}",
        "Changed files no file check names: 2",
        "  M          src/cli.py",
        "  R          docs/new.md (from docs/old.md)",
        OUTSIDE,
    ]


def test_a_quiet_wrap() -> None:
    text, doc = _summary([("Read the code", [ev("file_exists")])], ["claimed_only"])
    lines = _lines(text)
    assert lines[0] == f"Wrap {doc['wrap_id'][:8]} saved for session {SID[:8]}: 1 claim."
    assert lines[2] == "claimed only       Read the code · file_exists README pass"
    assert lines[4:] == ["Labels: 1 claimed only", "Open items in this repository now: 3",
                         "Git evidence: this_session", "Overlapping sessions: none",
                         "Changed files no file check names: none", OUTSIDE]


def test_no_claims_and_no_git() -> None:
    text, _ = _summary([], [], changes=None, attribution=("unknown", ["no baseline recorded for this session"]))
    lines = _lines(text)
    assert lines[0].endswith(": no claims.")
    assert "Labels: no claims" in lines
    assert "Git evidence: unknown (no baseline recorded for this session)" in lines
    assert "Changed files no file check names: not available (git facts were not available)" in lines


def test_a_file_check_by_old_or_new_path_covers_a_rename() -> None:
    changes = [{"status": "R", "path": "b.txt", "orig": "a.txt"}, {"status": "R", "path": "d.txt", "orig": "c.txt"},
               {"status": "untracked", "path": "e.txt", "orig": None}]
    claims = [("Renamed a", [ev("file_changed", target="a.txt")]), ("Renamed c", [ev("file_exists", target="d.txt")]),
              ("Made e", [ev("file_created", target="e.txt", result="skipped", attribution="unknown")])]
    text, _ = _summary(claims, ["verified", "claimed_only", "claimed_only"], changes=changes)
    assert "Changed files no file check names: none" in _lines(text)


def test_a_commit_claim_does_not_cover_its_files() -> None:
    changes = [{"status": "A", "path": "f.py", "orig": None}]
    text, _ = _summary([("Committed f.py", [ev("commit", target="c" * 40)])], ["verified"], changes=changes)
    assert _lines(text)[-3:-1] == ["Changed files no file check names: 1", "  A          f.py"]


def test_at_most_50_uncovered_files_are_listed() -> None:
    changes = [{"status": "M", "path": f"f{i:03d}.txt", "orig": None} for i in range(57)]
    lines = _lines(_summary([], [], changes=changes)[0])
    i = lines.index("Changed files no file check names: 57")
    assert lines[i + 1] == "  M          f000.txt" and lines[i + 50] == "  M          f049.txt"
    assert lines[i + 51] == "  … and 7 more"


def test_long_targets_are_cut_and_unknown_attribution_is_shown() -> None:
    long = "dir/" + "x" * 100 + ".txt"
    text, _ = _summary([("Changed a long path", [ev("file_changed", target=long, attribution="unknown",
                                                    result="skipped")])], ["claimed_only"])
    line = _lines(text)[2]
    assert f"file_changed {long[:59]}… skipped (unknown)" in line and long not in line


def test_text_from_the_model_stays_on_one_line() -> None:
    claims = [("Fixed the\nbug \x1b[31mnow\x1b[0m", [ev("file_changed", target="a\nb.txt")])]
    text, _ = _summary(claims, ["verified"], notes={0: "first\rsecond\tthird"})
    line = _lines(text)[2]
    assert "\x1b" not in text and "\r" not in text
    assert "Fixed the\\nbug \\x1b[31mnow\\x1b[0m" in line and "a\\nb.txt" in line and "first\\rsecond\\tthird" in line


def test_the_summary_never_says_the_work_is_done() -> None:
    claims = [(f"Claim {i}", rows) for i, rows in enumerate(
        [[ev()], [ev(result="fail")], [], [], [ev("file_exists")], []])]
    answers = [{"question": "Q?", "answer": "A", "result": "pass", "claims": [2, 5]}]
    text, _ = _summary(claims, ["verified", "failed", "confirmed_by_user", "open", "claimed_only", "dropped"],
                       answers=answers, changes=[{"status": "M", "path": "x", "orig": None}])
    assert not re.search(r"\b(done|complete|completed|finished|success|successfully)\b", text, re.IGNORECASE)
    assert "Labels: 1 verified, 1 confirmed by user, 1 claimed only, 1 failed, 1 open, 1 dropped" in text
