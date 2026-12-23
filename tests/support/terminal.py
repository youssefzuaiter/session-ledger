"""Runs the real command in a made-up terminal and types the answers (docs/M5.md §4.2, §7).

`stdout` and `stderr` are pipes, so that they can be told from what the command writes
to the terminal itself. The terminal is read all the time, because a command that waits
for its output to be taken would otherwise hang.
"""

from __future__ import annotations

import fcntl
import os
import pty
import select
import signal
import subprocess
import termios
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

from agekeys import age
from helpers import child_env, python_argv
from hookrun import RUN_MAIN

PROMPT = "Secret key (it stays hidden): "
SHELLS = {"zsh": ["/bin/zsh", "-f", "-i"], "bash": ["/bin/bash", "--noprofile", "--norc", "-i"]}


class Shown(NamedTuple):
    returncode: int
    screen: str
    stdout: str
    stderr: str
    echo: bool  # whether the terminal shows typed text again afterwards
    left_over: bool  # whether typed text is left, which the shell would take as a command

    @property
    def everything(self) -> str:
        return self.screen + self.stdout + self.stderr


# The shell owns the terminal, as in a window. A Mac closes it when its owner ends, so the shell
# waits until the test has looked at what the command left behind.
_SHELL = 'trap : INT; "$@"; echo $? >&{told}; read -r _ <&{wait}'


def in_terminal(
    args: Sequence[str], answers: Sequence[str], *, inject: str = "", env: Mapping[str, str] | None = None,
    cwd: Path | None = None, later: tuple[str, str] | None = None, timeout: float = 60.0,
) -> Shown:
    """Type one of `answers` at each prompt. They need their own Enter, `\\r`.

    `later` is something to wait for on the screen, and what to type then.
    """
    master, slave = pty.openpty()
    told_end, told = os.pipe()
    wait, wait_end = os.pipe()
    screen, code, typed = b"", b"", 0
    proc = subprocess.Popen(
        ["/bin/sh", "-c", _SHELL.format(told=told, wait=wait), "sh", *python_argv(f"{inject}\n{RUN_MAIN}", *args)],
        stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=child_env(env), cwd=cwd, shell=False,
        start_new_session=True, pass_fds=(told, wait), preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
    )
    try:
        deadline = time.monotonic() + timeout
        while not code:
            ready = select.select([master, told_end], [], [], 1)[0]
            if master in ready:
                screen += os.read(master, 65536)
            elif told_end in ready:  # only when everything on the screen was taken
                code = os.read(told_end, 16)
            if typed < len(answers) and screen.count(PROMPT.encode()) > typed:
                os.write(master, answers[typed].encode())
                typed += 1
            if later and later[0].encode() in screen:
                os.write(master, later[1].encode())
                later = None
            assert time.monotonic() < deadline, f"still running; on the screen: {screen!r}"
        echo = bool(termios.tcgetattr(slave)[3] & termios.ECHO)
        left_over = bool(select.select([slave], [], [], 0)[0])
        os.close(wait_end)
        wait_end = -1
        out, err = proc.communicate(timeout=10)
        assert typed == len(answers), f"only {typed} answers were asked for; on the screen: {screen!r}"
        return Shown(int(code), screen.decode(), out.decode(), err.decode(), echo, left_over)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        for fd in (master, slave, told_end, told, wait, wait_end):
            if fd != -1:
                os.close(fd)
        proc.communicate()  # last, since it doesn't end before its output on the screen was taken


def in_shell(
    shell: str, folder: Path, steps: Sequence[tuple[str | Callable[[str], str], str]], *, env: Mapping[str, str] | None = None
) -> str:
    """Paste each text, and wait each time for what must then be on the screen. Returns the whole screen.

    A text can also be made from what is on the screen by then.
    """
    master, slave = pty.openpty()
    screen, deadline = b"", time.monotonic() + 60
    proc = subprocess.Popen(
        SHELLS[shell], stdin=slave, stdout=slave, stderr=slave, cwd=folder, shell=False, start_new_session=True,
        env={"HOME": os.environ["HOME"], "PATH": f"{age().parent}:/usr/bin:/bin", "TERM": "dumb", "PS1": "ready> ",
             "LANG": "en_US.UTF-8", **(env or {})},
        preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
    )

    def take(wait: float) -> bool:
        nonlocal screen
        if not select.select([master], [], [], wait)[0]:
            return False
        screen += os.read(master, 65536)
        return True

    def wait_for(text: str, seen: int) -> None:
        while text.encode() not in screen[seen:]:
            assert time.monotonic() < deadline, f"{text!r} never came: {screen.decode()}"
            take(1)

    try:
        wait_for("ready> ", 0)
        for text, then in steps:
            while take(0.3):  # like a person: `read` first has to hide what is typed
                pass
            seen = len(screen)
            typed = text if isinstance(text, str) else text(screen.decode())
            os.write(master, typed.replace("\n", "\r").encode())
            wait_for(then, seen)
        return screen.decode()
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        os.close(master)  # first, since a shell doesn't end before its output was taken
        os.close(slave)
        proc.wait()
