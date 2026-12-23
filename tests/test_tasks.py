"""M2-CP-D: `session-ledger tasks` (docs/M2.md §4.4, D-D7)."""

from __future__ import annotations

import json
import os
import re

import pytest
from helpers import make_v1_db
from hookrun import realpath, run_cli
from gitrepo import GitShim, make_repo, make_worktree
from rows import insert_closure, insert_task, insert_wrap
from wrapdata import T_VERIFY, ev, saved_wrap

from session_ledger import cli, db, wrap
from session_ledger.items import open_items
from session_ledger.listing import iso_local, iso_utc, relative
from session_ledger.tasks import TaskFilters, format_json, format_text, query_tasks

A = "aaaa1111-1111-4111-8111-111111111111"
A2 = "aaaa2222-2222-4222-8222-222222222222"
B = "bbbb3333-3333-4333-8333-333333333333"
MIN = 60_000
NOW = T_VERIFY + 60 * MIN


def _claims(tasks, f: TaskFilters | None = None) -> list[tuple[str, str]]:
    return [(t["session_id"][:6], t["claim"]) for t in query_tasks(tasks, f or TaskFilters(), NOW).tasks]


@pytest.fixture
def ledger(conn):
    """Session A wrapped twice, A2 once (same id prefix 'aaaa'), B once in another repository."""
    saved_wrap(conn, [("A old claim", [ev()])], ["verified"], session_id=A, created_ms=T_VERIFY)
    saved_wrap(conn, [("A first", [ev(), ev("file_exists")]), ("A second", [ev(result="fail")])],
               ["verified", "failed"], session_id=A, created_ms=T_VERIFY + 30 * MIN,
               answers=[{"question": "Ok?", "answer": "Yes", "result": "pass", "claims": [0]}])
    saved_wrap(conn, [("A2 only", [])], ["open"], session_id=A2, created_ms=T_VERIFY + 20 * MIN,
               worktree_path="/wt/feature")
    saved_wrap(conn, [("B only", [ev("file_created", result="skipped", attribution="unknown")])], ["claimed_only"],
               session_id=B, created_ms=T_VERIFY + 40 * MIN, repo_root="/code/apple", worktree_path="/code/apple")
    return conn


def test_each_sessions_latest_wrap_newest_first(ledger) -> None:
    assert _claims(ledger) == [("bbbb33", "B only"), ("aaaa11", "A first"), ("aaaa11", "A second"),
                               ("aaaa22", "A2 only")]


def test_all_wraps(ledger) -> None:
    assert _claims(ledger, TaskFilters(all_wraps=True))[-1] == ("aaaa11", "A old claim")
    assert len(_claims(ledger, TaskFilters(all_wraps=True))) == 5


def test_session_prefix_may_match_several_sessions(ledger) -> None:
    assert [c for _, c in query_and(ledger, session_prefix="aaaa")] == ["A first", "A second", "A2 only"]
    assert [c for _, c in query_and(ledger, session_prefix=A2)] == ["A2 only"]
    assert query_and(ledger, session_prefix="aaaa%") == [] and query_and(ledger, session_prefix="cccc") == []


def query_and(conn, **f) -> list[tuple[str, str]]:
    return _claims(conn, TaskFilters(**f))


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/r", ["A first", "A second", "A2 only"]),
        ("/r/src/deep", ["A first", "A second", "A2 only"]),
        ("/wt/feature", ["A2 only"]),
        ("/wt/feature/sub", ["A2 only"]),
        ("/code/apple", ["B only"]),
        ("/code/app", []),
        ("/code", []),
        ("/", []),
    ],
)
def test_repo(ledger, path: str, expected: list[str]) -> None:
    assert [c for _, c in query_and(ledger, repo=path)] == expected


def test_labels_since_and_limit(ledger) -> None:
    assert [c for _, c in query_and(ledger, labels=("failed", "open"))] == ["A second", "A2 only"]
    assert [c for _, c in query_and(ledger, since_ms=35 * MIN)] == ["B only", "A first", "A second"]
    limited = query_tasks(ledger, TaskFilters(limit=2), NOW)
    assert ([t["claim"] for t in limited.tasks], limited.more) == (["B only", "A first"], True)
    assert query_tasks(ledger, TaskFilters(limit=4), NOW).more is False


def test_json(ledger) -> None:
    out = json.loads(format_json(query_tasks(ledger, TaskFilters(session_prefix=A), NOW), NOW))
    assert list(out) == ["generated_ms", "more", "tasks"] and out["generated_ms"] == NOW
    first = out["tasks"][0]
    assert list(first) == ["task_id", "wrap_id", "session_id", "wrap_created_ms", "wrap_created_iso", "repo_root",
                           "worktree_path", "claim_index", "claim", "label", "note", "evidence", "closed"]
    assert (first["session_id"], first["claim_index"], first["label"], first["repo_root"]) == (A, 0, "verified", "/r")
    assert first["wrap_created_iso"] == iso_utc(T_VERIFY + 30 * MIN)
    assert [(e["kind"], e["result"], e["attribution"]) for e in first["evidence"]] == [
        ("file_changed", "pass", "this_session"), ("file_exists", "pass", "n/a"), ("user_answer", "pass", "n/a")]
    assert first["evidence"][0]["detail"]["summary"] == "file_changed pass"
    assert first["evidence"][2]["detail"] == {"question": "Ok?", "answer": "Yes"}


def test_text(ledger) -> None:
    lines = format_text(query_tasks(ledger, TaskFilters(), NOW), NOW).splitlines()
    assert lines[0].split() == ["SESSION", "WRAPPED", "LABEL", "CLAIM", "EVIDENCE"]
    cells = [re.split(r" {2,}", line) for line in lines]
    assert cells[2] == ["aaaa1111", relative(NOW, T_VERIFY + 30 * MIN), iso_local(T_VERIFY + 30 * MIN), "verified",
                        "A first", "2 pass · 1 answer"]
    assert cells[3][-3:] == ["failed", "A second", "1 fail"]
    assert cells[1][-3:] == ["claimed only", "B only", "1 skipped"]
    assert cells[4][-3:] == ["open", "A2 only", "none"]


def test_text_footers(ledger, conn) -> None:
    assert format_text(query_tasks(ledger, TaskFilters(limit=1), NOW), NOW).splitlines()[-1] == \
        "more tasks match; showing the newest 1 (--limit)"
    assert format_text(query_tasks(ledger, TaskFilters(session_prefix="zzzz"), NOW), NOW) == "no tasks match\n"


def test_long_or_odd_claims_are_shortened_and_escaped(conn) -> None:
    saved_wrap(conn, [("x" * 100, []), ("bad\x1b[2Jline\nnext", [])], ["open", "open"], session_id=A)
    text = format_text(query_tasks(conn, TaskFilters(), NOW), NOW)
    assert "x" * 69 + "…" in text and "x" * 70 not in text
    assert "\x1b" not in text and "bad\\x1b[2Jline\\nnext" in text
    assert len(text.splitlines()) == 3


def test_the_cli_labels_match_the_label_rules() -> None:
    assert cli.TASK_LABELS == wrap.LABELS


# ----------------------------------------------------------------- the command


def test_tasks_cli(isolated) -> None:
    repo = isolated.root / "proj"
    (repo / "src").mkdir(parents=True)
    root = os.path.realpath(repo)  # as wrap verify records it
    conn = db.connect(isolated.paths.db, busy_timeout_ms=1000)
    try:
        saved_wrap(conn, [("Wrote src", [ev()])], ["verified"], session_id=A, repo_root=root, worktree_path=root)
        saved_wrap(conn, [("Elsewhere", [])], ["open"], session_id=B, repo_root="/elsewhere", worktree_path=None)
    finally:
        conn.close()
    cp = run_cli(["tasks", "--json", "--repo", str(repo / "src")], cwd=isolated.root)
    assert (cp.returncode, cp.stderr) == (0, "")
    assert [t["claim"] for t in json.loads(cp.stdout)["tasks"]] == ["Wrote src"]
    cp = run_cli(["tasks", "--label", "open", "verified", "--since", "1000w", "--limit", "5"], cwd=isolated.root)
    assert cp.returncode == 0 and "Wrote src" in cp.stdout and "Elsewhere" in cp.stdout
    help_text = run_cli(["--help"], cwd=isolated.root).stdout
    assert "tasks" in help_text


@pytest.mark.parametrize("args", [["tasks", "--label", "done"], ["tasks", "--limit", "0"], ["tasks", "--since", "x"],
                                  ["tasks", "--open", "--all-wraps"]])
def test_usage_errors_exit_1(isolated, args) -> None:
    cp = run_cli(args, cwd=isolated.root)
    assert cp.returncode == 1 and cp.stdout == "" and "usage:" in cp.stderr


def test_an_empty_or_version_1_ledger(isolated) -> None:
    cp = run_cli(["tasks"], cwd=isolated.root)
    assert (cp.returncode, cp.stdout) == (0, "no tasks match\n")
    v1 = isolated.root / "v1" / "ledger.db"
    make_v1_db(v1)
    cp = run_cli(["tasks", "--json", "--db", str(v1)], cwd=isolated.root)
    assert cp.returncode == 0 and json.loads(cp.stdout)["tasks"] == []


def test_an_unusable_database_exits_1(isolated) -> None:
    isolated.paths.db.parent.mkdir(parents=True, exist_ok=True)
    isolated.paths.db.mkdir()
    cp = run_cli(["tasks"], cwd=isolated.root)
    assert cp.returncode == 1 and cp.stdout == "" and cp.stderr.startswith("session-ledger tasks: ")


# ----------------------------------------------------------------- open and closed items (docs/M3.md §4.5)


@pytest.fixture
def mixed(conn):
    """Five sessions: an open and a failed item, a closed one, one in another repository, one outside git."""
    for i, (common, root) in enumerate((("/r/.git", "/r"), ("/r/.git", "/r"), ("/x/.git", "/x"), (None, None))):
        insert_wrap(conn, f"w{i}", session_id=f"s{i}", git_common_dir=common, repo_root=root, worktree_path=root,
                    created_ms=NOW - (i + 1) * MIN)
    insert_task(conn, "a" * 32, wrap_id="w0", session_id="s0", claim_index=0, label="open", claim="Push main")
    insert_task(conn, "b" * 32, wrap_id="w0", session_id="s0", claim_index=1, label="verified", claim="Wrote it")
    insert_task(conn, "c" * 32, wrap_id="w1", session_id="s1", claim_index=0, label="failed", claim="Tests pass")
    insert_task(conn, "d" * 32, wrap_id="w1", session_id="s1", claim_index=1, label="open", claim="Settled since")
    insert_task(conn, "e" * 32, wrap_id="w2", session_id="s2", label="open", claim="Elsewhere", repo_root="/x")
    insert_task(conn, "f" * 32, wrap_id="w3", session_id="s3", label="open", claim="Outside git", repo_root=None)
    insert_closure(conn, "d" * 32, closed_by_task_id="b" * 32, wrap_id="w0", created_ms=NOW - MIN)
    return conn


def _open(conn, **f) -> list[str]:
    return [c for _, c in query_and(conn, open_only=True, **f)]


def test_open_lists_every_open_item_newest_first(mixed) -> None:
    assert _open(mixed) == ["Push main", "Tests pass", "Elsewhere", "Outside git"]


@pytest.mark.parametrize("place", [("/r/.git", "/r"), (None, "/r"), ("/x/.git", "/x"), ("/r/.git", "/x"), (None, None)])
def test_open_in_a_repository_gives_exactly_the_notes_items(mixed, place) -> None:
    common, root = place
    expected = [i.claim for i in open_items(mixed, git_common_dir=common, repo_root=root)]
    assert _open(mixed, repository=place) == expected


def test_open_combines_with_the_other_filters(mixed) -> None:
    assert _open(mixed, labels=("failed",)) == ["Tests pass"] and _open(mixed, labels=("verified",)) == []
    assert _open(mixed, session_prefix="s1") == ["Tests pass"]
    assert _open(mixed, since_ms=MIN + 1) == ["Push main"]
    assert _open(mixed, limit=1) == ["Push main"] and query_tasks(mixed, TaskFilters(open_only=True, limit=1), NOW).more


def test_a_replaced_wraps_items_are_not_open(mixed) -> None:
    insert_wrap(mixed, "w9", session_id="s0", created_ms=NOW)
    assert "Push main" not in _open(mixed)


def test_open_has_an_item_column(mixed) -> None:
    lines = format_text(query_tasks(mixed, TaskFilters(open_only=True), NOW), NOW, items=True).splitlines()
    assert lines[0].split() == ["ITEM", "SESSION", "WRAPPED", "LABEL", "CLAIM", "EVIDENCE"]
    assert [line.split()[0] for line in lines[1:]] == ["aaaaaaaa", "cccccccc", "eeeeeeee", "ffffffff"]


def test_a_closed_item_is_marked_without_open(mixed) -> None:
    listing = query_tasks(mixed, TaskFilters(), NOW)
    labels = {t["claim"]: re.split(r" {2,}", line)[3] for t, line in zip(
        listing.tasks, format_text(listing, NOW).splitlines()[1:], strict=True)}
    assert labels["Settled since"] == "open (closed)" and labels["Push main"] == "open"
    assert labels["Tests pass"] == "failed" and "ITEM" not in format_text(listing, NOW)
    closed = {t["claim"]: t["closed"] for t in json.loads(format_json(listing, NOW))["tasks"]}
    assert closed.pop("Settled since") == {"by_task_id": "b" * 32, "wrap_id": "w0", "created_ms": NOW - MIN,
                                           "created_iso": iso_utc(NOW - MIN)}
    assert set(closed.values()) == {None} and len(closed) == 5


def _repo_item(isolated, repo, claim: str = "Push main") -> None:
    conn = db.connect(isolated.paths.db, busy_timeout_ms=1000)
    try:
        insert_wrap(conn, session_id=A, repo_root=realpath(repo), git_common_dir=realpath(repo / ".git"),
                    worktree_path=realpath(repo))
        insert_task(conn, "a" * 32, session_id=A, label="open", claim=claim)
    finally:
        conn.close()


def test_open_repo_cli_finds_the_repository_from_any_folder_of_it(isolated, repo, monkeypatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", realpath(isolated.root))
    _repo_item(isolated, repo)
    (repo / "src").mkdir()
    side, other = make_worktree(repo, isolated.root / "side"), make_repo(isolated.root / "other")
    plain = isolated.root / "plain"
    plain.mkdir()
    for folder, shown in ((repo, True), (repo / "src", True), (side, True), (other, False), (plain, False)):
        cp = run_cli(["tasks", "--open", "--repo", "."], cwd=folder)
        assert (cp.returncode, cp.stderr) == (0, "")
        assert ("aaaaaaaa  " in cp.stdout) is shown, (folder, cp.stdout)
        assert shown or cp.stdout == "no tasks match\n"


def test_open_repo_cli_says_so_when_git_fails(isolated, repo, git_shim: GitShim, monkeypatch) -> None:
    """Never "no tasks match" when it isn't known which repository PATH is in."""
    _repo_item(isolated, repo, "SECRET claim")
    monkeypatch.setenv("SHIM_FAIL_ON", "rev-parse")
    for path in (str(repo), str(isolated.root / "missing")):
        cp = run_cli(["tasks", "--open", "--repo", path], cwd=repo)
        assert (cp.returncode, cp.stdout) == (1, ""), cp
        assert cp.stderr.startswith("session-ledger tasks: cannot tell which repository ") and cp.stderr.count("\n") == 1
    assert run_cli(["tasks", "--repo", str(repo)], cwd=repo).returncode == 0  # no git call without --open
    text = isolated.paths.log.read_text()
    assert "tasks_failed" in text and "SECRET" not in text and str(repo) not in text


def test_open_cli_json_and_help(isolated, repo) -> None:
    _repo_item(isolated, repo)
    cp = run_cli(["tasks", "--open", "--json"], cwd=isolated.root)
    assert [(t["task_id"], t["closed"]) for t in json.loads(cp.stdout)["tasks"]] == [("a" * 32, None)]
    assert "--open" in run_cli(["tasks", "--help"], cwd=isolated.root).stdout
