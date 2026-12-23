"""Open items and item ids (docs/M3.md §3.1, §3.3)."""

from __future__ import annotations

import itertools
import json
import sqlite3
from pathlib import Path

import pytest
from gitrepo import make_repo, make_worktree
from helpers import make_v2_db, run_python
from hookrun import realpath
from rows import insert_closure, insert_evidence, insert_task, insert_wrap

from session_ledger import db, gitsnap, items
from session_ledger.deadline import Deadline
from session_ledger.items import Failure, ItemIdError, OpenItem, find_item, first_failure, open_items
from session_ledger.wrapctx import same_repository

HERE = {"git_common_dir": "/r/.git", "repo_root": "/r"}


def tid(head: str) -> str:
    """A full task id (32 hexadecimal characters) that starts with `head`."""
    return head.ljust(32, "0")


def claims(conn: sqlite3.Connection, **where: str | None) -> list[str]:
    return [item.claim for item in open_items(conn, **(where or HERE))]


# ------------------------------------------------------------ which tasks are open items


def test_only_open_and_failed_tasks_are_items(conn: sqlite3.Connection) -> None:
    insert_wrap(conn)
    labels = ("verified", "confirmed_by_user", "claimed_only", "failed", "open", "dropped")
    for i, label in enumerate(labels):
        insert_task(conn, f"t{i}", claim_index=i, label=label, claim=label)
    assert claims(conn) == ["failed", "open"]


def test_a_sessions_second_wrap_replaces_its_first(conn: sqlite3.Connection) -> None:
    insert_wrap(conn, "w1", created_ms=10)
    insert_task(conn, "t1", wrap_id="w1", label="open", claim="from the first wrap")
    insert_wrap(conn, "w2", created_ms=20)
    insert_task(conn, "t2", wrap_id="w2", label="open", claim="from the second wrap")
    assert claims(conn) == ["from the second wrap"]


def test_a_replacing_wrap_without_open_items_leaves_none(conn: sqlite3.Connection) -> None:
    insert_wrap(conn, "w1", created_ms=10)
    insert_task(conn, "t1", wrap_id="w1", label="open")
    insert_wrap(conn, "w2", created_ms=20)
    insert_task(conn, "t2", wrap_id="w2", label="verified")
    assert claims(conn) == []


def test_two_wraps_of_a_session_at_the_same_time_are_ordered_by_id(conn: sqlite3.Connection) -> None:
    for wrap_id in ("w-b", "w-a"):  # the greater id is the current one, whichever was inserted first
        insert_wrap(conn, wrap_id, created_ms=10)
        insert_task(conn, f"t-{wrap_id}", wrap_id=wrap_id, label="open", claim=wrap_id)
    assert claims(conn) == ["w-b"]


def test_another_sessions_later_wrap_replaces_nothing(conn: sqlite3.Connection) -> None:
    insert_wrap(conn, "w1", session_id="sess-a", created_ms=10)
    insert_task(conn, "t1", wrap_id="w1", label="open", claim="older")
    insert_wrap(conn, "w2", session_id="sess-b", created_ms=20)
    insert_task(conn, "t2", wrap_id="w2", session_id="sess-b", label="open", claim="newer")
    assert claims(conn) == ["newer", "older"]


def test_a_closed_item_is_gone_and_its_neighbour_stays(conn: sqlite3.Connection) -> None:
    insert_wrap(conn, "w1", session_id="sess-a", created_ms=10)
    insert_task(conn, "t1", wrap_id="w1", claim_index=0, label="open", claim="closed later")
    insert_task(conn, "t2", wrap_id="w1", claim_index=1, label="failed", claim="still failing")
    insert_wrap(conn, "w2", session_id="sess-b", created_ms=20)
    insert_task(conn, "t3", wrap_id="w2", session_id="sess-b", label="verified")
    assert claims(conn) == ["closed later", "still failing"]
    insert_closure(conn, "t1", closed_by_task_id="t3", wrap_id="w2", created_ms=20)
    assert claims(conn) == ["still failing"]


def test_newest_wrap_first_then_claim_order(conn: sqlite3.Connection) -> None:
    for wrap_id, sid, created in (("w-a", "s1", 10), ("w-b", "s2", 30), ("w-c", "s3", 10)):
        insert_wrap(conn, wrap_id, session_id=sid, created_ms=created)
        for index in (1, 0):
            insert_task(conn, f"{wrap_id}-{index}", wrap_id=wrap_id, session_id=sid, claim_index=index, label="open",
                        claim=f"{wrap_id} {index}")
    assert claims(conn) == ["w-b 0", "w-b 1", "w-c 0", "w-c 1", "w-a 0", "w-a 1"]


def test_an_items_fields(conn: sqlite3.Connection) -> None:
    insert_wrap(conn, "w1", session_id="sess-a", created_ms=1_797_000_000_000)
    insert_task(conn, tid("1a2b3c4d5e"), wrap_id="w1", label="failed", claim="Tests pass", note="two fail",
                evidence_ids_json=json.dumps(["e2", "e1"]), created_ms=5)
    (item,) = open_items(conn, **HERE)
    assert item == OpenItem(task_id=tid("1a2b3c4d5e"), session_id="sess-a", label="failed", claim="Tests pass",
                            note="two fail", evidence_ids=("e2", "e1"), wrapped_ms=1_797_000_000_000)
    assert item.item_id == "1a2b3c4d"


# ------------------------------------------------------------ the same repository


@pytest.mark.parametrize(
    ("where", "expected"),
    [
        ({"git_common_dir": "/r/.git", "repo_root": "/r"}, ["common and root", "root only"]),
        ({"git_common_dir": None, "repo_root": "/r"}, ["common and root", "root only"]),
        ({"git_common_dir": "/x/.git", "repo_root": "/x"}, []),
        ({"git_common_dir": None, "repo_root": None}, []),  # a folder outside git has no items
    ],
)
def test_items_of_one_repository(conn: sqlite3.Connection, where, expected: list[str]) -> None:
    for i, (name, common, root) in enumerate(
        (("neither", None, None), ("root only", None, "/r"), ("common and root", "/r/.git", "/r"))
    ):
        insert_wrap(conn, f"w{i}", session_id=f"s{i}", git_common_dir=common, repo_root=root, created_ms=i)
        insert_task(conn, f"t{i}", wrap_id=f"w{i}", session_id=f"s{i}", label="open", claim=name)
    assert claims(conn, **where) == expected


def test_the_query_agrees_with_m2_on_every_combination(conn: sqlite3.Connection) -> None:
    places = list(itertools.product((None, "/r/.git", "/x/.git"), (None, "/r", "/x")))
    for i, (common, root) in enumerate(places):
        insert_wrap(conn, f"w{i}", session_id=f"s{i}", git_common_dir=common, repo_root=root, created_ms=i)
        insert_task(conn, f"t{i}", wrap_id=f"w{i}", session_id=f"s{i}", label="open", claim=str(i))
    for common, root in places:
        expected = {str(i) for i, (c, r) in enumerate(places) if same_repository(c, r, common, root)}
        assert set(claims(conn, git_common_dir=common, repo_root=root)) == expected, (common, root)


def test_a_linked_worktree_shares_its_repositorys_items(isolated, repo: Path, conn, monkeypatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", realpath(isolated.root))
    outside = isolated.root / "plain"
    outside.mkdir()

    def place(folder: Path) -> dict[str, str | None]:
        snap = gitsnap.snapshot(folder, Deadline(10_000), 5_000)
        return {"git_common_dir": snap.git_common_dir, "repo_root": snap.repo_root}

    insert_wrap(conn, "w1", worktree_path=str(repo), **place(repo))
    insert_task(conn, "t1", label="open", claim="left in main")
    assert claims(conn, **place(make_worktree(repo, isolated.root / "linked"))) == ["left in main"]
    assert claims(conn, **place(make_repo(isolated.root / "other"))) == []
    assert claims(conn, **place(outside)) == []


# ------------------------------------------------------------ reading only


def test_it_only_reads(conn: sqlite3.Connection) -> None:
    insert_wrap(conn)
    insert_task(conn, label="open")
    conn.execute("PRAGMA query_only=ON")
    assert claims(conn) == ["Changed a.py"]


def test_an_older_ledger_is_a_typed_error(isolated) -> None:
    make_v2_db(isolated.paths.db)
    raw = sqlite3.connect(str(isolated.paths.db), isolation_level=None)
    try:
        with pytest.raises(db.LedgerDBError, match="no such table: closures"):
            open_items(raw, **HERE)
    finally:
        raw.close()


# ------------------------------------------------------------ item ids


def _items(*task_ids: str) -> list[OpenItem]:
    return [OpenItem(task_id, "sess-a", "open", f"claim {i}", None, (), 1) for i, task_id in enumerate(task_ids)]


@pytest.mark.parametrize("length", [8, 12, 32])
def test_an_id_or_a_longer_prefix_finds_its_item(length: int) -> None:
    found = _items(tid("1a2b3c4d5e6f"), tid("99999999"))
    assert find_item(tid("1a2b3c4d5e6f")[:length], found) is found[0]


@pytest.mark.parametrize(
    "given",
    ["", "1a2b3c4", "1a2b3c4d" * 4 + "0", "1A2B3C4D", "1a2b3c4g", " 1a2b3c4d", "1a2b3c4d\n", "1a2b3c4%", "١٢٣٤٥٦٧٨"],
    ids=["empty", "7 characters", "33 characters", "uppercase", "not hex", "space", "newline", "wildcard", "arabic digits"],
)
def test_a_badly_formed_id_is_refused(given: str) -> None:
    with pytest.raises(ItemIdError) as caught:
        find_item(given, _items(tid("1a2b3c4d")))
    assert caught.value.reason == "format"


def test_an_unknown_id_is_refused() -> None:
    with pytest.raises(ItemIdError) as caught:
        find_item("ffffffff", _items(tid("1a2b3c4d")))
    assert caught.value.reason == "no_match"


def test_a_closed_items_id_no_longer_matches(conn: sqlite3.Connection) -> None:
    insert_wrap(conn, "w1")
    insert_task(conn, tid("1a2b3c4d"), label="open")
    assert find_item("1a2b3c4d", open_items(conn, **HERE)).claim == "Changed a.py"
    insert_wrap(conn, "w2", session_id="sess-b", created_ms=3)
    insert_task(conn, "t2", wrap_id="w2", session_id="sess-b")
    insert_closure(conn, tid("1a2b3c4d"))
    with pytest.raises(ItemIdError) as caught:
        find_item("1a2b3c4d", open_items(conn, **HERE))
    assert caught.value.reason == "no_match"


def test_items_that_share_their_first_characters_need_a_longer_id() -> None:
    found = _items(tid("1a2b3c4d1"), tid("1a2b3c4d2"))
    with pytest.raises(ItemIdError) as caught:
        find_item("1a2b3c4d", found)
    assert caught.value.reason == "ambiguous"
    assert find_item("1a2b3c4d2", found) is found[1]


# ------------------------------------------------------------ the import path (docs/M3.md §8)


def test_items_stays_light_for_start_note() -> None:
    result = run_python("import json, sys\nimport session_ledger.items\nprint(json.dumps(sorted(sys.modules)))\n")
    assert (result.returncode, result.stderr) == (0, "")
    heavy = {"argparse", *(f"session_ledger.{m}" for m in ("wrap", "wrapctx", "checks", "listing", "tasks"))}
    loaded = set(json.loads(result.stdout))
    assert "session_ledger.items" in loaded
    assert loaded & heavy == set()


# ------------------------------------------------------------ what a failed item failed on


def failed_item(conn: sqlite3.Connection, *linked: str) -> OpenItem:
    insert_task(conn, label="failed", evidence_ids_json=json.dumps(linked))
    (found,) = open_items(conn, **HERE)
    return found


def test_first_failure_follows_the_tasks_order_not_the_tables(conn: sqlite3.Connection) -> None:
    insert_wrap(conn)
    for evidence_id, target in (("e1", "later.py"), ("e2", "first.py")):
        insert_evidence(conn, evidence_id, kind="file_changed", target=target, result="fail")
    assert first_failure(conn, failed_item(conn, "e2", "e1")) == Failure("file_changed", "first.py")


def test_first_failure_skips_every_other_result_and_unlinked_rows(conn: sqlite3.Connection) -> None:
    insert_wrap(conn)
    for result in ("pass", "error", "timeout", "skipped"):
        insert_evidence(conn, result, kind="check_command", target=result, result=result)
    insert_evidence(conn, "unlinked", kind="check_command", target="unlinked", result="fail")
    insert_evidence(conn, "e9", kind="check_command", target="unit tests", result="fail")
    found = failed_item(conn, "pass", "error", "timeout", "skipped", "e9")
    assert first_failure(conn, found) == Failure("check_command", "unit tests")


def test_first_failure_gives_the_users_answer(conn: sqlite3.Connection) -> None:
    insert_wrap(conn)
    insert_evidence(conn, "a1", kind="user_answer", target="Does it work?", result="fail", attribution="n/a",
                    detail_json=json.dumps({"question": "Does it work?", "answer": "No"}))
    assert first_failure(conn, failed_item(conn, "a1")) == Failure("user_answer", "Does it work?", "No")


def test_first_failure_may_find_nothing(conn: sqlite3.Connection) -> None:
    insert_wrap(conn)
    insert_evidence(conn, "e1")
    assert first_failure(conn, failed_item(conn, "e1", "gone")) is None


# ------------------------------------------------------------ opening the ledger to read it (ND7)


def test_a_query_only_connection_reads_but_never_writes(isolated, conn: sqlite3.Connection) -> None:
    insert_wrap(conn)
    insert_task(conn, label="open")
    reader = db.open_query_only(isolated.paths.db, busy_timeout_ms=50)
    try:
        assert claims(reader) == ["Changed a.py"]
        assert reader.execute("PRAGMA busy_timeout").fetchone()[0] == 50
        for statement in ("INSERT INTO closures VALUES ('t1', 't1', 'w1', 1)", "CREATE TABLE x (y)",
                          "PRAGMA user_version = 9"):
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                reader.execute(statement)
    finally:
        reader.close()
    assert db.user_version(conn) == 3


def test_opening_a_missing_ledger_creates_nothing(isolated) -> None:
    isolated.paths.data_dir.mkdir()
    with pytest.raises(db.LedgerDBError):
        db.open_query_only(isolated.paths.db, busy_timeout_ms=50)
    assert list(isolated.paths.data_dir.iterdir()) == []


# ------------------------------------------------------------ one session's own items (docs/M3.md §4.2)


def test_a_sessions_own_items_are_those_of_its_current_wrap(conn: sqlite3.Connection) -> None:
    insert_wrap(conn, "w1", created_ms=10)
    insert_task(conn, "t1", wrap_id="w1", label="open", claim="replaced")
    insert_wrap(conn, "w2", created_ms=20)
    for i, label in enumerate(("failed", "verified", "open")):
        insert_task(conn, f"u{i}", wrap_id="w2", claim_index=i, label=label, claim=label, note=f"n{i}")
    insert_wrap(conn, "w3", session_id="sess-b", created_ms=30)
    insert_task(conn, "t3", wrap_id="w3", session_id="sess-b", label="open", claim="another session's")
    assert [(i.claim, i.note) for i in items.session_items(conn, "sess-a")] == [("failed", "n0"), ("open", "n2")]
    insert_closure(conn, "u0", closed_by_task_id="t3", wrap_id="w3")
    assert [i.claim for i in items.session_items(conn, "sess-a")] == ["open"]
    assert items.session_items(conn, "sess-c") == []


def test_a_sessions_own_items_are_found_outside_git(conn: sqlite3.Connection) -> None:
    insert_wrap(conn, git_common_dir=None, repo_root=None)
    insert_task(conn, label="open", repo_root=None)
    assert [i.claim for i in items.session_items(conn, "sess-a")] == ["Changed a.py"]


# ------------------------------------------------------------ the item a pending wrap names (docs/M3.md §4.4)


def test_a_named_item_says_where_it_stands(conn: sqlite3.Connection) -> None:
    insert_wrap(conn, "w1", created_ms=10)
    insert_task(conn, tid("1a2b3c4d"), wrap_id="w1", label="failed", claim="Tests pass")
    found = items.named_item(conn, tid("1a2b3c4d"))
    assert (found.item_id, found.session_id, found.label, found.claim) == ("1a2b3c4d", "sess-a", "failed", "Tests pass")
    assert (found.git_common_dir, found.repo_root, found.current, found.closed) == ("/r/.git", "/r", True, False)
    insert_wrap(conn, "w2", created_ms=20)
    insert_task(conn, "t2", wrap_id="w2")
    insert_closure(conn, tid("1a2b3c4d"))
    again = items.named_item(conn, tid("1a2b3c4d"))
    assert (again.current, again.closed) == (False, True)
    assert items.named_item(conn, tid("1a2b3c4")) is None
