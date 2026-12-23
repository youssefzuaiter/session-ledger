"""Backups of made-up archives for the `backup` tests (docs/M5.md §7).

Every run goes through `backup_once` or `backup_cli`, which fail the test if the run
changed the archive or the ledger: same files, same bytes, same modification times.
The backup is read with `age` itself, not with session-ledger's code.
"""

from __future__ import annotations

import contextlib
import hashlib
import sqlite3
import subprocess
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from agekeys import HEADER, Keys, keys, opens
from conversations import MARKER, SID, SID2, archive_once, conversation, fingerprint
from helpers import make_event
from hookrun import run_cli

from session_ledger import backup, db
from session_ledger.config import resolve_paths

LIST, MARK = "index.age", ".session-ledger-backup.json"
ARCHIVE, LEDGER, EARLIER = "Claude archive/", "ledger.db", "Earlier versions/"
BESIDE = {"tool-results/out.txt": b"output\n" * 50, "subagents/agent-1.jsonl": b'{"a": 1}\n', "custom-title.json": b'{"t": 1}'}


class Line(NamedTuple):
    """One line of the list (§3.4)."""

    name: str
    sha256: str
    size: str
    date: str
    key: str
    path: str


def name_of(sid: str, what: str) -> str:
    """§3.2, written again here so that a change of the rule is noticed."""
    return hashlib.sha256(f"{sid}:{what}".encode()).hexdigest()[:32] + ".age"


def give_key(isolated: Any, pair: Keys | None = None) -> None:
    isolated.paths.data_dir.mkdir(mode=0o700, exist_ok=True)
    isolated.paths.backup_key.write_text((pair or keys()).public + "\n")


def add_events(isolated: Any, count: int = 1, text: str = MARKER) -> None:
    with contextlib.closing(db.connect(isolated.paths.db, busy_timeout_ms=5000)) as conn:
        for _ in range(count):
            db.insert_event(conn, make_event(SID, cwd=f"/Users/USER/{text}"))


def small_world(isolated: Any) -> Path:
    """A key, a ledger with three events and an archive of two conversations. Returns the first original."""
    give_key(isolated)
    path = conversation(isolated.paths.projects_dir, text=MARKER, beside=BESIDE)
    conversation(isolated.paths.projects_dir, SID2, text=MARKER, cwd="/Users/USER/second")
    add_events(isolated, 3)
    archive_once(isolated)
    return path


def ledger_bytes(isolated: Any) -> dict[str, tuple[bytes, int] | None]:
    """The database and its write-ahead log, and whether SQLite's third file is there."""
    found: dict[str, tuple[bytes, int] | None] = {}
    for suffix in ("", "-wal", "-shm"):
        path = Path(f"{isolated.paths.db}{suffix}")
        there = path.exists()
        found[suffix] = (b"", 0) if there and suffix == "-shm" else (path.read_bytes(), path.stat().st_mtime_ns) if there else None
    return found


def all_files(isolated: Any) -> dict[str, Any]:
    """Every file of the test, without the folders' own dates."""
    return {name: facts for name, facts in fingerprint(isolated.root).items() if facts[2] != "-"}


def untouched(isolated: Any) -> tuple[Any, Any]:
    return fingerprint(isolated.paths.archive_dir), ledger_bytes(isolated)


def temporary(isolated: Any) -> list[str]:
    folder = isolated.paths.backup_tmp
    return [p.name for p in folder.iterdir() if p.name != ".lock"] if folder.exists() else []


def backup_once(isolated: Any, *, dry_run: bool = False, everything: bool = False) -> backup.Report:
    """One run in this process; fails if it changed the archive or the ledger, or left a temporary file."""
    before = untouched(isolated)
    report = backup.run(resolve_paths(), isolated.home, dry_run=dry_run, everything=everything)
    assert untouched(isolated) == before, "the archive or the ledger was changed"
    assert dry_run or not temporary(isolated)
    return report


def backup_cli(isolated: Any, args: Sequence[str] = (), *, env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    before = untouched(isolated)
    proc = run_cli(["backup", *args], env=env)
    assert untouched(isolated) == before, "the archive or the ledger was changed"
    return proc


def counts(report: backup.Report) -> tuple[int, int, int, int]:
    return report.new, report.changed, report.unchanged, len(report.failed)


def encrypted(isolated: Any) -> list[Path]:
    """Every encrypted file except the list."""
    return sorted(p for p in isolated.paths.backup_dir.glob("*.age") if p.name != LIST)


def opened(isolated: Any, *pairs: Keys) -> dict[str, bytes]:
    """Name in the backup -> content, for every file but the list. Each one must open with one of the keys."""
    found: dict[str, bytes] = {}
    for path in encrypted(isolated):
        assert path.read_bytes().startswith(HEADER), path.name
        data = next((d for pair in pairs or (keys(),) if (d := opens(path, pair)) is not None), None)
        assert data is not None, f"{path.name} doesn't open"
        found[path.name] = data
    return found


def the_list(isolated: Any, pair: Keys | None = None) -> dict[str, Line]:
    data = opens(isolated.paths.backup_dir / LIST, pair)
    assert data is not None, "the list doesn't open"
    lines = [Line(*line.split("\t")) for line in data.decode().split("\n")[:-1]]
    assert len({line.name for line in lines}) == len({line.path for line in lines}) == len(lines)
    return {line.name: line for line in lines}


def by_path(isolated: Any, *pairs: Keys) -> dict[str, bytes]:
    """Path in the list -> content."""
    files, lines = opened(isolated, *pairs), the_list(isolated, pairs[0] if pairs else None)
    assert files.keys() == lines.keys()
    return {lines[name].path: data for name, data in files.items()}


def archived(isolated: Any) -> dict[str, bytes]:
    """What the backup must hold of the archive, by path."""
    folder = isolated.paths.archive_dir
    return {f"{ARCHIVE}{p.relative_to(folder)}": p.read_bytes()
            for p in folder.rglob("*") if p.is_file() and p.name != ".lock"}


def ledger_rows(data: bytes) -> dict[str, int]:
    """Opens a backed-up ledger as a database and counts its rows."""
    assert data[18:20] == b"\2\2"  # says "write-ahead log", which SQLite can't open in memory, only as a file
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        conn.deserialize(data[:18] + b"\1\1" + data[20:])
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return {table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in tables}


def check_complete(isolated: Any, pair: Keys | None = None) -> None:
    """Everything in the archive, and the ledger, is in the backup under its path, and the list is right."""
    found = by_path(isolated, pair or keys())
    wanted = archived(isolated)
    assert {path: found.get(path) for path in wanted} == wanted
    lines = {line.path: line for line in the_list(isolated, pair).values()}
    for path, data in wanted.items():
        line = lines[path]
        assert (line.sha256, line.size) == (hashlib.sha256(data).hexdigest(), str(len(data)))
        assert line.key == (pair or keys()).public
    assert (LEDGER in found) == isolated.paths.db.exists()
    if LEDGER in found:
        assert ledger_rows(found[LEDGER])["events"] == rows_now(isolated)


def rows_now(isolated: Any) -> int:
    with contextlib.closing(db.open_query_only(isolated.paths.db, busy_timeout_ms=5000)) as conn:  # leaves no files
        return conn.execute("SELECT count(*) FROM events").fetchone()[0]


def zip_holds(data: bytes, wanted: Mapping[str, bytes]) -> bool:
    """Whether a backed-up zip still has every file of `wanted`, beginning with exactly its bytes."""
    import io

    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = set(z.namelist())
        return all(name in names and z.read(name).startswith(content) for name, content in wanted.items())


def readable_outside(isolated: Any) -> list[str]:
    """Files outside the archive, the ledger and the originals that hold readable content."""
    own = [isolated.paths.archive_dir, isolated.paths.projects_dir]
    ledger = {f"{isolated.paths.db}{suffix}" for suffix in ("", "-wal", "-shm")}
    bad = []
    for path in isolated.root.rglob("*"):
        if not path.is_file() or str(path) in ledger or any(path.is_relative_to(place) for place in own):
            continue
        data = path.read_bytes()
        if MARKER.encode() in data or b"PK\x03\x04" in data[:4] or data.startswith(b"SQLite format 3"):
            bad.append(str(path.relative_to(isolated.root)))
    return bad
