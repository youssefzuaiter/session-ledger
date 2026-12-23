"""Closing open items through `/wrap`: the rules and the summary (docs/M3.md §3.1, §4.3, §4.4).

The items are saved by the real `plan_save` and `write_wrap`; only edited or raced states are made by hand.
"""

from __future__ import annotations

import json
import re
import sqlite3

import pytest
from wrapdata import SID, T_VERIFY, decisions, ev, labels, make_pending, plan_for, row_counts, saved_wrap

from session_ledger import items, wrap
from session_ledger.items import OpenItem, open_items
from session_ledger.wrap import InvalidInput, PendingError, parse_claims

EARLIER = "aaaa1111-1111-4111-8111-111111111111"
THIRD = "cccc3333-3333-4333-8333-333333333333"
HERE = {"git_common_dir": "/r/.git", "repo_root": "/r"}
DAY = 86_400_000
YES = {"question": "Is main pushed?", "answer": "Yes", "result": "pass", "claims": [0]}


def tid(head: str) -> str:
    return head.ljust(32, "0")


def save_item(conn: sqlite3.Connection, claim: str = "Push main to a remote", label: str = "open", *,
              session_id: str = EARLIER, created_ms: int = T_VERIFY - DAY, **pending) -> str:
    """One earlier wrap with one task; returns the task's id."""
    rows = {"failed": [ev(result="fail")], "verified": [ev()]}.get(label, [])
    plan = saved_wrap(conn, [(claim, rows)], [label], session_id=session_id, created_ms=created_ms, **pending)
    return plan.task_rows[0]["id"]


def closing_doc(*closes: list[str], rows=(), **pending) -> dict:
    """A pending wrap of SID with one claim per list of full item ids."""
    doc = make_pending([("Pushed main to origin" if i == 0 else f"Claim {i}", list(rows))
                        for i in range(len(closes))], **pending)
    for claim, ids in zip(doc["claims"], closes, strict=True):
        if ids:  # `verify` leaves the key out otherwise
            claim["closes"] = list(ids)
    return doc


def closures(conn: sqlite3.Connection) -> list[tuple]:
    return conn.execute("SELECT task_id, closed_by_task_id, wrap_id, created_ms FROM closures").fetchall()


def states(result) -> dict[int, list[tuple[str, str]]]:
    return {claim: [(o.item_id, o.state) for o in found] for claim, found in result.items.items()}


# ---------------------------------------------------------------- what `wrap verify` accepts


def _raw(*claims) -> bytes:
    return json.dumps({"claims": list(claims)}).encode()


def _closes(value) -> bytes:
    return _raw({"text": "x", "closes": value})


def test_a_claim_may_name_up_to_ten_items() -> None:
    ids = [f"{i:08x}" for i in range(10)]
    (claim,) = parse_claims(_closes(ids))
    assert claim.closes == tuple(ids) and len(ids) == wrap.MAX_CLOSES_PER_CLAIM
    assert parse_claims(_closes([tid("1a2b3c4d")]))[0].closes == (tid("1a2b3c4d"),)


def test_no_closes_and_an_empty_list_both_mean_none() -> None:
    assert parse_claims(_raw({"text": "x"}))[0].closes == ()
    assert parse_claims(_closes([]))[0].closes == ()


@pytest.mark.parametrize(
    ("value", "fragment"),
    [
        ("1a2b3c4d", "claims[0].closes must be a list of item ids"),
        (None, "claims[0].closes must be a list of item ids"),
        ([f"{i:08x}" for i in range(11)], "claims[0].closes names more than 10 items"),
        ([12345678], "claims[0].closes[0] must be an item id"),
        (["1a2b3c4d", "1a2b3c4"], "claims[0].closes[1]: '1a2b3c4' is not an item id"),
        (["1A2B3C4D"], "claims[0].closes[0]: '1A2B3C4D' is not an item id"),
        (["1a2b3c4d\n"], "claims[0].closes[0]: "),
        (["push main"], "claims[0].closes[0]: 'push main' is not an item id"),
        ([tid("1a2b3c4d") + "0"], "claims[0].closes[0]: "),
    ],
    ids=["a string", "null", "11 ids", "a number", "7 characters", "uppercase", "newline", "text", "33 characters"],
)
def test_badly_formed_closes_are_refused(value, fragment: str) -> None:
    with pytest.raises(InvalidInput) as caught:
        parse_claims(_closes(value))
    message = str(caught.value)
    assert fragment in message, message
    assert "\n" not in message


def test_a_huge_id_is_not_repeated_in_full() -> None:
    with pytest.raises(InvalidInput) as caught:
        parse_claims(_closes(["z" * 100_000]))
    assert len(str(caught.value)) < 300


# ---------------------------------------------------------------- which item an id names


FOUND = [
    OpenItem(tid("1a2b3c4d"), EARLIER, "open", "Push main to a remote", None, (), 1),
    OpenItem(tid("99999999"), EARLIER, "failed", "Tests pass", None, (), 1),
    OpenItem(tid("5e5e5e5e1"), THIRD, "open", "Twin one", None, (), 1),
    OpenItem(tid("5e5e5e5e2"), THIRD, "open", "Twin two", None, (), 1),
    OpenItem(tid("0a0a0a0a"), SID, "open", "This session's own", None, (), 1),
]


def _resolve(*closes: list[str], unavailable: str | None = None):
    claims = parse_claims(_raw(*({"text": f"c{i}", "closes": ids} for i, ids in enumerate(closes))))
    return wrap.resolve_closes(claims, FOUND, SID, unavailable)


def test_ids_become_their_items_claim_by_claim() -> None:
    found = _resolve(["1a2b3c4d", tid("99999999")], [], ["5e5e5e5e2"])
    assert found == ((FOUND[0], FOUND[1]), (), (FOUND[3],))


@pytest.mark.parametrize(
    ("closes", "fragment"),
    [
        ([["ffffffff"]], "claims[0].closes: ffffffff: no open item of this repository has this id; it may have been closed already"),
        ([[], ["1a2b3c4d", "ffffffff"]], "claims[1].closes: ffffffff: no open item"),
        ([["5e5e5e5e"]], "claims[0].closes: 5e5e5e5e: 2 open items start with this id; give more characters"),
        ([["0a0a0a0a"]], "claims[0].closes: 0a0a0a0a: this session's own earlier wrap left it open"),
        ([["1a2b3c4d", "1a2b3c4d"]], "claims[0].closes: 1a2b3c4d is named twice"),
        ([["1a2b3c4d", tid("1a2b3c4d")]], "claims[0].closes: 1a2b3c4d is named twice"),
        ([["1a2b3c4d"], ["1a2b3c4d0"]], "claims[1].closes: 1a2b3c4d is named twice"),
    ],
    ids=["unknown", "second unknown", "ambiguous", "own session", "repeated", "prefix and full id", "two claims"],
)
def test_ids_that_name_no_single_earlier_item_are_refused(closes, fragment: str) -> None:
    with pytest.raises(InvalidInput) as caught:
        _resolve(*closes)
    assert fragment in str(caught.value), str(caught.value)


def test_without_a_repository_only_claims_that_close_nothing_pass() -> None:
    assert _resolve([], [], unavailable="not a git repository") == ((), ())
    with pytest.raises(InvalidInput) as caught:
        _resolve([], ["1a2b3c4d"], unavailable="not a git repository")
    assert str(caught.value).startswith("claims[1].closes: 1a2b3c4d: open items are not available (not a git repository)")


# ---------------------------------------------------------------- which labels close an item


@pytest.mark.parametrize(
    ("label", "rows", "answers", "closes"),
    [
        ("verified", [ev()], None, True),
        ("confirmed_by_user", [], [YES], True),
        ("dropped", [], [YES], True),
        ("claimed_only", [], None, False),
        ("failed", [ev(result="fail")], None, False),
        ("open", [], None, False),
    ],
)
def test_only_a_settled_claim_closes_its_item(conn, label: str, rows, answers, closes: bool) -> None:
    item = save_item(conn)
    neighbour = save_item(conn, "Write the docs", session_id=THIRD)
    plan = plan_for(closing_doc([item], rows=rows), decisions(labels(label), answers))
    result = wrap.write_wrap(conn, plan)
    expected = [(item, plan.task_rows[0]["id"], plan.wrap_row["id"], plan.created_ms)] if closes else []
    assert closures(conn) == expected
    assert states(result) == {0: [(item[:8], "closes" if closes else "still_open")]}
    open_now = {i.task_id for i in open_items(conn, **HERE)}
    assert neighbour in open_now and (item in open_now) is not closes
    assert result.open_now == len(open_now)


def test_the_closing_labels_are_labels() -> None:
    assert set(items.CLOSING_LABELS) == {"verified", "confirmed_by_user", "dropped"} < set(wrap.LABELS)


def test_several_items_and_claims_at_once(conn) -> None:
    first, second = save_item(conn, "A"), save_item(conn, "B", "failed", session_id=THIRD)
    third = save_item(conn, "C", session_id="dddd")
    plan = plan_for(closing_doc([first, second], [third], []), decisions(
        labels("confirmed_by_user", "claimed_only", "open"), [YES]))
    result = wrap.write_wrap(conn, plan)
    assert states(result) == {0: [(first[:8], "closes"), (second[:8], "closes")], 1: [(third[:8], "still_open")]}
    assert {row[0] for row in closures(conn)} == {first, second}
    assert result.open_now == 2  # the third item and the new open claim


def test_a_pending_wrap_from_0_2_0_has_no_closes_and_still_saves(conn) -> None:
    save_item(conn)
    doc = make_pending([("Read the code", [])])
    assert "closes" not in doc["claims"][0] and doc["format"] == 1
    result = wrap.write_wrap(conn, plan_for(doc, decisions(labels("claimed_only"))))
    assert (states(result), result.open_now, closures(conn)) == ({}, 1, [])


def test_outside_git_there_is_no_count(conn) -> None:
    doc = make_pending([("Read the notes", [])], repo_root=None, worktree_path=None)
    assert wrap.write_wrap(conn, plan_for(doc, decisions(labels("open")))).open_now is None


# ---------------------------------------------------------------- an edited pending file


@pytest.mark.parametrize(
    "closes",
    [[], ["nothex"], ["1a2b3c4d"], [5], "1a2b3c4d", None, [tid(f"{i:08x}") for i in range(11)], [tid("1a2b3c4d")] * 2],
    ids=["an empty list", "not an id", "a short id", "a number", "a string", "null", "11 ids", "the same id twice"],
)
def test_a_malformed_closes_key_is_refused(closes) -> None:
    doc = make_pending([("x", [])])
    doc["claims"][0]["closes"] = closes
    with pytest.raises(PendingError, match=r"malformed: claims\[0\]\.closes"):
        plan_for(doc, decisions(labels("open")))


def test_the_same_item_in_two_claims_of_a_pending_file_is_refused() -> None:
    with pytest.raises(PendingError, match=r"malformed: claims\[1\]\.closes"):
        plan_for(closing_doc([tid("1a2b3c4d")], [tid("1a2b3c4d")]), decisions(labels("open", "open")))


@pytest.mark.parametrize("label", ["confirmed_by_user", "claimed_only"])
@pytest.mark.parametrize("case", ["unknown task", "a verified task", "another repository", "its own session",
                                  "a wrap outside git"])
def test_an_item_that_verify_would_have_refused_writes_nothing(conn, case: str, label: str) -> None:
    pending = {}
    if case == "unknown task":
        item = tid("ffffffff")
    elif case == "a verified task":
        item = save_item(conn, label="verified")
    elif case == "another repository":
        item = save_item(conn, repo_root="/elsewhere", worktree_path="/elsewhere")
    elif case == "its own session":
        item = save_item(conn, session_id=SID)
    else:
        item = save_item(conn)
        pending = {"repo_root": None, "worktree_path": None}
    before = row_counts(conn)
    plan = plan_for(closing_doc([item], **pending), decisions(labels(label), [YES]))
    with pytest.raises(PendingError, match=r"malformed: claims\[0\]\.closes"):
        wrap.write_wrap(conn, plan)
    assert (row_counts(conn), closures(conn)) == (before, [])


# ---------------------------------------------------------------- what can happen between verify and save


@pytest.mark.parametrize(("label", "answers"), [("confirmed_by_user", [YES]), ("claimed_only", None)])
def test_an_item_another_wrap_closed_meanwhile_is_skipped(conn, label: str, answers) -> None:
    item = save_item(conn)
    plan = plan_for(closing_doc([item]), decisions(labels(label), answers))
    other = plan_for(closing_doc([item], session_id=THIRD), decisions(labels("dropped"), [YES]), session_id=THIRD)
    wrap.write_wrap(conn, other)
    result = wrap.write_wrap(conn, plan)
    assert states(result) == {0: [(item[:8], "already_closed")]}
    assert [row[1] for row in closures(conn)] == [other.task_rows[0]["id"]]  # the first closing stands
    assert row_counts(conn)[0] == 3


def test_items_are_checked_while_the_ledger_is_locked(conn, monkeypatch: pytest.MonkeyPatch) -> None:
    """Checked any earlier, an item could be closed by another wrap before this one writes."""
    item, locked, look_up = save_item(conn), [], wrap.named_item

    def spy(c, task_id: str):
        locked.append(c.in_transaction)
        return look_up(c, task_id)

    monkeypatch.setattr(wrap, "named_item", spy)
    result = wrap.write_wrap(conn, plan_for(closing_doc([item]), decisions(labels("dropped"), [YES])))
    assert locked == [True] and states(result) == {0: [(item[:8], "closes")]}


def test_an_item_its_session_replaced_meanwhile_is_not_closed(conn) -> None:
    item = save_item(conn)
    plan = plan_for(closing_doc([item]), decisions(labels("confirmed_by_user"), [YES]))
    again = save_item(conn, created_ms=T_VERIFY - 1)
    result = wrap.write_wrap(conn, plan)
    assert (states(result), closures(conn)) == ({0: [(item[:8], "replaced")]}, [])
    assert [i.task_id for i in open_items(conn, **HERE)] == [again] and result.open_now == 1


def test_a_failure_while_closing_saves_nothing(conn) -> None:
    item = save_item(conn)
    conn.execute("CREATE TRIGGER boom BEFORE INSERT ON closures BEGIN SELECT RAISE(ABORT, 'boom'); END")
    before = row_counts(conn)
    with pytest.raises(Exception, match="boom"):
        wrap.write_wrap(conn, plan_for(closing_doc([item]), decisions(labels("dropped"), [YES])))
    assert row_counts(conn) == before and not conn.in_transaction
    assert [i.task_id for i in open_items(conn, **HERE)] == [item]


# ---------------------------------------------------------------- the summary


def _summary(conn, plan) -> list[str]:
    return wrap.format_summary(plan, wrap.write_wrap(conn, plan)).splitlines()


def test_the_summary_shows_both_texts_for_each_closed_item(conn) -> None:
    item = save_item(conn)
    failed = save_item(conn, "Tests pass", "failed", session_id=THIRD)
    lines = _summary(conn, plan_for(closing_doc([item, failed]), decisions(labels("confirmed_by_user"), [YES])))
    at = lines.index("confirmed by user  Pushed main to origin · answer pass")
    assert lines[at + 1:at + 4] == [
        f'  closes {item[:8]} (open): "Push main to a remote"',
        f'  closes {failed[:8]} (failed): "Tests pass"',
        "",
    ]
    assert lines[at + 4:at + 6] == ["Labels: 1 confirmed by user", "Open items in this repository now: 0"]


@pytest.mark.parametrize(
    ("label", "rows", "why"),
    [("claimed_only", [], "a claimed only claim closes nothing"), ("open", [], "an open claim closes nothing"),
     ("failed", [ev(result="fail")], "a failed claim closes nothing")],
)
def test_the_summary_says_why_an_item_is_still_open(conn, label: str, rows, why: str) -> None:
    item = save_item(conn)
    lines = _summary(conn, plan_for(closing_doc([item], rows=rows), decisions(labels(label))))
    assert f'  still open {item[:8]}: "Push main to a remote" ({why})' in lines
    assert f"Open items in this repository now: {1 if label == 'claimed_only' else 2}" in lines


def test_the_summary_of_an_item_closed_or_replaced_meanwhile(conn) -> None:
    item = save_item(conn)
    moved = save_item(conn, "Write the docs", session_id="dddd")
    plan = plan_for(closing_doc([item, moved]), decisions(labels("confirmed_by_user"), [YES]))
    wrap.write_wrap(conn, plan_for(closing_doc([item], session_id=THIRD), decisions(labels("dropped"), [YES]),
                                   session_id=THIRD))
    save_item(conn, "Write the docs", session_id="dddd", created_ms=T_VERIFY - 1)
    lines = _summary(conn, plan)
    assert f'  already closed {item[:8]}: "Push main to a remote" (by another wrap)' in lines
    assert f'  replaced {moved[:8]}: "Write the docs" (its session saved a new wrap)' in lines


def test_the_summary_outside_git_has_no_count(conn) -> None:
    doc = make_pending([("Read the notes", [])], repo_root=None, worktree_path=None)
    assert "Open items in this repository now: not available (no git repository found)" in _summary(
        conn, plan_for(doc, decisions(labels("claimed_only"))))


def test_an_items_text_stays_on_one_line_and_never_sounds_finished(conn) -> None:
    item = save_item(conn, "Push\nmain \x1b[31mnow")
    lines = _summary(conn, plan_for(closing_doc([item]), decisions(labels("dropped"), [YES])))
    assert f'  closes {item[:8]} (open): "Push\\nmain \\x1b[31mnow"' in lines
    assert not re.search(r"\b(done|complete|completed|finished|success|successfully)\b", "\n".join(lines), re.I)
