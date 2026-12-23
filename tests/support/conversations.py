"""Made-up conversations and archive checks for the `archive` tests (docs/M4.md §7).

Every run goes through `archive_once` or `archive_cli`, which fail the test if the
run changed any original: same files, same bytes, same modification times.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from hookrun import run_cli
from transcripts import iso, record, set_mtime, write_transcript

from session_ledger import archive
from session_ledger.config import resolve_paths

SID = "d6d2f2e1-1111-4222-8333-444444444444"
SID2 = "0a1b2c3d-1111-4222-8333-444444444444"
FIRST_MS = 1_797_266_280_000  # 2026-12-14 16:38:00 UTC
CWD = "/Users/USER/proj"
PROJECT = "-Users-USER-proj"
MARKER = "ARCHIVE-PRIVATE-MARKER"

Contents = dict[str, bytes]  # name inside a zip -> bytes


def message(sid: str, ms: int | None, text: str = "hello", *, kind: str = "user", **extra: Any) -> dict[str, Any]:
    return record(sid, ms, type=kind, message={"role": kind, "content": text}, **extra)


def conversation(
    projects: Path,
    sid: str = SID,
    *,
    first_ms: int = FIRST_MS,
    cwd: str | None = CWD,
    project: str = PROJECT,
    text: str = "hello",
    messages: int = 3,
    beside: Mapping[str, bytes] | None = None,
    mtime_ms: int | None = None,
) -> Path:
    """`<projects>/<project>/<sid>.jsonl`, and `beside` as files in the folder of the same name."""
    extra = {} if cwd is None else {"cwd": cwd}
    records = [{"type": "mode", "sessionId": sid, "mode": "normal"}]
    records += [
        message(sid, first_ms + i * 1000, f"{text} {i}", kind="user" if i % 2 == 0 else "assistant", **extra)
        for i in range(messages)
    ]
    path = write_transcript(projects, sid, records, project=project, mtime_ms=mtime_ms or first_ms + 60_000)
    for name, data in (beside or {}).items():
        put_beside(path, name, data)
    return path


def put_beside(path: Path, name: str, data: bytes) -> Path:
    target = path.with_suffix("") / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def grow(path: Path, text: str = "one more", ms: int = FIRST_MS + 3_600_000) -> None:
    with path.open("ab") as f:
        f.write(json.dumps(message(path.stem, ms, text)).encode() + b"\n")
    set_mtime(path, ms)


def fingerprint(root: Path) -> dict[str, tuple[int, int, str]]:
    out: dict[str, tuple[int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        st = path.lstat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() and not path.is_symlink() else "-"
        out[str(path.relative_to(root))] = (st.st_size if digest != "-" else 0, st.st_mtime_ns, digest)
    return out


def current(path: Path) -> Contents:
    """What an exact copy of `path` must hold now (without archive.json)."""
    folder = path.with_suffix("")
    found = {"conversation.jsonl": path.read_bytes()}
    if folder.is_dir():
        for p in sorted(folder.rglob("*")):
            if p.is_file() and not p.is_symlink():
                found[p.relative_to(folder).as_posix()] = p.read_bytes()
    return found


def copies(folder: Path) -> dict[str, Contents]:
    """Every readable zip of the archive by its name (`Home/2026-…`), without archive.json."""
    found: dict[str, Contents] = {}
    for path in sorted(folder.glob("*/*.zip")):
        try:
            with zipfile.ZipFile(path) as z:
                assert z.testzip() is None
                found[f"{path.parent.name}/{path.stem}"] = {n: z.read(n) for n in z.namelist() if n != "archive.json"}
        except zipfile.BadZipFile:
            continue
    return found


def the_copy(folder: Path) -> tuple[str, Contents]:
    (item,) = copies(folder).items()
    return item


def read_record(path: Path) -> dict[str, Any]:
    with zipfile.ZipFile(path) as z:
        return json.loads(z.read("archive.json"))


def holds(folder: Path, wanted: Contents) -> bool:
    """Some single copy still starts every file of `wanted` with exactly its bytes."""
    return any(
        all(name in got and got[name].startswith(data) for name, data in wanted.items())
        for got in copies(folder).values()
    )


def leftovers(folder: Path) -> list[str]:
    return [p.name for p in folder.rglob(".session-ledger-tmp-*")]


def archive_once(isolated: Any, *, dry_run: bool = False, job: bool = False) -> archive.Report:
    """One run in this process; fails if an original changed or a temporary file stayed behind."""
    paths = resolve_paths()
    before = fingerprint(paths.projects_dir)
    report = archive.run(paths, isolated.home, dry_run=dry_run, job=job)
    assert fingerprint(paths.projects_dir) == before, "an original was changed"
    assert not paths.archive_dir.exists() or not leftovers(paths.archive_dir)
    return report


def counts(report: archive.Report) -> tuple[int, int, int, int]:
    return report.new, report.updated, report.unchanged, len(report.failed)


def archive_cli(
    args: Sequence[str] = (), *, env: Mapping[str, str] | None = None, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    projects = Path(os.environ["SESSION_LEDGER_PROJECTS_DIR"])
    before = fingerprint(projects) if projects.is_dir() else {}
    proc = run_cli(["archive", *args], env=env, cwd=cwd)
    assert not projects.is_dir() or fingerprint(projects) == before, "an original was changed"
    return proc


__all__ = [name for name in globals() if not name.startswith("_")] + ["iso"]
