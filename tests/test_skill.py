"""M2-CP-E: the packaged `/wrap` skill (docs/M2.md §5, §7; M2-CP0 B2, B6, B7).

These tests read the packaged file only, never `~/.claude/skills/` (CLAUDE.md testing rules).
"""

from __future__ import annotations

import importlib.resources
import re
import tomllib
from pathlib import Path

import pytest

from session_ledger import items, wrap

SID_VAR = "${CLAUDE_SESSION_ID}"
CONTEXT_CMD = f"session-ledger wrap context --session {SID_VAR}"
VERIFY_LINE = f"session-ledger wrap verify --session {SID_VAR} <<'EOF'"
SAVE_LINE = f"session-ledger wrap save --session {SID_VAR} --wrap WRAP_ID <<'EOF'"
ALLOWED = "Bash(session-ledger wrap *)"


@pytest.fixture(scope="module")
def raw() -> bytes:
    return importlib.resources.files("session_ledger").joinpath("skill", "SKILL.md").read_bytes()


@pytest.fixture(scope="module")
def text(raw: bytes) -> str:
    return raw.decode("utf-8")


def _frontmatter(text: str) -> tuple[dict[str, str], str]:
    lines = text.split("\n")
    assert lines[0] == "---"
    end = lines.index("---", 1)
    fields = {}
    for line in lines[1:end]:
        key, sep, value = line.partition(": ")
        assert sep, line
        fields[key] = value
    return fields, "\n".join(lines[end + 1 :])


def _heredoc(text: str, first_line: str) -> bytes:
    lines = text.split("\n")
    start = lines.index(first_line) + 1
    end = lines.index("EOF", start)
    return "\n".join(lines[start:end]).encode()


def test_skill_bytes_is_the_packaged_file(raw: bytes) -> None:
    assert wrap.skill_bytes() == raw


def test_encoding_and_size(raw: bytes) -> None:
    raw.decode("utf-8")
    assert b"\r" not in raw and raw.endswith(b"\n") and not raw.endswith(b"\n\n")
    assert len(raw) < 16 * 1024
    assert not re.search(rb"[\x00-\x08\x0b-\x1f\x7f]", raw)


def test_frontmatter(text: str) -> None:
    fields, _ = _frontmatter(text)
    assert list(fields) == ["name", "description", "disable-model-invocation", "allowed-tools"]
    assert fields["name"] == "wrap"
    assert fields["disable-model-invocation"] == "true"
    assert fields["allowed-tools"] == ALLOWED
    assert 20 <= len(fields["description"]) <= 250 and ":" not in fields["description"]


def test_exactly_one_bang_command_and_it_is_wrap_context(text: str) -> None:
    assert text.count("!`") == 1
    assert not any(line.lstrip().startswith("```!") for line in text.split("\n"))
    (command,) = re.findall(r"!`([^`]*)`", text)
    assert command == CONTEXT_CMD


def test_allowed_tools_covers_the_bang_command(text: str) -> None:
    fields, _ = _frontmatter(text)
    pattern = re.fullmatch(r"Bash\((.*) \*\)", fields["allowed-tools"])
    assert pattern is not None
    assert CONTEXT_CMD.startswith(pattern.group(1) + " ")


def test_every_dollar_is_the_session_id_substitution(text: str) -> None:
    assert text.count(SID_VAR) == 3  # the context, verify and save commands
    assert "$" not in text.replace(SID_VAR, "")


def test_verify_and_save_use_quoted_heredocs_and_the_long_timeout(text: str) -> None:
    lines = text.split("\n")
    assert lines.count(VERIFY_LINE) == 1 and lines.count(SAVE_LINE) == 1
    assert "<<EOF" not in text and '<<"EOF"' not in text
    assert "600000 ms" in text


def test_the_verify_example_is_valid_input(text: str) -> None:
    claims = wrap.parse_claims(_heredoc(text, VERIFY_LINE))
    assert len(claims) == 1 and claims[0].checks


def test_the_save_example_is_valid_input(text: str) -> None:
    decisions = wrap.parse_decisions(_heredoc(text, SAVE_LINE))
    assert len(decisions.answers) == 1 and len(decisions.tasks) == 1


def test_names_every_check_kind_and_label(text: str) -> None:
    for kind in wrap.CHECK_KEYS:
        assert f'"kind": "{kind}"' in text, kind
    for label in wrap.LABELS:
        assert f"`{label}`" in text, label


@pytest.mark.parametrize(
    "phrase",
    [
        f"at most {wrap.MAX_CLAIMS} claims",
        f"at most {wrap.CLAIM_MAX} characters",
        f"at most {wrap.MAX_CHECKS_PER_CLAIM} checks",
        f"at most {wrap.ANSWERS_MAX} questions",
        f"at most {wrap.QUESTION_MAX} characters",
        f"at most {wrap.NOTE_MAX} characters",
    ],
)
def test_limits_match_the_cli(text: str, phrase: str) -> None:
    assert phrase in text


def test_steps_stop_on_a_context_error_and_never_call_the_work_done(text: str) -> None:
    assert "`wrap-context-error:`" in text and "`Stop:`" in text
    sentences = [s for s in re.split(r"(?<=[.:])\s+", text) if re.search(r"\b(done|complete|finished)\b", s)]
    assert len(sentences) == 1 and sentences[0].startswith("Add no words that say the work is done")


def test_pyproject_ships_the_skill_as_package_data() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parent.parent / "pyproject.toml").read_text())
    assert "skill/SKILL.md" in pyproject["tool"]["setuptools"]["package-data"]["session_ledger"]


# ---------------------------------------------------------------- closing items (docs/M3.md §5)


def _step(text: str, number: int) -> str:
    return text.partition(f"\n## {number}. ")[2].partition("\n## ")[0]


def test_step_1_notes_the_items_wrap_context_prints(text: str) -> None:
    assert "open items from earlier sessions" in _step(text, 1) and "this session's own earlier items" in _step(text, 1)


def test_step_2_says_how_to_close_an_earlier_item(text: str) -> None:
    step = _step(text, 2)
    (example,) = re.findall(r"`(\{\"text\".*?\})`", step)
    (claim,) = wrap.parse_claims(b'{"claims": [' + example.encode() + b"]}")
    assert len(claim.closes) == 1
    for phrase in ("Use an id only if the claim is about the same thing.", "it is already recorded",
                   f"at most {wrap.MAX_CLOSES_PER_CLAIM} ids", "Choose the label from the evidence, never to close an item."):
        assert phrase in step, phrase
    for label in items.CLOSING_LABELS:
        assert f"`{label}`" in step, label


def test_steps_5_and_7_mention_earlier_items(text: str) -> None:
    assert "Ask about an earlier item only if this conversation touched it or the user mentioned it." in _step(text, 5)
    assert "which items closed" in _step(text, 7) and "still open" in _step(text, 7)


def test_there_are_still_seven_steps(text: str) -> None:
    assert re.findall(r"^## (\d)\. ", text, re.M) == [str(n) for n in range(1, 8)]
