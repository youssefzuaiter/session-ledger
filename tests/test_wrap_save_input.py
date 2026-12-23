"""`wrap save`'s input: every rule of §4.3 as D-D3 states it, the first rule broken named (docs/M2.md §4.3)."""

from __future__ import annotations

import json

import pytest

from session_ledger.wrap import (
    ANSWER_MAX,
    ANSWERS_MAX,
    NOTE_MAX,
    QUESTION_MAX,
    STDIN_MAX_BYTES,
    Answer,
    Decisions,
    InvalidInput,
    TaskDecision,
    parse_decisions,
)


def _raw(doc) -> bytes:
    return json.dumps(doc).encode()


def _doc(tasks=None, answers=None, **extra) -> bytes:
    doc = {"tasks": [{"claim_index": 0, "label": "claimed_only"}] if tasks is None else tasks}
    if answers is not None:
        doc["answers"] = answers
    doc.update(extra)
    return _raw(doc)


ANSWER = {"question": "Did the export work for you?", "answer": "Yes", "result": "pass", "claims": [0]}


def test_the_spec_example_parses() -> None:
    raw = _doc(tasks=[{"claim_index": 0, "label": "verified", "note": None},
                      {"claim_index": 1, "label": "confirmed_by_user", "note": " checked by hand "}],
               answers=[{**ANSWER, "claims": [1, 0]}])
    assert parse_decisions(raw) == Decisions(
        (Answer("Did the export work for you?", "Yes", "pass", (1, 0)),),
        (TaskDecision(0, "verified", None), TaskDecision(1, "confirmed_by_user", "checked by hand")))


def test_answers_may_be_left_out_and_notes_are_optional() -> None:
    assert parse_decisions(_doc()) == Decisions((), (TaskDecision(0, "claimed_only", None),))
    assert parse_decisions(_doc(tasks=[])) == Decisions((), ())
    assert parse_decisions(_doc(answers=[])).answers == ()


def test_a_blank_note_is_no_note() -> None:
    assert parse_decisions(_doc(tasks=[{"claim_index": 0, "label": "open", "note": "  \n"}])).tasks[0].note is None


def test_the_limits_are_allowed_exactly() -> None:
    answers = [{"question": "q" * QUESTION_MAX, "answer": "a" * ANSWER_MAX, "result": "fail", "claims": [0]}] * 4
    tasks = [{"claim_index": 0, "label": "open", "note": "n" * NOTE_MAX}]
    parsed = parse_decisions(_doc(tasks=tasks, answers=answers))
    assert (len(parsed.answers), len(parsed.tasks[0].note)) == (ANSWERS_MAX, 500)
    assert (len(parsed.answers[0].question), len(parsed.answers[0].answer)) == (300, 300)


def _invalid(raw: bytes) -> str:
    with pytest.raises(InvalidInput) as info:
        parse_decisions(raw)
    return str(info.value)


def answer(**over) -> bytes:
    return _doc(answers=[{**ANSWER, **over}])


def without(key: str) -> bytes:
    return _doc(answers=[{k: v for k, v in ANSWER.items() if k != key}])


def task(**fields) -> bytes:
    return _doc(tasks=[fields])


INVALID = {
    "not JSON": (b"{tasks: []}", "the input is not UTF-8 JSON"),
    "not UTF-8": (b'{"tasks": ["\xff"]}', "the input is not UTF-8 JSON"),
    "empty input": (b"", "the input is not UTF-8 JSON"),
    "a list": (_raw([]), 'the input must be a JSON object with the key "tasks" and, optionally, "answers"'),
    "tasks missing": (_raw({"answers": []}), 'the key "tasks"'),
    "extra top key": (_doc(claims=[]), 'the key "tasks"'),
    "answers not a list": (_doc(answers={}), "answers must be a list"),
    "5 answers": (_doc(answers=[ANSWER] * 5), "more than 4 answers"),
    "answer not an object": (_doc(answers=["yes"]), "answers[0] must be an object"),
    "unknown answer key": (answer(asked_by="me"), "answers[0] has an unknown key 'asked_by'"),
    "question missing": (without("question"),
                         "answers[0].question must be a non-empty string of at most 300 characters"),
    "question blank": (answer(question=" "), "answers[0].question must be"),
    "question too long": (answer(question="q" * 301), "answers[0].question must be"),
    "question with NUL": (answer(question="a\x00b"), "answers[0].question must be"),
    "answer missing": (without("answer"), "answers[0].answer must be a non-empty string of at most 300 characters"),
    "answer not a string": (answer(answer=True), "answers[0].answer must be"),
    "answer too long": (answer(answer="a" * 301), "answers[0].answer must be"),
    "result missing": (without("result"), 'answers[0].result must be "pass" or "fail"'),
    "result skipped": (answer(result="skipped"), 'answers[0].result must be "pass" or "fail"'),
    "claims missing": (without("claims"), "answers[0].claims must be a non-empty list of claim indexes"),
    "claims empty": (answer(claims=[]), "answers[0].claims must be a non-empty list of claim indexes"),
    "claims not a list": (answer(claims=0), "answers[0].claims must be"),
    "claims with a bool": (answer(claims=[True]), "answers[0].claims must be"),
    "claims negative": (answer(claims=[-1]), "answers[0].claims must be"),
    "claims a string": (answer(claims=["0"]), "answers[0].claims must be"),
    "claims a float": (answer(claims=[0.0]), "answers[0].claims must be"),
    "claims repeated": (answer(claims=[1, 1]), "answers[0].claims names claim 1 twice"),
    "tasks not a list": (_raw({"tasks": {}}), "tasks must be a list"),
    "31 tasks": (_doc(tasks=[{"claim_index": i, "label": "open"} for i in range(31)]), "more than 30 tasks"),
    "task not an object": (_doc(tasks=["verified"]), "tasks[0] must be an object"),
    "unknown task key": (task(claim_index=0, label="open", why="x"), "tasks[0] has an unknown key 'why'"),
    "evidence_ids sent": (task(claim_index=0, label="verified", evidence_ids=["a"]),
                          "tasks[0] has an unknown key 'evidence_ids' (wrap save links each claim's evidence itself)"),
    "claim_index missing": (task(label="open"), "tasks[0].claim_index must be a whole number from 0"),
    "claim_index a bool": (task(claim_index=False, label="open"), "tasks[0].claim_index must be"),
    "claim_index negative": (task(claim_index=-1, label="open"), "tasks[0].claim_index must be"),
    "claim_index a string": (task(claim_index="0", label="open"), "tasks[0].claim_index must be"),
    "label missing": (task(claim_index=0), "tasks[0].label must be one of verified, confirmed_by_user, "
                                           "claimed_only, failed, open, dropped"),
    "label shown form": (task(claim_index=0, label="claimed only"), "tasks[0].label must be one of"),
    "label user_answer": (task(claim_index=0, label="user_answer"), "tasks[0].label must be one of"),
    "note not a string": (task(claim_index=0, label="open", note=5),
                          "tasks[0].note must be null or a string of at most 500 characters"),
    "note too long": (task(claim_index=0, label="open", note="n" * 501), "tasks[0].note must be"),
    "note with NUL": (task(claim_index=0, label="open", note="a\x00"), "tasks[0].note must be"),
}


@pytest.mark.parametrize("case", sorted(INVALID))
def test_each_rule_names_the_first_problem(case: str) -> None:
    raw, fragment = INVALID[case]
    message = _invalid(raw)
    assert fragment in message, message
    assert "\n" not in message


def test_answers_are_checked_before_tasks_and_the_first_problem_wins() -> None:
    raw = _doc(tasks=[{"claim_index": "x"}], answers=[ANSWER, {**ANSWER, "result": "maybe"}, {"question": ""}])
    assert _invalid(raw) == 'answers[1].result must be "pass" or "fail"'


def test_input_over_1_mib_is_refused_before_parsing() -> None:
    assert _invalid(b" " * (STDIN_MAX_BYTES + 1)) == "the input is larger than 1 MiB"
