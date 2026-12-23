"""M5-CP-A: a run killed before any of its file operations loses nothing (docs/M5.md §2, §3.5, §7).

A child process runs the real command with an audit hook that stops it, without any
clean-up, before the k-th operation in the backup folder or with one of `backup`'s own
files. At that moment everything backed up so far must still open, and nothing readable
may lie anywhere else. Then the next normal run must finish the job.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

import pytest
from agekeys import Keys, keys, opens, other_keys
from backups import (
    BESIDE, add_events, backup_once, check_complete, counts, give_key, readable_outside, temporary, untouched,
)
from conversations import FIRST_MS, MARKER, archive_once, conversation, grow
from helpers import run_python
from transcripts import set_mtime

from session_ledger import backup

KILLED = 9
CHILD = """
import os, sys
left = int(sys.argv.pop(1))
places = (os.environ["SESSION_LEDGER_BACKUP"], os.environ["SESSION_LEDGER_HOME"] + "/backup")
EVENTS = {"open", "os.mkdir", "os.rename", "os.link", "os.remove", "os.chmod", "subprocess.Popen"}
def hook(event, args):
    global left
    if event in EVENTS:
        paths = args[1] if event == "subprocess.Popen" else args[:2]
        if any(isinstance(a, (str, os.PathLike)) and os.fspath(a).startswith(places) for a in paths):
            if left == 0: os._exit(9)
            left -= 1
import runpy, session_ledger.backup
sys.argv = ["session-ledger", "backup", *sys.argv[1:]]
sys.addaudithook(hook)
runpy.run_module("session_ledger", run_name="__main__", alter_sys=True)
"""

_opened: dict[str, bytes] = {}  # opening the same file twice would only take time


def all_open(isolated, pairs: tuple[Keys, ...]) -> dict[str, bytes]:
    """Name -> content of every encrypted file in the folder, the list included. Each one must open."""
    found = {}
    for path in isolated.paths.backup_dir.glob("*.age"):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest not in _opened:
            data = next((d for pair in pairs if (d := opens(path, pair)) is not None), None)
            assert data is not None, f"{path.name} doesn't open"
            _opened[digest] = data
        found[path.name] = _opened[digest]
    return found


class Start:
    """The state before the killed run. Put back in place, because a copied folder would be another folder."""

    def __init__(self, isolated) -> None:
        self.paths, self.saved = isolated.paths, isolated.root.parent / f"{isolated.root.name}-start"
        self.had_backup = self.paths.backup_dir.exists()
        if self.had_backup:
            shutil.copytree(self.paths.backup_dir, self.saved)
        self.state = self.paths.backup_state.read_bytes() if self.paths.backup_state.exists() else None

    def restore(self) -> None:
        shutil.rmtree(self.paths.backup_tmp, ignore_errors=True)
        self.paths.backup_state.unlink(missing_ok=True)
        if self.state is not None:
            self.paths.backup_state.write_bytes(self.state)
        if not self.had_backup:
            shutil.rmtree(self.paths.backup_dir, ignore_errors=True)
            return
        for path in self.paths.backup_dir.iterdir():
            path.unlink()
        for path in self.saved.iterdir():
            shutil.copy2(path, self.paths.backup_dir / path.name)


def prepare(isolated, case: str) -> list[str]:
    """The world before the run that is killed; returns its arguments."""
    give_key(isolated)
    path = conversation(isolated.paths.projects_dir, text=MARKER, beside=BESIDE)
    add_events(isolated, 3)
    archive_once(isolated)
    if case == "first run":
        return []
    backup_once(isolated)
    if case == "a new key":
        give_key(isolated, other_keys())
        return ["--all"]
    if case == "grown":
        grow(path)
    elif case == "an older copy":
        path.write_bytes(b'{"rewritten": true}\n')
        set_mtime(path, FIRST_MS + 99_000)
    elif case == "made again with less":
        (path.with_suffix("") / "tool-results" / "out.txt").unlink()
        shutil.rmtree(isolated.paths.archive_dir)
        for suffix in ("", "-wal", "-shm"):
            Path(f"{isolated.paths.db}{suffix}").unlink(missing_ok=True)
        add_events(isolated, 1)
    elif case == "a lost state":
        isolated.paths.backup_state.unlink()
    archive_once(isolated)
    return []


@pytest.mark.parametrize(
    ("case", "kept"),
    [("first run", 0), ("grown", 0), ("an older copy", 0), ("made again with less", 2), ("a lost state", 2), ("a new key", 0)],
)
def test_killed_before_every_step(isolated, case: str, kept: int) -> None:
    args = prepare(isolated, case)
    pairs = (other_keys(), keys()) if case == "a new key" else (keys(),)
    start, before = Start(isolated), untouched(isolated)
    assert run_python(CHILD, "1000000", *args).returncode == 0
    names = set(all_open(isolated, pairs))  # what a run leaves that isn't killed
    assert sum("ledger-kept" in name for name in names) == (1 if kept else 0)
    start.restore()
    held = {data for name, data in all_open(isolated, pairs).items() if data.startswith((b"PK", b"SQLite"))}
    step = continued = 0
    while True:
        start.restore()
        proc = run_python(CHILD, str(step), *args)
        files = all_open(isolated, pairs)
        assert readable_outside(isolated) == [], f"readable after a stop before step {step}"
        assert untouched(isolated) == before
        if proc.returncode != KILLED:
            assert (proc.returncode, proc.stderr) == (0, "")
            break
        assert not kept or held <= set(files.values()), f"lost after a stop before step {step}"
        try:
            report = backup_once(isolated)
            continued += 1
        except backup.BackupError as exc:  # killed before it had accepted the new key
            assert (case, exc.code) == ("a new key", "new_key")
            report = backup_once(isolated, everything=True)
        assert counts(report)[3] == 0
        files = all_open(isolated, pairs)
        assert set(files) == names, f"other files than without a stop, after step {step}"
        assert not kept or held <= set(files.values())
        if step % 5 == 0:
            check_complete(isolated, pairs[0])
        report = backup_once(isolated)
        assert (report.new, report.changed, report.again, report.kept) == (0, 0, 0, 0), f"step {step}"
        step += 1
    assert step > 30 and continued > 20, "the child wasn't stopped where it should have been"


def test_killed_while_age_is_running(isolated) -> None:
    """The unfinished file is only in the data folder, encrypted, and the next run removes it."""
    give_key(isolated)
    path = conversation(isolated.paths.projects_dir, text=MARKER)
    add_events(isolated)
    with path.open("ab") as f:
        f.write(os.urandom(3_000_000).hex().encode() + b"\n")
    archive_once(isolated)
    code = (
        "import os, runpy, sys\nfrom session_ledger import agefile\n"
        "real, pieces = os.fdopen, []\n"
        "class Pipe:\n"
        "    def __init__(self, f): self.f = f\n"
        "    def __enter__(self): return self\n"
        "    def __exit__(self, *_): self.f.close()\n"
        "    def write(self, piece):\n"
        "        self.f.write(piece); self.f.flush(); pieces.append(len(piece))\n"
        "        if sum(pieces) > 2_000_000: os._exit(9)\n"
        "agefile.os = type('OS', (), {**vars(os), 'fdopen': staticmethod(lambda fd, mode: Pipe(real(fd, mode)))})\n"
        "sys.argv = ['session-ledger', 'backup']\n"
        "runpy.run_module('session_ledger', run_name='__main__', alter_sys=True)\n"
    )
    assert run_python(code).returncode == KILLED
    assert len(temporary(isolated)) == 1 and readable_outside(isolated) == []
    assert all(p.read_bytes() for p in isolated.paths.backup_dir.glob("*.age"))
    assert counts(backup_once(isolated))[3] == 0 and not temporary(isolated)
    check_complete(isolated)


def test_only_its_own_temporary_files_are_removed(isolated) -> None:
    prepare(isolated, "grown")
    tmp, folder = isolated.paths.backup_tmp, isolated.paths.backup_dir
    mine = tmp / ".session-ledger-tmp-0123456789abcdef"
    theirs = [tmp / "notes.txt", folder / "notes.txt", folder / ".session-ledger-tmp-0123456789abcdef",
              isolated.paths.data_dir / ".session-ledger-tmp-0123456789abcdef"]
    for path in (mine, *theirs):
        path.write_text("x")
    backup.run(isolated.paths, isolated.home)
    assert not mine.exists() and all(p.exists() for p in theirs)
