"""`wrap save`: label rules, answers, one task per claim, one transaction (docs/M2.md §3.1, §3.2, §4.3, D-D1–D-D4)."""

from __future__ import annotations

import dataclasses
import json
import sqlite3

import pytest
from helpers import event_id, make_event
from wrapdata import SID, T_VERIFY, decisions, ev, labels, make_pending, plan_for, row_counts, saved_wrap

from session_ledger import db, wrap
from session_ledger.wrap import AlreadySaved, InvalidInput, PendingError, load_pending_wrap, write_wrap

OTHER = "845ead76-8138-4144-b2a7-8661f58db9f3"
NOW = T_VERIFY + 5_000


@pytest.fixture
def conn(isolated):
    c = db.connect(isolated.paths.db, busy_timeout_ms=1000)
    yield c
    c.close()


def _refused(doc, raw: bytes, *, session_id: str = SID) -> InvalidInput:
    with pytest.raises(InvalidInput) as info:
        plan_for(doc, raw, session_id=session_id)
    return info.value


def _one_claim(*rows) -> dict:
    return make_pending([("The claim", list(rows))])


# ---------------------------------------------------------------- §3.1 through save


PASS = ev("file_changed", result="pass")
PASS_MIXED = ev("file_changed", result="pass", attribution="mixed")
PASS_UNKNOWN = ev("commit", target="c" * 40, result="pass", attribution="unknown")
FAIL = ev("check_command", target="unit tests", result="fail")
EXISTS = ev("file_exists", result="pass")
SKIPPED = ev("file_created", result="skipped", attribution="unknown")
YES = {"question": "Does the export work?", "answer": "Yes", "result": "pass", "claims": [0]}
NO = {"question": "Does the export work?", "answer": "No", "result": "fail", "claims": [0]}
DROP = {"question": "Still want the export?", "answer": "No, drop it", "result": "pass", "claims": [0]}

TABLE = [
    # (rows, answers, label, allowed)
    ([PASS], None, "verified", True),
    ([PASS, EXISTS, SKIPPED], None, "verified", True),
    ([ev("check_command", target="t", result="pass")], None, "verified", True),
    ([PASS_MIXED], None, "verified", False),
    ([PASS_UNKNOWN], None, "verified", False),
    ([EXISTS], None, "verified", False),
    ([PASS, FAIL], None, "verified", False),
    ([], [YES], "verified", False),
    ([], [YES], "confirmed_by_user", True),
    ([PASS_MIXED], [YES], "confirmed_by_user", True),
    ([], [NO], "confirmed_by_user", False),
    ([PASS], None, "confirmed_by_user", False),
    ([FAIL], None, "failed", True),
    ([ev("file_exists", result="fail")], None, "failed", True),
    ([], [NO], "failed", True),
    ([PASS], None, "failed", False),
    ([SKIPPED], None, "failed", False),
    ([], None, "claimed_only", True),
    ([FAIL], None, "claimed_only", True),
    ([], None, "open", True),
    ([PASS], None, "open", True),
    ([], [DROP], "dropped", True),
    ([], [NO], "dropped", True),
    ([FAIL], None, "dropped", False),
]


@pytest.mark.parametrize(("rows", "answers", "label", "allowed"), TABLE)
def test_every_label_rule_through_save(conn, rows, answers, label: str, allowed: bool) -> None:
    doc = _one_claim(*rows)
    raw = decisions(labels(label), answers)
    if allowed:
        write_wrap(conn, plan_for(doc, raw))
        assert row_counts(conn) == (1, len(rows) + len(answers or ()), 1)
    else:
        err = _refused(doc, raw)
        assert err.code == "labels"
        assert str(err).startswith(f"tasks[0] (claim 0): label {label!r} isn't allowed: ")
        assert row_counts(conn) == (0, 0, 0)


def test_a_failing_row_can_not_be_left_out() -> None:
    """D-D1: the task's evidence is every row verify recorded for its claim."""
    err = _refused(_one_claim(PASS, FAIL), decisions(labels("verified")))
    assert str(err) == "tasks[0] (claim 0): label 'verified' isn't allowed: a linked check failed"


def test_a_passing_row_of_another_claim_never_counts() -> None:
    doc = make_pending([("Claim with proof", [PASS]), ("Claim without proof", [EXISTS])])
    err = _refused(doc, decisions(labels("verified", "verified")))
    assert str(err).startswith("tasks[1] (claim 1): label 'verified' isn't allowed: no linked")
    plan = plan_for(doc, decisions(labels("verified", "claimed_only")))
    assert [json.loads(t["evidence_ids_json"]) for t in plan.task_rows] == [[PASS["id"]], [EXISTS["id"]]]


def test_answers_link_only_to_the_claims_they_name() -> None:
    doc = make_pending([("A", [PASS]), ("B", []), ("C", [FAIL])])
    answers = [{**YES, "claims": [1]}, {**DROP, "claims": [2, 1]}]
    plan = plan_for(doc, decisions(labels("verified", "confirmed_by_user", "dropped"), answers))
    yes_id, drop_id = (r["id"] for r in plan.evidence_rows if r["kind"] == "user_answer")
    links = [json.loads(t["evidence_ids_json"]) for t in plan.task_rows]
    assert links == [[PASS["id"]], [yes_id, drop_id], [FAIL["id"], drop_id]]
    err = _refused(doc, decisions(labels("confirmed_by_user", "open", "open"), answers))
    assert str(err).startswith("tasks[0] (claim 0): label 'confirmed_by_user' isn't allowed")


def test_the_first_label_problem_is_named() -> None:
    doc = make_pending([("A", [PASS]), ("B", []), ("C", [])])
    err = _refused(doc, decisions(labels("verified", "failed", "dropped")))
    assert str(err) == "tasks[1] (claim 1): label 'failed' isn't allowed: no linked check failed"


# ---------------------------------------------------------------- one task per claim, answers' claims


@pytest.mark.parametrize(
    ("tasks", "message"),
    [
        ([{"claim_index": 0, "label": "open"}], "no task for claim 1"),
        ([], "no task for claim 0"),
        ([{"claim_index": 0, "label": "open"}, {"claim_index": 0, "label": "open"}],
         "tasks[1] is a second task for claim 0"),
        ([{"claim_index": 0, "label": "open"}, {"claim_index": 1, "label": "open"},
          {"claim_index": 2, "label": "open"}], "tasks[2].claim_index 2 is not a claim of this wrap (it has 2 claims)"),
    ],
)
def test_exactly_one_task_per_claim(tasks, message: str) -> None:
    doc = make_pending([("A", []), ("B", [])])
    err = _refused(doc, decisions(tasks))
    assert (str(err), err.code) == (message, "input")


def test_an_answer_naming_an_unknown_claim() -> None:
    doc = make_pending([("A", [])])
    err = _refused(doc, decisions(labels("open"), [{**YES, "claims": [0, 3]}]))
    assert str(err) == "answers[0].claims names claim 3, which this wrap doesn't have (it has 1 claim)"


def test_another_sessions_pending_wrap() -> None:
    doc = make_pending([("A", [])], session_id=OTHER)
    err = _refused(doc, decisions(labels("open")))
    assert err.code == "other_session"
    assert str(err) == f"the pending wrap {doc['wrap_id'][:8]} belongs to another session"


# ---------------------------------------------------------------- the rows written


def test_the_rows_written(isolated, conn) -> None:
    assert db.insert_event(conn, make_event(SID, occurred_ms=T_VERIFY - 60_000, key="ev-base-1"))
    shared = ev("check_command", target="unit tests", result="pass", attribution="mixed",
                reasons=["1 file already modified at start"], summary="exit 0 in 1.2 s")
    skipped = ev("file_created", target="x.txt", result="skipped", attribution="unknown",
                 summary="not checked: no baseline recorded for this session")
    doc = make_pending([("Added the flag", [PASS, shared]), ("Kept tests green", [shared, skipped])],
                       baseline_event_id=event_id(conn, "ev-base-1"),
                       overlapping=[{"session_id": OTHER, "run_kind": "headless", "first_ms": 1, "last_ms": 2}],
                       checks_status="used")
    doc["checks"]["sha256"] = "ab" * 32
    raw = decisions([{"claim_index": 0, "label": "verified", "note": "  "},
                     {"claim_index": 1, "label": "confirmed_by_user", "note": "ran them myself"}],
                    [{**YES, "claims": [1]}])
    plan = plan_for(doc, raw, now=NOW)
    write_wrap(conn, plan)

    conn.row_factory = sqlite3.Row
    (w,) = conn.execute("SELECT * FROM wraps").fetchall()
    assert dict(w) == {
        "id": doc["wrap_id"], "session_id": SID, "baseline_event_id": doc["baseline"]["event_id"],
        "baseline_quality": "complete", "repo_root": "/r", "git_common_dir": "/r/.git", "worktree_path": "/r",
        "head_sha": "d" * 40,
        "overlapping_json": db.canonical_json(doc["overlapping"]), "checks_status": "used",
        "checks_sha256": "ab" * 32, "claim_count": 2, "verified_ms": T_VERIFY, "tool_version": doc["tool_version"],
        "created_ms": NOW,
    }
    rows = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM evidence")}
    assert len(rows) == 4
    assert rows[shared["id"]]["claim_index"] is None and rows[PASS["id"]]["claim_index"] == 0
    assert json.loads(rows[shared["id"]]["detail_json"]) == {
        **shared["detail"], "summary": "exit 0 in 1.2 s", "attribution_reasons": ["1 file already modified at start"]}
    assert json.loads(rows[skipped["id"]]["detail_json"])["summary"].startswith("not checked: no baseline")
    assert rows[PASS["id"]]["created_ms"] == T_VERIFY
    (answer_row,) = (r for r in rows.values() if r["kind"] == "user_answer")
    assert (answer_row["claim_index"], answer_row["target"], answer_row["result"], answer_row["attribution"],
            answer_row["created_ms"]) == (1, YES["question"], "pass", "n/a", NOW)
    assert json.loads(answer_row["detail_json"]) == {"question": YES["question"], "answer": "Yes"}
    tasks = [dict(r) for r in conn.execute("SELECT * FROM tasks ORDER BY claim_index")]
    assert [(t["claim_index"], t["claim"], t["label"], t["note"]) for t in tasks] == [
        (0, "Added the flag", "verified", None), (1, "Kept tests green", "confirmed_by_user", "ran them myself")]
    assert json.loads(tasks[1]["evidence_ids_json"]) == [shared["id"], skipped["id"], answer_row["id"]]
    assert {(t["session_id"], t["repo_root"], t["wrap_id"], t["created_ms"]) for t in tasks} == {
        (SID, "/r", doc["wrap_id"], NOW)}
    assert all(len(t["id"]) == 32 for t in tasks) and len(answer_row["id"]) == 32


def test_a_wrap_with_no_claims(conn) -> None:
    plan = saved_wrap(conn, [], [])
    assert row_counts(conn) == (1, 0, 0)
    assert conn.execute("SELECT claim_count FROM wraps").fetchone()[0] == 0
    assert plan.task_rows == ()


def test_a_wrap_outside_git(conn) -> None:
    saved_wrap(conn, [("Wrote notes", [EXISTS])], ["claimed_only"], repo_root=None, worktree_path=None,
               changes=None, attribution=("unknown", ["no baseline recorded for this session"]))
    assert conn.execute("SELECT repo_root FROM tasks").fetchone()[0] is None


def test_a_wrap_is_saved_once(conn) -> None:
    doc = make_pending([("A", [])])
    raw = decisions(labels("open"))
    write_wrap(conn, plan_for(doc, raw))
    with pytest.raises(AlreadySaved):
        write_wrap(conn, plan_for(doc, raw))
    assert row_counts(conn) == (1, 0, 1)


def test_a_missing_baseline_event_is_a_malformed_pending_wrap(conn) -> None:
    doc = make_pending([("A", [PASS])], baseline_event_id="not-in-the-ledger")
    with pytest.raises(PendingError, match="malformed: its baseline event is not in the ledger"):
        write_wrap(conn, plan_for(doc, decisions(labels("verified"))))
    assert row_counts(conn) == (0, 0, 0)


def test_one_transaction_nothing_is_written_when_a_later_insert_fails(conn, monkeypatch) -> None:
    real = wrap._insert

    def failing(c, table, rows):
        if table == "tasks":
            raise RuntimeError("disk on fire")
        return real(c, table, rows)

    monkeypatch.setattr(wrap, "_insert", failing)
    plan = plan_for(make_pending([("A", [PASS, FAIL])]), decisions(labels("failed")))
    with pytest.raises(RuntimeError):
        write_wrap(conn, plan)
    assert row_counts(conn) == (0, 0, 0)
    assert not conn.in_transaction


def test_a_constraint_failure_rolls_everything_back(conn) -> None:
    plan = plan_for(make_pending([("A", [PASS])]), decisions(labels("verified")))
    broken = dict(plan.task_rows[0], label="not-a-label")
    with pytest.raises(db.LedgerDBError):
        write_wrap(conn, dataclasses.replace(plan, task_rows=(broken,)))
    assert row_counts(conn) == (0, 0, 0)


def test_saved_rows_are_append_only(conn) -> None:
    saved_wrap(conn, [("A", [PASS])], ["verified"])
    for table in ("wraps", "evidence", "tasks"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(f"UPDATE {table} SET created_ms = 0")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(f"DELETE FROM {table}")


# ---------------------------------------------------------------- a pending file that was edited (§10)


def _malformed(doc) -> str:
    with pytest.raises(PendingError) as info:
        load_pending_wrap(doc, doc.get("wrap_id", "x" * 32))
    message = str(info.value)
    assert message.startswith("pending wrap is malformed: ")
    return message


def _edit(change) -> dict:
    doc = make_pending([("A", [ev()]), ("B", [ev("commit", target="c" * 40)])])
    change(doc)
    return doc


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(format=2),
        lambda d: d.pop("session_id"),
        lambda d: d.update(verified_ms="now"),
        lambda d: d.update(verified_ms=True),
        lambda d: d.update(baseline={"event_id": 5, "quality": "complete", "occurred_ms": 1}),
        lambda d: d.update(baseline={"event_id": "e", "quality": "great", "occurred_ms": 1}),
        lambda d: d.update(overlapping=[{"session_id": OTHER}]),
        lambda d: d.update(attribution={"value": "probably", "reasons": []}),
        lambda d: d["checks"].update(status="fine"),
        lambda d: d["claims"].pop(0),
        lambda d: d["claims"][0].update(text=""),
        lambda d: d["claims"][0].update(text="t" * 501),
        lambda d: d["claims"][0]["evidence_ids"].append("f" * 32),
        lambda d: d["evidence"][0].update(kind="user_answer"),
        lambda d: d["evidence"][0].update(result="passed"),
        lambda d: d["evidence"][0].update(attribution="mine"),
        lambda d: d["evidence"][0].update(detail="exists"),
        lambda d: d["evidence"][0].pop("target"),
        lambda d: d["evidence"][1].update(id=d["evidence"][0]["id"]),
        lambda d: d["evidence"][0].update(claim_index=7),
        lambda d: d.update(changes=[{"status": "M"}]),
        lambda d: d.update(claims=[*d["claims"], *[{"claim_index": i, "text": "x", "evidence_ids": []}
                                                 for i in range(2, 31)]]),
    ],
)
def test_a_malformed_pending_wrap_is_refused(change) -> None:
    _malformed(_edit(change))


def test_the_pending_wrap_id_must_match() -> None:
    doc = make_pending([("A", [])])
    with pytest.raises(PendingError, match="malformed: its wrap id"):
        load_pending_wrap(doc, "0" * 32)
