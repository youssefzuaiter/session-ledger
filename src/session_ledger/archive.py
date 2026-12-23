"""`session-ledger archive`: an exact copy and a readable file of every conversation (docs/M4.md §2, §3, §4.1).

Claude Code's files are only read. Everything written goes into the archive folder,
under a temporary name first. Two rules hold at every moment, also when a run is
killed: no original is changed, and no archived content is lost (AD8). The only
files ever removed are this module's own temporary ones.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import time
import traceback
import unicodedata
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote

from session_ledger import log, readable
from session_ledger.config import ARCHIVE_RESERVE_BYTES, HOOK_UMASK, Paths, resolve_paths
from session_ledger.deadline import now_ms
from session_ledger.hookio import SESSION_ID_RE
from session_ledger.ledgerfacts import Ledger, protected_places
from session_ledger.transcript import MAX_FIELD_CHARS, SUFFIX, list_transcripts, parse_timestamp

FORMAT = "session-ledger-archive"
VERSION = 1
STATE_NAME = ".session-ledger-archive.json"
LOCK_NAME = ".lock"
INDEX_NAME = "Index.md"
CONVERSATION = "conversation.jsonl"  # names inside a zip
RECORD = "archive.json"
BESIDE = "beside"  # holds files whose own name would clash with the two above

HOME_FOLDER = "Home"
UNKNOWN_FOLDER = "Unknown folder"
PIECE = 1 << 20
MAX_LINE_BYTES = 32 << 20  # a longer line isn't read, only counted in the readable file
MAX_JSON_BYTES = 64 << 20
MAX_MARKER_BYTES = 64 << 10
NAME_BYTES, PARENT_BYTES = 120, 60

IGNORED = frozenset({".DS_Store", ".localized", LOCK_NAME})  # a folder with only these counts as empty
_RELEASED = ".desktop-released.json"  # left beside the original by the desktop app
_RESERVED_FOLDERS = frozenset({"index.md"})
TEMP_RE = re.compile(r"\.session-ledger-tmp-[0-9a-f]{16}")
OLDER_RE = re.compile(r"(.*) older-(\d+)")
_MARKUP_RE = re.compile(r"([\\\[\]`*_<>])")
FULL_DISK = (errno.ENOSPC, errno.EDQUOT)
_BAD_ZIP = (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError, ValueError, KeyError)

EXIT_OK, EXIT_FAILURE, EXIT_USAGE = 0, 1, 2

REASONS = {
    "io_error": "a file can't be read or written",
    "changed": "the original got shorter while it was being copied; the next run tries again",
    "verify_failed": "the new copy didn't match the original and was discarded",
    "duplicate_id": "the same conversation id is in two project folders; the other one is archived",
    "unlistable": "a project folder can't be read",
    "error": "unexpected error; the log has its type",
}
READABLE_REASONS = {
    "readable": "its readable file couldn't be made; the exact copy isn't affected",
    "readable_io": "its readable file can't be written; the next run tries again",
    "copy_damaged": "its exact copy can't be read",
    "index_io": "Index.md can't be written; the next run tries again",
}


class ArchiveError(Exception):
    """The archive can't be used at all. The message is for the user; only `code` is logged."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class AlreadyRunning(Exception):
    """Another run holds the lock."""


class CopyError(Exception):
    """One conversation can't be copied now. `code` is a key of REASONS, or `vanished`."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class DamagedState(Exception):
    """The state file can't be understood. Nothing is lost: the zips complete a new one."""


class DamagedCopy(Exception):
    """An exact copy in the archive can't be read."""


@dataclass(frozen=True)
class Original:
    sid: str  # the file's name without `.jsonl`
    path: Path
    size: int
    mtime_ns: int
    beside: Mapping[str, tuple[int, int]]  # relative name -> (size, mtime_ns)

    @property
    def total(self) -> int:
        return self.size + sum(size for size, _ in self.beside.values())


@dataclass(frozen=True)
class CopiedFile:
    name: str  # inside the zip
    size: int
    mtime_ns: int
    sha256: str


@dataclass(frozen=True)
class Record:
    """A zip's `archive.json`: enough to rebuild the state from it."""

    sid: str
    original: str
    folder: str | None  # where the conversation started
    name: str  # `<subfolder>/<file name without suffix>`
    files: tuple[CopiedFile, ...]


@dataclass(frozen=True)
class Readable:
    """The result of the last readable file (§3.3)."""

    rules: int  # `readable.RULES` that made it; 0: not written yet, so the next run tries again
    ok: bool
    title: str | None
    ledger: str | None  # `Ledger.mark` when it was made; None: the ledger wasn't available


@dataclass(frozen=True)
class Entry:
    """One archived conversation in the state file."""

    name: str
    original: str
    folder: str | None
    size: int
    mtime_ns: int
    beside: Mapping[str, tuple[int, int]]
    zip_size: int
    readable: Readable | None = None


@dataclass
class Files:
    """What lies in the archive's subfolders now, by `<subfolder>/<name>`."""

    zips: dict[str, int] = field(default_factory=dict)  # -> size; older copies left out
    older: dict[str, list[int]] = field(default_factory=dict)  # -> the numbers of its older copies
    readables: set[str] = field(default_factory=set)


@dataclass
class State:
    conversations: dict[str, Entry] = field(default_factory=dict)
    last_run: dict[str, Any] | None = None
    last_job_ms: int | None = None  # when the hourly job last finished a run (§4.4)


@dataclass
class Report:
    new: int = 0
    updated: int = 0
    unchanged: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)  # (short session id or "-", code)
    empty: int = 0
    only_in_archive: int = 0
    not_reached: int = 0
    stopped: str | None = None
    renewed: int = 0  # readable files made again without a new exact copy
    rebuilt: int | None = None  # `--rebuild` only
    readable_failed: list[tuple[str, str]] = field(default_factory=list)  # (short session id or "-", code)
    planned: list[str] = field(default_factory=list)  # dry run only
    copied_bytes: int = 0


# ------------------------------------------------------------------ small helpers


def _loggable(sid: str) -> str | None:
    """A session id, or None for a file name that isn't one: names don't go into the log."""
    return sid if SESSION_ID_RE.fullmatch(sid) else None


def _short_id(sid: str) -> str:
    return sid[:8] if _loggable(sid) else "-"


def where(exc: BaseException) -> str:
    """The innermost line of this package that the error passed through, as `file.py:line`."""
    here = os.path.dirname(os.path.abspath(__file__))
    ours = [f for f in traceback.extract_tb(exc.__traceback__) if os.path.dirname(os.path.abspath(f.filename)) == here]
    return f"{os.path.basename(ours[-1].filename)}:{ours[-1].lineno}" if ours else "-"


def _key(name: str) -> str:
    """Two names with the same key are one name on the Mac's disk."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


def _cut(text: str, max_bytes: int) -> str:
    return text.encode("utf-8", "replace")[:max_bytes].decode("utf-8", "ignore").rstrip()


def printable(text: str) -> str:
    return "".join(ch if ch.isprintable() else "_" for ch in text)


def fsync_dir(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def temp_path(folder: Path) -> Path:
    return folder / f".session-ledger-tmp-{secrets.token_hex(8)}"


def create_private(path: Path) -> int:
    return os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)


def remove_own_temp(path: Path) -> None:
    assert TEMP_RE.fullmatch(path.name)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def write_private(path: Path, pieces: Iterable[bytes]) -> None:
    """Replace a file as a whole: a temporary file in the same folder, flushed to disk, then renamed."""
    tmp = temp_path(path.parent)
    try:
        with os.fdopen(create_private(tmp), "wb") as f:
            f.writelines(pieces)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        fsync_dir(path.parent)
    finally:
        remove_own_temp(tmp)


def free_bytes(folder: Path) -> int:
    st = os.statvfs(folder)
    return st.f_bavail * st.f_frsize


def _read_piece(fd: int, n: int) -> bytes:
    return os.read(fd, n)


# ------------------------------------------------------------------ the folder (§2)


def _existing_ids(paths: Iterable[Path]) -> set[tuple[int, int]]:
    ids = set()
    for path in paths:
        try:
            st = os.stat(path)
        except OSError:
            continue
        ids.add((st.st_dev, st.st_ino))
    return ids


def is_inside(folder: Path, places: Sequence[Path]) -> bool:
    """Whether `folder` is one of `places` or below it, by name (ignoring case) or by identity."""
    chain = (folder, *folder.parents)
    names = {_key(os.path.realpath(p)) for p in places}
    return any(_key(str(p)) in names for p in chain) or bool(_existing_ids(chain) & _existing_ids(places))


def check_folder(paths: Paths, home: Path) -> Path:
    """The archive folder with links resolved. Raises ArchiveError unless it is safe to use; writes nothing."""
    folder = Path(os.path.realpath(paths.archive_dir))
    claude = [paths.skills_dir.parent, home / ".claude", paths.projects_dir]
    cloud = [home / "Library" / "Mobile Documents", home / "Library" / "CloudStorage"]
    if is_inside(folder, claude):
        raise ArchiveError("inside_claude", f"{folder} is inside Claude Code's own folder; choose another folder")
    if is_inside(folder, cloud):
        raise ArchiveError("inside_cloud", f"{folder} is inside a folder that is copied to a cloud; choose another one")
    for parent in (folder, *folder.parents):
        if os.path.lexists(parent / ".git"):
            raise ArchiveError("inside_git", f"{folder} is inside a git repository ({parent}); choose another folder")
    try:
        st = os.stat(folder)
    except FileNotFoundError:
        return folder
    if not stat.S_ISDIR(st.st_mode):
        raise ArchiveError("not_a_folder", f"{folder} isn't a folder")
    if st.st_uid != os.getuid():
        raise ArchiveError("other_owner", f"{folder} belongs to another user")
    if st.st_mode & 0o077:
        raise ArchiveError("not_private", f'other users can open {folder}; make it private with: chmod 700 "{folder}"')
    names = {n for n in os.listdir(folder) if n not in IGNORED and not TEMP_RE.fullmatch(n)}
    if names and STATE_NAME not in names and not any(read_record(folder / f"{n}.zip") for n in scan(folder).zips):
        raise ArchiveError("not_empty", f"{folder} isn't empty and isn't an archive; choose an empty or new folder")
    return folder


def create_folder(folder: Path) -> None:
    if not folder.is_dir():
        folder.mkdir(parents=True, mode=0o700)
        os.chmod(folder, 0o700)


@contextmanager
def locked(folder: Path) -> Iterator[None]:
    """Hold the archive's lock. The system releases it even if the process is killed."""
    fd = os.open(folder / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning from None
        yield
    finally:
        os.close(fd)


def _subfolders(folder: Path) -> list[Path]:
    with os.scandir(folder) as entries:
        return sorted(Path(e.path) for e in entries if not e.name.startswith(".") and e.is_dir(follow_symlinks=False))


def remove_old_temps(folder: Path) -> None:
    """Temporary files of killed runs. Only called with the lock held, so no run still uses them."""
    for place in (folder, *_subfolders(folder)):
        with os.scandir(place) as entries:
            found = [Path(e.path) for e in entries if TEMP_RE.fullmatch(e.name) and e.is_file(follow_symlinks=False)]
        for path in found:
            remove_own_temp(path)


def scan(folder: Path) -> Files:
    """The exact copies, older copies and readable files in the archive."""
    found = Files()
    for sub in _subfolders(folder) if folder.is_dir() else ():
        with os.scandir(sub) as entries:
            for e in entries:
                stem, suffix = os.path.splitext(e.name)
                if suffix not in (".zip", ".md") or stem.startswith(".") or not e.is_file(follow_symlinks=False):
                    continue
                name, older = f"{sub.name}/{stem}", OLDER_RE.fullmatch(stem)
                if suffix == ".md":
                    found.readables.add(name)
                elif older:
                    found.older.setdefault(f"{sub.name}/{older[1]}", []).append(int(older[2]))
                else:
                    found.zips[name] = e.stat(follow_symlinks=False).st_size
    return found


# ------------------------------------------------------------------ archive.json and the state (§3.2, §3.3)


def typed(value: Any, *kinds: type) -> Any:
    if not isinstance(value, kinds) or isinstance(value, bool):
        raise ValueError("wrong type")
    return value


def _encode_record(record: Record) -> bytes:
    doc = {
        "format": FORMAT, "version": VERSION, "session_id": record.sid, "original": record.original,
        "folder": record.folder, "name": record.name,
        "files": [{"name": f.name, "size": f.size, "mtime_ns": f.mtime_ns, "sha256": f.sha256} for f in record.files],
    }
    return json.dumps(doc, ensure_ascii=True, indent=1).encode("ascii")


def read_record(path: Path | BinaryIO) -> Record | None:
    """The `archive.json` of a zip this archive made, or None for anything else."""
    try:
        with zipfile.ZipFile(path) as z:
            info = z.getinfo(RECORD)
            if info.file_size > MAX_JSON_BYTES:
                return None
            doc = json.loads(z.read(info))
            names = set(z.namelist())
        if not isinstance(doc, dict) or doc.get("format") != FORMAT or doc.get("version") != VERSION:
            return None
        files = tuple(
            CopiedFile(typed(f["name"], str), typed(f["size"], int), typed(f["mtime_ns"], int), typed(f["sha256"], str))
            for f in doc["files"]
        )
        listed = {f.name for f in files}
        if CONVERSATION not in listed or not listed <= names:
            return None
        return Record(
            typed(doc["session_id"], str), typed(doc["original"], str), typed(doc["folder"], str, type(None)),
            typed(doc["name"], str), files,
        )
    except (*_BAD_ZIP, OSError, TypeError, RecursionError):
        return None


def _inside_name(relative: str) -> str:
    """The name inside the zip of a file kept beside the conversation."""
    if _key(relative) in (CONVERSATION, RECORD) or _key(relative.split("/")[0]) == BESIDE:
        return f"{BESIDE}/{relative}"
    return relative


def entry_from(record: Record, name: str, zip_size: int) -> Entry:
    main = next(f for f in record.files if f.name == CONVERSATION)
    beside = {
        f.name.removeprefix(f"{BESIDE}/"): (f.size, f.mtime_ns) for f in record.files if f.name != CONVERSATION
    }
    return Entry(name, record.original, record.folder, main.size, main.mtime_ns, beside, zip_size)


def _decode_entry(doc: Any) -> Entry:
    beside = {
        typed(name, str): (typed(size, int), typed(mtime, int))
        for name, (size, mtime) in typed(doc["beside"], dict).items()
    }
    name = typed(doc["name"], str)
    if name.count("/") != 1 or any(part in ("", ".", "..") for part in name.split("/")):
        raise ValueError("bad name")
    return Entry(
        name, typed(doc["original"], str), typed(doc["folder"], str, type(None)), typed(doc["size"], int),
        typed(doc["mtime_ns"], int), beside, typed(doc["zip_size"], int), _decode_readable(doc.get("readable")),
    )


def _decode_readable(doc: Any) -> Readable | None:
    if doc is None:
        return None
    return Readable(
        typed(doc["rules"], int), doc["ok"] is True, typed(doc["title"], str, type(None)),
        typed(doc["ledger"], str, type(None)),
    )


def load_state(folder: Path) -> State:
    """The state file, or an empty state if it is missing or damaged: the zips then complete it."""
    try:
        return read_state(folder) or State()
    except DamagedState:
        log.warn("archive_state_damaged", "rebuilding it from the exact copies")
        return State()


def read_state(folder: Path) -> State | None:
    """The state file; None if there is none. Raises DamagedState, or ArchiveError if a newer version made it."""
    try:
        fd = os.open(folder / STATE_NAME, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        data = f.read(MAX_JSON_BYTES + 1)
    try:
        doc = json.loads(data)
        if not isinstance(doc, dict) or doc.get("format") != FORMAT:
            raise ValueError("not a state file")
        version = typed(doc["version"], int)
        if version <= VERSION:
            found = {typed(sid, str): _decode_entry(e) for sid, e in typed(doc["conversations"], dict).items()}
            last_run, last_job = doc.get("last_run"), doc.get("last_job_ms")
            return State(found, last_run if isinstance(last_run, dict) else None, last_job if type(last_job) is int else None)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
        raise DamagedState from exc
    raise ArchiveError("newer_archive", f"{folder} was made by a newer version of session-ledger; nothing was written")


def save_state(folder: Path, state: State) -> None:
    doc = {
        "format": FORMAT,
        "version": VERSION,
        "last_run": state.last_run,
        "last_job_ms": state.last_job_ms,
        "conversations": {
            sid: {"name": e.name, "original": e.original, "folder": e.folder, "size": e.size, "mtime_ns": e.mtime_ns,
                  "beside": {name: list(facts) for name, facts in sorted(e.beside.items())}, "zip_size": e.zip_size,
                  "readable": None if e.readable is None else vars(e.readable)}
            for sid, e in sorted(state.conversations.items())
        },
    }
    write_private(folder / STATE_NAME, [json.dumps(doc, ensure_ascii=True, indent=1).encode("ascii")])


def adopt_unknown_zips(folder: Path, state: State, zips: Mapping[str, int]) -> None:
    """Complete the state from the zips themselves (§3.3).

    Covers a lost or damaged state, a run killed between putting a copy in place and
    saving the state, and a subfolder the user renamed.
    """
    known = {e.name: e.zip_size for e in state.conversations.values()}
    found: list[tuple[bool, str, Record]] = []
    for name, size in zips.items():
        if known.get(name) != size:
            record = read_record(folder / f"{name}.zip")
            if record is not None:
                found.append((record.name != name, name, record))
    for _, name, record in sorted(found, key=lambda item: item[:2]):
        entry = state.conversations.get(record.sid)
        if entry is None or entry.name == name or entry.name not in zips:
            state.conversations[record.sid] = entry_from(record, name, zips[name])


# ------------------------------------------------------------------ the originals (§4.1)


def _scan_beside(folder: Path, prefix: str = "") -> dict[str, tuple[int, int]]:
    """Every regular file in `folder` and below, links skipped. Empty if there is no such folder."""
    found: dict[str, tuple[int, int]] = {}
    try:
        if not prefix and not stat.S_ISDIR(os.lstat(folder).st_mode):
            return found
        with os.scandir(folder) as entries:
            for e in entries:
                if e.is_dir(follow_symlinks=False):
                    found |= _scan_beside(Path(e.path), f"{prefix}{e.name}/")
                elif e.is_file(follow_symlinks=False):
                    st = e.stat(follow_symlinks=False)
                    found[prefix + e.name] = (st.st_size, st.st_mtime_ns)
    except FileNotFoundError:
        pass  # deleted meanwhile
    return found


def find_originals(projects_dir: Path, state: State, report: Report) -> list[Original]:
    """Every conversation to look at, the longest untouched first. Adds skips and failures to `report`."""
    try:
        listing = list_transcripts(projects_dir)
    except OSError as exc:
        raise ArchiveError("no_projects", f"Claude Code's projects folder can't be read: {projects_dir}") from exc
    for _ in listing.unlistable_dirs:
        log.warn("conversation_failed", "code=unlistable")
        report.failed.append(("-", "unlistable"))
    by_sid: dict[str, list[Original]] = {}
    for path in listing.paths:
        sid = path.name[: -len(SUFFIX)]
        try:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode) or path.parent.is_symlink():
                continue
            if st.st_size == 0:
                report.empty += 1
                continue
            original = Original(sid, path, st.st_size, st.st_mtime_ns, _scan_beside(path.with_suffix("")))
        except FileNotFoundError:
            continue  # deleted after the listing
        except OSError as exc:
            _fail(report, sid, "io_error", exc)
            continue
        by_sid.setdefault(sid, []).append(original)
    chosen: list[Original] = []
    for sid, found in by_sid.items():
        entry = state.conversations.get(sid)
        archived = entry.original if entry else None
        found.sort(key=lambda o: (str(o.path) == archived, o.mtime_ns, o.size), reverse=True)
        chosen.append(found[0])
        for _ in found[1:]:
            _fail(report, sid, "duplicate_id")
    return sorted(chosen, key=lambda o: (o.mtime_ns, o.sid))


def _lines(read: Callable[[int], bytes], size: int, longest: int) -> Iterator[bytes | None]:
    """The lines of the first `size` bytes. None stands for a line over `longest` bytes, so memory stays small."""
    buffer, skipping, left = bytearray(), False, size
    while left > 0:
        piece = read(min(PIECE, left))
        if not piece:
            break
        left -= len(piece)
        *whole, rest = piece.split(b"\n")
        for part in whole:
            if not skipping:
                yield bytes(buffer) + part
            buffer.clear()
            skipping = False
        if not skipping:
            buffer += rest
            if len(buffer) > longest:
                buffer.clear()
                skipping = True
                yield None
    if buffer:
        yield bytes(buffer)


def _open_original(path: Path) -> tuple[int, os.stat_result]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise CopyError("vanished") from None
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise CopyError("vanished")
    return fd, st


def first_facts(original: Original) -> tuple[int, str | None]:
    """(time of the first message in ms, starting folder), read from the original's beginning (§3.1)."""
    fd, st = _open_original(original.path)
    first_message = first_time = folder = None
    try:
        for line in _lines(lambda n: os.read(fd, n), st.st_size, MAX_LINE_BYTES):
            if line is None:
                continue
            try:
                doc = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(doc, dict):
                continue
            ms = parse_timestamp(doc.get("timestamp"))
            if first_time is None:
                first_time = ms
            if first_message is None and doc.get("type") in ("user", "assistant"):
                first_message = ms
            cwd = doc.get("cwd")
            if folder is None and isinstance(cwd, str) and cwd.startswith("/") and len(cwd) <= MAX_FIELD_CHARS:
                path = os.path.normpath(cwd)
                folder = path if "\x00" not in path and path.strip("/") else None
            if first_message is not None and folder is not None:
                break
    finally:
        os.close(fd)
    return next(ms for ms in (first_message, first_time, st.st_mtime_ns // 1_000_000) if ms is not None), folder


# ------------------------------------------------------------------ names (§3.1)


def _folder_names(folder: str | None, home: Path) -> Iterator[str]:
    """Names for a starting folder, best first: its last part, then with its parent's name, then numbered."""
    parent = ""
    if folder is None:
        base = UNKNOWN_FOLDER
    elif folder == os.path.normpath(home) or folder == os.path.realpath(home):
        base = HOME_FOLDER
    else:
        base = _cut(printable(os.path.basename(folder)).strip().lstrip(".").strip(), NAME_BYTES) or UNKNOWN_FOLDER
        parent = _cut(printable(os.path.basename(os.path.dirname(folder))).strip(), PARENT_BYTES)
    yield base
    if parent:
        base = f"{base} ({parent})"
        yield base
    number = 2
    while True:
        yield f"{base} {number}"
        number += 1


def _choose_subfolder(archive: Path, state: State, folder: str | None, home: Path) -> str:
    owners: dict[str, str | None] = {}
    for entry in state.conversations.values():
        sub = entry.name.split("/")[0]
        if entry.folder == folder:
            return sub
        owners[_key(sub)] = entry.folder
    for name in _folder_names(folder, home):
        path = archive / name
        usable = not os.path.lexists(path) or (path.is_dir() and not path.is_symlink())
        if _key(name) not in owners and _key(name) not in _RESERVED_FOLDERS and usable:
            return name
    raise AssertionError("unreachable: the names never run out")


def choose_name(archive: Path, state: State, sid: str, first_ms: int, folder: str | None, home: Path) -> str:
    """`<subfolder>/<date> <time> <short id>`, unused by any other conversation. Chosen once (§3.1)."""
    sub = _choose_subfolder(archive, state, folder, home)
    try:
        when = time.strftime("%Y-%m-%d %H%M", time.localtime(first_ms / 1000))
    except (OverflowError, ValueError, OSError):
        when = "0000-00-00 0000"
    taken = {_key(e.name) for e in state.conversations.values()}
    whole = _cut(printable(sid), NAME_BYTES)

    def candidates() -> Iterator[str]:
        yield _cut(printable(sid[:8]), NAME_BYTES)
        yield whole
        number = 2
        while True:
            yield f"{whole} {number}"
            number += 1

    for part in candidates():
        name = f"{sub}/{when} {part}"
        if _key(name) not in taken and not any(os.path.lexists(archive / f"{name}{s}") for s in (".zip", ".md")):
            return name
    raise AssertionError("unreachable: the names never run out")


# ------------------------------------------------------------------ one exact copy (§3.2)


def _zip_info(name: str, size: int, mtime_ns: int) -> zipfile.ZipInfo:
    when = time.localtime(mtime_ns // 1_000_000_000)[:6]
    info = zipfile.ZipInfo(name, when if 1980 <= when[0] <= 2107 else (1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED  # ZipInfo's own default is "stored"
    info.external_attr = (stat.S_IFREG | 0o600) << 16
    info.file_size = size  # lets zipfile choose the large-file format when needed
    return info


def _add(z: zipfile.ZipFile, name: str, path: Path, old: CopiedFile | None) -> tuple[CopiedFile, bool]:
    """Copy one file, up to its size now. Also whether it still begins with all of `old`."""
    fd, st = _open_original(path)
    try:
        digest, position = hashlib.sha256(), 0
        begins_with_old = old is not None and old.size == 0
        with z.open(_zip_info(name, st.st_size, st.st_mtime_ns), "w") as target:
            while position < st.st_size:
                end = old.size if old is not None and position < old.size < st.st_size else st.st_size
                piece = _read_piece(fd, min(PIECE, end - position))
                if not piece:
                    raise CopyError("changed")
                target.write(piece)
                digest.update(piece)
                position += len(piece)
                if old is not None and position == old.size:
                    begins_with_old = digest.hexdigest() == old.sha256
    finally:
        os.close(fd)
    return CopiedFile(name, st.st_size, st.st_mtime_ns, digest.hexdigest()), begins_with_old


def only_grows(name: str) -> bool:
    """Files whose earlier content must still be there; the others are small settings that may be rewritten."""
    return name.endswith((SUFFIX, ".record")) or name.startswith("tool-results/")


def write_copy(
    original: Original, tmp: Path, name: str, folder: str | None, old: Record | None
) -> tuple[Record, bool]:
    """Write the zip to `tmp` and flush it to disk. Also whether it still holds all of `old` (AD8)."""
    before = {f.name: f for f in old.files} if old else {}
    files: list[CopiedFile] = []
    complete: set[str] = set()
    sources = [(CONVERSATION, original.path)]
    sources += [(_inside_name(rel), original.path.with_suffix("") / rel) for rel in sorted(original.beside)]
    with os.fdopen(create_private(tmp), "w+b") as out:
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for inside, path in sources:
                try:
                    copied, begins_with_old = _add(z, inside, path, before.get(inside))
                except CopyError as exc:
                    if exc.code == "vanished" and inside != CONVERSATION:
                        continue  # deleted after the listing; `old` then decides whether anything is lost
                    raise
                files.append(copied)
                if begins_with_old or not only_grows(inside):
                    complete.add(inside)
            record = Record(original.sid, str(original.path), folder, name, tuple(files))
            data = _encode_record(record)
            z.writestr(_zip_info(RECORD, len(data), time.time_ns()), data)
        out.flush()
        os.fsync(out.fileno())
    return record, before.keys() <= complete


def verify_copy(tmp: Path | BinaryIO, record: Record) -> None:
    """Open the finished zip again and compare every file with the SHA-256 of what was read (§3.2)."""
    try:
        with zipfile.ZipFile(tmp) as z:
            if sorted(z.namelist()) != sorted([*(f.name for f in record.files), RECORD]):
                raise CopyError("verify_failed")
            if z.read(RECORD) != _encode_record(record):
                raise CopyError("verify_failed")
            for f in record.files:
                digest = hashlib.sha256()
                with z.open(f.name) as source:
                    while piece := source.read(PIECE):
                        digest.update(piece)
                if digest.hexdigest() != f.sha256:
                    raise CopyError("verify_failed")
    except _BAD_ZIP as exc:
        raise CopyError("verify_failed") from exc


def put_in_place(tmp: Path, target: Path, *, keep_old: bool) -> None:
    """Move the verified copy to its name. With `keep_old`, the copy there stays as `… older-N.zip`.

    The old file gets its second name before the new one takes its place, so a good
    copy exists at every moment. A link never replaces an existing file.
    """
    number = 1
    while keep_old:
        try:
            os.link(target, target.with_name(f"{target.stem} older-{number}.zip"))
        except FileExistsError:
            number += 1
        else:
            break
    os.replace(tmp, target)
    fsync_dir(target.parent)


def copy_conversation(archive: Path, original: Original, name: str, folder: str | None) -> Entry:
    """Make, verify and place one exact copy. Nothing in the archive changes unless all of it worked."""
    target = archive / f"{name}.zip"
    target.parent.mkdir(mode=0o700, exist_ok=True)
    exists = os.path.lexists(target)
    old = read_record(target) if exists else None
    tmp = temp_path(target.parent)
    try:
        record, holds_old = write_copy(original, tmp, name, folder, old)
        verify_copy(tmp, record)
        size = os.stat(tmp).st_size
        # An old copy that can't be read is kept too: nobody can tell what it held.
        put_in_place(tmp, target, keep_old=exists and (old is None or not holds_old))
    finally:
        remove_own_temp(tmp)
    return entry_from(record, name, size)


# ------------------------------------------------------------------ the readable file (§3.4) and the index (§3.5)


def _copied_lines(path: Path) -> Iterator[bytes | None]:
    """The conversation's lines from its exact copy. Reading to the end also checks the zip's checksum."""
    try:
        with zipfile.ZipFile(path) as z:
            info = z.getinfo(CONVERSATION)
            with z.open(info) as source:
                yield from _lines(source.read, info.file_size, MAX_LINE_BYTES)
    except _BAD_ZIP as exc:
        raise DamagedCopy from exc


def _needs_readable(sid: str, entry: Entry, ledger: Ledger, files: Files) -> bool:
    if entry.name not in files.zips:
        return False
    last = entry.readable
    if last is None or last.rules != readable.RULES:
        return True
    return last.ok and (entry.name not in files.readables or ledger.has_news(sid, last.ledger))


def make_readable(archive: Path, sid: str, entry: Entry, ledger: Ledger, report: Report) -> Entry:
    """Write the readable file from the exact copy. A failure is reported and leaves the previous file in place."""
    old_title = entry.readable.title if entry.readable else None
    path = archive / f"{entry.name}.zip"
    try:
        conversation = readable.read(_copied_lines(path), folder=entry.folder)
        header = readable.Header(log.shorten_home(entry.folder or "not known"), sid, path.name, ledger.lines(sid))
        pieces = (piece.encode("utf-8", "replace") for piece in readable.render(conversation, header))
        write_private(path.with_name(f"{path.stem}.md"), pieces)
    except OSError as exc:
        if exc.errno in FULL_DISK:
            log.warn("archive_stopped", "code=no_space")
            report.stopped = "no_space"
        else:
            _readable_failed(report, sid, "readable_io", exc)
        return replace(entry, readable=Readable(0, False, old_title, ledger.mark(sid)))
    except DamagedCopy as exc:
        _readable_failed(report, sid, "copy_damaged", exc)
        return replace(entry, readable=Readable(0, False, old_title, ledger.mark(sid)))
    except Exception as exc:
        _readable_failed(report, sid, "readable", exc)
        return replace(entry, readable=Readable(readable.RULES, False, old_title, ledger.mark(sid)))
    return replace(entry, readable=Readable(readable.RULES, True, conversation.title, ledger.mark(sid)))


def _readable_failed(report: Report, sid: str, code: str, exc: BaseException) -> None:
    log.warn("readable_failed", f"code={code} type={type(exc).__name__} at {where(exc)}", sid=_loggable(sid))
    report.readable_failed.append((_short_id(sid), code))


def _is_gone(entry: Entry) -> bool:
    """Whether the original no longer exists, or is empty. One that can't be read isn't gone."""
    try:
        return os.lstat(entry.original).st_size == 0
    except (FileNotFoundError, NotADirectoryError):
        return True
    except (OSError, ValueError):
        return False


def _was_deleted_in_the_app(entry: Entry) -> bool:
    try:
        fd = os.open(f"{entry.original.removesuffix(SUFFIX)}{_RELEASED}", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            doc = json.loads(f.read(MAX_MARKER_BYTES))
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(doc, dict) and doc.get("reason") == "delete"


def _plain(text: str) -> str:
    """Text that can't be taken for Markdown."""
    return _MARKUP_RE.sub(r"\\\1", readable.one_line(text))


def _index_line(entry: Entry, files: Files, gone: bool) -> str:
    stamp = entry.name.split("/")[1]
    try:
        when = time.strptime(stamp[:15], "%Y-%m-%d %H%M")
        parts = [f"{when.tm_mday} {readable.MONTHS[when.tm_mon - 1]} {when.tm_year}, {when.tm_hour:02d}:{when.tm_min:02d}"]
    except ValueError:  # renamed by the user
        parts = [_plain(stamp)]
    title = _plain((entry.readable.title if entry.readable else None) or readable.NO_TITLE)
    parts.append(f"[{title}]({quote(f'{entry.name}.md')})" if entry.name in files.readables else "no readable file")
    if entry.name in files.zips:
        parts.append(f"[exact copy]({quote(f'{entry.name}.zip')})")
    for number in sorted(files.older.get(entry.name, ())):
        parts.append(f"[older copy {number}]({quote(f'{entry.name} older-{number}.zip')})")
    if gone:
        parts.append("deleted in the app" if _was_deleted_in_the_app(entry) else "only in the archive")
    return f"- {' · '.join(parts)}"


def index_text(state: State, files: Files, gone: set[str]) -> str:
    """`Index.md`: a section per subfolder, the newest conversation first."""
    sections: dict[str, list[tuple[str, str]]] = {}
    for sid, entry in state.conversations.items():
        sections.setdefault(entry.name.split("/")[0], []).append((entry.name, sid))
    count = len(state.conversations)
    out = ["# Claude archive", "", f"{count} conversation{'' if count == 1 else 's'}. "
           "session-ledger writes this list; changes made to it are lost."]
    for sub in sorted(sections, key=lambda name: (_key(name), name)):
        out += ["", f"## {_plain(sub)}", ""]
        out += [_index_line(state.conversations[sid], files, sid in gone) for _, sid in sorted(sections[sub], reverse=True)]
    return "\n".join(out) + "\n"


def _finish(folder: Path, state: State, present: set[str], report: Report) -> None:
    """Forget what the user removed everywhere, and rewrite the index if it changed."""
    files = scan(folder)
    gone = {sid for sid, entry in state.conversations.items() if sid not in present and _is_gone(entry)}
    for sid in list(gone):
        name = state.conversations[sid].name
        if name not in files.zips and name not in files.readables and name not in files.older:
            del state.conversations[sid]
            gone.remove(sid)
    report.only_in_archive = len(gone)
    if report.stopped:
        return
    data = index_text(state, files, gone).encode("utf-8", "replace")
    path = folder / INDEX_NAME
    try:
        if path.is_symlink() or not path.is_file() or path.read_bytes() != data:
            write_private(path, [data])
    except OSError as exc:
        _readable_failed(report, "-", "index_io", exc)


# ------------------------------------------------------------------ the run (§4.1)


def _fail(report: Report, sid: str, code: str, exc: BaseException | None = None) -> None:
    detail = f" type={type(exc).__name__} at {where(exc)}" if exc is not None else ""
    log.warn("conversation_failed", f"code={code}{detail}", sid=_loggable(sid))
    report.failed.append((_short_id(sid), code))


def _is_unchanged(original: Original, entry: Entry, zips: Mapping[str, int]) -> bool:
    return (
        (original.size, original.mtime_ns, dict(original.beside)) == (entry.size, entry.mtime_ns, dict(entry.beside))
        and zips.get(entry.name) == entry.zip_size
    )


def size_text(size: int) -> str:
    return f"{size / 1e6:.1f} MB" if size >= 1e6 else f"{size / 1e3:.1f} kB"


def _process(
    archive: Path, home: Path, state: State, originals: Sequence[Original], files: Files, ledger: Ledger,
    report: Report, *, dry_run: bool,
) -> set[str]:
    """Copy what is new or changed, each with its readable file. Returns the session ids it dealt with."""
    handled: set[str] = set()
    todo: list[Original] = []
    for original in originals:
        entry = state.conversations.get(original.sid)
        if entry is None or not _is_unchanged(original, entry, files.zips):
            todo.append(original)
            continue
        report.unchanged += 1
        if entry.original != str(original.path):  # moved to another project folder, otherwise the same
            state.conversations[original.sid] = replace(entry, original=str(original.path))
    for index, original in enumerate(todo):
        if report.stopped:
            report.not_reached = len(todo) - index
            break
        handled.add(original.sid)
        entry = state.conversations.get(original.sid)
        try:
            if entry is not None:
                name, folder = entry.name, entry.folder
            else:
                first_ms, folder = first_facts(original)
                name = choose_name(archive, state, original.sid, first_ms, folder, home)
            if dry_run:
                kind = "new" if entry is None else "changed"
                report.planned.append(f"would copy: {name} ({kind}, {size_text(original.total)})")
                copied = Entry(name, "", folder, 0, 0, {}, 0)
            else:
                if free_bytes(archive) < original.total + ARCHIVE_RESERVE_BYTES:
                    raise OSError(errno.ENOSPC, "less than the reserve would stay free")
                started = time.monotonic()
                copied = copy_conversation(archive, original, name, folder)
                state.conversations[original.sid] = copied
                files.zips[name] = copied.zip_size
                if entry is not None:  # keeps the title for the index if the readable file fails
                    copied = replace(copied, readable=entry.readable)
                copied = make_readable(archive, original.sid, copied, ledger, report)
                state.conversations[original.sid] = copied
                if not report.stopped:
                    save_state(archive, state)
                ms = round((time.monotonic() - started) * 1000)
                log.info("archive_copied", f"bytes={original.total} ms={ms}", sid=_loggable(original.sid))
                report.copied_bytes += original.total
        except CopyError as exc:
            if exc.code != "vanished":
                _fail(report, original.sid, exc.code)
            continue
        except OSError as exc:
            if exc.errno in FULL_DISK:
                report.stopped, report.not_reached = "no_space", len(todo) - index
                log.warn("archive_stopped", "code=no_space")
                break
            _fail(report, original.sid, "io_error", exc)
            continue
        except Exception as exc:
            _fail(report, original.sid, "error", exc)
            continue
        state.conversations[original.sid] = copied
        if entry is None:
            report.new += 1
        else:
            report.updated += 1
    return handled


def _renew(archive: Path, state: State, handled: set[str], files: Files, ledger: Ledger, report: Report, *, dry_run: bool) -> None:
    """Make the other readable files again that are missing, out of date, or where the ledger has news."""
    for sid, entry in sorted(state.conversations.items(), key=lambda item: item[1].name):
        if report.stopped:
            return
        if sid in handled or not _needs_readable(sid, entry, ledger, files):
            continue
        if dry_run:
            report.planned.append(f"would make again: {entry.name}.md")
            continue
        renewed = make_readable(archive, sid, entry, ledger, report)
        state.conversations[sid] = renewed
        report.renewed += renewed.readable is not None and renewed.readable.ok


def run(paths: Paths, home: Path, *, dry_run: bool = False, job: bool = False) -> Report:
    """Update the archive once (§4.1). Raises ArchiveError or AlreadyRunning.

    `job`: this is the hourly job, which doesn't open repositories in protected folders (§4.3).
    """
    started = time.monotonic()
    report = Report()
    folder = check_folder(paths, home)
    if dry_run:
        _update(folder, paths, home, load_state(folder), report, dry_run=True, job=job)
        return report
    if not paths.projects_dir.is_dir():  # before anything is created
        raise ArchiveError("no_projects", f"Claude Code's projects folder wasn't found: {paths.projects_dir}")
    create_folder(folder)
    with locked(folder):
        state = load_state(folder)
        if not os.path.lexists(folder / STATE_NAME):
            save_state(folder, state)  # from now on the folder is recognised as an archive
        remove_old_temps(folder)
        _update(folder, paths, home, state, report, dry_run=False, job=job)
        ms = round((time.monotonic() - started) * 1000)
        numbers = {
            "new": report.new, "updated": report.updated, "unchanged": report.unchanged, "failed": len(report.failed),
            "empty": report.empty, "only_in_archive": report.only_in_archive, "not_reached": report.not_reached,
            "renewed": report.renewed, "readable_failed": len(report.readable_failed),
        }
        state.last_run = {"finished_ms": now_ms(), **numbers, "stopped": report.stopped}
        if job:
            state.last_job_ms = state.last_run["finished_ms"]
        try:
            save_state(folder, state)
        except OSError:
            if not report.stopped:  # a full disk is already being reported
                raise
        log.info("archive_done", " ".join(f"{k}={v}" for k, v in numbers.items()) + f" bytes={report.copied_bytes} ms={ms}")
    return report


def _update(
    folder: Path, paths: Paths, home: Path, state: State, report: Report, *, dry_run: bool, job: bool
) -> None:
    files = scan(folder)
    adopt_unknown_zips(folder, state, files.zips)
    originals = find_originals(paths.projects_dir, state, report)
    present = {o.sid for o in originals}
    with Ledger(paths.db, stay_out_of=protected_places(home) if job else ()) as ledger:
        if dry_run:
            report.only_in_archive = sum(_is_gone(e) for sid, e in state.conversations.items() if sid not in present)
        handled = _process(folder, home, state, originals, files, ledger, report, dry_run=dry_run)
        _renew(folder, state, handled, files, ledger, report, dry_run=dry_run)
    if not dry_run:
        _finish(folder, state, present, report)


def rebuild(paths: Paths, home: Path, *, dry_run: bool = False) -> Report:
    """`--rebuild`: every readable file and the index again, from the exact copies only (§4.1)."""
    started = time.monotonic()
    report = Report(rebuilt=0)
    folder = check_folder(paths, home)
    if not folder.is_dir() or not (os.path.lexists(folder / STATE_NAME) or scan(folder).zips):
        raise ArchiveError("no_archive", f"there is no archive at {folder} yet")
    with nullcontext() if dry_run else locked(folder):
        state = load_state(folder)
        if not dry_run:
            remove_old_temps(folder)
        files = scan(folder)
        adopt_unknown_zips(folder, state, files.zips)
        todo = sorted((e.name, sid) for sid, e in state.conversations.items() if e.name in files.zips)
        if dry_run:
            report.planned = [f"would make again: {name}.md" for name, _ in todo]
            report.rebuilt = len(todo)
            return report
        with Ledger(paths.db) as ledger:
            for index, (_, sid) in enumerate(todo):
                if report.stopped:
                    report.not_reached = len(todo) - index
                    break
                made = make_readable(folder, sid, state.conversations[sid], ledger, report)
                state.conversations[sid] = made
                report.rebuilt += made.readable is not None and made.readable.ok
        _finish(folder, state, set(), report)
        if not report.stopped:
            save_state(folder, state)
        ms = round((time.monotonic() - started) * 1000)
        log.info("archive_rebuilt", f"made={report.rebuilt} failed={len(report.readable_failed)} ms={ms}")
    return report


# ------------------------------------------------------------------ the command


def print_report(report: Report, *, dry_run: bool = False) -> int:
    """Print the result and return the exit code (§2, §4.1)."""
    for line in report.planned:
        print(line)
    failed, unreadable = len(report.failed), len(report.readable_failed)
    extras = [(report.not_reached, "not reached")]
    if report.rebuilt is not None:
        result = f"{report.rebuilt} {_files(report.rebuilt)}" + ("" if dry_run else f" made again, {unreadable} failed")
    else:
        total = report.new + report.updated + report.unchanged + failed
        result = (f"{total} conversation{'' if total == 1 else 's'}: {report.new} new, {report.updated} updated, "
                  f"{report.unchanged} unchanged, {failed} failed")
        extras = [
            (report.empty, "empty skipped"), (report.only_in_archive, "only in the archive"), *extras,
            (report.renewed, f"{_files(report.renewed)} made again"), (unreadable, f"{_files(unreadable)} failed"),
        ]
    more = ", ".join(f"{n} {what}" for n, what in extras if n)
    print(f"archive{' (dry run, nothing written)' if dry_run else ''}: {result}" + (f" ({more})" if more else ""))
    for sid, code in report.failed:
        subject = "" if sid == "-" else f"{sid} not copied: "
        sys.stderr.write(f"session-ledger archive: {subject}{REASONS[code]}\n")
    for sid, code in report.readable_failed:
        subject = "" if sid == "-" else f"{sid}: "
        sys.stderr.write(f"session-ledger archive: {subject}{READABLE_REASONS[code]}\n")
    if report.stopped:
        sys.stderr.write("session-ledger archive: stopped: less than 1 GB would stay free on the disk\n")
    damaged = any(code == "copy_damaged" for _, code in report.readable_failed)
    return EXIT_FAILURE if failed or damaged or report.stopped else EXIT_OK


def _files(count: int) -> str:
    return "readable file" if count == 1 else "readable files"


def _stop(message: str) -> int:
    sys.stderr.write(f"session-ledger archive: {log.shorten_home(message)}\n")
    return EXIT_FAILURE


def main(opts: Any) -> int:
    """`session-ledger archive` (parsed by cli.build_parser)."""
    os.umask(HOOK_UMASK)
    paths = resolve_paths(archive_dir=opts.archive_dir)
    log.configure(paths.log, "archive")
    home = Path(os.environ.get("HOME") or Path.home())
    try:
        if opts.rebuild:
            report = rebuild(paths, home, dry_run=opts.dry_run)
        else:
            report = run(paths, home, dry_run=opts.dry_run, job=opts.job)
    except AlreadyRunning:
        print("archive: another run is in progress")
        return EXIT_OK
    except ArchiveError as exc:
        log.error("archive_refused", f"code={exc.code}")
        return _stop(printable(str(exc)))
    except KeyboardInterrupt:
        return _stop("stopped; the next run continues")
    except Exception as exc:
        log.error("archive_crash", f"{type(exc).__name__} at {where(exc)}")
        return _stop(f"unexpected error ({type(exc).__name__}); nothing archived was lost")
    return print_report(report, dry_run=opts.dry_run)
