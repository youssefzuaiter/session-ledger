"""`find --show`: one message in full, with the one beside it (docs/M6.md §3.3). Every text is made up."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest
from finds import DAY, SID, archived, claude, find_cli, queued, tool, user


@pytest.fixture(autouse=True)
def utc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


TOP = "15 Dec 2026  proj  A name"


def shown(isolated: Any, wanted: str) -> tuple[list[str], str]:
    """The lines between the title and the path, and the path."""
    proc = find_cli(isolated, "--show", wanted)
    assert (proc.returncode, proc.stderr) == (0, ""), proc
    # A line break in a message by the user is stored with two spaces, as Markdown wants it.
    first, empty, *middle, last_empty, path = (line.removesuffix("  ") for line in proc.stdout.split("\n")[:-1])
    assert (first, empty, last_empty) == (TOP, "", "")
    return middle, path


@pytest.fixture
def talk(isolated) -> Any:
    archived(isolated, [
        user("first\n\nsecond line"), claude("answer one", tool("Look")), user("two", 2), user("three", 3),
        claude("answer\n\n- a\n\t- \\<b>", minute=4), user("last", DAY)])
    return isolated


def test_a_question_is_followed_by_its_answer(talk) -> None:
    middle, path = shown(talk, "d6d2f2e1:1")
    assert middle == [
        "d6d2f2e1:1  You, 14 Dec 2026, 16:38", "first", "", "second line", "",
        "d6d2f2e1:2  Claude, 14 Dec 2026, 16:39", "answer one", "", "> Bash: Look"]
    assert path.endswith("/archive/proj/2026-12-14 1638 d6d2f2e1.md")


def test_an_answer_comes_after_its_question(talk) -> None:
    middle, _ = shown(talk, "d6d2f2e1:5")
    assert middle[:2] == ["d6d2f2e1:4  You, 14 Dec 2026, 16:41", "three"]
    assert middle[3:] == ["d6d2f2e1:5  Claude, 14 Dec 2026, 16:42", "answer", "", "- a", "\t- \\<b>"]


def test_two_questions_in_a_row_have_the_same_answer(talk) -> None:
    middle, _ = shown(talk, "d6d2f2e1:3")
    assert [line for line in middle if line.startswith("d6d2f2e1:")] == [
        "d6d2f2e1:3  You, 14 Dec 2026, 16:40", "d6d2f2e1:5  Claude, 14 Dec 2026, 16:42"]


def test_a_message_without_one_beside_it(talk) -> None:
    assert shown(talk, "d6d2f2e1:6")[0] == ["d6d2f2e1:6  You, 15 Dec 2026, 16:38", "last"]


def test_an_answer_at_the_very_beginning(isolated) -> None:
    archived(isolated, [claude("hello", minute=DAY)])
    assert shown(isolated, "d6d2f2e1:1")[0] == ["d6d2f2e1:1  Claude, 15 Dec 2026, 16:38", "hello"]


def test_after_an_interruption_and_a_message_sent_meanwhile(isolated) -> None:
    archived(isolated, [user("go"), claude("starting"), user("[Request interrupted by user]", 2, isMeta=False), queued("wait", 3),
                        claude("waiting", minute=DAY)])
    middle, _ = shown(isolated, "d6d2f2e1:3")
    assert "wait" in middle and "waiting" in middle and "starting" not in middle


def test_the_beginning_of_an_id_in_capitals_and_the_whole_id(talk) -> None:
    for sid in ("d6", "D6D2F2E1", SID):
        assert "last" in shown(talk, f"{sid}:6")[0]


@pytest.mark.parametrize("lines", [100, 101, 300])
def test_only_the_message_beside_it_is_cut(isolated, lines: int) -> None:
    text = "\n".join(f"line {i}" for i in range(lines))
    archived(isolated, [user(text), claude(text, minute=DAY)])
    question, answer = shown(isolated, "d6d2f2e1:1")[0], shown(isolated, "d6d2f2e1:2")[0]
    more = [] if lines == 100 else [f"  {lines - 100} more line{'s' * (lines > 101)}: session-ledger find --show d6d2f2e1:"]
    assert question[1:lines + 1] == text.split("\n")
    assert question[lines + 3:] == text.split("\n")[:100] + [m + "2" for m in more]
    assert answer[1:101 + len(more)] == text.split("\n")[:100] + [m + "1" for m in more]
    assert answer[-lines:] == text.split("\n")


def test_the_command_for_the_rest_keeps_the_archive(isolated) -> None:
    archived(isolated, [user("a\n" * 150 + "b"), claude("c", minute=DAY)])
    folder = isolated.root / "a copy"
    isolated.paths.archive_dir.rename(folder)
    out = find_cli(isolated, "--show", "d6d2f2e1:2", "--archive-dir", str(folder)).stdout
    assert f"find --show d6d2f2e1:1 --archive-dir '{folder}'" in out


@pytest.mark.parametrize(("wanted", "says"), [
    ("ffff:1", "no conversation has an id that begins with ffff"),
    ("d6d2f2e1:7", "d6d2f2e1 has 6 messages, so there is no number 7"),
    ("d6d2f2e1:0", "d6d2f2e1 has 6 messages, so there is no number 0"),
    ("d6d2:1", "2 conversations have an id that begins with d6d2: d6d2f2e1, d6d2ffff"),
])
def test_unknown_or_unclear(talk, wanted: str, says: str) -> None:
    archived(talk, [user("x")], "d6d2ffff-1111-4222-8333-444444444444")
    proc = find_cli(talk, "--show", wanted)
    assert (proc.returncode, proc.stdout, proc.stderr) == (1, "", f"session-ledger find: {says}\n")


def test_an_id_that_fits_very_many(isolated) -> None:
    for i in range(12):
        archived(isolated, [user("x")], f"{i:08x}-1111-4222-8333-444444444444")
    err = find_cli(isolated, "--show", "0:1").stderr
    assert "12 conversations" in err and err.endswith("00000004, …\n")


def test_its_readable_file_is_missing(talk) -> None:
    for path in talk.paths.archive_dir.glob("proj/*.md"):
        path.unlink()
    proc = find_cli(talk, "--show", "d6d2f2e1:1")
    assert (proc.returncode, proc.stdout) == (1, "")
    assert proc.stderr == "session-ledger find: the readable file of d6d2f2e1 is missing or can't be read\n"
