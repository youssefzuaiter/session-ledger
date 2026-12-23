"""What `find` finds, and its list (docs/M6.md §3.1, §3.2). Every text is made up."""

from __future__ import annotations

import shlex
import time
from collections.abc import Iterator
from typing import Any

import pytest
from finds import DAY, MIN, SID, SID2, T0, archived, claude, find_cli, on_screen, queued, tool, user

from session_ledger import find

ACUTE, COMBINED = "caf\u00e9", "cafe\u0301"


@pytest.fixture(autouse=True)
def utc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def lines(isolated: Any, *args: str) -> list[str]:
    proc = find_cli(isolated, *args)
    assert (proc.returncode, proc.stderr) == (0, ""), proc
    return proc.stdout.splitlines()


# ------------------------------------------------------------------ matching


@pytest.mark.parametrize(("words", "text", "there"), [
    (["loss"], "The loss goes up", True),
    (["LOSS"], "the loss goes up", True),
    (["token"], "two tokens", True),
    (["up", "loss"], "The loss goes up", True),
    (["loss", "down"], "The loss goes up", False),
    (["loss goes"], "The loss  \ngoes up", True),
    (["loss  goes "], "The loss goes up", True),
    (["loss goes"], "The loss that goes", False),
    (["goes loss"], "The loss goes up", False),
    (["loss goes"], "The lossgoes", False),
    (["loss goes down"], "the **loss** goes _down_", True),
    (["run pytest now"], "run `pytest` now", True),
    (["loss\u00a0goes"], "the loss goes", True),
    (["loss goes"], "the loss\u00a0goes", True),
    (["**kwargs"], "def f(**kwargs)", True),
    (["my_var"], "set my_var = 1", True),
    (["myvar"], "set my_var = 1", False),
    ([ACUTE], f"the {COMBINED} was full", True),
    ([COMBINED], f"the {ACUTE.upper()} was full", True),
    (["cafe"], f"the {ACUTE} was full", False),
    (["strasse"], "Hauptstraße", True),
    (["STRAßE"], "hauptstrasse", True),
    (["🎉 done"], "🎉  done", True),
    (["<div>"], "use \\<div> here", True),
    (["#1 rule"], "\\#1 rule", True),
    (["a.c"], "abc", False),
    (["--force"], "git push --force", True),
    (["C:\\dir"], "in C:\\dir\\x", True),
])
def test_matching(words: list[str], text: str, there: bool) -> None:
    assert find.matches(find.patterns(words), find.plain(text)) is there


@pytest.mark.parametrize("number", range(3))
def test_each_word_must_be_in_the_same_message(isolated, number: int) -> None:
    archived(isolated, [user("alpha one"), claude("beta two"), user("alpha three beta", 3)])
    out = lines(isolated, *(["alpha", "beta"], ["beta", "alpha"], ["three beta"])[number])
    assert [line.split()[0] for line in out if line.startswith("  ")] == ["d6d2f2e1:3"]
    assert out[-1] == "1 conversation, 1 message (1 searched)"


def test_headings_and_the_top_of_the_file_arent_searched(isolated) -> None:
    archived(isolated, [user("alpha"), claude("beta")])
    for word in ("Claude", "16:38", "Exact copy", "USER/proj"):
        proc = find_cli(isolated, word)
        assert (proc.returncode, proc.stdout) == (1, "nothing found in 1 conversation\n"), word


def test_tool_lines_and_errors_are_found(isolated) -> None:
    failed = {"type": "user", "timestamp": "2026-12-14T16:40:00.000Z", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t-Train briefly", "content": "Exit code 1\nNo module named torch", "is_error": True}]}}
    archived(isolated, [user("go"), claude(tool("Train briefly")), failed])
    assert "d6d2f2e1:2" in lines(isolated, "briefly")[1]
    assert "No module named torch" in lines(isolated, "named torch")[1]


# ------------------------------------------------------------------ the piece of text shown


def shown(text: str, *words: str, width: int = 40) -> str:
    return find.excerpt(text, find.patterns(words), width)


def test_a_short_message_is_shown_whole_on_one_line() -> None:
    assert shown("a\n\n- loss  \n\\<b> \x1b[31mred", "loss") == "a - loss <b> \\x1b[31mred"


@pytest.mark.parametrize("where", ["start", "middle", "end"])
@pytest.mark.parametrize("filler", ["word ", "ß ", "İx ", "e\u0301 ", "🎉 ", "长"])
def test_a_long_message_is_cut_around_the_first_word_found(where: str, filler: str) -> None:
    text = {"start": f"Loss up {filler * 60}", "middle": f"{filler * 60} Loss up {filler * 60}",
            "end": f"{filler * 60} Loss up"}[where]
    out = shown(text, "up", "loss")
    assert "Loss up" in out and len(out) <= 40
    assert out.startswith("…") is (where != "start") and out.endswith("…") is (where != "end")


def test_a_cut_doesnt_split_words() -> None:
    out = shown("abcdefgh " * 20 + "loss" + " abcdefgh" * 20, "loss")
    assert set(out.strip("…").split()) == {"abcdefgh", "loss"}


def test_a_word_longer_than_the_line() -> None:
    assert len(shown("x" * 500, "x" * 200)) <= 40


# ------------------------------------------------------------------ the list (§3.2)


def test_the_list(isolated) -> None:
    archived(isolated, [user("Why does the loss go up?"), claude("The learning rate.", minute=1.0), user("ok", 3 * DAY),
                        claude("Lower the learning rate", minute=3 * DAY + 1)],
             title="Loss goes up")
    archived(isolated, [user("Which rate?", -30 * DAY), claude("Learning: any rate", minute=-30 * DAY)], SID2,
             folder="/Users/USER/thesis", title="Which optimiser?")
    assert lines(isolated, "learning", "rate") == [
        "17 Dec 2026  proj  Loss goes up",
        "  d6d2f2e1:2  Claude, 14 Dec 16:39  The learning rate.",
        "  d6d2f2e1:4  Claude, 16:39         Lower the learning rate",
        "",
        "14 Nov 2026  thesis  Which optimiser?",
        "  0b7e51c2:2  Claude, 16:38  Learning: any rate",
        "",
        "2 conversations, 3 messages (2 searched)",
    ]


def test_another_year_is_shown(isolated) -> None:
    archived(isolated, [user("alpha"), claude("b", minute=30 * DAY)])
    assert lines(isolated, "alpha")[1] == "  d6d2f2e1:1  You, 14 Dec 2026 16:38  alpha"


def test_three_messages_each_and_a_command_that_shows_the_rest(isolated) -> None:
    archived(isolated, [m for i in range(4) for m in (user(f"it's 'x y' {i}", 2 * i), claude(f"no {i}", minute=2 * i + 1))])
    out = lines(isolated, "'x y'", "it's")
    assert [line.split()[0] for line in out[1:4]] == ["d6d2f2e1:1", "d6d2f2e1:3", "d6d2f2e1:5"]
    more, _, command = out[4].partition(": ")
    assert more == "  1 more" and out[5:] == ["", "1 conversation, 4 messages (1 searched)"]
    argv = shlex.split(command)
    assert argv[:2] == ["session-ledger", "find"]
    rest = lines(isolated, *argv[2:])
    assert [line.split()[0] for line in rest[1:5]] == [f"d6d2f2e1:{n}" for n in (1, 3, 5, 7)]
    assert not any("more" in line for line in rest)


def test_the_command_for_the_rest_keeps_the_archive_and_the_dash(isolated) -> None:
    archived(isolated, [m for i in range(4) for m in (user(f"--force {i}", 2 * i), claude("no", minute=2 * i + 1))])
    folder = isolated.root / "a copy"
    isolated.paths.archive_dir.rename(folder)
    out = lines(isolated, "--archive-dir", str(folder), "--", "--force")
    rest = lines(isolated, *shlex.split(out[4].partition(": ")[2])[2:])
    assert sum("--force" in line for line in rest) == 4


def test_a_word_only_in_the_title(isolated) -> None:
    archived(isolated, [user("alpha"), claude("beta")], title="About # gamma <b>")
    assert lines(isolated, "gamma", "about # GAMMA <b>") == [
        "14 Dec 2026  proj  About # gamma <b>", "  d6d2f2e1:title  About # gamma <b>", "",
        "1 conversation, 0 messages (1 searched)"]


def test_a_word_in_the_title_and_in_messages(isolated) -> None:
    archived(isolated, [user(f"alpha {i}", i) for i in range(5)], title=None)  # named after the first message
    out = lines(isolated, "alpha")
    assert [line.split()[0] for line in out[1:] if line] == [
        "d6d2f2e1:title", "d6d2f2e1:1", "d6d2f2e1:2", "d6d2f2e1:3", "2", "1"]
    assert out[5].startswith("  2 more: ") and out[-1] == "1 conversation, 5 messages (1 searched)"


def test_long_names_are_shortened_in_the_list(isolated) -> None:
    archived(isolated, [{"type": "system", "subtype": "compact_boundary", "timestamp": "2026-12-14T16:38:00.000Z"},
                        user("alpha", isCompactSummary=True), queued("alpha", 1, mode="other")])
    assert [line.split("  ")[2] for line in lines(isolated, "alpha")[1:3]] == [
        "Claude's summary, 16:38", "You or Claude Code, 16:39"]


def many(isolated: Any) -> None:
    for i in range(12):
        archived(isolated, [user(f"alpha {i}", -i * DAY)], f"{i:08x}-1111-4222-8333-444444444444",
                 folder=f"/Users/USER/work/P{i % 2}")


def test_limits_and_filters(isolated) -> None:
    many(isolated)
    found = lambda out: [line.split(" ")[-1] for line in out if line.startswith("  ")]  # noqa: E731
    out = lines(isolated, "alpha")
    assert found(out) == [str(i) for i in range(10)]
    assert out[-1] == "12 conversations, 12 messages (12 searched); only the newest 10 are shown, --limit 12 shows all"
    out = lines(isolated, "alpha", "--limit", "12")
    assert found(out) == [str(i) for i in range(12)] and out[-1] == "12 conversations, 12 messages (12 searched)"
    assert found(lines(isolated, "alpha", "--project", "p1")) == ["1", "3", "5", "7", "9", "11"]
    assert len(found(lines(isolated, "alpha", "--project", "USER/WORK"))) == 10
    out = lines(isolated, "alpha", "--session", "0000000A")
    assert found(out) == ["10"] and out[-1] == "1 conversation, 1 message (1 searched)"
    out = lines(isolated, "alpha", "--session", "0000000", "--limit", "1")  # fits all twelve
    assert found(out) == ["0"]


def test_since_goes_by_the_last_message(isolated) -> None:
    now = (time.time() * 1000 - T0) / MIN
    archived(isolated, [user("alpha old", now - 3 * DAY)], minute=now)  # closed just now in the app
    archived(isolated, [user("alpha new", now - 3 * DAY), claude("beta", minute=now - 1.9 * DAY)], SID2)
    out = lines(isolated, "alpha", "--since", "2d")
    assert len(out) == 4 and "alpha new" in out[1]
    assert len(lines(isolated, "alpha", "--since", "4d")) == 7


def test_closing_a_session_doesnt_make_it_newer(isolated) -> None:
    """Closing it changes the file, but nobody wrote anything (found in the M6-CP-B trial)."""
    archived(isolated, [user("alpha"), claude("beta", minute=2 * DAY)], minute=60 * DAY)
    archived(isolated, [user("alpha", 3 * DAY)], SID2, minute=3 * DAY + 5)
    assert [line for line in lines(isolated, "alpha") if "  proj  " in line] == [
        "17 Dec 2026  proj  A name", "16 Dec 2026  proj  A name"]
    assert lines(isolated, "--show", "d6d2f2e1:1")[0] == "16 Dec 2026  proj  A name"


def test_the_last_message_in_the_same_minute_on_the_same_day_and_later(isolated) -> None:
    ids = [f"{i:08x}{SID[8:]}" for i in range(4)]
    archived(isolated, [user("alpha"), claude("b", minute=5 * 60)], ids[0], minute=DAY)
    archived(isolated, [user("alpha"), claude("b", minute=0.1)], ids[1], minute=2 * DAY)
    archived(isolated, [user("alpha"), claude("b", minute=DAY - 60)], ids[2], minute=3 * DAY)
    archived(isolated, [user("alpha"), claude("b", minute=0.2)], ids[3], minute=2 * DAY + 1)  # same minute as [1]
    assert [line.split(":")[0].strip() for line in lines(isolated, "alpha") if ":1  " in line] == [
        "00000002", "00000000", "00000003", "00000001"]


def test_without_any_time_the_file_s_own_counts(isolated) -> None:
    records = [user("alpha\n\n- **When:** 1 Jan 2020, 10:00"), claude("b")]
    for r in records:
        r["timestamp"] = "?"
    archived(isolated, records, minute=DAY)
    assert lines(isolated, "alpha", "--since", "9999d")[0] == "15 Dec 2026  proj  A name"


def test_ids_that_begin_alike_are_shown_longer(isolated) -> None:
    other = f"{SID[:9]}2{SID[10:]}"
    archived(isolated, [user("alpha")])
    archived(isolated, [user("alpha")], other)
    ids = {line.split()[0].partition(":")[0] for line in lines(isolated, "alpha") if line.startswith("  ")}
    assert ids == {SID[:10], other[:10]}


# ------------------------------------------------------------------ in a terminal

BOLD, END = "\x1b[1m", "\x1b[22m"


def test_bold_only_in_a_terminal_that_wants_it(isolated) -> None:
    archived(isolated, [user("The Loss rate; the loss"), claude("no")])
    assert f"The {BOLD}Loss rate{END}; the loss" in on_screen(["loss rate"])
    assert f"The {BOLD}Loss{END} {BOLD}rate{END}; the {BOLD}loss{END}" in on_screen(["loss", "rate"])
    assert "\x1b" not in on_screen(["loss"], env={"NO_COLOR": "1"})
    assert "\x1b" not in on_screen(["loss"], env={"TERM": "dumb"})
    assert "\x1b" not in find_cli(isolated, "loss").stdout


def test_a_narrow_terminal_gets_shorter_lines(isolated) -> None:
    archived(isolated, [user("word " * 40 + "loss " + "word " * 40), claude("no")])
    env = {"NO_COLOR": "1"}
    assert len(on_screen(["loss"], env, columns=80).splitlines()[1]) <= 80
    wide = on_screen(["loss"], env, columns=300).splitlines()[1]
    assert 100 < len(wide) <= 130
    assert "loss" in on_screen(["loss"], env, columns=20).splitlines()[1]
