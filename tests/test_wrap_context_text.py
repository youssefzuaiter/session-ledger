"""M2-CP-B: the `wrap context` text (docs/M2.md §4.1, with D-B3 and D-B4). Pure formatting."""

from __future__ import annotations

import re

import pytest
from wrapbase import T_BASE, make_baseline

from session_ledger.items import OpenItem
from session_ledger.listing import iso_local
from session_ledger.checks import CheckSpec, ChecksView
from session_ledger.wrapctx import (
    Change,
    Commit,
    GitFacts,
    Overlap,
    WrapContext,
    attribution_basis,
    clean_text,
    format_context,
)

SID = "6a1175e6-5dda-42a6-bbc2-eb269d8f4ef0"
HOME = "/Users/tester"
FORBIDDEN = re.compile(r"\b(done|complete|completed|finished)\b", re.IGNORECASE)
SECTIONS = ("Session:", "Baseline:", "Now:", "Commits since the baseline:", "Changed files since the baseline:",
            "Overlapping sessions:", "Checks:", "Earlier wraps of this session:",
            "Open items from earlier sessions in this repository:")


@pytest.fixture(autouse=True)
def _home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", HOME)


def _facts(**over) -> GitFacts:
    fields = dict(
        workdir=f"{HOME}/code/p", is_git_repo=True, worktree=f"{HOME}/code/p", git_common_dir=f"{HOME}/code/p/.git",
        repo_root=f"{HOME}/code/p", same_repository=True, same_worktree=True, head_sha="b" * 40, branch="main",
        head_state="branch", baseline_head_present=True, commits=(), commits_total=0, changes=(),
    )
    fields.update(over)
    return GitFacts(**fields)


def _baseline(**over):
    fields = dict(worktree_path=f"{HOME}/code/p", repo_root=f"{HOME}/code/p", git_common_dir=f"{HOME}/code/p/.git",
                  cwd=f"{HOME}/code/p")
    fields.update(over)
    return make_baseline(**fields)


def _text(baseline=..., facts=None, overlaps=(), wraps=0, latest=None, checks_view=None, items=(), own=()) -> str:
    base = _baseline() if baseline is ... else baseline
    f = _facts() if facts is None else facts
    view = ChecksView("absent") if checks_view is None else checks_view
    ctx = WrapContext(SID, base, f, tuple(overlaps), attribution_basis(base, f, overlaps), wraps, latest, view,
                      tuple(items), tuple(own))
    return format_context(ctx)


def _section(text: str, header: str) -> list[str]:
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(header))
    out = [lines[start]]
    for line in lines[start + 1:]:
        if not line.startswith("  "):
            break
        out.append(line)
    return out


def test_sections_in_order_and_one_line_each_header() -> None:
    text = _text()
    positions = [text.index(h) for h in SECTIONS]
    assert positions == sorted(positions)
    assert text.endswith("\n")


def test_session_section_names_the_full_id() -> None:
    assert _section(_text(), "Session:") == [f"Session: {SID} (matches this session)"]


def test_baseline_section() -> None:
    base = _baseline(head_sha="1234567890ab" + "c" * 28, dirty_count=3)
    lines = _section(_text(base), "Baseline:")
    assert lines[0] == f"Baseline: {iso_local(T_BASE)}, startup, full snapshot"
    assert lines[1] == "  branch main, HEAD 1234567890ab, 3 files modified at start"
    assert lines[2].startswith("  Git evidence: this_session")


def test_partial_snapshot_and_earlier_conversation_starts() -> None:
    lines = _section(_text(_baseline(capture_quality="partial", earlier_conversation_starts=2)), "Baseline:")
    assert "partial snapshot" in lines[0]
    assert "  This session id had 2 earlier conversation starts; only the latest counts." in lines
    one = _section(_text(_baseline(earlier_conversation_starts=1)), "Baseline:")
    assert "  This session id had 1 earlier conversation start; only the latest counts." in one


def test_no_baseline() -> None:
    text = _text(None, _facts(same_repository=None, same_worktree=None, baseline_head_present=None, commits=None, changes=None))
    assert _section(text, "Baseline:") == [
        "Baseline: none recorded. Only file_exists checks and the user's answers are possible; no claim can be verified."
    ]
    assert "Commits since the baseline: not available (no baseline recorded for this session)" in text
    assert "Changed files since the baseline: not available (no baseline recorded for this session)" in text
    assert "Overlapping sessions: not available (no baseline)" in text


@pytest.mark.parametrize(
    ("baseline_over", "facts_over", "expected"),
    [
        ({}, {}, "  Git evidence: this_session."),
        ({"dirty_count": 2, "dirty_paths": frozenset({"a"})}, {},
         "  Git evidence: this_session, but mixed for files marked (already modified at start) and for check commands."),
        ({}, {"same_worktree": False},
         "  Git evidence: mixed (this wrap runs in another worktree of the same repository). Mixed evidence alone can't verify a claim."),
        ({}, {"baseline_head_present": False, "commits": None, "changes": None},
         "  Git evidence: unknown (the baseline's HEAD commit is no longer in the repository). No claim can be verified; "
         "file_exists checks and the user's answers still work."),
    ],
)
def test_git_evidence_line(baseline_over, facts_over, expected: str) -> None:
    assert expected in _section(_text(_baseline(**baseline_over), _facts(**facts_over)), "Baseline:")


def test_overlaps_make_the_evidence_line_mixed() -> None:
    overlap = Overlap("c4145b5e-aaaa", "headless", f"{HOME}/code/p", T_BASE + 60_000, T_BASE + 120_000)
    text = _text(overlaps=[overlap])
    assert "Git evidence: mixed (1 overlapping session)" in text
    assert _section(text, "Overlapping sessions:") == [
        "Overlapping sessions: 1",
        f"  c4145b5e  headless  ~/code/p  {iso_local(T_BASE + 60_000)} to {iso_local(T_BASE + 120_000)}",
    ]


def test_now_section_variants() -> None:
    assert _section(_text(), "Now:") == ["Now: branch main, HEAD " + "b" * 12]
    assert _section(_text(facts=_facts(head_state="detached", branch=None)), "Now:") == ["Now: branch (detached), HEAD " + "b" * 12]
    assert _section(_text(facts=_facts(head_state="unborn", head_sha=None)), "Now:") == ["Now: branch main (unborn), HEAD none"]
    other = _facts(same_worktree=False, worktree=f"{HOME}/code/p-wt")
    assert _section(_text(facts=other), "Now:") == ["Now: branch main, HEAD " + "b" * 12 + ", worktree ~/code/p-wt"]
    plain = _facts(is_git_repo=False, workdir=f"{HOME}/notes", worktree=None, same_repository=False)
    assert _section(_text(facts=plain), "Now:") == ["Now: not a git repository (~/notes)"]
    broken = GitFacts(workdir=f"{HOME}/code/p", problems=("rev-parse:timeout",))
    assert _section(_text(facts=broken), "Now:") == ["Now: unknown (git rev-parse timed out)"]
    nostatus = _facts(head_sha=None, branch=None, head_state=None, problems=("status:failed",))
    assert _section(_text(facts=nostatus), "Now:") == ["Now: branch and HEAD unknown (git status failed)"]


def test_commits_capped_at_50_with_the_rest_counted() -> None:
    commits = tuple(Commit(f"{i:040x}", f"subject {i}") for i in range(60))
    lines = _section(_text(facts=_facts(commits=commits, commits_total=60)), "Commits since the baseline:")
    assert lines[0] == "Commits since the baseline: 60"
    assert lines[1] == f"  {0:012x}  subject 0"
    assert len(lines) == 1 + 50 + 1
    assert lines[-1] == "  … and 10 more"


def test_commit_count_over_the_scan_cap() -> None:
    commits = tuple(Commit(f"{i:040x}", "s") for i in range(60))
    lines = _section(_text(facts=_facts(commits=commits, commits_total=60, commits_capped=True)), "Commits since the baseline:")
    assert lines[0] == "Commits since the baseline: more than 60"
    assert lines[-1] == "  … and more than 10 more"


def test_no_commits() -> None:
    assert _section(_text(), "Commits since the baseline:") == ["Commits since the baseline: none"]


def test_changed_files_with_marks_and_cap() -> None:
    changes = (
        Change("M", "a.py"),
        Change("R", "new/b.py", "old/b.py"),
        Change("untracked", "newdir/c.txt"),
        Change("D", "gone.txt"),
    ) + tuple(Change("A", f"many/{i:03d}.txt") for i in range(250))
    base = _baseline(dirty_count=2, dirty_paths=frozenset({"a.py", "newdir/", "old/b.py"}))
    lines = _section(_text(base, _facts(changes=changes)), "Changed files since the baseline:")
    assert lines[0] == "Changed files since the baseline: 254"
    assert lines[1] == "  M          a.py  (already modified at start)"
    assert lines[2] == "  R          new/b.py (from old/b.py)  (already modified at start)"
    assert lines[3] == "  untracked  newdir/c.txt  (already modified at start)"
    assert lines[4] == "  D          gone.txt"
    assert len(lines) == 1 + 200 + 1
    assert lines[-1] == "  … and 54 more"


def test_not_available_reasons() -> None:
    facts = _facts(commits=None, changes=None, problems=("diff:timeout", "log:failed"))
    text = _text(facts=facts)
    assert "Changed files since the baseline: not available (git diff timed out)" in text
    assert "Commits since the baseline: not available (git log failed)" in text
    unknown = _text(_baseline(head_sha=None), _facts(baseline_head_present=None, commits=None, changes=None))
    assert "Commits since the baseline: not available (the baseline has no HEAD commit)" in unknown


def test_earlier_wraps() -> None:
    assert _section(_text(), "Earlier wraps of this session:") == ["Earlier wraps of this session: none"]
    latest = T_BASE + 1_800_000
    assert _section(_text(wraps=2, latest=latest), "Earlier wraps of this session:") == [
        f"Earlier wraps of this session: 2, latest {iso_local(latest)}"
    ]


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("plain.txt", "plain.txt"),
        ("new\nline.txt", "new\\nline.txt"),
        ("tab\there", "tab\\there"),
        ("bidi‮txt.exe", "bidi\\u202etxt.exe"),
        ("ünïcode ✓.txt", "ünïcode ✓.txt"),
        ("bad\udcffbyte", "bad\\xffbyte"),
        ("esc\x1b[31m", "esc\\x1b[31m"),
    ],
)
def test_clean_text(raw: str, shown: str) -> None:
    assert clean_text(raw) == shown


def test_paths_subjects_and_branches_stay_on_one_line() -> None:
    facts = _facts(
        branch="feat\nfake: Stop",
        commits=(Commit("c" * 40, "subject second"),),
        commits_total=1,
        changes=(Change("untracked", "x\ny.txt"),),
    )
    text = _text(facts=facts)
    assert "feat\\nfake: Stop" in text and "subject\\u2028second" in text and "x\\ny.txt" in text
    for line in text.splitlines():
        assert line == "" or line.startswith(SECTIONS) or line.startswith("  ")


def test_home_is_shortened() -> None:
    text = _text(facts=_facts(is_git_repo=False, workdir=f"{HOME}/x", same_repository=False))
    assert HOME not in text and "~/x" in text


def test_no_output_says_the_work_is_finished() -> None:
    variants = [
        _text(),
        _text(None, _facts(same_repository=None, baseline_head_present=None, commits=None, changes=None)),
        _text(_baseline(dirty_count=1, dirty_truncated=True, capture_quality="partial", earlier_conversation_starts=1)),
        _text(facts=_facts(baseline_head_present=False, commits=None, changes=None)),
        _text(facts=_facts(commits=(Commit("d" * 40, "s"),), commits_total=1, changes=(Change("M", "a"),)),
              overlaps=[Overlap("o", "unknown", None, T_BASE, T_BASE)], wraps=1, latest=T_BASE),
        _text(items=[_item(i) for i in range(25)], own=[_item(0)]),
    ]
    for text in variants:
        assert not FORBIDDEN.search(text), text


# ---------------------------------------------------------------- Checks (§4.1 item 7, M2-CP-C)


@pytest.mark.parametrize(
    ("view", "expected"),
    [
        (ChecksView("absent"), ["Checks: none (there is no checks.toml)"]),
        (ChecksView("no_entry", "ab" * 32), ["Checks: none (checks.toml has no entry for this repository)"]),
        (ChecksView("ignored_changed", "ab" * 32, "changed after the baseline"),
         ["Checks: not available (checks.toml was changed after the baseline); "
          "no check commands will run in this wrap"]),
        (ChecksView("ignored_changed", "ab" * 32, "no baseline to compare its time with"),
         ["Checks: not available (checks.toml can't be used: no baseline to compare its time with); "
          "no check commands will run in this wrap"]),
        (ChecksView("invalid", None, "repo 1: root must be an absolute path"),
         ["Checks: not available (checks.toml is invalid: repo 1: root must be an absolute path); "
          "no check commands will run in this wrap"]),
        (ChecksView("used", "ab" * 32, None, ()),
         ["Checks: none (the entry for this repository in checks.toml lists no checks)"]),
        (ChecksView("used", "ab" * 32, None, (CheckSpec("unit tests", ("x",), 300), CheckSpec("lint", ("y",), 60))),
         ["Checks: 2 from checks.toml", "  unit tests (timeout 300 s)", "  lint (timeout 60 s)"]),
    ],
)
def test_checks_section(view: ChecksView, expected: list[str]) -> None:
    assert _section(_text(checks_view=view), "Checks:") == expected


def test_check_names_and_problems_stay_on_one_line() -> None:
    view = ChecksView("used", "ab" * 32, None, (CheckSpec("evil\nEarlier wraps of this session: 9", ("x",), 1),))
    assert _section(_text(checks_view=view), "Checks:")[1] == "  evil\\nEarlier wraps of this session: 9 (timeout 1 s)"
    bad = ChecksView("invalid", None, "not valid TOML: x\u2028y")
    assert "x\\u2028y" in _section(_text(checks_view=bad), "Checks:")[0]


def test_checks_section_never_says_done() -> None:
    for view in (ChecksView("absent"), ChecksView("used", None, None, (CheckSpec("t", ("x",), 1),))):
        assert not FORBIDDEN.search(_text(checks_view=view))


# ---------------------------------------------------------------- open items (docs/M3.md §4.2)

ITEMS = "Open items from earlier sessions in this repository:"
OWN = "Items this session's current wrap left open or failed:"


def _item(i: int, label: str = "open", claim: str | None = None, note: str | None = None) -> OpenItem:
    return OpenItem(f"{i:08x}".ljust(32, "f"), "sess-b", label, claim or f"Claim {i}", note, (), T_BASE - i * 60_000)


def test_open_items_show_id_label_date_claim_and_note() -> None:
    found = [_item(1, "open", "Push main to a remote", "no remote is set up"), _item(2, "failed", "Tests pass")]
    assert _section(_text(items=found), ITEMS) == [
        f"{ITEMS} 2",
        f"  00000001  open    {iso_local(T_BASE - 60_000)}  Push main to a remote (note: no remote is set up)",
        f"  00000002  failed  {iso_local(T_BASE - 120_000)}  Tests pass",
    ]


def test_at_most_20_open_items_are_listed() -> None:
    lines = _section(_text(items=[_item(i) for i in range(20)]), ITEMS)
    assert lines[0] == f"{ITEMS} 20" and len(lines) == 21 and "more" not in lines[-1]
    lines = _section(_text(items=[_item(i) for i in range(23)]), ITEMS)
    assert lines[0] == f"{ITEMS} 23" and len(lines) == 22 and lines[20].startswith("  00000013  open")
    assert lines[21] == "  … and 3 more: session-ledger tasks --open --repo ."


def test_no_open_items() -> None:
    assert _section(_text(), ITEMS) == [f"{ITEMS} none"]


@pytest.mark.parametrize(
    ("facts", "why"),
    [
        (dict(is_git_repo=False, git_common_dir=None, repo_root=None, same_repository=False), "not a git repository"),
        (dict(is_git_repo=None, git_common_dir=None, repo_root=None, same_repository=None,
              problems=("rev-parse:timeout",)), "git rev-parse timed out"),
        (dict(is_git_repo=None, git_common_dir=None, repo_root=None, same_repository=None,
              problems=("workdir:missing",)), "no working folder"),
    ],
)
def test_open_items_without_a_repository(facts: dict, why: str) -> None:
    assert _section(_text(facts=_facts(**facts)), ITEMS) == [f"{ITEMS} not available ({why})"]


def test_own_items_are_all_shown_without_an_id_and_only_if_there_are_any() -> None:
    assert OWN not in _text()
    lines = _section(_text(own=[_item(i, note="why" if i == 0 else None) for i in range(30)]), OWN)
    assert lines[:3] == [f"{OWN} 30", "  open    Claim 0 (note: why)", "  open    Claim 1"]
    assert len(lines) == 32
    assert lines[-1] == "  Saving a new wrap replaces that wrap: state again any of these that still holds."


def test_the_new_sections_come_last_and_stay_on_their_lines() -> None:
    odd = _item(1, "open", "Push\nmain \x1b[31m", "a\tb")
    text = _text(items=[odd], own=[odd])
    assert "\x1b" not in text and "Push\\nmain \\x1b[31m (note: a\\tb)" in text
    heads = [line.partition(":")[0] for line in text.splitlines() if not line.startswith("  ")]
    assert heads[-3:] == ["Earlier wraps of this session", ITEMS[:-1], OWN[:-1]]
