"""`wrap verify`'s input: every rule of §4.2, with the first rule broken named (docs/M2.md §4.2, D-C4)."""

from __future__ import annotations

import json

import pytest

from session_ledger.wrap import (
    CLAIM_MAX,
    MAX_CHECKS_PER_CLAIM,
    MAX_CLAIMS,
    STDIN_MAX_BYTES,
    CheckRequest,
    Claim,
    InvalidInput,
    parse_claims,
)


def _raw(doc) -> bytes:
    return json.dumps(doc).encode()


def _claims(*items) -> bytes:
    return _raw({"claims": list(items)})


def test_the_spec_example_parses() -> None:
    raw = _claims({"text": "Added the --since flag to list", "checks": [
        {"kind": "file_changed", "path": "src/session_ledger/listing.py"},
        {"kind": "commit", "sha": "ABC1234"},
        {"kind": "check_command", "name": "unit tests"}]})
    assert parse_claims(raw) == (Claim("Added the --since flag to list", (
        CheckRequest("file_changed", "src/session_ledger/listing.py"),
        CheckRequest("commit", "abc1234"),
        CheckRequest("check_command", "unit tests"))),)


def test_no_claims_and_claims_without_checks_are_fine() -> None:
    assert parse_claims(_claims()) == ()
    assert parse_claims(_claims({"text": "Left the docs unfinished"})) == (Claim("Left the docs unfinished", ()),)
    assert parse_claims(_claims({"text": " x ", "checks": []})) == (Claim("x", ()),)


def test_repeated_checks_in_one_claim_collapse() -> None:
    check = {"kind": "file_exists", "path": "a"}
    assert parse_claims(_claims({"text": "x", "checks": [check, check]}))[0].checks == (CheckRequest("file_exists", "a"),)


def test_the_limits_are_allowed_exactly() -> None:
    checks = [{"kind": "file_exists", "path": f"f{i}"} for i in range(MAX_CHECKS_PER_CLAIM)]
    claims = [{"text": "t" * CLAIM_MAX, "checks": checks} for _ in range(MAX_CLAIMS)]
    parsed = parse_claims(_claims(*claims))
    assert (len(parsed), len(parsed[0].checks), len(parsed[0].text)) == (30, 10, 500)
    for sha in ("a" * 7, "a" * 40, "a" * 64):
        assert parse_claims(_claims({"text": "x", "checks": [{"kind": "commit", "sha": sha}]}))


def _invalid(raw: bytes) -> str:
    with pytest.raises(InvalidInput) as info:
        parse_claims(raw)
    return str(info.value)


def check(**fields) -> bytes:
    return _claims({"text": "x", "checks": [fields]})


INVALID = {
    "not JSON": (b"{claims: []}", "not UTF-8 JSON"),
    "not UTF-8": (b'{"claims": ["\xff"]}', "not UTF-8 JSON"),
    "empty input": (b"", "not UTF-8 JSON"),
    "a list": (_raw([]), 'exactly one key, "claims"'),
    "extra top key": (_raw({"claims": [], "answers": []}), 'exactly one key, "claims"'),
    "claims not a list": (_raw({"claims": {}}), "claims must be a list"),
    "31 claims": (_claims(*[{"text": "x"}] * 31), "more than 30 claims"),
    "claim not an object": (_claims("x"), "claims[0] must be an object"),
    "unknown claim key": (_claims({"text": "x", "label": "verified"}), "claims[0] has an unknown key 'label'"),
    "text missing": (_claims({"checks": []}), "claims[0].text must be a non-empty string"),
    "text blank": (_claims({"text": "  \n"}), "claims[0].text must be a non-empty string"),
    "text not a string": (_claims({"text": 5}), "claims[0].text must be a non-empty string"),
    "text with NUL": (_claims({"text": "a\x00b"}), "claims[0].text must be a non-empty string"),
    "text too long": (_claims({"text": "t" * 501}), "claims[0].text is longer than 500 characters"),
    "checks not a list": (_claims({"text": "x", "checks": "file_exists"}), "claims[0].checks must be a list"),
    "11 checks": (_claims({"text": "x", "checks": [{"kind": "file_exists", "path": f"{i}"} for i in range(11)]}),
                  "claims[0] has more than 10 checks"),
    "check not an object": (_claims({"text": "x", "checks": ["a"]}), "claims[0].checks[0] must be an object"),
    "unknown kind": (check(kind="file_deleted", path="a"), "claims[0].checks[0].kind must be one of"),
    "kind missing": (check(path="a"), "claims[0].checks[0].kind must be one of"),
    "user_answer is not a check": (check(kind="user_answer", question="q"), "kind must be one of"),
    "wrong key for kind": (check(kind="commit", path="a"), "unknown key 'path'"),
    "extra key": (check(kind="file_exists", path="a", result="pass"), "unknown key 'result'"),
    "path missing": (check(kind="file_created"), "claims[0].checks[0].path must be a non-empty string"),
    "path empty": (check(kind="file_changed", path=""), ".path must be"),
    "path not a string": (check(kind="file_exists", path=["a"]), ".path must be"),
    "path too long": (check(kind="file_exists", path="a" * 4097), ".path must be"),
    "path with NUL": (check(kind="file_exists", path="a\x00b"), ".path must be"),
    "sha too short": (check(kind="commit", sha="abc123"), ".sha must be 7 to 64 hexadecimal characters"),
    "sha too long": (check(kind="commit", sha="a" * 65), ".sha must be"),
    "sha not hex": (check(kind="commit", sha="HEAD~1xx"), ".sha must be"),
    "sha a branch name": (check(kind="commit", sha="main"), ".sha must be"),
    "sha option-like": (check(kind="commit", sha="--all"), ".sha must be"),
    "sha not a string": (check(kind="commit", sha=1234567), ".sha must be"),
    "name missing": (check(kind="check_command"), ".name must be a non-empty string"),
    "name blank": (check(kind="check_command", name=" "), ".name must be"),
    "name too long": (check(kind="check_command", name="n" * 201), ".name must be"),
}


@pytest.mark.parametrize("case", sorted(INVALID))
def test_each_rule_names_the_first_problem(case: str) -> None:
    raw, fragment = INVALID[case]
    message = _invalid(raw)
    assert fragment in message, message
    assert "\n" not in message


def test_the_first_problem_wins() -> None:
    raw = _claims({"text": "ok"}, {"text": ""}, {"text": "x", "checks": [{"kind": "nope"}]})
    assert _invalid(raw) == "claims[1].text must be a non-empty string"


def test_input_over_1_mib_is_refused_before_parsing() -> None:
    assert _invalid(b" " * (STDIN_MAX_BYTES + 1)) == "the input is larger than 1 MiB"
    assert _invalid(b" " * STDIN_MAX_BYTES) == "the input is not UTF-8 JSON"
