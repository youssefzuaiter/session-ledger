"""One conversation as a Markdown text (docs/M4.md §3.4). Pure functions: no file, ledger or network access.

`read` goes through the lines of a `conversation.jsonl` once and keeps only what is shown,
so memory stays small for a large file. `render` turns the result into the readable file.
The rule behind every doubtful case: nothing the user may have written is hidden.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from session_ledger import redact
from session_ledger.log import shorten_home
from session_ledger.transcript import parse_timestamp

RULES = 4  # raise this whenever the same conversation would give a different text

TITLE_CHARS = 80  # of a first line used as the title
LINE_CHARS = 200  # of a tool's line, an error or a chosen title
NO_TITLE = "Conversation without a text"
YOU, UNCLEAR, AUTOMATIC, CLAUDE, TOOL, NOTE = "You", "You or Claude Code", "Automatic", "Claude", "tool", "note"
COMPACTED, INTERRUPTED, NOT_ANSWERED = "conversation compacted here", "interrupted", "not answered"
BEGINNING = f"{COMPACTED}; what came before isn't stored in this conversation's file"
SUMMARY = "Claude's summary of the missing beginning"
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# Every record type and attachment kind seen in M4-CP0. Those without a rule below are internal
# and left out; anything else is left out too, but counted.
_TYPES = frozenset({
    "user", "assistant", "attachment", "system", "custom-title", "ai-title", "agent-name", "api-request",
    "api-request-blob", "api-request-route", "api-request-shape", "artifact-autoreact-ledger",
    "artifact-comment-monitor", "atis-latch", "bridge-session", "cost-state", "data-flow-incomplete",
    "data-flow-records", "denial-counts", "derived-from", "file-history-delta", "file-history-snapshot",
    "frame-link", "last-prompt", "mode", "permission-mode", "pr-link", "queue-operation", "relocated",
    "session-owner", "tools-used", "worktree-state",
})
_ATTACHMENTS = frozenset({
    "agent_listing_delta", "at_mention_reference", "auto_mode", "auto_mode_exit", "command_permissions",
    "compact_file_reference", "credential_org", "critical_system_reminder", "date", "date_change",
    "deferred_tools_delta", "deferred_tools_record", "directory", "edited_text_file", "environment", "file",
    "hook_additional_context", "hook_success", "instructions", "invoked_skills", "mcp_instructions_delta", "model",
    "nested_memory", "pdf_reference", "plan_file_reference", "plan_mode", "plan_mode_exit", "plan_mode_reentry",
    "prompt_snapshot", "queued_command", "read_truncation_notice", "remote_session_change", "session_context",
    "silent_turn_reminder", "skill_listing", "skill_mention", "task_reminder", "task_status", "thinking_drop",
    "total_tokens_reminder", "workflow_size_guideline_change",
})
_FROM_THE_USER = frozenset({"human", "sdk"})  # `sdk`: a prompt given with `claude -p` or by a script
_FROM_THE_APP = frozenset({"auto_continuation", "host_synthetic"})
_INTERNAL = frozenset({"task-notification", "task_notification", "peer"})
_COMMAND_OUTPUT = ("<local-command-stdout", "<local-command-stderr", "<bash-stdout", "<bash-stderr")
_INTERRUPTED = re.compile(r"\[Request interrupted by user[^\]\n]{0,40}\]\s*")
_IDENTIFIER = re.compile(r"[A-Za-z][\w.-]{0,39}")

_DECLINED = "The user doesn't want to proceed with this tool use"
_WORDS_BEFORE, _WORDS_AFTER = "the user said:\n", "\n\nNote: The user's next message may contain a correction"
_UNTOLD = "Claude Code may have stored an earlier version of its text"
_TASK_LIST = "mcp__ccd_turn__update_plan"
_DETAILS = ("description", "ask", "question", "file_path", "notebook_path", "pattern", "query", "skill", "path",
            "command", "url")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


@dataclass(frozen=True)
class Header:
    """What the file says above the conversation. `ledger` holds finished Markdown lines."""

    folder: str
    session_id: str
    copy_name: str
    ledger: Sequence[str] = ()


@dataclass
class Block:
    """One shown piece, in the order of the original. `text` is Markdown; None means: not shown after all."""

    kind: str
    ms: int | None
    text: str | None


@dataclass
class Conversation:
    title: str = NO_TITLE
    blocks: list[Block] = field(default_factory=list)
    unknown: Counter[str] = field(default_factory=Counter)
    unreadable: int = 0
    unsure: list[tuple[str, int | None]] = field(default_factory=list)  # where a value may be a credential


# ------------------------------------------------------------------ text

_ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[!-/]*[@-~]|\][^\x07\x1b\n]{0,500}(?:\x07|\x1b\\))")  # only complete ones
_CONTROLS = {c: None for c in (*range(0x20), *range(0x7F, 0xA0)) if chr(c) not in "\n\t"}
_CONTROLS |= {c: "\ufffd" for c in range(0xD800, 0xE000)}
_FENCE = re.compile(r"(`{3,}|~{3,})(.*)", re.S)
_ITEM = re.compile(r"([-*+]|\d{1,9}[.)])( +|$)")  # the marker of a list item
_HEADING = re.compile(r"( {0,3}(?:> {0,3})*)(#{1,6})(?=[ \t]|$)")  # also in a quote
_TAG = r"(?<!\\)<(?=[A-Za-z/!?])(?!https?:|mailto:)"
_CODE_OR_TAG = re.compile(r"(?P<code>(?<!`)(?P<ticks>`+)(?!`).+?(?<!`)(?P=ticks)(?!`))|" + _TAG)
_ONLY_TAG = re.compile(_TAG)
_SPAN_LINE_MAX = 10_000  # in a longer line, code between backticks isn't looked for: that could take minutes
_ERROR_TAG = re.compile(r"</?tool_use_error>")
_EXIT_CODE = re.compile(r"Exit code \d+")
_PASTE = re.compile(r"<(/?)pasted_content(?:\s[^<>\n]{0,80})?>")
_REMINDER = re.compile(r"\s*<system-reminder>.*?</system-reminder>\s*", re.S)


def clean(text: str) -> str:
    """The text without terminal colours and control characters, with plain line ends."""
    text = _ESCAPES.sub("", text) if "\x1b" in text else text
    return text.replace("\r\n", "\n").replace("\r", "\n").translate(_CONTROLS)


def escape_tags(line: str) -> str:
    """`<x>` would vanish in a rendered Markdown file, and `<!--` would take the rest with it."""
    if "<" not in line:
        return line
    if len(line) > _SPAN_LINE_MAX:
        return _ONLY_TAG.sub(r"\\<", line)
    return _CODE_OR_TAG.sub(lambda m: m["code"] or "\\<", line)


def one_line(text: str, limit: int = LINE_CHARS) -> str:
    """Plain text on one line, at most `limit` characters."""
    text = " ".join(clean(text[: limit * 50]).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def markdown(text: str, *, typed: bool) -> str:
    """Text that can't be confused with the file's own headings, nor swallow what follows it.

    `typed` text isn't Markdown: a leading `#` is escaped, and each line stays a line. In Claude's
    replies, headings move down two levels, below the file's own. Code blocks are left as they are.
    """
    out: list[str] = []
    fence = indent = ""
    items = [0]  # the column where the text of each open list item starts, below the message's own 0
    lines = text.split("\n")
    for line, following in zip(lines, [*lines[1:], ""]):
        plain = line.expandtabs(4)
        at = len(plain) - len(plain.lstrip(" "))
        while at < items[-1] and at < len(plain):  # the list item ended, and a code block in it too
            items.pop()
            fence = ""
        while not fence and at <= items[-1] + 3 and (marker := _ITEM.match(plain, at)):
            at = marker.end()
            items.append(at if 1 <= len(marker[2]) <= 4 and at < len(plain) else marker.end(1) + 1)
        # Further in than three spaces it's text, such as the `~~~^^^` below a line of a Python error.
        found = _FENCE.match(plain, at) if at <= items[-1] + 3 else None
        if fence:
            if found and found[1].startswith(fence) and not found[2].strip():
                fence = ""
            out.append(line)
        elif found and not (found[1][0] == "`" and "`" in found[2]):
            fence, indent = found[1], " " * at
            out.append(line)
        else:
            heading = _HEADING.match(line)
            if heading and typed:
                line = f"{heading[1]}\\{line[heading.end(1):]}"
            elif heading:
                line = f"{heading[1]}{'#' * min(6, len(heading[2]) + 2)}{line[heading.end():]}"
            line = escape_tags(line)
            out.append(f"{line.rstrip()}  " if typed and line.strip() and following.strip() else line)  # a line break in Markdown
    if fence:
        out.append(indent + fence)
    return "\n".join(out)


def _typed(text: str) -> str:
    """The user's own text. Each pasted part stands in a code block of its own, as it was."""
    parts: list[str] = []
    end = 0
    opened: str | None = None  # what the marker of the open pasted part looks like, without its brackets
    for tag in _PASTE.finditer(text):
        if opened is not None and tag[0] != f"</{opened}>":
            continue  # part of what was pasted
        parts.append(_paste(text[end:tag.start()]) if opened is not None else markdown(text[end:tag.start()], typed=True))
        opened = None if opened is not None or tag[1] else tag[0][1:-1]
        end = tag.end()
    parts.append(_paste(text[end:]) if opened is not None else markdown(text[end:], typed=True))
    return "\n\n".join(p for p in map(_trim, parts) if p)


def _paste(text: str) -> str:
    text = text.removeprefix("\n").removesuffix("\n")
    longest = max(map(len, re.findall("`{3,}", text)), default=2)
    return f"[pasted]\n{'`' * (longest + 1)}\n{text}\n{'`' * (longest + 1)}"


def _trim(text: str) -> str:
    """Without empty lines at both ends; the first line keeps its indentation."""
    return re.sub(r"\A(?:[ \t]*\n)+", "", text.rstrip())


# ------------------------------------------------------------------ reading the records


def _kind(value: Any) -> str | None:
    """`origin` and `turnOrigin` are `{"kind": …}`. None: not recorded."""
    if isinstance(value, Mapping):
        value = value.get("kind")
    return value if isinstance(value, str) or value is None else "?"


def _blocks(content: Any) -> list[Mapping[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content if isinstance(b, Mapping)] if isinstance(content, list) else []


def _text_of(content: Any) -> str:
    return "\n".join(b["text"] for b in _blocks(content) if isinstance(b.get("text"), str))


def _message(record: Mapping[str, Any]) -> Mapping[str, Any]:
    message = record.get("message")
    return message if isinstance(message, Mapping) else {}


def _strings(value: Any) -> Iterator[str]:
    """Every text in a message, tool calls and results included, but no pictures or thinking."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, Mapping) and value.get("type") not in ("base64", "thinking", "redacted_thinking"):
        for item in value.values():
            yield from _strings(item)


def _between(text: str, tag: str) -> str | None:
    """The text of the first `<tag>` up to the last `</tag>`: an argument may contain the closing tag itself."""
    start, end = text.find(f"<{tag}>"), text.rfind(f"</{tag}>")
    return text[start + len(tag) + 2 : end] if 0 <= start < end else None


def _as_typed(text: str) -> str:
    """A slash command or `!` command the way the user typed it; any other text unchanged."""
    if text.startswith("<bash-input>"):
        command = _between(text, "bash-input")
        return text if command is None else f"! {command}"
    if not text.startswith(("<command-name>", "<command-message>")):
        return text
    name = re.search(r"<command-name>([^<\n]+)</command-name>", text)
    if name is None:
        return text
    args = _between(text, "command-args")
    rest = text if args is None else text.replace(f"<command-args>{args}</command-args>", "", 1)
    rest = re.sub(r"<command-message>[^<]*</command-message>", "", rest.replace(name[0], "", 1), count=1).strip()
    command = f"/{name[1].strip().lstrip('/')} {(args or '').strip()}".rstrip()
    return f"{command}\n{rest}" if rest else command


@dataclass
class _Call:
    """A tool call whose result may follow."""

    block: Block
    name: str
    line: str = ""
    given: Mapping[str, Any] = field(default_factory=dict)


@dataclass
class _Queued:
    block: Block
    signature: str


class _Reader:
    def __init__(self, folder: str | None) -> None:
        self.folder = folder.rstrip("/") + "/" if folder else None
        self.out = Conversation()
        self.seen: set[str] = set()
        self.calls: dict[str, _Call] = {}
        self.queued: list[_Queued] = []  # since the user's last message
        self.credentials: set[str] = set()  # to hide wherever they appear, see redact.py
        self.chosen_title = self.made_title = self.first_line = ""

    def show(self, kind: str, ms: int | None, text: str | None) -> Block:
        block = Block(kind, ms, text)
        self.out.blocks.append(block)
        return block

    def line(self, data: bytes | None) -> None:
        if data is not None and not data.strip():
            return
        try:
            record = json.loads(data) if data is not None else None
        except (ValueError, RecursionError):
            record = None
        if not isinstance(record, dict):
            self.out.unreadable += 1
            return
        uuid = record.get("uuid")
        if isinstance(uuid, str):
            if uuid in self.seen:
                return
            self.seen.add(uuid)
        self.record(record)

    def record(self, record: Mapping[str, Any]) -> None:
        kind, ms = record.get("type"), parse_timestamp(record.get("timestamp"))
        if not isinstance(kind, str) or kind not in _TYPES:
            self.unknown("", kind)
        elif kind in ("user", "assistant", "attachment"):
            for text in _strings(record.get("attachment" if kind == "attachment" else "message")):
                self.credentials |= redact.find(text)
            {"user": self.user, "assistant": self.assistant, "attachment": self.attachment}[kind](record, ms)
        elif kind == "system" and record.get("subtype") == "compact_boundary":
            self.compacted(ms)
        elif kind == "custom-title" and isinstance(record.get("customTitle"), str):
            self.chosen_title = one_line(record["customTitle"]) or self.chosen_title
        elif kind == "ai-title" and isinstance(record.get("aiTitle"), str):
            self.made_title = one_line(record["aiTitle"]) or self.made_title

    def unknown(self, prefix: str, name: Any) -> None:
        known_form = isinstance(name, str) and _IDENTIFIER.fullmatch(name)
        self.out.unknown[f"{prefix}{name}" if known_form else "others"] += 1

    def compacted(self, ms: int | None, summary: str = "") -> None:
        """One line. The summary, a second record, only counts if what it summarises isn't in the file."""
        missing = all(b.kind == NOTE for b in self.out.blocks)
        last, line = self.out.blocks[-1] if self.out.blocks else None, BEGINNING if missing else COMPACTED
        if last is None or (last.kind, last.text) != (NOTE, line):
            self.show(NOTE, ms, line)
        if missing and summary.strip():
            self.show(SUMMARY, ms, _trim(markdown(clean(summary), typed=False)))

    # ---------------------------------------------------------- the user

    def user(self, record: Mapping[str, Any], ms: int | None) -> None:
        if record.get("isSidechain") is True:
            return
        content = _blocks(_message(record).get("content"))
        for block in content:
            if block.get("type") == "tool_result":
                self.result(record, block, ms)
        content = [b for b in content if b.get("type") != "tool_result"]
        if not content or record.get("isMeta") is True:
            return
        if record.get("isCompactSummary") is True:
            self.compacted(ms, _text_of(content))
            return
        origin = _kind(record.get("origin"))
        source = origin or _kind(record.get("turnOrigin"))
        if source in _INTERNAL:
            return
        text = _text_of(content).lstrip()
        if origin not in _FROM_THE_USER:
            if text.startswith(_COMMAND_OUTPUT):
                return
            if _INTERRUPTED.fullmatch(text):
                self.show(NOTE, ms, INTERRUPTED)
                return
        self.says(_speaker(source), ms, content)

    def attachment(self, record: Mapping[str, Any], ms: int | None) -> None:
        what = record.get("attachment")
        what = what if isinstance(what, Mapping) else {}
        if what.get("type") not in _ATTACHMENTS:
            self.unknown("attachment ", what.get("type"))
        if what.get("type") != "queued_command" or record.get("isMeta") is True or what.get("isMeta") is True:
            return
        source, mode = _kind(what.get("origin")), what.get("commandMode")
        if source in _INTERNAL or mode == "task-notification":
            return
        self.says(_speaker(source) if mode == "prompt" else UNCLEAR, ms, _blocks(what.get("prompt")), queued=True)

    def says(self, kind: str, ms: int | None, content: Sequence[Mapping[str, Any]], *, queued: bool = False) -> None:
        shown: list[str] = []
        signature: list[str] = []  # tells pictures apart, which all look like `[image]` in the file
        for block in content:
            what = block.get("type")
            if what == "text":
                if isinstance(block.get("text"), str):
                    text = clean(block["text"])
                    without = _REMINDER.match(text)
                    while without and without.end() and (kind != YOU or text[without.end():].strip() or len(content) > 1):
                        text = text[without.end():]
                        without = _REMINDER.match(text)
                    text = _as_typed(_trim(text))
                    if text.strip():
                        self.first_line = self.first_line or _first_line(text)
                        shown.append(_typed(text))
                        signature.append(text.strip())
            else:
                name = what if isinstance(what, str) and _IDENTIFIER.fullmatch(what) else "attachment"
                data = json.dumps(block, sort_keys=True, default=str).encode("utf-8", "replace")
                shown.append(f"[{name}]")
                signature.append(f"[{hashlib.sha256(data).hexdigest()}]")
        if not shown:
            return
        whole = "\n".join(signature)
        if not queued:
            for earlier in self.queued:
                if f"\n{earlier.signature}\n" in f"\n{whole}\n":
                    earlier.block.text = None
            self.queued.clear()
        block = self.show(kind, ms, "  \n".join(shown))
        if queued:
            self.queued.append(_Queued(block, whole))

    # ---------------------------------------------------------- Claude

    def assistant(self, record: Mapping[str, Any], ms: int | None) -> None:
        if record.get("isSidechain") is True or record.get("isMeta") is True:
            return
        message = _message(record)
        by_the_app = record.get("isApiErrorMessage") is True or message.get("model") == "<synthetic>"
        for block in _blocks(message.get("content")):
            kind = block.get("type")
            if kind == "text":
                text = block.get("text")
                if not isinstance(text, str) or not text.strip():
                    continue
                if not by_the_app:
                    self.show(CLAUDE, ms, _trim(markdown(clean(text), typed=False)))
                elif text.strip() != "No response requested.":
                    self.show(NOTE, ms, escape_tags(one_line(text)))
            elif kind in ("tool_use", "server_tool_use"):
                self.call(block, ms)
            elif kind not in ("thinking", "redacted_thinking") and not str(kind).endswith("_tool_result"):
                self.unknown("block ", kind)

    def call(self, use: Mapping[str, Any], ms: int | None) -> None:
        name = use["name"] if isinstance(use.get("name"), str) else "tool"
        given = use["input"] if isinstance(use.get("input"), Mapping) else {}
        if name == _TASK_LIST:
            return
        questions = _questions(given) if name == "AskUserQuestion" else None
        if questions:
            call = _Call(self.show(CLAUDE, ms, questions), name, given=given)
        elif name == "ExitPlanMode":
            call = _Call(self.show(CLAUDE, ms, _plan("no answer recorded", given.get("plan"), sure=False)), name, given=given)
        else:
            line = self.tool_line(name, given)
            call = _Call(self.show(TOOL, ms, escape_tags(line)), name, line)
        if isinstance(use.get("id"), str):
            self.calls[use["id"]] = call

    def tool_line(self, name: str, given: Mapping[str, Any]) -> str:
        if name.startswith("mcp__"):
            server, _, tool = name.removeprefix("mcp__").partition("__")
            name = tool if _UUID.fullmatch(server) else f"{server}/{tool}"
        detail = next((given[k] for k in _DETAILS if isinstance(given.get(k), str) and given[k].strip()), "")
        if not detail and isinstance(given.get("files"), list):
            detail = ", ".join(self.path(f) for f in given["files"] if isinstance(f, str))
        detail = one_line(self.path(detail))
        return one_line(f"{name}: {detail}" if detail else name)

    def path(self, text: str) -> str:
        """A path relative to the conversation's folder, or from `~`. Other texts stay as they are."""
        if not text.startswith("/"):
            return text
        if self.folder and text.startswith(self.folder) and len(text) > len(self.folder):
            return text[len(self.folder):]
        return shorten_home(text)

    def result(self, record: Mapping[str, Any], block: Mapping[str, Any], ms: int | None) -> None:
        call_id = block.get("tool_use_id")
        call = self.calls.pop(call_id, None) if isinstance(call_id, str) else None
        text, found = _text_of(block.get("content")), record.get("toolUseResult")
        found = found if isinstance(found, Mapping) else {}
        failed = block.get("is_error") is True
        declined = failed and (text.startswith(_DECLINED) or bool(record.get("toolDenialKind")))
        words = ""
        if failed and text.startswith(_DECLINED):
            words = text.partition(_WORDS_BEFORE)[2].partition(_WORDS_AFTER)[0].strip()
        name = call.name if call else ""
        if name == "AskUserQuestion" or (call is None and isinstance(found.get("answers"), Mapping)):
            self.answers(call, found, "" if failed else text, ms, answered=bool(words))
        elif call is not None and name == "ExitPlanMode":
            if failed:
                call.block.text = _plan("not approved", call.given.get("plan"), sure=False)
            else:
                approved = found.get("plan")
                sure = isinstance(approved, str) and bool(approved.strip())
                call.block.text = _plan("approved", approved if sure else call.given.get("plan"), sure=sure)
        elif call is not None and (failed or declined):
            suffix = " (declined or stopped)" if declined else " (failed)"
            call.block.text = escape_tags(one_line(call.line, LINE_CHARS - len(suffix)) + suffix)
            if not declined and (error := _error(text)):
                call.block.text += f"\n↳ {error}"
        if words:
            self.says(YOU, ms, _blocks(words))

    def answers(self, call: _Call | None, found: Mapping[str, Any], text: str, ms: int | None, *, answered: bool) -> None:
        given = found.get("answers")
        given = {q: a for q, a in given.items() if isinstance(a, str) and a.strip()} if isinstance(given, Mapping) else {}
        asked = [q.get("question") for q in _question_list(call.given)] if call else []
        notes = found.get("annotations")
        notes = notes if isinstance(notes, Mapping) else {}
        parts: list[str] = []
        for number, question in enumerate(asked, 1):
            if question in given:
                label = f"**Answer {number}:** " if len(asked) > 1 else ""
                parts += [label + _typed(clean(given.pop(question))), *_note(notes.get(question))]
        for question, answer in given.items():  # to a question that isn't in the call
            parts += [_typed(clean(question)), _typed(clean(answer)), *_note(notes.get(question))]
        if not parts and text.strip():  # no separate answers: what Claude was told
            parts = [_typed(clean(text))]
        if parts:
            self.show(YOU, ms, "\n\n".join(parts))
            self.queued.clear()
        elif not answered:
            self.show(NOTE, ms, NOT_ANSWERED)

    def finish(self) -> Conversation:
        self.out.blocks = [b for b in self.out.blocks if b.text]
        for block in self.out.blocks:
            block.text = redact.hide(block.text or "", self.credentials)
            self.out.unsure += [(block.kind, block.ms)] * redact.unsure(block.text)
        self.out.title = redact.hide(self.chosen_title or self.made_title or self.first_line or NO_TITLE, self.credentials)
        return self.out


def _speaker(source: str | None) -> str:
    if source is None or source in _FROM_THE_USER:
        return YOU
    return AUTOMATIC if source in _FROM_THE_APP else UNCLEAR


def _error(text: str) -> str:
    """One line that says what went wrong. After an exit code comes the command's output, where the error is usually last."""
    lines = [line for line in clean(_ERROR_TAG.sub("", text)).split("\n") if line.strip()]
    if len(lines) > 1 and _EXIT_CODE.fullmatch(lines[0].strip()):
        lines = [f"{lines[0].strip()}: {lines[-1]}"]
    return escape_tags(one_line(lines[0], LINE_CHARS - 2)) if lines else ""


def _first_line(text: str) -> str:
    return next((one_line(line, TITLE_CHARS) for line in _PASTE.sub("", text).split("\n") if line.strip()), "")


def _note(annotation: Any) -> list[str]:
    notes = annotation.get("notes") if isinstance(annotation, Mapping) else None
    return [f"Note: {_typed(clean(notes))}"] if isinstance(notes, str) and notes.strip() else []


def _question_list(given: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    found = given.get("questions")
    return [q for q in found if isinstance(q, Mapping) and isinstance(q.get("question"), str)] if isinstance(found, list) else []


def _questions(given: Mapping[str, Any]) -> str | None:
    asked = _question_list(given)
    parts = []
    for number, question in enumerate(asked, 1):
        label = f"Question {number}" if len(asked) > 1 else "Question"
        several = " (several answers possible)" if question.get("multiSelect") is True else ""
        lines = [f"**{label}:** {_trim(markdown(clean(question['question']), typed=False))}{several}"]
        options = question.get("options")
        for option in options if isinstance(options, list) else []:
            if isinstance(option, Mapping) and isinstance(option.get("label"), str):
                about = option.get("description")
                about = f": {_flat(about)}" if isinstance(about, str) and about.strip() else ""
                lines.append(f"- {_flat(option['label'])}{about}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts) or None


def _flat(text: str) -> str:
    return escape_tags(" ".join(clean(text).split()))


def _plan(outcome: str, text: Any, *, sure: bool) -> str:
    if not isinstance(text, str) or not text.strip():
        return f"**Plan** ({outcome})"
    return f"**Plan** ({outcome}{'' if sure else f'; {_UNTOLD}'})\n\n{_trim(markdown(clean(text), typed=False))}"


def read(lines: Iterable[bytes | None], *, folder: str | None = None) -> Conversation:
    """A conversation from the lines of its file. None stands for a line that was too long to read.

    `folder` is where the conversation started: files below it are shown by their relative path.
    """
    reader = _Reader(folder)
    for data in lines:
        reader.line(data)
    return reader.finish()


# ------------------------------------------------------------------ writing the text


def _date(when: time.struct_time) -> str:
    return f"{when.tm_mday} {MONTHS[when.tm_mon - 1]} {when.tm_year}"


def _local(ms: int | None) -> time.struct_time | None:
    try:
        return None if ms is None else time.localtime(ms / 1000)
    except (OverflowError, ValueError, OSError):
        return None


def moment(ms: int) -> str:
    """`14 Dec 2026, 19:38` in local time."""
    when = _local(ms)
    return "not known" if when is None else f"{_date(when)}, {when.tm_hour:02d}:{when.tm_min:02d}"


def _when(blocks: Sequence[Block]) -> str:
    times = [b.ms for b in blocks if b.ms is not None]
    if not times:
        return "not known"
    first, last = moment(min(times)), moment(max(times))
    if first == last:
        return first
    return f"{first} to {last.rpartition(', ')[2] if last.rpartition(', ')[0] == first.rpartition(', ')[0] else last}"


def render(conversation: Conversation, header: Header) -> Iterator[str]:
    """The readable file in pieces, so that a long conversation isn't in memory several times."""
    ending = ""
    for part in _parts(conversation, header):
        text = part if part.endswith("\n") else f"{part}\n\n"
        if body := text.rstrip("\n"):
            yield ending
            yield body
            ending = text[len(body):]
        else:
            ending += text
    yield "\n"


def _parts(conversation: Conversation, header: Header) -> list[str]:
    """The paragraphs of the file. One that ends with a line break has no empty line after it."""
    parts = ["\n".join([
        f"# {escape_tags(conversation.title)}",
        "",
        f"- **Folder:** {escape_tags(one_line(header.folder, 1000))}",
        f"- **When:** {_when(conversation.blocks)}",
        f"- **Session:** {header.session_id}",
        *map(redact.hide, header.ledger),
        f"- **Exact copy:** {header.copy_name}",
    ]), "---"]
    if not conversation.blocks:
        parts.append("*No messages.*")
    day: str | None = None
    claudes = False  # whether Claude's heading still covers the next reply
    tools: list[str] = []

    def end_tools() -> None:
        if tools:
            parts.append("  \n".join(f"> {line}" for line in tools))  # two spaces: a line break in Markdown
            tools.clear()

    for block in conversation.blocks:
        when = _local(block.ms)
        if when is not None:
            if day is not None and _date(when) != day:
                end_tools()
                parts.append(f"**{_date(when)}**")
            day = _date(when)
        clock = f", {when.tm_hour:02d}:{when.tm_min:02d}" if when is not None else ""
        text = block.text or ""
        if block.kind in (CLAUDE, TOOL) and not claudes:
            parts.append(f"## {CLAUDE}{clock}\n")
            claudes = True
        if block.kind == TOOL:
            tools += text.split("\n")
            continue
        end_tools()
        if block.kind == NOTE:
            parts.append(f"*{text}*")
        elif block.kind == CLAUDE:
            parts.append(text)
        else:
            parts += [f"## {block.kind}{clock}\n", text]
            claudes = False
    end_tools()
    left_out = _left_out(conversation)
    last = [f"*Left out: {left_out}.*"] if left_out else []
    if count := len(conversation.unsure):
        values = "1 random-looking value" if count == 1 else f"{count} random-looking values"
        where = [f"{CLAUDE if kind == TOOL else kind}, {'not known' if ms is None else moment(ms)}" for kind, ms in conversation.unsure]
        places = "; ".join(dict.fromkeys(where))
        last.append(f"*Not redacted, please check: {values} that may be credentials ({places}).*")
    return [*parts, "---", *last] if last else parts


def _left_out(conversation: Conversation) -> str:
    found = []
    if n := conversation.unknown.total():
        names = sorted(k for k in conversation.unknown if k != "others") + ["others"] * ("others" in conversation.unknown)
        what = "record or part" if n == 1 else "records or parts"
        found.append(f"{n} {what} of a kind this version doesn't know ({', '.join(names)})")
    if n := conversation.unreadable:
        found.append(f"{n} line{'' if n == 1 else 's'} that couldn't be read")
    return "; ".join(found)
