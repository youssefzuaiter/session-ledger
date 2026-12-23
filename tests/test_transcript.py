"""CP-D: transcript head/tail reader and listing (docs/M1.md §4.3; T43, T49, T50, T65)."""

from __future__ import annotations

import ast
import json
import os
import shutil
import time
from pathlib import Path

import pytest
from transcripts import record, session_transcript, set_mtime, untimestamped_transcript, write_transcript

from session_ledger import transcript
from session_ledger.config import HEAD_MAX_BYTES, HEAD_MAX_RECORDS, TAIL_MAX_BYTES
from session_ledger.transcript import TranscriptError, list_transcripts, parse_timestamp, read_transcript

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "transcripts"
T0 = 1_796_221_721_686  # 2026-12-02T14:28:41.686Z
SID = "8d908865-92b1-4233-9bbc-6b7d84ce4c24"


@pytest.fixture
def projects(isolated) -> Path:
    path = isolated.paths.projects_dir
    path.mkdir()
    return path


# ------------------------------------------------------------ timestamps


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-02T14:28:41.686Z", T0),
        ("2026-12-02T15:28:41.686+01:00", T0),
        ("2026-12-02T14:28:41.686", T0),  # naive: taken as UTC
        ("2026-12-02T14:28:41Z", T0 - 686),
        ("1970-01-01T00:00:00.001Z", 1),
        ("not a time", None),
        ("", None),
        (1796221721686, None),
        (None, None),
        (["2026-12-02T14:28:41.686Z"], None),
    ],
)
def test_parse_timestamp(value: object, expected: int | None) -> None:
    assert parse_timestamp(value) == expected


# ------------------------------------------------------------ head / tail


def test_reads_session_cwd_branch_and_activity(projects: Path) -> None:
    path = session_transcript(projects, SID, first_ms=T0 - 60_000, last_ms=T0, cwd="/Users/USER/p", branch="dev")
    info = read_transcript(path)
    assert info is not None
    assert (info.session_id, info.filename_mismatch) == (SID, False)
    assert (info.first_activity_ms, info.last_activity_ms, info.activity_source) == (T0 - 60_000, T0, "record")
    assert (info.cwd, info.git_branch, info.size) == ("/Users/USER/p", "dev", path.stat().st_size)


def test_t43_session_id_from_records_not_filename(projects: Path) -> None:
    path = session_transcript(projects, SID, last_ms=T0, name="not-the-session-id")
    info = read_transcript(path)
    assert info is not None and (info.session_id, info.filename_mismatch) == (SID, True)


def test_t65_greatest_tail_timestamp_ignores_order_and_untimestamped_records(projects: Path) -> None:
    records = [
        record(SID, type="meta"),
        record(SID, T0 - 5),
        record(SID, T0),  # the greatest, not the last timestamped one
        record(SID, T0 - 3),
        record(SID, T0 - 9),
        record(SID, type="system"),
        record(SID, type="system"),
        record(None),
    ]
    path = write_transcript(projects, SID, records, mtime_ms=T0 + 13_000)
    info = read_transcript(path)
    assert info is not None and (info.last_activity_ms, info.activity_source) == (T0, "record")


def test_t65_mtime_only_when_no_tail_record_has_a_timestamp(projects: Path) -> None:
    path = untimestamped_transcript(projects, SID, mtime_ms=T0 + 149)
    info = read_transcript(path)
    assert info is not None
    assert (info.last_activity_ms, info.activity_source, info.first_activity_ms) == (T0 + 149, "mtime", None)


def test_invalid_lines_and_non_objects_are_ignored(projects: Path) -> None:
    records = [b"\xff\xfe not utf-8", "{not json", "[1, 2]", '"text"', "", "   ", record(SID, T0), "{truncated"]
    info = read_transcript(write_transcript(projects, SID, records))
    assert info is not None and (info.session_id, info.last_activity_ms) == (SID, T0)


@pytest.mark.parametrize("bad", ["", "has space", "a/b", "x" * 129, 42, None])
def test_invalid_session_ids_are_skipped(projects: Path, bad: object) -> None:
    info = read_transcript(write_transcript(projects, SID, [{"sessionId": bad}, record(SID, T0)]))
    assert info is not None and info.session_id == SID


def test_no_valid_session_id_anywhere_is_an_error(projects: Path) -> None:
    path = write_transcript(projects, SID, [{"sessionId": "bad id", "timestamp": "2026-12-02T14:28:41.686Z"}, {"x": 1}])
    with pytest.raises(TranscriptError) as caught:
        read_transcript(path)
    assert caught.value.code == "no_session_id"


def test_head_parses_at_most_64_records_then_falls_back_to_the_tail(projects: Path) -> None:
    head = [{"type": "summary", "timestamp": "2026-12-01T00:00:00.000Z"}] * HEAD_MAX_RECORDS
    other = "99999999-9999-4999-8999-999999999999"
    # The 65th record has a session id; the head ignores it, the tail (whole small file) has it.
    path = write_transcript(projects, SID, [*head, record(other, T0), record(SID, T0 - 1)])
    info = read_transcript(path)
    assert info is not None
    assert info.session_id == other  # first valid id in the tail, in file order
    assert info.first_activity_ms == parse_timestamp("2026-12-01T00:00:00.000Z")  # head only
    assert info.cwd is None


def test_head_window_drops_the_record_cut_at_256_kb(projects: Path) -> None:
    filler = "f" * (HEAD_MAX_BYTES - 200)
    cut = record(SID, T0 - 50_000, cwd="/cut/at/boundary", pad="p" * 400)  # straddles the 256 KB boundary
    tail = [record(SID, T0 - 10)] + [record(SID, T0)] * 4
    path = write_transcript(projects, SID, [{"pad": filler}, cut, {"pad": "t" * TAIL_MAX_BYTES}, *tail])
    assert path.stat().st_size > HEAD_MAX_BYTES + TAIL_MAX_BYTES
    info = read_transcript(path)
    assert info is not None
    assert info.session_id == SID and info.cwd is None and info.first_activity_ms is None
    assert info.last_activity_ms == T0


def test_tail_window_keeps_a_whole_first_line_and_drops_a_cut_one(projects: Path) -> None:
    # Large file: the tail window's first line is whole only if a newline sits right before it.
    pad = {"pad": "h" * (HEAD_MAX_BYTES + 1000)}
    last = json.dumps(record(SID, T0)).encode() + b"\n"
    filler_len = TAIL_MAX_BYTES - len(last) - 1  # "\n" after the filler line
    whole = json.dumps({"timestamp": "2026-12-03T00:00:00.000Z", "f": ""}).encode()
    whole = whole[:-2] + b"f" * (filler_len - len(whole)) + b'"}'
    assert len(whole) == filler_len
    path = projects / "x" / f"{SID}.jsonl"
    path.parent.mkdir()
    path.write_bytes(json.dumps(record(SID)).encode() + b"\n" + json.dumps(pad).encode() + b"\n" + whole + b"\n" + last)
    info = read_transcript(path)
    assert info is not None and info.last_activity_ms == parse_timestamp("2026-12-03T00:00:00.000Z")
    # One byte more and the same line is cut at the window start: it is dropped.
    path.write_bytes(json.dumps(record(SID)).encode() + b"\n" + json.dumps(pad).encode() + b"\n" + b"x" + whole + b"\n" + last)
    info = read_transcript(path)
    assert info is not None and info.last_activity_ms == T0


def test_empty_file_is_none(projects: Path) -> None:
    assert read_transcript(write_transcript(projects, SID, [])) is None


def test_unreadable_and_vanished_and_not_a_file(projects: Path) -> None:
    path = write_transcript(projects, SID, [record(SID, T0)])
    path.chmod(0)
    try:
        with pytest.raises(TranscriptError) as caught:
            read_transcript(path)
        assert caught.value.code == "io_error"
    finally:
        path.chmod(0o600)
    with pytest.raises(TranscriptError) as caught:
        read_transcript(projects / "gone.jsonl")
    assert caught.value.code == "vanished"
    fifo = projects / "fifo.jsonl"
    os.mkfifo(fifo)
    with pytest.raises(TranscriptError) as caught:
        read_transcript(fifo)  # opened O_NONBLOCK: never waits for a writer
    assert caught.value.code == "not_a_file"


def test_t49_large_transcript_reads_only_head_and_tail(projects: Path) -> None:
    path = projects / "big" / f"{SID}.jsonl"
    path.parent.mkdir()
    line = json.dumps(record(SID, T0 - 1_000, pad="z" * 1000)).encode() + b"\n"
    with path.open("wb") as out:
        out.write(json.dumps(record(SID, T0 - 99_000, cwd="/Users/USER/big")).encode() + b"\n")
        out.write(line * (50 * 1024 * 1024 // len(line)))
        out.write(json.dumps(record(SID, T0)).encode() + b"\n")
    assert path.stat().st_size >= 50 * 1024 * 1024 - len(line)
    read_bytes = 0

    def counting_pread(fd: int, n: int, offset: int) -> bytes:
        nonlocal read_bytes
        data = os.pread(fd, n, offset)
        read_bytes += len(data)
        return data

    started = time.monotonic()
    info = read_transcript(path, pread=counting_pread)
    elapsed = time.monotonic() - started
    assert info is not None
    assert (info.first_activity_ms, info.last_activity_ms, info.cwd) == (T0 - 99_000, T0, "/Users/USER/big")
    assert read_bytes <= 600 * 1024, read_bytes
    assert elapsed < 1.0, elapsed


def test_reading_never_changes_the_file(projects: Path) -> None:
    path = session_transcript(projects, SID, last_ms=T0)
    before = (path.stat().st_size, path.stat().st_mtime_ns, path.read_bytes())
    read_transcript(path)
    assert (path.stat().st_size, path.stat().st_mtime_ns, path.read_bytes()) == before


# ------------------------------------------------------------ fixtures


def test_clean_end_fixture(projects: Path) -> None:
    folder = projects / "-Users-USER-ledger-scratch"
    folder.mkdir()
    path = folder / "11111111-2222-4333-8444-555555555555.jsonl"
    shutil.copyfile(FIXTURES / path.name, path)
    info = read_transcript(path)
    assert info is not None
    assert info.session_id == "11111111-2222-4333-8444-555555555555" and not info.filename_mismatch
    assert info.first_activity_ms == parse_timestamp("2026-12-02T14:28:26.477Z")
    assert info.last_activity_ms == parse_timestamp("2026-12-02T14:28:41.686Z")
    assert (info.activity_source, info.cwd, info.git_branch) == ("record", "/Users/USER/ledger-scratch", "main")


def test_fork_fixture_first_activity_predates_the_fork(projects: Path) -> None:
    folder = projects / "-Users-USER-ledger-scratch"
    folder.mkdir()
    path = folder / "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee.jsonl"
    shutil.copyfile(FIXTURES / path.name, path)
    info = read_transcript(path)
    assert info is not None
    assert info.first_activity_ms == parse_timestamp("2026-12-04T08:41:40.292Z")  # the parent's time
    assert info.last_activity_ms == parse_timestamp("2026-12-04T08:49:31.948Z")


# ------------------------------------------------------------ listing (T50)


def test_t50_listing_skips_agent_files_and_nested_dirs(projects: Path) -> None:
    keep_a = write_transcript(projects, "a", [record("a", T0)], project="p1")
    keep_b = write_transcript(projects, "b", [record("b", T0)], project="p2")
    write_transcript(projects, "agent-123", [record("a", T0)], project="p1")
    nested = projects / "p1" / "a" / "subagents"
    nested.mkdir(parents=True)
    (nested / "agent-x.jsonl").write_text(json.dumps(record("a", T0)) + "\n")
    (nested / "other.jsonl").write_text(json.dumps(record("a", T0)) + "\n")
    (projects / "p1" / "notes.txt").write_text("x")
    (projects / "p1" / "dir.jsonl").mkdir()  # a directory named like a transcript
    (projects / "top-level.jsonl").write_text(json.dumps(record("t", T0)) + "\n")  # not inside a project dir
    listing = list_transcripts(projects)
    assert listing.paths == [keep_a, keep_b]
    assert listing.unlistable_dirs == []


def test_listing_reports_unlistable_project_dirs(projects: Path) -> None:
    good = write_transcript(projects, "a", [record("a", T0)], project="p1")
    locked = projects / "p2"
    locked.mkdir()
    locked.chmod(0)
    try:
        listing = list_transcripts(projects)
    finally:
        locked.chmod(0o700)
    assert (listing.paths, listing.unlistable_dirs) == ([good], [locked])


def test_listing_a_missing_projects_dir_raises(isolated) -> None:
    with pytest.raises(FileNotFoundError):
        list_transcripts(isolated.root / "missing")


def test_module_only_uses_read_only_os_calls() -> None:
    tree = ast.parse(Path(transcript.__file__).read_text())
    os_names = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "os"
    }
    assert os_names <= {"open", "fstat", "close", "scandir", "pread", "DirEntry", "O_RDONLY", "O_CLOEXEC", "O_NONBLOCK"}
    builtin_calls = {
        node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "open" not in builtin_calls
    assert not any(isinstance(node, ast.Attribute) and node.attr.startswith("write") for node in ast.walk(tree))


def test_set_mtime_helper_matches_reader(projects: Path) -> None:
    path = untimestamped_transcript(projects, SID, mtime_ms=T0)
    set_mtime(path, T0 + 7)
    info = read_transcript(path)
    assert info is not None and info.last_activity_ms == T0 + 7
