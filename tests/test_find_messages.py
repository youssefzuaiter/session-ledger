"""Telling the messages of a readable file apart (docs/M6.md §3.1). Every text is made up.

The true list comes from `readable` itself. A wrong rule isn't a detail: a simpler one lost
750 messages in two real conversations (docs/m6-checkpoint0-findings.md S1).
"""

from __future__ import annotations

import random
import time
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

import pytest
from finds import DAY, claude, queued, tool, user, written

from session_ledger import find, readable


@pytest.fixture(autouse=True)
def utc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def found(text: str) -> list[tuple[str, str | None, str | None, int]]:
    file = find.parse(text)
    assert [m.number for m in file.messages] == list(range(1, len(file.messages) + 1))
    return [(m.who, m.clock, m.day, file.text[: m.start].count("\n") - 1) for m in file.messages]


def check(records: Sequence[Mapping[str, Any]]) -> find.File:
    text, true = written(records)
    assert found(text) == true
    return find.parse(text)


def texts(file: find.File) -> list[str]:
    return [file.text[m.start:m.end].strip("\n") for m in file.messages]


PASTED = written([user("Is `a` right?"), claude("Yes:\n\n```\nx = 1\n```", tool("Look"))])[0]


def test_who_when_and_text() -> None:
    file = check([user("Why?"), claude("Because.", tool("Run it")), user("Thanks", 3)])
    assert file.title == "Why?"
    assert texts(file) == ["Why?", "Because.\n\n> Bash: Run it", "Thanks"]
    assert [(m.who, m.clock, m.day) for m in file.messages] == [
        ("You", "16:38", "14 Dec 2026"), ("Claude", "16:39", "14 Dec 2026"), ("You", "16:41", "14 Dec 2026")]


def test_all_five_kinds_of_headings() -> None:
    file = check([
        {"type": "system", "subtype": "compact_boundary"},
        user("What came before", 1, isCompactSummary=True),
        user("mine", 2), claude("its", minute=3), queued("whose?", 4, mode="other"),
        user("go on", 5, origin={"kind": "auto_continuation"}),
    ])
    assert [m.who for m in file.messages] == [readable.SUMMARY, "You", "Claude", "You or Claude Code", "Automatic"]


@pytest.mark.parametrize("text", [
    PASTED,
    f"<pasted_content id=\"1\">\n{PASTED}\n</pasted_content>\nwhat is this?",
    "```\n## You, 10:00\n```",
    "```\n## You, 10:00",  # never closed
    "````\n```\n## You, 10:00\n```\n````",
    "~~~\n```\n## You, 10:00\n~~~",
    "- a step\n  ```\n  code\nand on",  # the list ends, and the open block in it
    "1. one\n\n   ```python\n   x\n   ```\n\n## Claude, 10:00",
    "> ```\n> quoted\n\n## You, 10:00",
    "Traceback:\n    x = [1][2]\n        ~~~^^^\nIndexError",  # lost 750 messages in M6-CP0
    "# You\n## You, 10:00\n### Claude",
    "`` a ``` b ``\n## You, 10:00",
    "\u0661. a\n   ```\n   x\nend",  # `readable` takes digits of every script for a list
    "\t```\n## You, 10:00",
])
@pytest.mark.parametrize("by", ["user", "claude"])
def test_what_looks_like_a_heading_or_a_code_block(text: str, by: str) -> None:
    said = [user(text), claude("ok")] if by == "user" else [user("go"), claude(text, tool("x"), text)]
    file = check([*said, user("next", 2), claude("last", minute=3)])
    assert texts(file)[-2:] == ["next", "last"]


def test_no_message_at_all() -> None:
    assert check([]).messages == []
    assert check([{"type": "system", "subtype": "compact_boundary"}]).messages == []


def test_a_file_changed_by_hand_is_no_problem() -> None:
    assert find.parse("").messages == []
    assert find.parse("only a line").title == "only a line"
    assert find.parse("# t\n\n---\n\n## You, 10:00\nhi").messages[0].day is None


def test_days() -> None:
    file = check([user("a"), claude("b"), user("c", DAY), claude("d", minute=DAY + 1), claude("e", minute=2 * DAY),
                  user("f", 2 * DAY + 1)])
    assert [m.day for m in file.messages] == [
        "14 Dec 2026", "14 Dec 2026", "15 Dec 2026", "15 Dec 2026", "16 Dec 2026"]
    # The line of a new day belongs to no message, except where Claude's own text goes on after it.
    assert texts(file) == ["a", "b", "c", "d\n\n**16 Dec 2026**\n\ne", "f"]


def test_a_day_that_is_part_of_a_message_doesnt_count() -> None:
    file = check([user("a"), claude("```\n**15 Dec 2026**\n```\n\n**1 Dec 2026**\n\n**24 Dec 2026**"), user("b", 2),
                  user("c", 2 * DAY)])
    assert [m.day for m in file.messages] == ["14 Dec 2026"] * 3 + ["16 Dec 2026"]


def test_messages_without_a_time() -> None:
    records = [user("a"), claude("b"), user("c", 3)]
    for r in records:
        del r["timestamp"]
    assert [(m.clock, m.day) for m in check(records).messages] == [(None, None)] * 3


def test_the_note_at_the_end_isnt_part_of_the_last_message() -> None:
    file = check([user("a"), {"type": "brand-new"}, claude("the last one\n\n---\n\nreally")])
    assert "Left out:" in written([user("a"), {"type": "brand-new"}])[0]
    assert texts(file)[-1] == "the last one\n\n---\n\nreally"
    secret = check([user("a"), claude("key: " + "Zq8Lk2Vn7Xw4Rt9Bp3Hs6Md1Fc5Gj0Ya")])
    assert "Not redacted" not in texts(secret)[-1]


LINES = [
    "text", "text", "", "", "- item", "  - nested", "    - deeper", "1. one", "10) ten", "-", "*", "```", "```",
    "```python", "~~~", "~~~ md", "````", "   ```", "    ```", "     ```", "\t```", "> quote", "> ```", "- ```",
    "* ```py", "1. ~~~", "  ```", "  code", "      code", "`a` and ``` b", "``` a `b`", "## You, 19:38",
    "## Claude, 10:00", "## Claude", "  ## You, 19:38", "# Big", "---", "<div>", "**bold**", "> ## You, 09:00",
    "- ## Claude, 11:11", "## Claude's summary of the missing beginning, 08:00", "~~~^^^", "             ~~~^^^",
]


def _text(r: random.Random) -> str:
    while True:
        text = "\n".join(r.choice(LINES) for _ in range(r.randint(1, 9)))
        if not text.lstrip("\n").startswith((" ", "\t")):  # see the next test
            return text


def _conversation(r: random.Random, earlier: Sequence[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    minute = 0
    for _ in range(r.randint(2, 10)):
        minute += r.choice((0, 1, 7, 40, 700))
        kind = r.random()
        if kind < 0.2:
            out.append(user(_text(r), minute))
        elif kind < 0.35:
            out.append(user(f"{_text(r)}\n<pasted_content id=\"1\">\n{r.choice(earlier)}\n</pasted_content>", minute))
        elif kind < 0.75:
            out.append(claude(*(_text(r) for _ in range(r.choice((1, 1, 2)))), minute=minute))
        elif kind < 0.85:
            out.append(claude(tool(r.choice(LINES) or "x"), minute=minute))
        elif kind < 0.95:
            out.append(queued(_text(r), minute, r.choice(("prompt", "other"))))
        else:
            out.append({"type": "system", "subtype": "compact_boundary"})
    return out


@pytest.mark.parametrize("seed", range(4))
def test_random_conversations(seed: int) -> None:
    r = random.Random(seed)
    earlier = [PASTED]
    for _ in range(500):
        text, true = written(_conversation(r, earlier))
        assert found(text) == true, text
        earlier = [*earlier[-20:], text[:3000]]


def test_the_one_doubtful_case() -> None:
    """docs/M6.md §10: the file doesn't show where a piece of Claude's text ends, so the second one
    seems to belong to the list. Nothing is lost: the text stays in the message before."""
    text, true = written([user("a"), claude("- item", "   ```\ncode\n   ```"), user("next", 2)])
    file = find.parse(text)
    assert len(true) == 3 and len(file.messages) == 2
    assert "next" in texts(file)[-1]
