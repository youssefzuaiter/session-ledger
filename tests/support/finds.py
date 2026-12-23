"""Made-up conversations for the `find` tests (docs/M6.md §7).

They become readable files through the real `readable` and `archive` code, so that a change
there is noticed here. `find_cli` fails the test if a run changed or added any file.
"""

from __future__ import annotations

import json
import os
import pty
import subprocess
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from conversations import archive_once, fingerprint
from helpers import child_env, python_argv
from hookrun import RUN_MAIN, run_cli
from transcripts import iso, write_transcript

from session_ledger import readable

SID = "d6d2f2e1-1111-4222-8333-444444444444"
SID2 = "0b7e51c2-1111-4222-8333-444444444444"
T0 = 1_797_266_280_000  # 2026-12-14 16:38:00 UTC
MIN = 60_000
DAY = 24 * 60
HUMAN = {"origin": {"kind": "human"}, "turnOrigin": {"kind": "human"}}


def user(text: str, minute: float = 0, **extra: Any) -> dict[str, Any]:
    return {"type": "user", "timestamp": iso(T0 + int(minute * MIN)), "message": {"role": "user", "content": text},
            **(extra or HUMAN)}


def claude(*blocks: str | dict[str, Any], minute: float = 1) -> dict[str, Any]:
    content = [{"type": "text", "text": b} if isinstance(b, str) else b for b in blocks]
    return {"type": "assistant", "timestamp": iso(T0 + int(minute * MIN)),
            "message": {"role": "assistant", "model": "claude-x", "content": content}}


def tool(description: str, name: str = "Bash") -> dict[str, Any]:
    return {"type": "tool_use", "id": f"t-{description}", "name": name, "input": {"description": description}}


def queued(text: str, minute: float, mode: str = "prompt") -> dict[str, Any]:
    return {"type": "attachment", "timestamp": iso(T0 + int(minute * MIN)),
            "attachment": {"type": "queued_command", "commandMode": mode, "prompt": text}}


class Heading(NamedTuple):
    who: str
    clock: str | None
    day: str | None
    line: int  # of the file, counted from 0


def written(records: Sequence[Mapping[str, Any]], ledger: Sequence[str] = ()) -> tuple[str, list[Heading]]:
    """The readable file, and the messages in it as `readable` itself put them there."""
    conversation = readable.read(json.dumps(r).encode() for r in records)
    header = readable.Header("~/proj", SID, "x.zip", ledger)
    true: list[Heading] = []
    line, day = 0, None
    times = [readable.moment(b.ms).rpartition(", ")[0] for b in conversation.blocks if b.ms is not None]
    names = {readable.YOU, readable.UNCLEAR, readable.AUTOMATIC, readable.CLAUDE, readable.SUMMARY}
    for i, part in enumerate(readable._parts(conversation, header)):
        if i > 1 and part.startswith("## ") and part.endswith("\n"):
            who, _, clock = part[3:-1].rpartition(", ") if part[-4:-3] == ":" else (part[3:-1], "", None)
            assert who in names
            true.append(Heading(who, clock, day or (times[0] if times else None), line))
        elif i > 1 and part.startswith("**") and part[2:-2] in times:
            day = part[2:-2]
        line += (part if part.endswith("\n") else part + "\n\n").count("\n")
    return "".join(readable.render(conversation, header)), true


def archived(
    isolated: Any, records: Sequence[Mapping[str, Any]], sid: str = SID, *, folder: str = "/Users/USER/proj",
    minute: float | None = None, title: str | None = "A name",
) -> None:
    """One more conversation in the archive, last changed at `minute`, else with its last message."""
    named = [] if title is None else [{"type": "custom-title", "customTitle": title}]
    lines = [{**r, "cwd": folder, "uuid": f"{sid[:8]}-{i}", "sessionId": sid} for i, r in enumerate([*records, *named])]
    last = max((r["timestamp"] for r in records), default=iso(T0))
    path = write_transcript(isolated.paths.projects_dir, sid, lines, project=folder.replace("/", "-"))
    ms = T0 + int(minute * MIN) if minute is not None else _ms(last)
    os.utime(path, ns=(ms * 1_000_000, ms * 1_000_000))
    archive_once(isolated)


def _ms(stamp: str) -> int:
    from session_ledger.readable import parse_timestamp

    ms = parse_timestamp(stamp)
    assert ms is not None
    return ms


def find_cli(isolated: Any, *args: str, env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    before = fingerprint(isolated.root)
    proc = run_cli(["find", *args], env=env)
    assert fingerprint(isolated.root) == before, "find changed or added a file"
    return proc


def on_screen(args: Sequence[str], env: Mapping[str, str] | None = None, columns: int = 0) -> str:
    """What `find` writes when its output is a terminal."""
    master, slave = pty.openpty()
    if columns:
        import termios

        termios.tcsetwinsize(slave, (24, columns))
    proc = subprocess.Popen(python_argv(RUN_MAIN, "find", *args), stdin=subprocess.DEVNULL, stdout=slave,
                            stderr=subprocess.PIPE, env=child_env({"TERM": "xterm", "NO_COLOR": "", **(env or {})}), shell=False)
    os.close(slave)
    out = b""
    try:
        while True:
            try:
                piece = os.read(master, 65536)
            except OSError:  # the other end was closed
                break
            if not piece:
                break
            out += piece
        assert proc.wait(timeout=60) in (0, 1), proc.stderr.read() if proc.stderr else ""
    finally:
        os.close(master)
        proc.kill()
        proc.communicate()
    return out.decode().replace("\r\n", "\n")
