"""M4-CP-A: a run killed before any of its file operations loses nothing (docs/M4.md §2, §7).

A child process runs the real command with an audit hook that stops it, without any
clean-up, before the k-th operation inside the archive folder. Then the next normal
run must find every earlier copy and finish the job.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from conversations import (
    FIRST_MS, SID, SID2, archive_once, conversation, copies, counts, current, grow, holds, leftovers, put_beside,
)
from helpers import run_python
from transcripts import set_mtime

from session_ledger import archive

KILLED = 9
CHILD = """
import os, sys
left = int(sys.argv[1]); folder = os.environ["SESSION_LEDGER_ARCHIVE"]
EVENTS = {"open", "os.mkdir", "os.rename", "os.link", "os.remove", "os.chmod"}
def hook(event, args):
    global left
    if event in EVENTS and any(isinstance(a, (str, os.PathLike)) and os.fspath(a).startswith(folder) for a in args[:2]):
        if left == 0: os._exit(9)
        left -= 1
import runpy, session_ledger.archive
sys.argv = ["session-ledger", "archive"]
sys.addaudithook(hook)
runpy.run_module("session_ledger", run_name="__main__", alter_sys=True)
"""


def _setup(projects: Path, folder: Path, case: str, isolated) -> list[dict[str, bytes]]:
    """Prepare the originals; returns everything that must never disappear from the archive."""
    path = conversation(projects, beside={"tool-results/a.txt": b"first"})
    if case == "first-run":
        return []
    archive_once(isolated)
    kept = [current(path)]
    if case == "grown":
        grow(path)
    elif case == "rewritten":
        path.write_bytes(b'{"rewritten": true}\n')
        put_beside(path, "tool-results/a.txt", b"changed")
        set_mtime(path, FIRST_MS + 99_000)
    conversation(projects, SID2, cwd="/Users/USER/second")
    return kept


@pytest.mark.parametrize("case", ["first-run", "grown", "rewritten"])
def test_killed_before_every_step(isolated, case: str) -> None:
    projects, folder = isolated.paths.projects_dir, isolated.paths.archive_dir
    kept = _setup(projects, folder, case, isolated)
    start = isolated.root / "start"
    if folder.exists():
        shutil.copytree(folder, start)
    step = 0
    texts: list[dict[str, str]] = []
    while True:
        shutil.rmtree(folder, ignore_errors=True)
        if start.exists():
            shutil.copytree(start, folder)
        proc = run_python(CHILD, str(step))
        if proc.returncode != KILLED:
            assert (proc.returncode, proc.stderr) == (0, "")
            break
        for wanted in kept:
            assert holds(folder, wanted), f"lost after a stop before step {step}"
        report = archive_once(isolated)
        assert counts(report)[3] == 0, f"step {step}"
        for path in projects.glob("*/*.jsonl"):
            assert holds(folder, current(path)), f"step {step}"
        for wanted in kept:
            assert holds(folder, wanted), f"step {step}"
        assert not leftovers(folder)
        names = [n for n in copies(folder) if " older-" not in n]
        assert len(names) == len(list(projects.glob("*/*.jsonl"))), f"duplicates after step {step}"
        assert counts(archive_once(isolated)) == (0, 0, len(names), 0)
        texts.append({p.relative_to(folder).as_posix(): p.read_text() for p in folder.rglob("*.md")})
        assert sorted(texts[-1]) == sorted(["Index.md", *(f"{n}.md" for n in names)]), f"step {step}"
        assert archive.rebuild(isolated.paths, isolated.home).readable_failed == []
        assert texts[-1] == {name: (folder / name).read_text() for name in texts[-1]}, f"out of date after step {step}"
        step += 1
    assert step > 20, "the child wasn't stopped where it should have been"


def test_only_its_own_temporary_files_are_removed(isolated) -> None:
    projects, folder = isolated.paths.projects_dir, isolated.paths.archive_dir
    conversation(projects)
    archive_once(isolated)
    sub = folder / "proj"
    mine = [sub / ".session-ledger-tmp-0123456789abcdef", folder / ".session-ledger-tmp-fedcba9876543210"]
    theirs = [
        sub / ".session-ledger-tmp-notes", sub / "session-ledger-tmp-0123456789abcdef", sub / "notes.txt",
        folder / ".session-ledger-tmp-0123456789abcdef.txt",
    ]
    for path in (*mine, *theirs):
        path.write_text("x")
    archive.run(isolated.paths, isolated.home, dry_run=False)
    assert [p.exists() for p in mine] == [False, False]
    assert all(p.exists() for p in theirs)


def test_a_failed_run_removes_its_temporary_file(isolated, monkeypatch) -> None:
    conversation(isolated.paths.projects_dir)

    def fail(*_args, **_kw):
        raise OSError(5, "made-up failure")

    monkeypatch.setattr(archive, "verify_copy", fail)
    report = archive_once(isolated)  # also checks that nothing temporary is left
    assert report.failed == [(SID[:8], "io_error")]
