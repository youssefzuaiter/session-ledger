"""`session-ledger backup`: an encrypted copy of the archive and the ledger (docs/M5.md §2, §3, §4.1).

The archive and the ledger are only read. Two rules hold at every moment, also when a run
is killed: nothing readable is written outside them, and nothing that was backed up is
lost (BD7, BD14). The only files ever removed are this module's own temporary ones.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
import stat
import sys
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from importlib import resources
from itertools import count
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple

from session_ledger import agefile, archive, db, log
from session_ledger.config import (
    ARCHIVE_RESERVE_BYTES, BACKUP_DUE_MS, HOOK_UMASK, Paths, ensure_private_dir, resolve_paths,
)
from session_ledger.deadline import now_ms

FORMAT, STATE_FORMAT = "session-ledger-backup", "session-ledger-backup-state"
VERSION = 1
MARK_NAME = ".session-ledger-backup.json"
SUFFIX = ".age"
LIST_NAME, LEDGER_NAME = "index.age", "ledger.age"
HOW_TO_NAME = "HOW TO RESTORE.txt"

# The beginnings of the paths in the list, as `restore --to` writes them (§3.4).
ARCHIVE_PATH, LEDGER_PATH, EARLIER_PATH = "Claude archive/", "ledger.db", "Earlier versions/"
FIXED = {archive.INDEX_NAME: "archive-index.age", archive.STATE_NAME: "archive-state.age"}
_LEDGER_TABLES = ("events", "wraps", "evidence", "tasks", "closures")  # append-only, so fewer rows mean a loss
_LEDGER_TIMEOUT_MS = 5000
_MAX_MARK_BYTES = 1 << 16
CONTROL_RE = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff]")  # would break a line of the list, or can't be written

EXIT_OK, EXIT_FAILURE, EXIT_USAGE = archive.EXIT_OK, archive.EXIT_FAILURE, archive.EXIT_USAGE

REASONS = {
    "damaged": "the archive's file is damaged, so it isn't backed up; an earlier backup of it stays",
    "ledger_damaged": "the ledger is damaged, so it isn't backed up; an earlier backup of it stays",
    "ledger_unreadable": "the ledger can't be read now; the next run tries again",
    "io_error": "a file can't be read or written",
    "age_failed": "age couldn't encrypt it; the next run tries again",
    "age_timeout": "age took too long and was stopped; the next run tries again",
    "wrong_size": "the encrypted file didn't have the expected size and was discarded",
    "error": "unexpected error; the log has its type",
}


class BackupError(Exception):
    """The backup can't be used at all. The message is for the user; only `code` is logged."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class DamagedLedger(Exception):
    """The ledger isn't a whole database."""


class LeftTheArchive(Exception):
    """The file was there when the archive was listed, but not when it was opened."""


@dataclass(frozen=True)
class Entry:
    """One encrypted file. None where session-ledger doesn't know (a kept file after the state was lost)."""

    path: str  # in the list (§3.4)
    encrypted: int  # its size in the backup folder
    size: int | None = None
    mtime_ns: int | None = None
    sha256: str | None = None
    key: str | None = None  # the public key that locked it
    holds: Mapping[str, int] | None = None  # a zip's files and their sizes, or the ledger's tables and their rows


class Placing(NamedTuple):
    """Saved just before a file is put in place, so that a run killed right then is understood later."""

    name: str
    inode: int
    entry: Entry


@dataclass
class State:
    files: dict[str, Entry] = field(default_factory=dict)  # by name in the backup
    folder: int | None = None  # the inode of the backup folder this is about
    key: str | None = None  # the public key used so far
    placing: Placing | None = None
    listed: str | None = None  # SHA-256 of the key and the text of the last list
    last_run: dict[str, Any] | None = None
    last_check: dict[str, Any] | None = None  # the last test with the secret key, by `restore`
    last_ok_ms: int | None = None  # when a run last succeeded, with this key and in this folder
    last_job_ms: int | None = None  # when the daily job last ran, whatever came of it


class Placed(NamedTuple):
    """A file in the backup folder now."""

    size: int
    inode: int


@dataclass(frozen=True)
class Item:
    """One file to back up."""

    name: str  # in the backup
    path: str  # in the list
    source: Path
    size: int = -1
    mtime_ns: int = -1
    sid: str | None = None  # only for zips, whose earlier versions may have to be kept
    what: str = ""  # `zip` or `older-N`, with `sid`

    @property
    def is_older(self) -> bool:
        return self.what.startswith("older-")

    @property
    def is_ledger(self) -> bool:
        return self.name == LEDGER_NAME

    def kept(self, number: int) -> tuple[str, str]:
        """Name and path of an earlier version that stays (§3.2)."""
        stem, suffix = os.path.splitext(self.path.removeprefix(ARCHIVE_PATH))
        path = f"{EARLIER_PATH}{stem} kept-{number}{suffix}"
        if self.is_ledger:
            return f"ledger-kept-{number}{SUFFIX}", path
        return hidden_name(f"{self.sid}:{self.what}:kept-{number}"), path


@dataclass
class Report:
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)  # (path in the list, code)
    list_failed: str | None = None  # a code
    again: int = 0  # unchanged, but encrypted again
    kept: int = 0
    only_in_backup: int = 0
    earlier_key: int = 0
    others: int = 0  # in the archive folder, not backed up
    not_in_list: int = 0
    not_reached: int = 0
    stopped: str | None = None
    no_archive: Path | None = None
    planned: list[str] = field(default_factory=list)  # dry run only
    encrypted_bytes: int = 0  # in a dry run: to encrypt

    @property
    def ok(self) -> bool:
        return not (self.failed or self.list_failed or self.stopped)


# ------------------------------------------------------------------ names and the list (§3.2, §3.4)


def hidden_name(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:32] + SUFFIX


def _one_line(path: str) -> str:
    return CONTROL_RE.sub("_", path)


def _date(mtime_ns: int | None) -> str:
    try:
        return "-" if mtime_ns is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(mtime_ns // 1_000_000_000))
    except (OverflowError, ValueError, OSError):
        return "-"


def list_text(files: Mapping[str, Entry]) -> str:
    """One line per file: name in the backup, SHA-256, size, date, public key, path. `-` where it isn't known."""
    return "".join(
        "\t".join((name, e.sha256 or "-", "-" if e.size is None else str(e.size), _date(e.mtime_ns), e.key or "-", e.path))
        + "\n" for name, e in _sorted(files)
    )


def _sorted(files: Mapping[str, Entry]) -> list[tuple[str, Entry]]:
    return sorted(files.items(), key=lambda item: (item[1].path, item[0]))


# ------------------------------------------------------------------ the folder (§2)


def disk_of(path: Path) -> int:
    """The disk a path is on, or would be on."""
    for place in (path, *path.parents):
        try:
            return os.stat(place).st_dev
        except (FileNotFoundError, NotADirectoryError):
            continue
    raise AssertionError("unreachable: the root folder always exists")


def our_places(paths: Paths, home: Path) -> dict[str, list[Path]]:
    """Folders that neither a backup nor restored files may be in, by what they are."""
    return {
        "the archive": [paths.archive_dir],
        "session-ledger's own data folder": [paths.data_dir],
        "Claude Code's own folder": [paths.skills_dir.parent, home / ".claude", paths.projects_dir],
    }


def refuse_inside(folder: Path, places: Mapping[str, list[Path]]) -> None:
    """Raises BackupError if the folder is in one of the places, or in a git repository."""
    for what, found in places.items():
        if archive.is_inside(folder, found):
            raise BackupError("inside_ours", f"{folder} is inside {what}; choose another folder")
    for parent in (folder, *folder.parents):
        if os.path.lexists(parent / ".git"):
            raise BackupError("inside_git", f"{folder} is inside a git repository ({parent}); choose another folder")


def check_folder(paths: Paths, home: Path) -> Path:
    """The backup folder with links resolved. Raises BackupError unless it is safe to use; writes nothing."""
    folder = Path(os.path.realpath(paths.backup_dir))
    places = our_places(paths, home)
    refuse_inside(folder, places)
    for what, found in places.items():
        if any(archive.is_inside(Path(os.path.realpath(place)), [folder]) for place in found):
            raise BackupError("contains_ours", f"{folder} contains {what}; choose another folder")
    if archive.is_inside(folder, [home / "Library" / "CloudStorage"]):
        raise BackupError("inside_cloud", f"{folder} is inside the folder of a cloud app; choose an ordinary folder "
                                          "and let the app sync it")
    if disk_of(folder) != disk_of(paths.data_dir):
        raise BackupError("other_disk", f"{folder} is on another disk than session-ledger's data; choose another folder")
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
    if st.st_mode & 0o077:
        raise BackupError("not_private", f'other users can open {folder}; make it private with: chmod 700 "{folder}"')
    version = mark_version(folder)
    if version is None and set(os.listdir(folder)) - archive.IGNORED:
        raise BackupError("not_empty", f"{folder} isn't empty and isn't a backup; choose an empty or new folder")
    if version is not None and version > VERSION:
        raise BackupError("newer_backup", f"{folder} was made by a newer version of session-ledger; nothing was written")
    return folder


def mark_version(folder: Path) -> int | None:
    """The version in the folder's mark, or None if it isn't a backup."""
    try:
        with open(folder / MARK_NAME, "rb") as f:
            doc = json.loads(f.read(_MAX_MARK_BYTES))
        return archive.typed(doc["version"], int) if doc["format"] == FORMAT else None
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


def placed_files(folder: Path) -> dict[str, Placed]:
    """Every ordinary file in the backup folder."""
    if not folder.is_dir():
        return {}
    with os.scandir(folder) as entries:
        stats = {e.name: e.stat(follow_symlinks=False) for e in entries if e.is_file(follow_symlinks=False)}
    return {name: Placed(st.st_size, st.st_ino) for name, st in stats.items()}


def _write(paths: Paths, target: Path, data: bytes) -> None:
    """Replace a file as a whole. The unfinished one is never in the backup folder."""
    tmp = archive.temp_path(paths.backup_tmp)
    try:
        with os.fdopen(archive.create_private(tmp), "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
        archive.fsync_dir(target.parent)
    finally:
        archive.remove_own_temp(tmp)


# ------------------------------------------------------------------ what session-ledger remembers (§3.5)


def _decode_entry(doc: Any) -> Entry:
    number, text = (int, type(None)), (str, type(None))
    holds = archive.typed(doc["holds"], dict, type(None))
    return Entry(
        archive.typed(doc["path"], str), archive.typed(doc["encrypted"], int), archive.typed(doc["size"], *number),
        archive.typed(doc["mtime_ns"], *number), archive.typed(doc["sha256"], *text), archive.typed(doc["key"], *text),
        None if holds is None else {archive.typed(k, str): archive.typed(v, int) for k, v in holds.items()},
    )


def load_state(paths: Paths) -> State:
    """The state, or an empty one if it is missing or damaged. Raises BackupError if a newer version made it."""
    try:
        return read_state(paths) or State()
    except archive.DamagedState:
        log.warn("backup_state_damaged", "encrypting everything again and keeping what is there")
        return State()


def read_state(paths: Paths) -> State | None:
    """The state; None if there is none. Raises DamagedState, or BackupError if it can't be read or is from a newer version."""
    try:
        doc = json.loads(paths.backup_state.read_bytes())
        if not isinstance(doc, dict) or doc.get("format") != STATE_FORMAT:
            raise ValueError("not a state file")
        version = archive.typed(doc["version"], int)
        if version <= VERSION:
            placing = doc["placing"]
            last_run = doc["last_run"]  # the other three are newer than M5-CP-A
            last_check, last_ok, last_job = doc.get("last_check"), doc.get("last_ok_ms"), doc.get("last_job_ms")
            return State(
                {archive.typed(name, str): _decode_entry(e) for name, e in archive.typed(doc["files"], dict).items()},
                archive.typed(doc["folder"], int, type(None)), archive.typed(doc["key"], str, type(None)),
                None if placing is None else Placing(
                    archive.typed(placing["name"], str), archive.typed(placing["inode"], int), _decode_entry(placing["entry"])),
                archive.typed(doc["listed"], str, type(None)), last_run if isinstance(last_run, dict) else None,
                last_check if isinstance(last_check, dict) else None,
                last_ok if type(last_ok) is int else None, last_job if type(last_job) is int else None,
            )
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise BackupError("state_unreadable", f"{paths.backup_state} can't be read") from exc
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
        raise archive.DamagedState from exc
    raise BackupError("newer_state", f"{paths.backup_state} was made by a newer version of session-ledger; nothing was written")


def save_state(paths: Paths, state: State) -> None:
    doc = {
        "format": STATE_FORMAT, "version": VERSION, "folder": state.folder, "key": state.key, "listed": state.listed,
        "last_run": state.last_run, "last_check": state.last_check, "last_ok_ms": state.last_ok_ms,
        "last_job_ms": state.last_job_ms,
        "placing": None if state.placing is None else {
            "name": state.placing.name, "inode": state.placing.inode, "entry": vars(state.placing.entry)},
        "files": {name: vars(entry) for name, entry in sorted(state.files.items())},
    }
    _write(paths, paths.backup_state, json.dumps(doc, ensure_ascii=True).encode("ascii"))


def _settle(state: State, placed: Mapping[str, Placed]) -> None:
    """Finish what a killed run had begun: whether its last file got to its place shows in the file's inode."""
    if state.placing is not None:
        name, inode, entry = state.placing
        if placed.get(name) == Placed(entry.encrypted, inode):
            state.files[name] = entry
        state.placing = None


def loses(old: Mapping[str, int], new: Mapping[str, int], *, only_grows: bool = False) -> bool:
    """Whether `new` lacks something `old` held. `only_grows`: nothing in it may get smaller, as in the ledger."""
    return any(
        name not in new or (new[name] < size and (only_grows or archive.only_grows(name))) for name, size in old.items()
    )


# ------------------------------------------------------------------ what there is to back up (§3.2)


def _archive_files(folder: Path) -> Iterator[tuple[str, os.stat_result | None]]:
    """Every file below the archive folder, with None for a link or another thing that isn't an ordinary file."""

    def fail(exc: OSError) -> None:
        raise exc

    for place, folders, names in os.walk(folder, onerror=fail):
        links = [name for name in folders if os.path.islink(os.path.join(place, name))]
        for name in (*names, *links):
            if name in archive.IGNORED or archive.TEMP_RE.fullmatch(name):
                continue
            path = os.path.join(place, name)
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue  # replaced by a run of `archive` at this moment
            yield os.path.relpath(path, folder), st if stat.S_ISREG(st.st_mode) else None


def find_items(folder: Path, conversations: Mapping[str, archive.Entry]) -> tuple[list[Item], int]:
    """The archive's files in the order of §4.1, and how many other files there are."""
    by_name = {entry.name: sid for sid, entry in conversations.items()}
    found: dict[str, Item] = {}
    unclear: list[tuple[str, str, os.stat_result]] = []
    others = 0

    def add(relative: str, st: os.stat_result, sid: str, what: str) -> None:
        nonlocal others
        name = hidden_name(f"{sid}:{what}")
        if name in found:  # a second zip of the same conversation, such as one copied by the user
            others += 1
            return
        is_zip = what != "md"
        found[name] = Item(name, _one_line(f"{ARCHIVE_PATH}{relative}"), folder / relative, st.st_size, st.st_mtime_ns,
                           sid if is_zip else None, what if is_zip else "")

    for relative, st in _archive_files(folder):
        stem, suffix = os.path.splitext(relative)
        if st is not None and relative in FIXED:
            name = FIXED[relative]
            found[name] = Item(name, f"{ARCHIVE_PATH}{relative}", folder / relative, st.st_size, st.st_mtime_ns)
        elif st is None or suffix not in (".zip", ".md") or relative.count("/") != 1:
            others += 1
        else:
            what = suffix[1:]
            if what == "zip" and (older := archive.OLDER_RE.fullmatch(stem)):
                stem, what = older[1], f"older-{int(older[2])}"
            if stem in by_name:
                add(relative, st, by_name[stem], what)
            elif what == "md":
                others += 1
            else:
                unclear.append((relative, what, st))
    for relative, what, st in sorted(unclear, key=lambda item: item[0]):
        record = archive.read_record(folder / relative)  # says itself which conversation it belongs to
        if record is None:
            others += 1
        else:
            add(relative, st, record.sid, what)
    return sorted(found.values(), key=lambda item: (not item.is_older, item.size, item.path)), others


def read_ledger(path: Path) -> tuple[bytes, dict[str, int]]:
    """The whole ledger as one database file, and the rows of its tables, from one moment.

    The ledger stays as it is. With events still in `ledger.db-wal`, the connection must not be able to
    move them into the database. Without that file, only one that may write removes SQLite's own files again.
    """
    open_ledger = db.open_readonly if os.path.exists(f"{path}-wal") else db.open_query_only
    conn = open_ledger(path, busy_timeout_ms=_LEDGER_TIMEOUT_MS)
    try:
        with db.mapped():
            conn.execute("BEGIN")
            if conn.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                raise DamagedLedger
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            rows = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in _LEDGER_TABLES if t in tables}
            return conn.serialize(), rows
    except db.LedgerDBError as exc:
        code = getattr(exc.__cause__, "sqlite_errorcode", None)
        if isinstance(code, int) and code & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            raise DamagedLedger from exc
        raise
    finally:
        conn.close()


class _Opened(NamedTuple):
    source: BinaryIO
    size: int
    mtime_ns: int
    rows: Mapping[str, int] | None  # the ledger's


@contextmanager
def _open(item: Item) -> Iterator[_Opened]:
    if item.is_ledger:
        data, rows = read_ledger(item.source)
        yield _Opened(io.BytesIO(data), len(data), _ledger_mtime_ns(item.source), rows)
        return
    try:
        source = open(item.source, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK))
    except FileNotFoundError:
        raise LeftTheArchive from None
    with source:
        st = os.fstat(source.fileno())
        yield _Opened(source, st.st_size, st.st_mtime_ns, None)


def _ledger_mtime_ns(path: Path) -> int:
    """The newest events can still be in the write-ahead log."""
    times = [os.stat(path).st_mtime_ns]
    try:
        times.append(os.stat(f"{path}-wal").st_mtime_ns)
    except FileNotFoundError:
        pass
    return max(times)


# ------------------------------------------------------------------ the run (§4.1)


@dataclass
class _Run:
    paths: Paths
    folder: Path
    age: Path
    key: str
    state: State
    report: Report
    everything: bool
    dry_run: bool
    placed: dict[str, Placed] = field(default_factory=dict)
    # Per conversation, what the archive's older copies hold that are in the backup now (§3.5).
    older: dict[str, list[Mapping[str, int]]] = field(default_factory=dict)

    def process(self, items: list[Item]) -> None:
        for index, item in enumerate(items):
            try:
                self._back_up(item)
            except LeftTheArchive:
                continue
            except archive.CopyError as exc:
                self._fail(item, "damaged", exc)
            except DamagedLedger as exc:
                self._fail(item, "ledger_damaged", exc)
            except db.LedgerDBError as exc:
                self._fail(item, "ledger_unreadable", exc)
            except agefile.AgeError as exc:
                self._fail(item, exc.code, exc)
            except OSError as exc:
                if exc.errno in archive.FULL_DISK:
                    self.report.stopped, self.report.not_reached = "no_space", len(items) - index
                    log.warn("backup_stopped", "code=no_space")
                    return
                self._fail(item, "io_error", exc)
            except Exception as exc:
                self._fail(item, "error", exc)

    def _fail(self, item: Item, code: str, exc: BaseException) -> None:
        log.warn("backup_failed", f"file={item.name[:8]} code={code} type={type(exc).__name__} at {archive.where(exc)}")
        self.report.failed.append((item.path, code))

    def _back_up(self, item: Item) -> None:
        entry, there = self.state.files.get(item.name), self.placed.get(item.name)
        good = entry is not None and there is not None and (there.size, self.key) == (entry.encrypted, entry.key)
        if good and not self.everything and (item.size, item.mtime_ns) == (entry.size, entry.mtime_ns):
            self._unchanged(item, replace(entry, path=item.path))
            return
        with _open(item) as opened:
            same = entry is not None and _sha256(opened.source) == entry.sha256
            if good and same and not self.everything:
                self._unchanged(item, replace(entry, path=item.path, size=opened.size, mtime_ns=opened.mtime_ns))
                return
            if self.dry_run:
                kind = "again" if same else "new" if entry is None and there is None else "changed"
                self.report.planned.append(f"would encrypt: {archive.printable(item.path)} ({kind}, {size_text(opened.size)})")
                self.report.encrypted_bytes += opened.size
            else:
                self._encrypt(item, opened)
        if same:
            self.report.unchanged += 1
            self.report.again += 1
        elif entry is None and there is None:
            self.report.new += 1
        else:
            self.report.changed += 1

    def _unchanged(self, item: Item, entry: Entry) -> None:
        self.state.files[item.name] = entry
        self._remember_older(item, entry)
        self.report.unchanged += 1

    def _remember_older(self, item: Item, entry: Entry) -> None:
        if item.sid is not None and item.is_older and entry.holds is not None:
            self.older.setdefault(item.sid, []).append(entry.holds)

    def _encrypt(self, item: Item, opened: _Opened) -> None:
        started = time.monotonic()
        holds = opened.rows if item.sid is None else _checked_zip(opened.source)
        if archive.free_bytes(self.paths.backup_tmp) < opened.size + ARCHIVE_RESERVE_BYTES:
            raise OSError(archive.FULL_DISK[0], "less than the reserve would stay free")
        with self._encrypted(opened.source, opened.size) as (tmp, made, sha256):
            entry = Entry(item.path, made.size, opened.size, opened.mtime_ns, sha256, self.key, holds)
            self._put_in_place(item, entry, tmp, made)
        self._remember_older(item, entry)
        self.report.encrypted_bytes += made.size
        ms = round((time.monotonic() - started) * 1000)
        log.info("backup_encrypted", f"file={item.name[:8]} bytes={opened.size} ms={ms}")

    @contextmanager
    def _encrypted(self, source: BinaryIO, size: int) -> Iterator[tuple[Path, Placed, str]]:
        """An encrypted, checked and flushed temporary file, with the SHA-256 of what went into it."""
        tmp = archive.temp_path(self.paths.backup_tmp)
        try:
            os.close(archive.create_private(tmp))
            source.seek(0)
            sha256 = agefile.encrypt(self.age, self.key, source, size, tmp)
            with open(tmp, "rb") as f:
                os.fsync(f.fileno())
                st = os.fstat(f.fileno())
            yield tmp, Placed(st.st_size, st.st_ino), sha256
        finally:
            archive.remove_own_temp(tmp)

    def _put_in_place(self, item: Item, entry: Entry, tmp: Path, made: Placed) -> None:
        """Move the new file to its name. If needed, the file there gets a second name first, so that it stays.

        The state is saved before, with both, so it is right whether or not a killed run got further.
        """
        target, kept = self.folder / item.name, None
        if self._must_stay(item, entry):
            kept, path = self._free_kept_name(item)
            old, there = self.state.files.get(item.name), self.placed[item.name]
            known = old is not None and old.encrypted == there.size
            self.state.files[kept] = replace(old, path=path) if known else Entry(path, there.size)
        self.state.placing = Placing(item.name, made.inode, entry)
        try:
            save_state(self.paths, self.state)
            if kept is not None and not os.path.lexists(self.folder / kept):
                os.link(target, self.folder / kept)
            os.replace(tmp, target)
            archive.fsync_dir(self.folder)
        finally:
            self.state.placing = None
        self.state.files[item.name] = entry
        self.placed[item.name] = made
        self.report.kept += kept is not None

    def _must_stay(self, item: Item, entry: Entry) -> bool:
        """Whether something would be lost if the file there were replaced (§3.5)."""
        old, there = self.state.files.get(item.name), self.placed.get(item.name)
        if there is None or not (item.is_ledger or item.sid is not None):
            return False
        if old is None or old.holds is None or old.encrypted != there.size:
            return True
        if old.sha256 == entry.sha256 or not loses(old.holds, entry.holds or {}, only_grows=item.is_ledger):
            return False
        return all(loses(old.holds, holds) for holds in self.older.get(item.sid or "", ()))

    def _free_kept_name(self, item: Item) -> tuple[str, str]:
        for number in count(1):
            name, path = item.kept(number)
            there = self.placed.get(name)
            # The same file under both names: a killed run was about to replace the first one.
            if there == self.placed[item.name] or not os.path.lexists(self.folder / name):
                return name, path
        raise AssertionError("unreachable: the numbers never run out")

    def find_kept(self, items: list[Item]) -> None:
        """Earlier versions that the state doesn't know, because it was lost. Their names are found again."""
        for item in items:
            if item.is_ledger or item.sid is not None:
                for number in count(1):
                    name, path = item.kept(number)
                    if name not in self.placed:
                        break
                    self.state.files.setdefault(name, Entry(path, self.placed[name].size))

    def forget_missing(self, items: list[Item]) -> None:
        """A file stays in the list as long as its encrypted file is there (§3.4)."""
        wanted = {item.name for item in items}
        self.placed = placed_files(self.folder)
        self.state.files = {name: entry for name, entry in self.state.files.items() if name in self.placed}
        files = self.state.files
        self.report.only_in_backup = sum(
            name not in wanted and not entry.path.startswith(EARLIER_PATH) for name, entry in files.items())
        self.report.earlier_key = sum(entry.key not in (None, self.key) for entry in files.values())
        self.report.not_in_list = sum(
            name.endswith(SUFFIX) and name != LIST_NAME and name not in files for name in self.placed)

    def write_list(self) -> None:
        """`index.age`, if its text or the key changed, or it isn't there (§3.4)."""
        text = list_text(self.state.files).encode("utf-8")
        listed = hashlib.sha256(self.key.encode() + b"\n" + text).hexdigest()
        there = self.placed.get(LIST_NAME)
        if (not self.everything and listed == self.state.listed and there is not None
                and there.size == agefile.encrypted_size(len(text), self.key)):
            return
        try:
            with self._encrypted(io.BytesIO(text), len(text)) as (tmp, _made, _sha256_of_text):
                os.replace(tmp, self.folder / LIST_NAME)
                archive.fsync_dir(self.folder)
            self.state.listed = listed
        except (agefile.AgeError, OSError) as exc:
            code = exc.code if isinstance(exc, agefile.AgeError) else "io_error"
            log.warn("backup_failed", f"file={LIST_NAME} code={code} type={type(exc).__name__} at {archive.where(exc)}")
            self.report.list_failed = code


def _sha256(source: BinaryIO) -> str:
    source.seek(0)
    return hashlib.file_digest(source, "sha256").hexdigest()


def _checked_zip(source: BinaryIO) -> dict[str, int]:
    """The files inside a zip and their sizes. Raises CopyError if it isn't exactly what the archive wrote (§3.3)."""
    source.seek(0)
    record = archive.read_record(source)
    if record is None:
        raise archive.CopyError("damaged")
    archive.verify_copy(source, record)
    return {f.name: f.size for f in record.files}


def _archived_conversations(folder: Path) -> Mapping[str, archive.Entry] | None:
    """What the archive knows, completed from its zips as `archive` does. None: there is no archive."""
    if not folder.is_dir():
        return None
    try:
        state = archive.read_state(folder)
        zips = archive.scan(folder).zips
    except archive.DamagedState:
        state, zips = archive.State(), archive.scan(folder).zips
    except archive.ArchiveError as exc:
        raise BackupError(exc.code, str(exc)) from exc
    if state is None and not zips:
        return None
    state = state or archive.State()
    archive.adopt_unknown_zips(folder, state, zips)
    return state.conversations


def find_age() -> Path:
    age = agefile.find()
    if age is None:
        raise BackupError("no_age", "the program age isn't installed; install it with: brew install age")
    return age


def _key_and_age(paths: Paths) -> tuple[str, Path]:
    """The public key and the program, tried out together."""
    try:
        key = agefile.read_public_key(paths.backup_key)
    except agefile.AgeError as exc:
        raise BackupError(exc.code, str(exc)) from None
    age = find_age()
    try:
        agefile.try_out(age, key)
    except agefile.AgeError as exc:
        raise BackupError(f"try_out_{exc.code}", f"{age} doesn't work with the key in {paths.backup_key}; "
                                                 "check that file, and that age is up to date") from None
    return key, age


def folder_inode(folder: Path) -> int | None:
    return os.stat(folder).st_ino if folder.is_dir() else None


def is_due(paths: Paths, now: int) -> bool:
    """Whether the daily job has something to do (§4.1). Writes nothing, not even a log line."""
    try:
        state, inode = read_state(paths), folder_inode(paths.backup_dir)
    except (archive.DamagedState, BackupError, OSError):
        return True  # the run says what is wrong
    if state is None or state.last_ok_ms is None or state.folder != inode:
        return True
    return not 0 <= now - state.last_ok_ms < BACKUP_DUE_MS  # in the future: the clock was wrong


def run(paths: Paths, home: Path, *, dry_run: bool = False, everything: bool = False, job: bool = False) -> Report:
    """Update the backup once (§4.1). Raises BackupError or archive.AlreadyRunning."""
    started = time.monotonic()
    report = Report()
    key, age = _key_and_age(paths)
    source = Path(os.path.realpath(paths.archive_dir))
    try:
        conversations = _archived_conversations(source)
    except OSError as exc:
        raise BackupError("archive_unreadable", f"the archive {source} can't be read ({type(exc).__name__})") from exc
    folder = check_folder(paths, home)
    if conversations is None:
        report.no_archive = source
        return report
    if dry_run:
        _update(_Run(paths, folder, age, key, State(), report, everything, dry_run), source, conversations)
        return report
    ensure_private_dir(paths.backup_tmp)
    with archive.locked(paths.backup_tmp):
        state = _update(_Run(paths, folder, age, key, State(), report, everything, dry_run), source, conversations)
        ms = round((time.monotonic() - started) * 1000)
        numbers = {"new": report.new, "changed": report.changed, "unchanged": report.unchanged,
                   "failed": len(report.failed) + (report.list_failed is not None), "again": report.again, "kept": report.kept,
                   "not_reached": report.not_reached}
        now = now_ms()
        state.last_run = {"finished_ms": now, **numbers, "stopped": report.stopped}
        state.last_ok_ms = now if report.ok else state.last_ok_ms
        state.last_job_ms = now if job else state.last_job_ms
        save_state(paths, state)
        log.info("backup_done", " ".join(f"{k}={v}" for k, v in numbers.items()) + f" bytes={report.encrypted_bytes} ms={ms}")
    return report


def _write_how_to(paths: Paths, target: Path) -> None:
    """The text that explains how to open the backup without session-ledger (§3.1), if it is missing or different."""
    text = resources.files("session_ledger").joinpath("how-to-restore.txt").read_bytes()
    try:
        if target.read_bytes() == text:
            return
    except OSError:
        pass
    _write(paths, target, text)


def _update(this: _Run, source: Path, conversations: Mapping[str, archive.Entry]) -> State:
    inode = folder_inode(this.folder)
    state = load_state(this.paths)
    if inode is None or state.folder != inode:  # what it says is about another folder
        state = State(last_run=state.last_run, last_job_ms=state.last_job_ms)
    if state.key not in (None, this.key) and not this.everything:
        raise BackupError("new_key", f"{this.paths.backup_key} isn't the key used so far, so your old secret key wouldn't open "
                                     "new files; if you did change the key, keep the old one too and run: "
                                     "session-ledger backup --all")
    this.state = state
    if not this.dry_run:
        archive.create_folder(this.folder)
        archive.remove_old_temps(this.paths.backup_tmp)
        if mark_version(this.folder) is None:
            mark = json.dumps({"format": FORMAT, "version": VERSION}).encode("ascii")
            _write(this.paths, this.folder / MARK_NAME, mark)
        _write_how_to(this.paths, this.folder / HOW_TO_NAME)
        if state.key != this.key:
            state.last_check = state.last_ok_ms = None  # nothing is known about the new key yet
        state.folder, state.key = os.stat(this.folder).st_ino, this.key
    this.placed = placed_files(this.folder)
    _settle(state, this.placed)
    try:
        items, this.report.others = find_items(source, conversations)
    except OSError as exc:
        raise BackupError("archive_unreadable", f"the archive {source} can't be read ({type(exc).__name__})") from exc
    if this.paths.db.is_file():
        items = [*items, Item(LEDGER_NAME, LEDGER_PATH, this.paths.db)]
    this.find_kept(items)
    this.process(items)
    this.forget_missing(items)
    if not this.dry_run:
        this.write_list()
    return state


# ------------------------------------------------------------------ the command


def size_text(size: int) -> str:
    return f"{size / 1e6:.0f} MB" if size >= 1e7 else archive.size_text(size)


def _files(number: int, one: str, many: str) -> tuple[int, str]:
    return number, one if number == 1 else many


def print_report(report: Report, *, dry_run: bool = False) -> int:
    """Print the result and return the exit code (§4.1)."""
    if report.no_archive is not None:
        where = log.shorten_home(archive.printable(str(report.no_archive)))
        print(f"backup: there is no archive at {where} yet, so there is nothing to back up")
        return EXIT_OK
    for line in report.planned:
        print(line)
    total = report.new + report.changed + report.unchanged + len(report.failed)
    did = "to encrypt" if dry_run else "encrypted"
    more = [f"{size_text(report.encrypted_bytes)} {did}" if report.encrypted_bytes else f"nothing {did}"]
    more += [f"{number} {what}" for number, what in (
        (report.again, "to make again" if dry_run else "made again"),
        _files(report.kept, "earlier version kept", "earlier versions kept"),
        (report.only_in_backup, "only in the backup"),
        (report.earlier_key, "locked with an earlier key"),
        _files(report.others, "other file not backed up", "other files not backed up"),
        _files(report.not_in_list, "unknown file in the backup folder", "unknown files in the backup folder"),
        (report.not_reached, "not reached"),
    ) if number]
    print(f"backup{' (dry run, nothing written)' if dry_run else ''}: {total} file{'' if total == 1 else 's'}: "
          f"{report.new} new, {report.changed} changed, {report.unchanged} unchanged, {len(report.failed)} failed "
          f"({', '.join(more)})")
    for path, code in report.failed:
        sys.stderr.write(f"session-ledger backup: {archive.printable(path)}: {REASONS[code]}\n")
    if report.list_failed is not None:
        sys.stderr.write(f"session-ledger backup: the list of names ({LIST_NAME}): {REASONS[report.list_failed]}\n")
    if report.stopped:
        sys.stderr.write("session-ledger backup: stopped: less than 1 GB would stay free on the disk\n")
    return EXIT_OK if report.ok else EXIT_FAILURE


def print_list(paths: Paths) -> int:
    """`--list`: each name in the backup with its path, from the state."""
    files = load_state(paths).files
    if not files:
        print("backup: nothing has been backed up yet")
    for name, entry in _sorted(files):
        print(f"{name}  {archive.printable(entry.path)}")
    return EXIT_OK


def _stop(message: str) -> int:
    sys.stderr.write(f"session-ledger backup: {log.shorten_home(archive.printable(message))}\n")
    return EXIT_FAILURE


def main(opts: Any) -> int:
    """`session-ledger backup` (parsed by cli.build_parser)."""
    os.umask(HOOK_UMASK)
    paths = resolve_paths(backup_dir=opts.backup_dir)
    log.configure(paths.log, "backup")
    home = Path(os.environ.get("HOME") or Path.home())
    try:
        if opts.job and not is_due(paths, now_ms()):
            return EXIT_OK
        if opts.list:
            return print_list(paths)
        report = run(paths, home, dry_run=opts.dry_run, everything=opts.all, job=opts.job)
    except archive.AlreadyRunning:
        print("backup: another run is in progress")
        return EXIT_OK
    except BackupError as exc:
        log.error("backup_refused", f"code={exc.code}")
        return _stop(str(exc))
    except KeyboardInterrupt:
        return _stop("stopped; the next run continues")
    except Exception as exc:
        log.error("backup_crash", f"{type(exc).__name__} at {archive.where(exc)}")
        return _stop(f"unexpected error ({type(exc).__name__}); nothing backed up was lost")
    return print_report(report, dry_run=opts.dry_run)
