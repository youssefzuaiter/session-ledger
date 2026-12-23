"""`session-ledger restore`: test the backup, or bring everything back (docs/M5.md §4.2).

The secret key is asked for in the terminal and goes to `age` through a pipe. It is never
shown, stored, logged or repeated in a message. The backup is only read. Readable content
is written nowhere but into the folder the user names.
"""

from __future__ import annotations

import calendar
import contextlib
import os
import re
import stat
import sys
import termios
import time
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple, Protocol

from session_ledger import agefile, archive, backup, log
from session_ledger.backup import BackupError
from session_ledger.config import ARCHIVE_RESERVE_BYTES, HOOK_UMASK, Paths, expand_home, resolve_paths
from session_ledger.deadline import now_ms

TRIES = 3
PROMPT = "Secret key (it stays hidden): "
MAX_LINES = 20  # about single files

EXIT_OK, EXIT_FAILURE = archive.EXIT_OK, archive.EXIT_FAILURE

_NAME_RE = re.compile(r"[0-9a-z-]+\.age")
# Files whose real name is known without the list.
_KNOWN = {**{name: f"{backup.ARCHIVE_PATH}{real}" for real, name in backup.FIXED.items()}, backup.LEDGER_NAME: backup.LEDGER_PATH}

PROBLEMS = {
    "damaged": "it is damaged",
    "missing": "it isn't in the backup folder",
    "differs": "it opens, but isn't the version in the list; an interrupted backup can cause this",
    "other_key": "it is locked with another key",
    "closed": "it doesn't open with this key; it is damaged, or locked with another one",
    "unknown": "it isn't in the list and doesn't open with this key",
    "renamed": "its path in the list can't be used, so it gets its name in the backup",
    "unreadable": "it can't be read now",
    "not_written": "it can't be written",
}
_LIST_PROBLEMS = {
    "missing": "is missing",
    "closed": "doesn't open with this key; it is damaged, or this is an earlier key",
    "damaged": "is damaged",
}


class Line(NamedTuple):
    """One line of the list (§3.4). None where it says `-`."""

    path: str
    sha256: str | None
    size: int | None
    mtime: int | None
    key: str | None


@dataclass
class Report:
    opened: int = 0
    problems: list[tuple[str, str]] = field(default_factory=list)  # (what, path in the list)
    unlisted: int = 0  # opened, although they aren't in the list
    list_problem: str | None = None
    not_reached: int = 0
    stopped: bool = False  # too little space
    bytes: int = 0
    target: Path | None = None
    own: bool = True  # this Mac's backup folder, not another one

    @property
    def complete(self) -> bool:
        """Whether everything in the list was opened and matched."""
        return not (self.list_problem or self.stopped or any(what != "unknown" for what, _path in self.problems))


# ------------------------------------------------------------------ asking for the key


class Asks(Protocol):
    def __enter__(self) -> Asks: ...
    def __exit__(self, *exc: object) -> None: ...
    def ask(self) -> str: ...
    def say(self, text: str) -> None: ...


_CTRL_D, _CTRL_U, _BACKSPACE = 0x04, 0x15, b"\x7f\b"  # what a terminal does with them itself, if it reads whole lines


class Terminal:
    """The terminal the command was started in. What is typed stays hidden until the command ends, and whatever
    is left then is thrown away: a second paste would otherwise be shown, and be a command for the shell."""

    def __init__(self) -> None:
        try:
            self._fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
        except OSError:
            raise BackupError("no_terminal", "the secret key has to be typed in, so run this yourself in the Terminal app; "
                                             "nothing was written") from None
        self._before = termios.tcgetattr(self._fd)
        self._typed = b""  # what came after the last line

    def __enter__(self) -> Terminal:
        hidden = termios.tcgetattr(self._fd)
        hidden[3] &= ~(termios.ECHO | termios.ICANON)
        hidden[6][termios.VMIN], hidden[6][termios.VTIME] = 1, 0
        termios.tcsetattr(self._fd, termios.TCSAFLUSH, hidden)
        return self

    def __exit__(self, *exc: object) -> None:
        termios.tcsetattr(self._fd, termios.TCSAFLUSH, self._before)
        os.close(self._fd)

    def ask(self) -> str:
        termios.tcflush(self._fd, termios.TCIFLUSH)  # the rest of an earlier paste
        self._typed = b""
        os.write(self._fd, PROMPT.encode())
        while (line := self._line()).lstrip().startswith(b"#"):
            pass  # the first two lines that `age-keygen` prints
        self.say("")
        return line.decode("utf-8", "replace")

    def _line(self) -> bytes:
        """What was typed up to Enter. Read in pieces: a terminal that waits for whole lines holds 1,024 characters,
        and the line with a public key of the new kind, which `age-keygen` prints too, has more."""
        line = bytearray()
        while True:
            for at, byte in enumerate(self._typed):
                if byte in b"\r\n" or (byte == _CTRL_D and line):
                    self._typed = self._typed[at + 1:]
                    return bytes(line)
                if byte == _CTRL_D:
                    raise EOFError
                if byte in _BACKSPACE:
                    del line[-1:]
                elif byte == _CTRL_U:
                    line.clear()
                else:
                    line.append(byte)
            self._typed = os.read(self._fd, 4096)
            if not self._typed:
                raise EOFError

    def say(self, text: str) -> None:
        os.write(self._fd, f"{text}\n".encode("utf-8", "replace"))


# ------------------------------------------------------------------ the folders


def _check_source(paths: Paths, source: Path | None) -> Path:
    folder = Path(os.path.realpath(source or paths.backup_dir))
    if not folder.is_dir():
        raise BackupError("no_backup", f"there is no backup at {folder} yet" if source is None else f"{folder} isn't a folder")
    version = backup.mark_version(folder)
    if version is not None and version > backup.VERSION:
        raise BackupError("newer_backup", f"{folder} was made by a newer version of session-ledger; update it, or follow "
                                          f"{backup.HOW_TO_NAME} in that folder")
    if not _encrypted_files(folder):
        raise BackupError("no_files", f"there are no encrypted files in {folder}; choose the folder that holds "
                                      f"{backup.LIST_NAME}")
    return folder


def _check_target(paths: Paths, home: Path, to: Path, source: Path) -> Path:
    """The folder to write into, with links resolved. Raises BackupError unless it is safe to use; writes nothing."""
    folder = Path(os.path.realpath(to))
    library = home / "Library"
    backup.refuse_inside(folder, {
        "the backup folder": [source, paths.backup_dir],
        **backup.our_places(paths, home),
        "a folder that is copied to a cloud": [library / "CloudStorage", library / "Mobile Documents"],
    })
    try:
        st = os.stat(folder)
    except FileNotFoundError:
        return folder
    except NotADirectoryError:  # a part of the path is a file
        st = None
    if st is None or not stat.S_ISDIR(st.st_mode):
        raise BackupError("not_a_folder", f"{folder} isn't a folder")
    if st.st_uid != os.getuid():
        raise BackupError("other_owner", f"{folder} belongs to another user")
    try:
        names = set(os.listdir(folder))
    except PermissionError as exc:
        raise _cant_use(folder, exc) from None
    if names - archive.IGNORED:
        raise BackupError("not_empty", f"{folder} isn't empty; choose a new or an empty folder")
    return folder


def _cant_use(folder: Path, exc: OSError) -> BackupError:
    return BackupError("io_error", f"{folder} can't be used ({type(exc).__name__}); choose another folder")


def _create_target(folder: Path) -> None:
    try:
        archive.create_folder(folder)
        os.chmod(folder, 0o700)
    except OSError as exc:
        raise _cant_use(folder, exc) from None


def _encrypted_files(folder: Path) -> dict[str, backup.Placed]:
    """Without hidden ones: a Mac puts a `._` file beside each file on some disks."""
    return {name: placed for name, placed in backup.placed_files(folder).items()
            if name.endswith(backup.SUFFIX) and not name.startswith(".")}


# ------------------------------------------------------------------ the list (§3.4)


def _usable(path: str) -> bool:
    """Whether a path from the list stays inside the target. Anyone with the public key could write a list."""
    first, *rest = path.split("/")
    if backup.CONTROL_RE.search(path):
        return False
    if not rest:
        return path == backup.LEDGER_PATH
    return f"{first}/" in (backup.ARCHIVE_PATH, backup.EARLIER_PATH) and not set(rest) & {"", ".", ".."}


def _mtime(text: str) -> int | None:
    try:
        return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, OverflowError):
        return None


def read_list(data: bytes) -> dict[str, Line]:
    """The lines by name in the backup. Raises ValueError if this isn't a list."""
    found: dict[str, Line] = {}
    *lines, end = data.decode("utf-8").split("\n")
    if end:
        raise ValueError("the last line isn't whole")
    for text in lines:
        name, sha256, size, date, key, path = text.split("\t")
        if not _NAME_RE.fullmatch(name) or name in found or name == backup.LIST_NAME:
            raise ValueError("not a name in the backup")
        found[name] = Line(path, None if sha256 == "-" else sha256, None if size == "-" else int(size), _mtime(date),
                           None if key == "-" else key)
    return found


# ------------------------------------------------------------------ the run


@dataclass
class _Run:
    folder: Path
    target: Path | None
    age: Path
    secret: str
    placed: Mapping[str, backup.Placed]
    report: Report
    lines: dict[str, Line] = field(default_factory=dict)
    opened: set[str] = field(default_factory=set)  # names

    def _decrypt(self, name: str, sink: Callable[[bytes], object]) -> agefile.Opened:
        return agefile.decrypt(self.age, self.secret, self.folder / name, self.placed[name].size, sink)

    def key_fits(self) -> bool:
        """Read the list. If it doesn't open, the key is still right if it opens any other file: `age` can't tell
        a wrong key from a damaged file, and after a new key some files stay locked with the old one."""
        self.report.list_problem = None  # from another key
        if backup.LIST_NAME not in self.placed:
            self.report.list_problem = "missing"
        else:
            text = bytearray()
            try:
                self._decrypt(backup.LIST_NAME, text.extend)
                self.lines = read_list(bytes(text))
                return True
            except agefile.AgeError:
                self.report.list_problem = "closed"
            except ValueError:
                self.report.list_problem = "damaged"
                return True
        return any(self._opens(name) for name in sorted(self.others(), key=lambda name: self.placed[name].size))

    def _opens(self, name: str) -> bool:
        try:
            self._decrypt(name, lambda piece: None)
            return True
        except agefile.AgeError:
            return False

    def others(self) -> list[str]:
        """Encrypted files that aren't in the list."""
        return sorted(name for name in self.placed if name != backup.LIST_NAME and name not in self.lines)

    def process(self) -> None:
        listed = sorted(self.lines, key=lambda name: (self.lines[name].path, name))
        closed: list[str] = []
        names = [*listed, *self.others()]
        for index, name in enumerate(names):
            line = self.lines.get(name)
            if name not in self.placed:
                self._problem("missing", name)
                continue
            try:
                with open(self.folder / name, "rb"):
                    pass
            except OSError:
                self._problem("unreadable", name)
                continue
            try:
                self._restore(name, line)
            except agefile.AgeError as exc:
                if exc.code == "age_timeout":
                    self._problem("unreadable", name)
                else:
                    closed.append(name)
            except OSError as exc:
                if exc.errno in archive.FULL_DISK:
                    self.report.stopped, self.report.not_reached = True, len(names) - index
                    break
                self._problem("not_written", name)
        self._explain(closed)
        self.report.problems.sort(key=lambda problem: problem[1])

    def _problem(self, what: str, name: str) -> None:
        line = self.lines.get(name)
        self.report.problems.append((what, line.path if line and line.path else name))

    def _explain(self, closed: list[str]) -> None:
        """Why files didn't open. The list says which key locked each one (§4.2)."""
        ours = {self.lines[name].key for name in self.opened if name in self.lines} - {None}
        for name in closed:
            line = self.lines.get(name)
            if line is None:
                self._problem("closed" if self.report.list_problem else "unknown", name)
            elif line.key is None or not ours:
                self._problem("closed", name)
            else:
                self._problem("damaged" if line.key in ours else "other_key", name)

    def _restore(self, name: str, line: Line | None) -> None:
        usable = line is not None and _usable(line.path)
        if self.target is None:
            found, renamed = self._decrypt(name, lambda piece: None), False
        else:
            found, renamed = self._write(name, line, line.path if line is not None and usable else None)
        self.opened.add(name)
        self.report.opened += 1
        self.report.bytes += found.size
        if line is None:
            self.report.unlisted += self.report.list_problem is None
            return
        if _differs(line, found):
            self._problem("differs", name)
        if renamed or not usable:
            self._problem("renamed", name)

    def _write(self, name: str, line: Line | None, path: str | None) -> tuple[agefile.Opened, bool]:
        """Into a temporary file, which gets its name only when it is whole. Also says if it couldn't have `path`."""
        assert self.target is not None
        if archive.free_bytes(self.target) < self.placed[name].size + ARCHIVE_RESERVE_BYTES:
            raise OSError(archive.FULL_DISK[0], "less than the reserve would stay free")
        tmp = archive.temp_path(self.target)
        try:
            with os.fdopen(archive.create_private(tmp), "w+b") as f:
                found = self._decrypt(name, f.write)
                f.flush()
                os.fsync(f.fileno())
                f.seek(0)
                begins = f.read(16)
            if line is not None and line.mtime is not None and not _differs(line, found):
                os.utime(tmp, (line.mtime, line.mtime))
            final = None if path is None else self.target / path
            taken = final is not None and os.path.lexists(final)
            if final is None or taken:
                final = self.target / _name_without_list(name, begins)
            final.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.path.lexists(final):
                raise FileExistsError(final)
            os.rename(tmp, final)
            archive.fsync_dir(final.parent)
            return found, taken
        finally:
            archive.remove_own_temp(tmp)


def _differs(line: Line, found: agefile.Opened) -> bool:
    return (line.sha256 or found.sha256, found.size if line.size is None else line.size) != (found.sha256, found.size)


def _name_without_list(name: str, begins: bytes) -> str:
    if name in _KNOWN:
        return _KNOWN[name]
    suffix = ".zip" if begins.startswith(b"PK\x03\x04") else ".db" if begins.startswith(b"SQLite format 3\x00") else ".md"
    return name.removesuffix(backup.SUFFIX) + suffix


def _alone(paths: Paths, own: bool) -> AbstractContextManager[None]:
    """No run of `backup` replaces files meanwhile. Without its folder, none has ever run here."""
    return archive.locked(paths.backup_tmp) if own and paths.backup_tmp.is_dir() else contextlib.nullcontext()


def run(
    paths: Paths, home: Path, open_terminal: Callable[[], Asks], *, to: Path | None = None, source: Path | None = None
) -> Report:
    """Test the backup, or write it into `to` (§4.2). Raises BackupError."""
    age = backup.find_age()
    folder = _check_source(paths, source)
    target = None if to is None else _check_target(paths, home, to, folder)
    report = Report(target=target, own=source is None)
    writing = False
    try:
        with open_terminal() as terminal:
            for _ in range(TRIES):
                try:
                    secret = agefile.complete_secret_key(terminal.ask())
                except agefile.AgeError as exc:
                    terminal.say(str(exc))
                    continue
                with _alone(paths, report.own):
                    this = _Run(folder, target, age, secret, _encrypted_files(folder), report)
                    if this.key_fits():
                        number = sum(name in this.placed for name in this.lines) + len(this.others())
                        fits = ("The key is right." if report.list_problem != "closed" else
                                "This key doesn't open the list of names, but it opens other files.")
                        terminal.say(f"{fits} Opening {number} file{'' if number == 1 else 's'}...")
                        if target is not None:
                            writing = True
                            _create_target(target)
                        this.process()
                        if report.own:
                            try:
                                _note_result(paths, this)
                            except OSError as exc:
                                log.error("restore_not_noted", type(exc).__name__)
                        return report
                terminal.say("This key is complete, but it doesn't open this backup.")
    except archive.AlreadyRunning:
        raise BackupError("backup_runs", "a backup is running; try again in a minute") from None
    except (KeyboardInterrupt, EOFError):
        done = f"the files written so far stay in {target}" if writing else "nothing was written"
        raise BackupError("stopped", f"stopped; {done}") from None
    raise BackupError("three_tries", "stopped after three tries; nothing was written")


def _note_result(paths: Paths, this: _Run) -> None:
    """For `doctor`, if the state is about this folder and this is the key in use, not an earlier one."""
    state = backup.load_state(paths)
    if state.folder != os.stat(this.folder).st_ino:
        return
    if not this.lines and not any(name in state.files and state.files[name].key == state.key for name in this.opened):
        return
    state.last_check = {
        "finished_ms": now_ms(), "opened": this.report.opened, "list": this.report.list_problem is None,
        "stopped": this.report.stopped, "problems": dict(Counter(what for what, _path in this.report.problems)),
    }
    backup.save_state(paths, state)


# ------------------------------------------------------------------ the command


def print_report(report: Report) -> int:
    """Print the result and return the exit code (§4.2)."""
    number = Counter(what for what, _path in report.problems)
    files = f"restore: {report.opened} file{'' if report.opened == 1 else 's'}"
    where = "can be restored" if report.target is None else f"restored to {_shown(str(report.target))}"
    closed = number["closed"] + number["unknown"]
    more = [f"{count} {what}" for count, what in (
        (number["differs"], "not as in the list"),
        (report.unlisted, "not in the list"),
        (number["other_key"], "locked with another key"),
        (closed, f"that {'doesn' if closed == 1 else 'don'}'t open with this key"),
        (number["renamed"], "under another name"),
        (number["unreadable"], "that can't be read"),
        (number["not_written"], "that can't be written"),
        (report.not_reached, "not reached"),
    ) if count]
    print(", ".join((f"{files} {where}", f"{number['damaged']} damaged", f"{number['missing']} missing", *more)))
    if report.target is not None and report.opened:
        print("Everyone who can open that folder can read them. Don't keep it where an app uploads it, "
              "such as a folder that Google Drive syncs.")
    if report.list_problem:
        _tell(f"the list of names ({backup.LIST_NAME}) {_LIST_PROBLEMS[report.list_problem]}, so most files "
              "have only their names in the backup")
    for what, path in report.problems[:MAX_LINES]:
        _tell(f"{archive.printable(path)}: {PROBLEMS[what]}")
    if len(report.problems) > MAX_LINES:
        _tell(f"and {len(report.problems) - MAX_LINES} more")
    if report.stopped:
        _tell("stopped: less than 1 GB would stay free on the disk")
    if report.own and (number["damaged"] or number["missing"] or report.list_problem in ("missing", "damaged")):
        _tell("what the archive still has can be made again with: session-ledger backup --all")
    if not report.own and number["missing"]:
        _tell("if Google Drive made more than one ZIP file, unpack all of them into the same folder")
    return EXIT_OK if report.complete else EXIT_FAILURE


def _shown(text: str) -> str:
    return log.shorten_home(archive.printable(text))


def _tell(message: str) -> int:
    sys.stderr.write(f"session-ledger restore: {message}\n")
    return EXIT_FAILURE


def main(opts: Any) -> int:
    """`session-ledger restore` (parsed by cli.build_parser)."""
    os.umask(HOOK_UMASK)
    paths = resolve_paths()
    log.configure(paths.log if opts.source is None else None, "restore")  # with --from, nothing is noted here
    started = time.monotonic()
    to, source = (None if path is None else expand_home(path, os.environ) for path in (opts.to, opts.source))
    try:
        report = run(paths, Path(os.environ.get("HOME") or Path.home()), Terminal, to=to, source=source)
    except BackupError as exc:
        log.info("restore_refused", f"code={exc.code}")  # on the screen already: no warning in `doctor` for a day
        return _tell(_shown(str(exc)))
    except Exception as exc:
        log.error("restore_crash", f"{type(exc).__name__} at {archive.where(exc)}")
        return _tell(f"unexpected error ({type(exc).__name__}); the backup wasn't changed")
    problems = "".join(f" {what}={count}" for what, count in Counter(w for w, _path in report.problems).items())
    log.info("restore_done", f"mode={'check' if to is None else 'to'} opened={report.opened} list={report.list_problem or 'ok'}"
                             f" bytes={report.bytes}{problems} ms={round((time.monotonic() - started) * 1000)}")
    return print_report(report)
