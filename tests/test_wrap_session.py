"""M2-CP-A: the /wrap session check (docs/M2.md MD3; M2-CP0 B1–B4)."""

from __future__ import annotations

import os

import pytest

from session_ledger.wrapctx import SESSION_ENV, SessionCheckError, check_session

SID = "6a1175e6-5dda-42a6-bbc2-eb269d8f4ef0"
OTHER = "845ead76-8138-4144-b2a7-8661f58db9f3"


def _code(arg: str | None, env: dict[str, str]) -> str:
    with pytest.raises(SessionCheckError) as caught:
        check_session(arg, env)
    return caught.value.code


def test_the_test_environment_never_carries_a_real_session_id() -> None:
    assert SESSION_ENV == "CLAUDE_CODE_SESSION_ID"
    assert SESSION_ENV not in os.environ


def test_match_returns_the_id() -> None:
    assert check_session(SID, {SESSION_ENV: SID}) == SID


@pytest.mark.parametrize("arg", [None, "", "   ", "${CLAUDE_SESSION_ID}", "$CLAUDE_SESSION_ID", "{CLAUDE_SESSION_ID}"])
def test_substitution_missing(arg: str | None) -> None:
    assert _code(arg, {SESSION_ENV: SID}) == "substitution_missing"


@pytest.mark.parametrize("env", [{}, {SESSION_ENV: ""}, {SESSION_ENV: "  "}])
def test_environment_missing(env: dict[str, str]) -> None:
    assert _code(SID, env) == "environment_missing"


@pytest.mark.parametrize(
    ("arg", "env_value"),
    [
        ("abc/def", "abc/def"),
        ("a" * 129, "a" * 129),
        (SID, "not an id"),
        ("x;rm", SID),
    ],
)
def test_invalid_ids(arg: str, env_value: str) -> None:
    assert _code(arg, {SESSION_ENV: env_value}) == "invalid"


def test_mismatch_names_only_prefixes() -> None:
    with pytest.raises(SessionCheckError) as caught:
        check_session(OTHER, {SESSION_ENV: SID})
    assert caught.value.code == "mismatch"
    message = str(caught.value)
    assert OTHER[:8] in message and SID[:8] in message
    assert OTHER not in message and SID not in message
