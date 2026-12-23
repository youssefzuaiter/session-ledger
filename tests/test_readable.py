"""One conversation as Markdown (docs/M4.md §3.4): a test per row of its table. All texts are made up."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from transcripts import iso

from session_ledger import readable

SID = "d6d2f2e1-1111-4222-8333-444444444444"
T0 = 1_797_266_280_000  # 2026-12-14 16:38:00 UTC
MIN = 60_000
HUMAN = {"origin": {"kind": "human"}, "turnOrigin": {"kind": "human"}}
DECLINED = (
    "The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it was a file edit, the "
    "new_string was NOT written to the file). "
)
STOP = "STOP what you are doing and wait for the user to tell you how to proceed."
NOTE = "\n\nNote: The user's next message may contain a correction or preference. Pay close attention"


@pytest.fixture(autouse=True)
def set_zone() -> Iterator[Callable[[str], None]]:
    with pytest.MonkeyPatch.context() as patch:

        def choose(name: str) -> None:
            patch.setenv("TZ", name)
            time.tzset()

        choose("UTC")
        yield choose
    time.tzset()


# ------------------------------------------------------------------ made-up records


def user(content: Any, minute: float = 0, **extra: Any) -> dict[str, Any]:
    fields = HUMAN if not extra else {}
    return {"type": "user", "timestamp": iso(T0 + int(minute * MIN)), "message": {"role": "user", "content": content},
            **fields, **extra}


def claude(*blocks: Any, minute: float = 1, **extra: Any) -> dict[str, Any]:
    content = [{"type": "text", "text": b} if isinstance(b, str) else b for b in blocks]
    return {"type": "assistant", "timestamp": iso(T0 + int(minute * MIN)),
            "message": {"role": "assistant", "model": "claude-x", "content": content}, **extra}


def use(name: str, tool_id: str = "t1", **given: Any) -> dict[str, Any]:
    return {"type": "tool_use", "id": tool_id, "name": name, "input": given}


def result(text: Any = "ok", tool_id: str = "t1", *, error: bool = False, minute: float = 2, **extra: Any) -> dict[str, Any]:
    block = {"type": "tool_result", "tool_use_id": tool_id, "content": text, **({"is_error": True} if error else {})}
    return {"type": "user", "timestamp": iso(T0 + int(minute * MIN)), "message": {"role": "user", "content": [block]},
            "toolUseResult": "x", **extra}


def queued(prompt: Any, minute: float = 2, mode: str = "prompt", **extra: Any) -> dict[str, Any]:
    return {"type": "attachment", "timestamp": iso(T0 + int(minute * MIN)),
            "attachment": {"type": "queued_command", "prompt": prompt, "commandMode": mode, **extra}}


IMAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"}}


def read(*records: Any, folder: str | None = "/Users/USER/proj") -> readable.Conversation:
    lines = [r if r is None or isinstance(r, bytes) else json.dumps(r).encode() for r in records]
    return readable.read(lines, folder=folder)


def full(*records: Any, **kw: Any) -> str:
    header = readable.Header("~/proj", SID, "2026-12-14 1638 d6d2f2e1.zip", ("- **Git:** none", "- **/wrap:** none"))
    return "".join(readable.render(read(*records, **kw), header))


def body(*records: Any, **kw: Any) -> str:
    """Everything after the header."""
    return full(*records, **kw).split("\n---\n\n", 1)[1]


# ------------------------------------------------------------------ the whole file


def test_the_example_of_the_spec() -> None:
    text = full(
        {"type": "ai-title", "aiTitle": "Fix the training loop", "sessionId": SID},
        user("Why does the loss go up after epoch 3?"),
        claude("Let me look at the training loop first."),
        claude(use("Read", "r", file_path="/Users/USER/proj/train.py"), use("Bash", "b", description="Run one short training epoch")),
        result("…", "r"),
        result("Exit code 1\nstarting\nModuleNotFoundError: No module named 'torch'", "b", error=True),
        claude("The learning rate is never lowered, so …", minute=78),
    )
    assert text == """\
# Fix the training loop

- **Folder:** ~/proj
- **When:** 14 Dec 2026, 16:38 to 17:56
- **Session:** d6d2f2e1-1111-4222-8333-444444444444
- **Git:** none
- **/wrap:** none
- **Exact copy:** 2026-12-14 1638 d6d2f2e1.zip

---

## You, 16:38
Why does the loss go up after epoch 3?

## Claude, 16:39
Let me look at the training loop first.

> Read: train.py\x20\x20
> Bash: Run one short training epoch (failed)\x20\x20
> ↳ Exit code 1: ModuleNotFoundError: No module named 'torch'

The learning rate is never lowered, so …
"""


@pytest.mark.parametrize("records,title", [
    ([{"type": "ai-title", "aiTitle": "Made"}, {"type": "custom-title", "customTitle": "Old"},
      {"type": "custom-title", "customTitle": "Chosen"}, {"type": "ai-title", "aiTitle": "Later"}], "Chosen"),
    ([{"type": "ai-title", "aiTitle": "Made"}, {"type": "custom-title", "customTitle": " "}], "Made"),
    ([user("\n\n  First line  \nsecond")], "First line"),
    ([user("x" * 100)], "x" * 79 + "…"),
    ([user('<pasted_content id="a1">\nlog line\n</pasted_content id="a1">\nwhat is this?')], "log line"),
    ([user([IMAGE]), user("and now?")], "and now?"),
    ([user([IMAGE])], "Conversation without a text"),
    ([], "Conversation without a text"),
    ([{"type": "custom-title", "customTitle": "two\nlines \x1b[31m<b>"}], "two lines <b>"),
    ([{"type": "custom-title", "customTitle": 7}, user("hi")], "hi"),
])
def test_the_title(records, title) -> None:
    assert read(*records).title == title


def test_the_title_is_safe_in_the_heading() -> None:
    assert full({"type": "custom-title", "customTitle": "Use <div> here"}).startswith("# Use \\<div> here\n")


# ------------------------------------------------------------------ what the user wrote


def test_the_users_messages_are_in_full() -> None:
    """And each line stays a line: two spaces at its end are a line break in Markdown."""
    lines = [f"line {i} " + "word " * 40 + "end" for i in range(500)]
    shown = "  \n".join(lines)
    assert body(user("one"), user("\n".join(lines), 1)) == f"## You, 16:38\none\n\n## You, 16:39\n{shown}\n"
    assert body(user("a \n  b\n\nc\n```\nd\ne\n```")) == "## You, 16:38\na  \n  b\n\nc  \n```\nd\ne\n```\n"


def test_an_image_and_other_attachments() -> None:
    assert "[image]  \ncorrect ?" in body(user([IMAGE, {"type": "text", "text": "correct ?"}]))
    assert "[document]  \n[video_clip]" in body(user([{"type": "document"}, {"type": "video_clip"}]))


@pytest.mark.parametrize("extra", [{}, {"origin": {"kind": "human"}}])
def test_a_message_sent_while_claude_was_working(extra) -> None:
    text = body(user("start"), claude("working"), queued("also do this", **extra), claude("ok", minute=3))
    assert text.index("working") < text.index("## You, 16:40\nalso do this") < text.index("## Claude, 16:41\nok")


def test_a_queued_message_repeated_in_the_next_one_is_shown_once() -> None:
    assert body(queued("also this"), user("also this", 3)).count("also this") == 1
    assert body(queued("also this"), user("first\nalso this\nlast", 3)).count("also this") == 1
    assert body(queued([IMAGE]), user([IMAGE], 3)).count("[image]") == 1


def test_a_queued_message_is_kept_if_the_next_one_only_looks_similar() -> None:
    text = body(queued("yes"), user("yesterday it worked, yes and no", 3))
    assert "## You, 16:40\nyes\n" in text
    other = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "WFla"}}
    assert body(queued([IMAGE]), user([other], 3)).count("[image]") == 2
    assert body(queued("also this"), user("no", 3), user("also this", 4)).count("also this") == 2  # not the next one


def test_queued_messages_that_are_not_the_users() -> None:
    peer = queued("<agent-message>secret</agent-message>", origin={"kind": "peer"})
    assert "secret" not in body(peer, queued("secret", mode="task-notification"), queued("secret", isMeta=True))


def test_a_queued_message_of_an_unknown_kind_is_shown() -> None:
    assert "## You or Claude Code, 16:40\nls -la" in body(queued("ls -la", mode="bash"))


@pytest.mark.parametrize("text,shown", [
    ("<command-name>/model</command-name>\n  <command-message>model</command-message>\n  <command-args></command-args>", "/model"),
    ("<command-message>wrap</command-message>\n<command-name>/wrap</command-name>", "/wrap"),
    ("<command-name>/fix</command-name><command-args>the <b> tag\nand </command-args> this</command-args>",
     "/fix the \\<b> tag  \nand \\</command-args> this"),
    ("<command-name>fix</command-name>\nmore words", "/fix  \nmore words"),
    ("<bash-input>git status</bash-input>", "! git status"),
    ("<command-name>broken", "\\<command-name>broken"),
])
def test_a_slash_command_is_shown_as_typed(text, shown) -> None:
    assert body(user(text)) == f"## You, 16:38\n{shown}\n"
    assert body(user(text, rowSource="local")) == f"## You, 16:38\n{shown}\n"


@pytest.mark.parametrize("tag", ["local-command-stdout", "local-command-stderr", "bash-stdout", "bash-stderr"])
def test_the_output_of_a_command_is_left_out(tag) -> None:
    assert "secret" not in body(user(f"<{tag}>secret</{tag}>", rowSource="local"))


@pytest.mark.parametrize("text", ["[Request interrupted by user]", "[Request interrupted by user for tool use]"])
def test_an_interruption_is_one_line(text) -> None:
    got = body(user("go"), claude("working"), user([{"type": "text", "text": text}], 2, rowSource="harness"))
    assert got.endswith("working\n\n*interrupted*\n") and "Request" not in got
    assert "[Request interrupted by user" in body(user(text))  # typed by the user themself


@pytest.mark.parametrize("kind", ["auto_continuation", "host_synthetic"])
def test_a_message_the_app_sent_by_itself(kind) -> None:
    got = body(user("The app was quit. # Please continue.", 2, turnOrigin={"kind": kind}))
    assert got == "## Automatic, 16:40\nThe app was quit. # Please continue.\n"


@pytest.mark.parametrize("extra,heading", [
    ({"turnOrigin": {"kind": "sdk"}}, "You"),
    ({"rowSource": "local"}, "You"),
    ({"origin": "human"}, "You"),
    ({"origin": {"kind": "telepathy"}}, "You or Claude Code"),
    ({"turnOrigin": {"kind": "telepathy"}}, "You or Claude Code"),
    ({"origin": ["odd"]}, "You or Claude Code"),
])
def test_a_message_that_cannot_be_classified_is_shown(extra, heading) -> None:
    assert body(user("who wrote this?", **extra)) == f"## {heading}, 16:38\nwho wrote this?\n"


def test_text_beside_a_tool_result_is_shown() -> None:
    record = result()
    record["message"]["content"].append({"type": "text", "text": "and one more thing"})
    assert "## You, 16:40\nand one more thing" in body(claude(use("Bash", command="ls")), record)


def test_what_the_app_put_in_front_of_a_message_is_left_out() -> None:
    reminder = {"type": "text", "text": "<system-reminder>\nsecret\n</system-reminder>\n"}
    assert body(user([reminder, {"type": "text", "text": "how to?"}])) == "## You, 16:38\nhow to?\n"
    assert body(user("<system-reminder>secret</system-reminder>\n\nhow to?")) == "## You, 16:38\nhow to?\n"
    inside = body(user("what is <system-reminder>this</system-reminder>?"))
    assert "what is \\<system-reminder>this\\</system-reminder>?" in inside


def test_pasted_text_is_marked() -> None:
    got = body(user('\n\n<pasted_content id="3a61">\n```\nopen block\n</pasted_content id="3a61">\n\n this is what i got'))
    assert got == "## You, 16:38\n[pasted]\n````\n```\nopen block\n````\n\n this is what i got\n"
    # text that mentions the markers itself, and a pasted part without an end
    tag, other = 'pasted_content id="3a61"', 'pasted_content id="b2"'
    got = body(user(f"a\n<{tag}>one\n</{other}>\n<{other}>\ntwo</{tag}>b\n</{tag}>\n<{other}>\n  # c\n\n"))
    assert got == (f"## You, 16:38\na\n\n[pasted]\n```\none\n</{other}>\n<{other}>\ntwo\n```\n\nb\n\n"
                   "[pasted]\n```\n  # c\n```\n")


# ------------------------------------------------------------------ what is left out


@pytest.mark.parametrize("record", [
    user("secret", isMeta=True),
    user("secret", origin={"kind": "task-notification"}, turnOrigin={"kind": "task_notification"}),
    user("secret", turnOrigin={"kind": "task_notification"}),
    user("secret", origin={"kind": "peer"}),
    user("secret", isSidechain=True, origin={"kind": "human"}),
    claude("secret", isSidechain=True),
    claude({"type": "thinking", "thinking": "secret"}, {"type": "redacted_thinking", "data": "secret"}),
    claude({"type": "web_search_tool_result", "content": "secret"}),
    claude("No response requested.", message={"model": "<synthetic>", "content": [{"type": "text", "text": "No response requested."}]}),
    result("secret"),
    {"type": "attachment", "attachment": {"type": "hook_success", "content": "secret"}},
    {"type": "queue-operation", "operation": "enqueue", "content": "secret"},
    {"type": "system", "subtype": "local_command", "content": "secret"},
    {"type": "last-prompt", "lastPrompt": "secret"},
])
def test_internal_records_are_left_out(record) -> None:
    got = body(user("hi"), record)
    assert got == "## You, 16:38\nhi\n"


def test_a_compaction_is_one_line() -> None:
    boundary = {"type": "system", "subtype": "compact_boundary", "timestamp": iso(T0 + MIN), "content": "secret"}
    summary = user("secret", 1, isCompactSummary=True, isVisibleInTranscriptOnly=True)
    expected = "## You, 16:38\nbefore\n\n*conversation compacted here*\n\n## You, 16:41\nafter\n"
    assert body(user("before"), boundary, summary, user("after", 3)) == expected
    assert body(user("before"), summary, user("after", 3)) == expected
    assert body(user("a"), boundary, summary, user("b"), boundary, summary).count("compacted here") == 2


def test_a_file_that_starts_with_a_compaction() -> None:
    """What came before isn't in it, so its summary is shown: nothing else is left of that part."""
    boundary = {"type": "system", "subtype": "compact_boundary", "timestamp": iso(T0 + MIN)}
    summary = user("Summary:\n# One\n<b>", 1, isCompactSummary=True)
    line = "*conversation compacted here; what came before isn't stored in this conversation's file*\n\n"
    shown = f"{line}## Claude's summary of the missing beginning, 16:39\nSummary:\n### One\n\\<b>\n\n## You, 16:41\nhi\n"
    assert body(boundary, summary, user("hi", 3)) == body(summary, user("hi", 3)) == shown
    assert body(boundary, summary, user("hi", 3), boundary, summary) == f"{shown}\n*conversation compacted here*\n"
    assert body(boundary, user("hi", 3)) == f"{line}## You, 16:41\nhi\n"


def test_unknown_records_are_counted_at_the_end() -> None:
    got = body(
        user("hi"), {"type": "new-kind", "text": "secret"}, {"type": "new-kind"}, {"type": "bad kind; secret"}, {"no": "type"},
        {"type": "attachment", "attachment": {"type": "new_thing"}}, claude({"type": "hologram"}),
    )
    assert got.endswith("\n\n---\n\n*Left out: 6 records or parts of a kind this version doesn't know "
                        "(attachment new_thing, block hologram, new-kind, others).*\n")
    assert "secret" not in got


# ------------------------------------------------------------------ Claude


def test_claudes_replies_share_one_heading_until_the_next_message() -> None:
    got = body(claude("one"), claude("two", minute=5), user("stop", 6), claude("three", minute=7))
    assert got == "## Claude, 16:39\none\n\ntwo\n\n## You, 16:44\nstop\n\n## Claude, 16:45\nthree\n"


def test_errors_in_claudes_name_are_one_line() -> None:
    error = claude("API Error: can't\nreach <it>", isApiErrorMessage=True)
    assert body(user("hi"), error) == "## You, 16:38\nhi\n\n*API Error: can't reach \\<it>*\n"


@pytest.mark.parametrize("tool,line", [
    (use("Bash", description="Run the tests", command="pytest"), "Bash: Run the tests"),
    (use("Bash", command="ls  -la\n| wc"), "Bash: ls -la | wc"),
    (use("Read", file_path="/Users/USER/proj/src/a b.py"), "Read: src/a b.py"),
    (use("Read", file_path="/Users/USER/proj2/a.py"), "Read: /Users/USER/proj2/a.py"),
    (use("Grep", pattern="def <x>", path="/Users/USER/proj"), "Grep: def \\<x>"),
    (use("WebSearch", query="python zip", mode="standard"), "WebSearch: python zip"),
    (use("WebFetch", url="https://example.com", prompt="long"), "WebFetch: https://example.com"),
    (use("Skill", skill="wrap", args="x"), "Skill: wrap"),
    (use("Agent", description="Read the docs", prompt="secret"), "Agent: Read the docs"),
    (use("SendUserFile", files=["a.md", "/Users/USER/proj/b.md"]), "SendUserFile: a.md, b.md"),
    (use("mcp__ccd_turn__wrap_up", recap="x", ask="Which first?"), "ccd_turn/wrap_up: Which first?"),
    (use("mcp__1a59c906-04da-521d-bda7-7f71b9f9e01c__update", question="Sure?"), "update: Sure?"),
    (use("EnterPlanMode"), "EnterPlanMode"),
    (use("Odd", description=7, command=["x"]), "Odd"),
    ({"type": "server_tool_use", "id": "t1", "name": "web_search", "input": {"query": "q"}}, "web_search: q"),
    ({"type": "tool_use", "name": None, "input": None}, "tool"),
])
def test_a_tool_is_one_line(tool, line) -> None:
    assert body(claude(tool)) == f"## Claude, 16:39\n> {line}\n"


def test_a_tool_line_has_at_most_200_characters() -> None:
    got = body(claude(use("Bash", command="x" * 5000)), result("y" * 5000, error=True))
    line, error = [x.rstrip() for x in got.splitlines() if x[:1] == ">"]
    assert len(line.removeprefix("> ")) == 200 and line.endswith("x… (failed)")
    assert len(error.removeprefix("> ")) == 200 and error.startswith("> ↳ yyy") and error.endswith("y…")


def test_a_tool_that_failed_or_was_declined() -> None:
    call = claude(use("Bash", description="Run it"))
    assert body(call, result("no", error=True)).endswith("> Bash: Run it (failed)  \n> ↳ no\n")
    assert body(call, result("\n Exit code 2\n\n", error=True)).endswith("> Bash: Run it (failed)  \n> ↳ Exit code 2\n")
    assert body(call, result(" ", error=True)).endswith("> Bash: Run it (failed)\n")
    assert "> Bash: Run it (declined or stopped)\n" in body(call, result(DECLINED + STOP + NOTE, error=True))
    assert "> Bash: Run it (declined or stopped)\n" in body(call, result("odd", error=True, toolDenialKind="user-rejected"))
    assert "> Bash: Run it\n" in body(call, result("fine"))


def test_the_apps_task_list_is_left_out() -> None:
    assert body(user("hi"), claude(use("mcp__ccd_turn__update_plan", advance=True))) == "## You, 16:38\nhi\n"


@pytest.mark.parametrize("ending", ["", NOTE])
def test_what_the_user_typed_when_declining(ending) -> None:
    words = "Not yet.\n# Change step 2"
    reply = result(f"{DECLINED}To tell you how to proceed, the user said:\n{words}{ending}", error=True)
    got = body(claude(use("Bash", description="Run it")), reply)
    assert got.endswith("> Bash: Run it (declined or stopped)\n\n## You, 16:40\nNot yet.  \n\\# Change step 2\n")


def test_a_tools_output_is_not_taken_for_the_users_words() -> None:
    got = body(claude(use("Bash", description="Run it")), result("log: the user said:\nsecret", error=True))
    assert "secret" not in got


# ------------------------------------------------------------------ questions and plans


def ask(*questions: tuple[str, list[tuple[str, str]]], multi: bool = False) -> dict[str, Any]:
    return use("AskUserQuestion", "q", questions=[
        {"question": q, "header": "h", "multiSelect": multi, "options": [{"label": a, "description": b} for a, b in options]}
        for q, options in questions])


def test_a_question_with_its_answer() -> None:
    reply = result("…", "q", toolUseResult={"questions": [], "answers": {"Which one?": "B\n# and C"}})
    got = body(claude(ask(("Which one?", [("A (Recommended)", "First"), ("B", "")]))), reply)
    assert got == ("## Claude, 16:39\n**Question:** Which one?\n- A (Recommended): First\n- B\n\n"
                   "## You, 16:40\nB  \n\\# and C\n")


def test_several_questions_with_answers_and_notes() -> None:
    asked = ask(("One?", [("A", "a")]), ("Two?", [("B", "b")]), ("Three?", []), multi=True)
    found = {"answers": {"Two?": "B", "One?": "A", "Other?": "odd"}, "annotations": {"Two?": {"notes": "because"}}}
    got = body(claude(asked), result("…", "q", toolUseResult=found))
    assert "**Question 1:** One? (several answers possible)\n- A: a\n\n**Question 2:** Two?" in got
    assert got.endswith("## You, 16:40\n**Answer 1:** A\n\n**Answer 2:** B\n\nNote: because\n\nOther?\n\nodd\n")


def test_answers_that_are_only_in_the_text() -> None:
    reply = result('The user answered: "Which?"="my own words"', "q", toolUseResult="odd")
    assert "## You, 16:40\nThe user answered: \"Which?\"=\"my own words\"\n" in body(claude(ask(("Which?", []))), reply)


def test_a_question_without_an_answer() -> None:
    asked = claude(ask(("Which?", [])))
    assert body(asked, result(DECLINED + STOP + NOTE, "q", error=True)).endswith("**Question:** Which?\n\n*not answered*\n")
    words = result(f"{DECLINED}To tell you how to proceed, the user said:\nneither", "q", error=True)
    assert body(asked, words).endswith("## You, 16:40\nneither\n")
    assert body(asked) == "## Claude, 16:39\n**Question:** Which?\n"


def test_a_question_this_version_cannot_read_is_still_shown() -> None:
    assert "> AskUserQuestion\n" in body(claude(use("AskUserQuestion", "q", questions="odd")))
    assert "**Question 2:** B?" in body(claude(use("AskUserQuestion", "q", questions=[{"question": "A?"}, {"question": "B?", "options": 3}])))


def test_a_plan_is_shown_as_approved() -> None:
    """The call often still holds an earlier plan, so the approval's text counts."""
    reply = result("User has approved your plan.", "p", toolUseResult={"plan": "# New plan\n\nstep", "filePath": "x"})
    got = body(claude(use("ExitPlanMode", "p", plan="# Old plan")), reply)
    assert got == "## Claude, 16:39\n**Plan** (approved)\n\n### New plan\n\nstep\n"


def test_a_plan_that_was_not_approved() -> None:
    call = claude(use("ExitPlanMode", "p", plan="# Plan\n```\nopen"))
    shown = "(not approved; Claude Code may have stored an earlier version of its text)\n\n### Plan\n```\nopen\n```\n"
    words = result(f"{DECLINED}To tell you how to proceed, the user said:\nchange it", "p", error=True)
    assert body(call, words) == f"## Claude, 16:39\n**Plan** {shown}\n## You, 16:40\nchange it\n"
    assert "**Plan** (no answer recorded; Claude Code may" in body(call)
    assert "**Plan** (no answer recorded)\n" in body(claude(use("ExitPlanMode", "p")))


# ------------------------------------------------------------------ text that stays text


@pytest.mark.parametrize("typed,shown", [
    ("# not a heading\n####### seven\n#hash", "\\# not a heading\n####### seven\n#hash"),
    ("run git checkout <branch>", "run git checkout \\<branch>"),
    ("a < b, 1 <2, <- and <https://example.com>", "a < b, 1 <2, <- and <https://example.com>"),
    ("`<id>` and ``a ` <b>`` but <c>", "`<id>` and ``a ` <b>`` but \\<c>"),
    ("already \\<id>", "already \\<id>"),
    ("<!-- open comment", "\\<!-- open comment"),
    ("```html\n<div>\n# code\n```\n<div>", "```html\n<div>\n# code\n```\n\\<div>"),
    ("~~~\n```\n<a>", "~~~\n```\n<a>\n~~~"),
    ("  ````\n```\n<a>", "  ````\n```\n<a>\n  ````"),
    ("- ```sh\n  # x\n  ```\n# y", "- ```sh\n  # x\n  ```\n\\# y"),
    ("``` not ` a fence\n# x", "``` not ` a fence\n\\# x"),
    ("> # quoted", "> \\# quoted"),
])
def test_what_the_user_typed_is_never_markup(typed, shown) -> None:
    assert body(user(typed)).replace("  \n", "\n") == f"## You, 16:38\n{shown}\n"


@pytest.mark.parametrize("typed,shown", [
    # error markers from Python and other tools: no code block starts here, so nothing has to be closed
    ('  File "<frozen x>", line 1\n    run(a)\n    ~~~^^^\n  File "<stdin>", line 2',
     '  File "\\<frozen x>", line 1\n    run(a)\n    ~~~^^^\n  File "\\<stdin>", line 2'),
    ("const a = b\n          ~~~~\n<c>", "const a = b\n          ~~~~\n\\<c>"),
    ("- a\n\nb\n      ~~~~\n<c>", "- a\n\nb\n      ~~~~\n\\<c>"),
    ("1. a\n       ~~~~\n<b>", "1. a\n       ~~~~\n\\<b>"),
    # in a list item, a code block may start up to three spaces after the item's text
    ("1. a\n      ```\n      <b>", "1. a\n      ```\n      <b>\n      ```"),
    ("- a\n  10. b\n\n         ```\n         # <c>\n         ```\n# d",
     "- a\n  10. b\n\n         ```\n         # <c>\n         ```\n\\# d"),
    ("- a\n\t```\n\t<b>\n\t```\n<c>", "- a\n\t```\n\t<b>\n\t```\n\\<c>"),
    # a deeper ``` belongs to the code, and the end of a list item ends its code block
    ("```\n    ```\n<a>\n```\n<b>", "```\n    ```\n<a>\n```\n\\<b>"),
    ("- ```\n  x\n<a>\n```\n<b>", "- ```\n  x\n\\<a>\n```\n<b>\n```"),
    ("```\n- ```\n<a>\n``` x\n<b>\n`````\n<c>", "```\n- ```\n<a>\n``` x\n<b>\n`````\n\\<c>"),
    # which lines start a list item, and where its text starts
    ("   - ```\n     <a>", "   - ```\n     <a>\n     ```"),
    ("a\n    - ```\n      <b>", "a\n    - ```\n      \\<b>"),
    ("-      ```\n       <a>", "-      ```\n       \\<a>"),
    ("-    \n     ```\n   <a>", "-\n     ```\n   <a>\n     ```"),
])
def test_where_a_code_block_starts_and_ends(typed, shown) -> None:
    assert body(user(typed)).replace("  \n", "\n") == f"## You, 16:38\n{shown}\n"


def test_headings_in_replies_move_down() -> None:
    got = body(claude("# A\n## B\n##### C\n```\n# code\n```\n#tag <br>\n> ## D\n> > # E *e*"))
    assert got == "## Claude, 16:39\n### A\n#### B\n###### C\n```\n# code\n```\n#tag \\<br>\n> #### D\n> > ### E *e*\n"


def test_an_open_code_block_does_not_swallow_the_next_message() -> None:
    got = body(user("look:\n```py\nx = 1"), claude("```\ny"), user("next", 3))
    assert got == "## You, 16:38\nlook:  \n```py\nx = 1\n```\n\n## Claude, 16:39\n```\ny\n```\n\n## You, 16:41\nnext\n"


def test_control_characters_are_removed() -> None:
    raw = "a\x1b[2mdim\x1b[0m \x1b]0;title\x07b\x00\x07\x9bc\r\nd\te\rf \ud83d 👩‍👩‍👧 مرحبا"
    assert body(user(raw)) == "## You, 16:38\nadim bc  \nd\te  \nf � 👩‍👩‍👧 مرحبا\n"
    body(user(raw)).encode("utf-8")


# ------------------------------------------------------------------ order, days, repeated records


def test_the_order_of_the_original_is_kept() -> None:
    got = body(user("later", 10), user("earlier", 5), claude("reply", minute=11))
    assert got.index("## You, 16:48\nlater") < got.index("## You, 16:43\nearlier") < got.index("## Claude, 16:49")
    assert "**When:** 14 Dec 2026, 16:43 to 16:49\n" in full(user("later", 10), user("earlier", 5), claude("x", minute=11))


def test_a_new_day_gets_its_own_line() -> None:
    records = [user("late"), claude("a", minute=10), claude("b", minute=8 * 60), user("early", 8 * 60 + 1)]
    assert body(*records) == ("## You, 16:38\nlate\n\n## Claude, 16:48\na\n\n**15 Dec 2026**\n\nb\n\n"
                              "## You, 00:39\nearly\n")
    assert "**When:** 14 Dec 2026, 16:38 to 15 Dec 2026, 00:39\n" in full(*records)


def test_times_are_local(set_zone) -> None:
    set_zone("Asia/Tokyo")
    assert body(user("hi")) == "## You, 01:38\nhi\n"


def test_a_record_with_the_same_id_is_shown_once() -> None:
    same = {"uuid": "u1", **HUMAN}
    assert body(user("twice", **same), user("twice", **same)).count("twice") == 1
    assert body(user("twice"), user("twice")).count("twice") == 2  # without an id, nothing is dropped


# ------------------------------------------------------------------ difficult input


def test_broken_lines_are_counted_never_silent() -> None:
    got = body(user("hi"), b"{broken", b'"text"', b"", None, b'{"type": "user", "message": {"content": "cut')
    assert got == "## You, 16:38\nhi\n\n---\n\n*Left out: 4 lines that couldn't be read.*\n"


@pytest.mark.parametrize("record", [
    {"type": "user"}, {"type": "user", "message": None}, {"type": "user", "message": {"content": None}},
    {"type": "user", "message": {"content": [None, 3, {"type": "text"}, {"type": "text", "text": 5}]}},
    {"type": "assistant", "message": {"content": "text"}}, {"type": "assistant", "message": {"content": [None, {}]}},
    {"type": "attachment", "attachment": None}, {"type": "attachment", "attachment": {"type": "queued_command"}},
    {"type": "system"}, {"type": ["x"]}, {"type": "user", "message": {"content": [{"type": "tool_result"}]}},
    {"type": "user", "uuid": ["x"], "message": {"content": [{"type": "tool_result", "tool_use_id": ["x"], "content": 3}]}},
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": ["x"], "name": "Bash", "input": []}]}},
])
def test_odd_records_do_not_stop_the_file(record) -> None:
    got = body(user("before"), record, user("after", 3))
    assert "before" in got and "## You, 16:41\nafter" in got


def test_a_conversation_without_messages_says_so() -> None:
    assert body(user("secret", isMeta=True)) == "*No messages.*\n"
    assert body(None).startswith("*No messages.*\n\n---\n\n*Left out: 1 line that couldn't be read.*")


def test_an_unfinished_terminal_code_hides_nothing() -> None:
    assert body(user("a\x1b]0;title and\nall the rest\x1b[ \x1bHello")) == "## You, 16:38\na]0;title and  \nall the rest[ Hello\n"


def test_messages_without_a_time() -> None:
    records = [{"type": "user", "message": {"content": "hi"}}, {"type": "user", "timestamp": "odd", "message": {"content": "yo"}}]
    assert body(*records) == "## You\nhi\n\n## You\nyo\n"
    assert "- **When:** not known\n" in full(*records)


def test_a_very_long_line_is_fast() -> None:
    started = time.monotonic()
    got = body(user("`a` <b> ``" * 100_000), claude("x" * 1_000_000))
    assert time.monotonic() - started < 2 and got.count("b>") == 100_000


def test_reading_takes_any_iterable_once() -> None:
    lines = (json.dumps(r).encode() for r in [user("hi"), claude("yo")])
    assert len(readable.read(lines).blocks) == 2
