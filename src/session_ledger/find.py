"""`session-ledger find`: search the archive's readable files (docs/M6.md §3).

Reads the archive and writes nothing. The words searched for are private too: they never go into the log.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
import time
import unicodedata
from bisect import bisect_left, bisect_right
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import accumulate
from pathlib import Path
from typing import Any, NamedTuple

from session_ledger import log, readable
from session_ledger.archive import ArchiveError, DamagedState, Entry, read_state, scan, where
from session_ledger.config import resolve_paths
from session_ledger.deadline import now_ms
from session_ledger.text import clean_text

EXIT_OK, EXIT_NOTHING = 0, 1
CONVERSATIONS = 10  # shown unless --limit says otherwise
MESSAGES = 3  # shown per conversation, unless --session asks for all
LINE_CHARS, LEAST_CHARS = 100, 40  # of a message in the list; the second in a narrow terminal
TOP_BYTES = 8192  # of a readable file, more than enough for its `When` line
BESIDE_LINES = 100  # of the message beside the one that --show asks for
SHORT_NAMES = {readable.SUMMARY: "Claude's summary"}
_ID_AND_NUMBER = re.compile(r"([^:\s]+):(\d{1,9})", re.ASCII)
_ORDINARY = re.compile("([\t\u200c\u200d\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+)")  # spaces, and joiners as in some emoji


class FindError(Exception):
    """Nothing can be searched or shown. The message is for the user."""


# ------------------------------------------------------------------ telling messages apart (§3.1)

_KINDS = "|".join(map(re.escape, (readable.UNCLEAR, readable.YOU, readable.AUTOMATIC, readable.CLAUDE, readable.SUMMARY)))
_DAY = rf"\d{{1,2}} (?:{'|'.join(readable.MONTHS)}) \d{{4}}"
# A heading, or a new day. It begins with the line break, because `^` would take five times as long.
_MARK = re.compile(rf"\n(?:## ({_KINDS})(?:, (\d\d:\d\d))?|\*\*({_DAY})\*\*)(?=\n|\Z)")
_WHEN = re.compile(rf"^- \*\*When:\*\* ({_DAY}), (\d\d:\d\d)(?: to (?:({_DAY}), )?(\d\d:\d\d))?$", re.M)
_ENDING = re.compile(r"\n\n---\n\n(?:\*(?:Left out: |Not redacted, please check: )[^\n]*\*\n*)+\Z")
_BEGINNING = re.compile(r"[ \t`~*+\d-]")  # of a line that can open a code block or a list item
_ESCAPED = re.compile(r"\\(?=[#<])")  # what `readable` puts before a character that Markdown would act on


class Message(NamedTuple):
    number: int
    who: str
    clock: str | None
    day: str | None  # `14 Dec 2026`
    start: int  # where its text is in the file's text
    end: int


class File(NamedTuple):
    title: str
    last_day: str | None  # of its last message
    text: str
    messages: list[Message]


class _Code:
    """Whether the next line is in a code block, by the rules `readable.markdown` writes by."""

    def __init__(self) -> None:
        self.fence = ""
        self.items = [0]  # the column where the text of each open list item starts

    def line(self, line: str) -> None:
        if len(self.items) == 1 and (self.fence not in line if self.fence else not _BEGINNING.match(line)):
            return  # outside a list, most lines can't change anything
        plain = line.expandtabs(4)
        at = len(plain) - len(plain.lstrip(" "))
        while at < self.items[-1] and at < len(plain):  # the list item ended, and a code block in it too
            self.items.pop()
            self.fence = ""
        while not self.fence and at <= self.items[-1] + 3 and (marker := readable._ITEM.match(plain, at)):
            at = marker.end()
            self.items.append(at if 1 <= len(marker[2]) <= 4 and at < len(plain) else marker.end(1) + 1)
        found = readable._FENCE.match(plain, at) if at <= self.items[-1] + 3 else None
        if self.fence:
            if found and found[1].startswith(self.fence) and not found[2].strip():
                self.fence = ""
        elif found and not (found[1][0] == "`" and "`" in found[2]):
            self.fence = found[1]


def _date_key(day: str | None) -> tuple[int, int, int]:
    if day is None:
        return 0, 0, 0
    number, month, year = day.split()
    return int(year), readable.MONTHS.index(month) + 1, int(number)


def _top(text: str) -> str:
    """What `readable` puts above the messages."""
    return text.partition("\n---\n")[0]


def _last_message_ms(text: str) -> int | None:
    """When the last message was written, to the minute. None if the file doesn't say."""
    when = _WHEN.search(_top(text))
    if when is None:
        return None
    hour, _, minute = (when[4] or when[2]).partition(":")
    try:
        return int(time.mktime((*_date_key(when[3] or when[1]), int(hour), int(minute), 0, 0, 0, -1))) * 1000
    except (OverflowError, ValueError):  # changed by hand
        return None


def parse(text: str) -> File:
    """The messages of a readable file. Only the parts with a code block are read line by line."""
    text = _ENDING.sub("", text)
    head = _top(text)
    title = _ESCAPED.sub("", head.split("\n", 1)[0].removeprefix("# "))
    when = _WHEN.search(head)
    day, last_day = (when[1], when[3] or when[1]) if when else (None, None)
    starts: list[tuple[str, str | None, str | None, int]] = []
    ends: list[int] = []
    code, at, end = _Code(), len(head), None
    for mark in _MARK.finditer(text, at):
        part = text[at:mark.start() + 1]
        if code.fence or "```" in part or "~~~" in part:
            for line in part.split("\n")[:-1]:
                code.line(line)
        if code.fence and len(code.items) == 1:  # in a list, a line at the very left ends the code block
            at = mark.start() + 1
            continue
        if end is not None and part.strip():
            end = None  # Claude's text went on after the line of the new day
        code, at = _Code(), min(mark.end() + 1, len(text))
        if mark[1]:
            starts.append((mark[1], mark[2], day, at))
            ends.append(mark.start() if end is None else end)  # of the message before
            end = None
        elif _date_key(day) < _date_key(mark[3]) <= _date_key(last_day):
            day, end = mark[3], mark.start()
    return File(title, last_day, text, [
        Message(number, *start, stop) for number, (start, stop) in enumerate(zip(starts, [*ends[1:], len(text)]), 1)])


def _safe(line: str) -> str:
    """Without anything that could act on the terminal, but with every ordinary space and joiner."""
    return line if line.isprintable() else "".join(
        part if i % 2 else clean_text(part) for i, part in enumerate(_ORDINARY.split(line)))


# ------------------------------------------------------------------ matching (§3.1)


def plain(text: str) -> str:
    """The one form in which texts and the words searched for are compared."""
    return unicodedata.normalize("NFC", _ESCAPED.sub("", text) if "\\" in text else text).casefold()


def patterns(words: Sequence[str]) -> list[re.Pattern[str]]:
    """One for each argument. Between two words may be any space, and Markdown's signs for bold and code."""
    return [re.compile(r"[*_`]*\s+[*_`]*".join(map(re.escape, plain(word).split()))) for word in words if word.split()]


def matches(wanted: Sequence[re.Pattern[str]], text: str) -> bool:
    return all(p.search(text) for p in wanted)


def _spans(line: str, wanted: Sequence[re.Pattern[str]]) -> list[tuple[int, int]]:
    """Where the words are in `line`, in order. The compared form can be longer: `ß` becomes `ss`."""
    folded = line.casefold()
    found = sorted(m.span() for p in wanted for m in p.finditer(folded))
    if len(folded) != len(line):
        starts = list(accumulate((len(ch.casefold()) for ch in line), initial=0))
        found = [(bisect_right(starts, a) - 1, bisect_left(starts, b)) for a, b in found]
    merged: list[tuple[int, int]] = []
    for a, b in found:
        if merged and a < merged[-1][1]:
            merged[-1] = merged[-1][0], max(b, merged[-1][1])
        else:
            merged.append((a, b))
    return merged


def excerpt(text: str, wanted: Sequence[re.Pattern[str]], width: int, *, bold: bool = False) -> str:
    """The message as one line, or the part of it around the first word found."""
    line = " ".join(_ESCAPED.sub("", unicodedata.normalize("NFC", text)).split())
    start, end = 0, len(line)
    if end > width:
        a, b = next(iter(_spans(line, wanted)), (0, 0))
        room = width - 2
        start = max(0, min(a - room // 3, end - room))
        end = min(end, start + room)
        if start and (space := line.find(" ", start, a)) >= 0:
            start = space + 1
        if end < len(line) and (space := line.rfind(" ", b, end)) >= 0:
            end = space
    piece = line[start:end]
    out, at = [], 0
    for a, b in _spans(piece, wanted) if bold else ():
        out += [_safe(piece[at:a]), "\x1b[1m", _safe(piece[a:b]), "\x1b[22m"]
        at = b
    return "".join(["…" if start else "", *out, _safe(piece[at:]), "…" if end < len(line) else ""])


# ------------------------------------------------------------------ the archive


@dataclass(frozen=True)
class Archive:
    folder: Path
    entries: Mapping[str, Entry]  # by session id
    readables: set[str]  # the names of those that have a readable file

    def read(self, entry: Entry, size: int = -1) -> str | None:
        """The readable file, or its first `size` bytes. None if it is missing or can't be read. Links aren't followed."""
        if entry.name not in self.readables:
            return None
        try:
            fd = os.open(self.folder / f"{entry.name}.md", os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as f:
                return f.read(size).decode("utf-8", "replace")
        except OSError:
            return None

    def last_ms(self, entry: Entry) -> int:
        """When its last message was written. The time the file changed says less: closing a session changes it too."""
        last = _last_message_ms(self.read(entry, TOP_BYTES) or "")
        return entry.mtime_ns // 1_000_000 if last is None else last

    def short_id(self, sid: str) -> str:
        """Its first 8 characters, or more if another one begins alike."""
        length = 8
        while length < len(sid) and sum(other.startswith(sid[:length]) for other in self.entries) > 1:
            length += 1
        return sid[:length]

    def beginning_with(self, prefix: str) -> list[str]:
        return [sid for sid in self.entries if sid.casefold().startswith(prefix.casefold())]


def open_archive(folder: Path) -> Archive:
    shown = log.shorten_home(str(folder))
    folder = Path(os.path.realpath(folder))
    if not folder.exists():
        raise FindError(f"there is no archive at {shown}; docs/INSTALL.md §13 says how to set it up")
    try:
        state = read_state(folder)
        if state is None:
            raise FindError(f"{shown} isn't an archive")
        return Archive(folder, state.conversations, scan(folder).readables)
    except DamagedState:
        raise FindError(f"the list of the archive at {shown} is damaged; `session-ledger archive` repairs it") from None
    except ArchiveError:
        raise FindError(f"{shown} was made by a newer version of session-ledger") from None
    except OSError as exc:
        raise FindError(f"{shown} can't be read ({type(exc).__name__})") from None


def _last_day(entry: Entry, file: File) -> str:
    return file.last_day or readable.moment(entry.mtime_ns // 1_000_000).rpartition(", ")[0]


def _top_line(entry: Entry, file: File) -> str:
    return "  ".join(map(_safe, (_last_day(entry, file), entry.name.split("/")[0], file.title)))


# ------------------------------------------------------------------ the list (§3.2)


def _count(number: int, what: str) -> str:
    return f"{number} {what}{'' if number == 1 else 's'}"


def _command(words: Sequence[str], *options: str, archive_dir: str | None) -> str:
    """A command the user can paste."""
    if archive_dir is not None:
        options = (*options, "--archive-dir", archive_dir)
    dash = any(word.startswith("-") for word in words)
    return _safe(shlex.join(["session-ledger", "find", *([*options, "--", *words] if dash else [*words, *options])]))


def _who_and_when(message: Message, last_day: str) -> str:
    """`You, 19:41`, with the day if it isn't the one above, and the year if that differs too."""
    when = [message.clock] if message.clock else []
    if message.day and message.day != last_day:
        same_year = message.day[-4:] == last_day[-4:]
        when.insert(0, message.day[:-5] if same_year else message.day)
    who = SHORT_NAMES.get(message.who, message.who)
    return f"{who}, {' '.join(when)}" if when else who


def _chosen(archive: Archive, opts: Any) -> list[tuple[str, Entry]]:
    """The conversations the options ask for, the one with the newest message first."""
    sids = archive.entries if opts.session is None else archive.beginning_with(opts.session)
    project = plain(opts.project or "")
    since_ms = 0 if opts.since is None else now_ms() - opts.since
    found = []
    for sid in sids:
        entry = archive.entries[sid]
        if project in plain(entry.name.split("/")[0]) or project in plain(entry.folder or ""):
            last = archive.last_ms(entry)
            if last >= since_ms:
                found.append((-last, -entry.mtime_ns, entry.name, sid))
    return [(sid, archive.entries[sid]) for *_, sid in sorted(found)]


def _found_in(file: File, wanted: Sequence[re.Pattern[str]]) -> tuple[bool, list[Message]]:
    """Whether all words are in the title, and the messages that have them all."""
    return matches(wanted, plain(file.title)), [m for m in file.messages if matches(wanted, plain(file.text[m.start:m.end]))]


def _is_in(file: File, word: re.Pattern[str]) -> bool:
    parts = (file.title, *(file.text[m.start:m.end] for m in file.messages))
    return any(word.search(plain(part)) for part in parts)


def _rows(
    archive: Archive, sid: str, entry: Entry, file: File, in_title: bool, found: Sequence[Message],
    wanted: Sequence[re.Pattern[str]],
) -> Iterator[str]:
    """The lines of one conversation: its title, then the messages, in columns."""
    terminal = sys.stdout.isatty()
    bold = terminal and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"
    columns = shutil.get_terminal_size((0, 0)).columns if terminal else 0
    short, last_day = clean_text(archive.short_id(sid)), _last_day(entry, file)
    yield _top_line(entry, file)
    if in_title:
        yield f"  {short}:title  {excerpt(file.title, wanted, LINE_CHARS, bold=bold)}"
    names = [(f"{short}:{m.number}", _who_and_when(m, last_day)) for m in found]
    first, second = (max((len(n[i]) for n in names), default=0) for i in (0, 1))
    room = min(LINE_CHARS, max(LEAST_CHARS, columns - first - second - 6)) if columns else LINE_CHARS
    for (number, who), m in zip(names, found):
        yield f"  {number:{first}}  {who:{second}}  {excerpt(file.text[m.start:m.end], wanted, room, bold=bold)}"


def search(archive: Archive, opts: Any) -> tuple[list[str], int]:
    """The list and the exit code."""
    wanted = patterns(opts.words)
    limit = opts.limit or CONVERSATIONS
    chosen = _chosen(archive, opts)
    if archive.entries and not chosen:
        return ["no conversation fits these options"], EXIT_NOTHING
    out: list[str] = []
    conversations = messages = unread = 0
    with_word = [0] * len(wanted)  # conversations that have each word, counted as long as nothing was found
    for sid, entry in chosen:
        text = archive.read(entry)
        if text is None:
            unread += 1
            continue
        whole = plain(text)
        there = [i for i, p in enumerate(wanted) if p.search(whole)]
        if len(there) < len(wanted) and (conversations or not there):
            continue  # most conversations end here, so only a few are read message by message
        file = parse(text)
        in_title, found = _found_in(file, wanted) if len(there) == len(wanted) else (False, [])
        if not in_title and not found:
            for i in there if len(wanted) > 1 and not conversations else ():
                with_word[i] += _is_in(file, wanted[i])
            continue
        conversations += 1
        messages += len(found)
        if conversations <= limit:
            shown = found if opts.session is not None else found[:MESSAGES]
            out += _rows(archive, sid, entry, file, in_title, shown, wanted)
            if more := len(found) - len(shown):
                command = _command(opts.words, "--session", archive.short_id(sid), archive_dir=opts.archive_dir)
                out.append(f"  {more} more: {command}")
            out.append("")
    searched = len(chosen) - unread
    missing = [f"{_count(unread, 'readable file')} couldn't be read"] if unread else []
    if not conversations:
        out = ["; ".join([f"nothing found in {_count(searched, 'conversation')}", *missing])]
        if len(wanted) > 1:
            words = [_safe(" ".join(word.split())) for word in opts.words if word.split()]
            out += [f"  {w}: in {_count(n, 'conversation') if n else 'none'}" for w, n in zip(words, with_word)]
        return out, EXIT_NOTHING
    last = [f"{_count(conversations, 'conversation')}, {_count(messages, 'message')} ({searched} searched)", *missing]
    if conversations > limit:
        last.append(f"only the newest {limit} are shown, --limit {conversations} shows all" if limit > 1
                    else f"only the newest is shown, --limit {conversations} shows all")
    return [*out, "; ".join(last)], EXIT_NOTHING if unread else EXIT_OK


# ------------------------------------------------------------------ one message (§3.3)


def _beside(file: File, message: Message) -> Message | None:
    """The answer to a question, or the question before an answer."""
    if message.who == readable.CLAUDE:
        return file.messages[message.number - 2] if message.number > 1 else None
    return next((m for m in file.messages[message.number:] if m.who == readable.CLAUDE), None)


def show(archive: Archive, opts: Any) -> list[str]:
    """The message asked for in full, with the one beside it."""
    prefix, number = opts.show.split(":")
    sids = archive.beginning_with(prefix)
    if not sids:
        raise FindError(f"no conversation has an id that begins with {prefix}")
    if len(sids) > 1:
        ids = [archive.short_id(sid) for sid in sorted(sids)]
        raise FindError(f"{len(sids)} conversations have an id that begins with {prefix}: "
                        + ", ".join([*ids[:5], *["…"][:len(ids) > 5]]))
    short, entry = archive.short_id(sids[0]), archive.entries[sids[0]]
    text = archive.read(entry)
    if text is None:
        raise FindError(f"the readable file of {short} is missing or can't be read")
    file = parse(text)
    if not 1 <= int(number) <= len(file.messages):
        raise FindError(f"{short} has {_count(len(file.messages), 'message')}, so there is no number {int(number)}")
    asked = file.messages[int(number) - 1]
    beside = _beside(file, asked)
    out = [_top_line(entry, file), ""]
    for m in sorted((m for m in (asked, beside) if m is not None), key=lambda m: m.number):
        out.append(f"{_safe(short)}:{m.number}  {', '.join(filter(None, (m.who, m.day, m.clock)))}")
        lines = file.text[m.start:m.end].strip("\n").split("\n")
        keep = len(lines) if m is asked else BESIDE_LINES
        out += map(_safe, lines[:keep])
        if more := len(lines[keep:]):
            command = _command([], "--show", f"{short}:{m.number}", archive_dir=opts.archive_dir)
            out.append(f"  {_count(more, 'more line')}: {command}")
        out.append("")
    return [*out, _safe(log.shorten_home(str(archive.folder / f"{entry.name}.md")))]


# ------------------------------------------------------------------ the command


def usage_error(opts: Any) -> str | None:
    """What is wrong with the arguments, or None."""
    if opts.show is not None:
        if opts.words or any(v is not None for v in (opts.project, opts.since, opts.session, opts.limit)):
            return "find --show can only be used with --archive-dir"
        if not _ID_AND_NUMBER.fullmatch(opts.show):
            return "find --show needs an id and a number, such as d6d2f2e1:3"
        return None
    if not opts.words:
        return "find needs at least one word"
    if not any(len("".join(plain(word).split())) >= 2 for word in opts.words):
        return "at least one word must have two characters or more"
    return None


def _stop(message: str) -> int:
    sys.stderr.write(f"session-ledger find: {_safe(message)}\n")
    return EXIT_NOTHING


def main(opts: Any) -> int:
    """`session-ledger find` (parsed by cli.build_parser)."""
    paths = resolve_paths(archive_dir=opts.archive_dir)
    log.configure(paths.log, "find")
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="backslashreplace")  # for an output that can't show every character
    try:
        archive = open_archive(paths.archive_dir)
        lines, code = search(archive, opts) if opts.show is None else (show(archive, opts), EXIT_OK)
        sys.stdout.write("\n".join(lines) + "\n")
        sys.stdout.flush()
    except FindError as exc:
        return _stop(str(exc))
    except BrokenPipeError:  # the reader has seen enough, as with `| head`
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())  # else Python complains when it ends
    except KeyboardInterrupt:
        return _stop("stopped")
    except Exception as exc:
        log.error("find_crash", f"{type(exc).__name__} at {where(exc)}")
        return _stop(f"unexpected error ({type(exc).__name__}); nothing was changed")
    return code
