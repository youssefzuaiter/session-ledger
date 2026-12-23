"""M4-CP-A: exact copies, and never losing one (docs/M4.md §3.2, AD8, §7)."""

from __future__ import annotations

import hashlib
import json
import os
import zipfile
from pathlib import Path

import pytest
from conversations import (
    CWD, FIRST_MS, SID, SID2, archive_once, conversation, copies, counts, current, grow, holds, leftovers,
    put_beside, read_record, the_copy,
)
from transcripts import set_mtime

from session_ledger import archive

BESIDE = {
    "subagents/agent-1.jsonl": b'{"a": 1}\n',
    "subagents/agent-1.meta.json": b"{}",
    "subagents/model-calls/1.record": b"r1\n",
    "tool-results/out.txt": b"output\n",
    "tool-results/images/1.jpg": bytes(range(256)) * 40,
    "custom-title.json": b'{"t": 1}',
}


@pytest.fixture
def projects(isolated) -> Path:
    return isolated.paths.projects_dir


@pytest.fixture
def folder(isolated) -> Path:
    return isolated.paths.archive_dir


# ------------------------------------------------------------------ exactness


def test_a_copy_holds_every_file_exactly(isolated, projects, folder) -> None:
    path = conversation(projects, beside=BESIDE)
    assert counts(archive_once(isolated)) == (1, 0, 0, 0)
    name, files = the_copy(folder)
    assert files == current(path) and set(files) == {"conversation.jsonl", *BESIDE}
    record = read_record(folder / f"{name}.zip")
    assert (record["session_id"], record["original"], record["folder"], record["name"]) == (SID, str(path), CWD, name)
    listed = {f["name"]: f for f in record["files"]}
    assert set(listed) == set(files)
    for item, data in files.items():
        assert (listed[item]["size"], listed[item]["sha256"]) == (len(data), hashlib.sha256(data).hexdigest())
    assert listed["conversation.jsonl"]["mtime_ns"] == path.stat().st_mtime_ns


def test_the_zip_is_compressed_and_opens_with_private_files(isolated, projects, folder) -> None:
    conversation(projects, text="a" * 1000, messages=50)
    archive_once(isolated)
    (path,) = folder.glob("*/*.zip")
    with zipfile.ZipFile(path) as z:
        info = z.getinfo("conversation.jsonl")
    assert info.compress_size < info.file_size / 10
    assert info.external_attr >> 16 == 0o100600
    assert info.date_time[0] == 2026


def test_an_unfinished_last_line_is_copied_and_later_completed(isolated, projects, folder) -> None:
    path = conversation(projects)
    with path.open("ab") as f:
        f.write(b'{"type": "user", "mess')
    archive_once(isolated)
    assert the_copy(folder)[1] == current(path)
    with path.open("ab") as f:
        f.write(b'age": {}}\n')
    set_mtime(path, FIRST_MS + 99_000)
    assert counts(archive_once(isolated)) == (0, 1, 0, 0)
    assert the_copy(folder)[1] == current(path)


def _while_reading(monkeypatch, action) -> None:
    """Run `action` once, right after the first piece of an original was read for the copy."""
    real, done = archive._read_piece, []

    def read(fd: int, n: int) -> bytes:
        data = real(fd, n)
        if not done:
            done.append(1)
            action()
        return data

    monkeypatch.setattr(archive, "_read_piece", read)


def test_an_original_that_grows_during_the_copy(isolated, projects, folder) -> None:
    """The copy is the original up to its size at the start; the next run completes it."""
    path = conversation(projects, messages=40)
    before = path.read_bytes()
    paths = isolated.paths
    with pytest.MonkeyPatch.context() as patch:
        _while_reading(patch, lambda: grow(path))
        report = archive.run(paths, isolated.home, dry_run=False)
    assert counts(report) == (1, 0, 0, 0)
    assert the_copy(folder)[1]["conversation.jsonl"] == before
    assert counts(archive.run(paths, isolated.home, dry_run=False)) == (0, 1, 0, 0)
    assert the_copy(folder)[1]["conversation.jsonl"] == path.read_bytes() != before


def test_an_original_that_shrinks_during_the_copy(isolated, projects, folder, monkeypatch) -> None:
    path = conversation(projects, messages=40)
    monkeypatch.setattr(archive, "PIECE", 64)
    _while_reading(monkeypatch, lambda: os.truncate(path, 100))
    report = archive.run(isolated.paths, isolated.home, dry_run=False)
    assert report.failed == [(SID[:8], "changed")]
    assert copies(folder) == {} and not leftovers(folder)


@pytest.mark.parametrize("damage", ["flip", "cut", "drop", "swap"])
def test_a_damaged_copy_is_caught_before_it_is_put_in_place(isolated, projects, folder, damage) -> None:
    path = conversation(projects, beside=BESIDE)
    archive_once(isolated)
    good = copies(folder)
    grow(path)
    real = archive.write_copy

    def damaged(*args, **kw):
        result = real(*args, **kw)
        tmp = next(folder.rglob(".session-ledger-tmp-*"))
        data = bytearray(tmp.read_bytes())
        if damage == "flip":
            data[200] ^= 0xFF
        elif damage == "cut":
            del data[-50:]
        else:  # a sound zip that isn't the original: only the SHA-256 can tell
            with zipfile.ZipFile(tmp) as z:
                inside = {name: z.read(name) for name in z.namelist()}
            if damage == "drop":
                del inside["tool-results/out.txt"]
            else:
                inside["conversation.jsonl"] = inside["conversation.jsonl"].replace(b"hello 1", b"hello 7")
            with zipfile.ZipFile(tmp, "w") as z:
                for name, content in inside.items():
                    z.writestr(name, content)
            return result
        tmp.write_bytes(bytes(data))
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(archive, "write_copy", damaged)
        report = archive_once(isolated)
    assert report.failed == [(SID[:8], "verify_failed")]
    assert copies(folder) == good
    assert counts(archive_once(isolated)) == (0, 1, 0, 0)


def test_links_and_special_files_are_skipped(isolated, projects, folder) -> None:
    path = conversation(projects, beside={"tool-results/real.txt": b"x"})
    secret = isolated.root / "secret"
    secret.mkdir()
    (secret / "s.jsonl").write_text("{}\n")
    (path.with_suffix("") / "link.txt").symlink_to(secret / "s.jsonl")
    (path.with_suffix("") / "linked").symlink_to(secret)
    os.mkfifo(path.with_suffix("") / "pipe")
    (projects / "-linked-project").symlink_to(secret)
    (path.parent / f"{SID2}.jsonl").symlink_to(secret / "s.jsonl")
    report = archive_once(isolated)
    assert counts(report) == (1, 0, 0, 0)
    assert set(the_copy(folder)[1]) == {"conversation.jsonl", "tool-results/real.txt"}


def test_files_beside_it_with_the_copy_s_own_names(isolated, projects, folder) -> None:
    """They may not replace conversation.jsonl or archive.json inside the zip."""
    path = conversation(projects, beside={"archive.json": b"theirs", "Conversation.jsonl": b"theirs too"})
    assert counts(archive_once(isolated)) == (1, 0, 0, 0)
    name, files = the_copy(folder)
    assert files == {
        "conversation.jsonl": path.read_bytes(), "beside/archive.json": b"theirs",
        "beside/Conversation.jsonl": b"theirs too",
    }
    assert read_record(folder / f"{name}.zip")["session_id"] == SID
    assert counts(archive_once(isolated)) == (0, 0, 1, 0)


# ------------------------------------------------------------------ what is copied again


def test_nothing_changed_copies_nothing(isolated, projects, folder) -> None:
    conversation(projects, beside=BESIDE)
    archive_once(isolated)
    (path,) = folder.glob("*/*.zip")
    before = path.stat()
    assert counts(archive_once(isolated)) == (0, 0, 1, 0)
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


@pytest.mark.parametrize("change", ["grow", "beside-new", "beside-grow", "touch"])
def test_a_change_is_copied_without_an_older_copy(isolated, projects, folder, change: str) -> None:
    path = conversation(projects, beside=BESIDE)
    archive_once(isolated)
    if change == "grow":
        grow(path)
    elif change == "beside-new":
        put_beside(path, "subagents/agent-2.jsonl", b"{}\n")
    elif change == "beside-grow":
        put_beside(path, "subagents/agent-1.jsonl", BESIDE["subagents/agent-1.jsonl"] + b"{}\n")
        put_beside(path, "subagents/agent-1.meta.json", b'{"changed": true}')  # small settings may be rewritten
    else:
        set_mtime(path, FIRST_MS + 99_000)
    assert counts(archive_once(isolated)) == (0, 1, 0, 0)
    assert the_copy(folder)[1] == current(path)
    assert counts(archive_once(isolated)) == (0, 0, 1, 0)


def test_empty_originals_are_skipped(isolated, projects, folder) -> None:
    conversation(projects)
    (projects / "-Users-USER-proj" / f"{SID2}.jsonl").write_bytes(b"")
    report = archive_once(isolated)
    assert (counts(report), report.empty) == ((1, 0, 0, 0), 1)


# ------------------------------------------------------------------ never loses (AD8)


def _shorten(path: Path) -> None:
    path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:2]))


def _rewrite(path: Path) -> None:
    path.write_bytes(path.read_bytes().replace(b"hello 1", b"HELLO 1") + b"{}\n")


def _lose(name: str):
    return lambda path: (path.with_suffix("") / name).unlink()


def _change(name: str):
    return lambda path: put_beside(path, name, b"something else entirely, and longer than before" * 300)


@pytest.mark.parametrize(
    "harm",
    [_shorten, _rewrite, *map(_lose, BESIDE), *map(_change, [n for n in BESIDE if not n.endswith(".json")])],
    ids=["shortened", "rewritten", *(f"lost-{n}" for n in BESIDE),
         *(f"changed-{n}" for n in BESIDE if not n.endswith(".json"))],
)
def test_lost_content_stays_in_an_older_copy(isolated, projects, folder, harm) -> None:
    path = conversation(projects, beside=BESIDE)
    archive_once(isolated)
    first = current(path)
    name = the_copy(folder)[0]
    harm(path)
    set_mtime(path, FIRST_MS + 99_000)
    assert counts(archive_once(isolated)) == (0, 1, 0, 0)
    assert copies(folder) == {name: current(path), f"{name} older-1": first}
    assert counts(archive_once(isolated)) == (0, 0, 1, 0)


def test_several_older_copies_are_numbered(isolated, projects, folder) -> None:
    path = conversation(projects)
    seen = []
    for i in range(3):
        path.write_bytes(b'{"version": %d, "cwd": "/Users/USER/proj"}\n' % i)
        set_mtime(path, FIRST_MS + i * 1000)
        archive_once(isolated)
        seen.append(current(path))
    stem = min(copies(folder), key=len)
    assert copies(folder) == {f"{stem} older-1": seen[0], f"{stem} older-2": seen[1], stem: seen[2]}


def test_an_existing_older_copy_is_never_replaced(isolated, projects, folder) -> None:
    path = conversation(projects)
    archive_once(isolated)
    stem = the_copy(folder)[0]
    mine = folder / f"{stem} older-1.zip"
    mine.write_bytes(b"the user's own file")
    _rewrite(path)
    set_mtime(path, FIRST_MS + 99_000)
    archive_once(isolated)
    assert mine.read_bytes() == b"the user's own file"
    assert f"{stem} older-2" in copies(folder)


@pytest.mark.parametrize("how", ["deleted", "emptied", "folder-gone"])
def test_a_deleted_original_stays_in_the_archive(isolated, projects, folder, how: str) -> None:
    path = conversation(projects)
    conversation(projects, SID2, project="-other")
    archive_once(isolated)
    before = copies(folder)
    if how == "emptied":
        path.write_bytes(b"")
    else:
        path.unlink()
        if how == "folder-gone":
            path.parent.rmdir()
    report = archive_once(isolated)
    assert (counts(report), report.only_in_archive) == ((0, 0, 1, 0), 1)
    assert copies(folder) == before


def test_a_deleted_archive_file_is_made_again(isolated, projects, folder) -> None:
    path = conversation(projects)
    archive_once(isolated)
    name = the_copy(folder)[0]
    (folder / f"{name}.zip").unlink()
    assert counts(archive_once(isolated)) == (0, 1, 0, 0)
    assert copies(folder) == {name: current(path)}


def test_a_damaged_archive_file_is_kept_and_replaced(isolated, projects, folder) -> None:
    """Nobody can tell what it held, so it isn't thrown away."""
    path = conversation(projects)
    archive_once(isolated)
    name = the_copy(folder)[0]
    (folder / f"{name}.zip").write_bytes(b"damaged")
    assert counts(archive_once(isolated)) == (0, 1, 0, 0)
    assert copies(folder) == {name: current(path)}
    assert (folder / f"{name} older-1.zip").read_bytes() == b"damaged"


def test_the_same_id_in_two_project_folders(isolated, projects, folder) -> None:
    """The archived one stays the original; the other is reported, never mixed in."""
    path = conversation(projects)
    archive_once(isolated)
    other = conversation(projects, project="-other", text="different", mtime_ms=FIRST_MS + 900_000)
    for _ in range(2):
        report = archive_once(isolated)
        assert counts(report) == (0, 0, 1, 1) and report.failed == [(SID[:8], "duplicate_id")]
    assert the_copy(folder)[1] == current(path)
    path.unlink()
    assert counts(archive_once(isolated)) == (0, 1, 0, 0)
    assert holds(folder, current(other)) and len(copies(folder)) == 2


def test_the_same_id_twice_and_none_archived_takes_the_newer(isolated, projects, folder) -> None:
    conversation(projects, project="-a")
    newer = conversation(projects, project="-b", text="newer", mtime_ms=FIRST_MS + 900_000)
    assert counts(archive_once(isolated)) == (1, 0, 0, 1)
    assert the_copy(folder)[1] == current(newer)


# ------------------------------------------------------------------ the state file (§3.3)


@pytest.mark.parametrize("state", ["missing", "empty", "cut", "not-json", "wrong-shape", "wrong-entry"])
def test_a_lost_state_is_rebuilt_without_copying_again(isolated, projects, folder, state: str) -> None:
    path = conversation(projects, beside=BESIDE)
    conversation(projects, SID2, cwd="/Users/USER/other/PROJ")
    archive_once(isolated)
    before = copies(folder)
    file = folder / archive.STATE_NAME
    good = file.read_bytes()
    if state == "missing":
        file.unlink()
    else:
        entry = json.loads(good)
        entry["conversations"][SID]["size"] = "big"
        file.write_bytes({"empty": b"", "cut": good[:-20], "not-json": b"\xff\x00", "wrong-shape": b"[]",
                          "wrong-entry": json.dumps(entry).encode()}[state])
    assert counts(archive_once(isolated)) == (0, 0, 2, 0)
    assert copies(folder) == before
    assert json.loads(file.read_bytes())["conversations"] == json.loads(good)["conversations"]
    grow(path)
    assert counts(archive_once(isolated)) == (0, 1, 1, 0)


def test_a_state_from_a_newer_version_is_refused(isolated, projects, folder) -> None:
    conversation(projects)
    archive_once(isolated)
    file = folder / archive.STATE_NAME
    newer = json.dumps({**json.loads(file.read_bytes()), "version": archive.VERSION + 1}).encode()
    file.write_bytes(newer)
    with pytest.raises(archive.ArchiveError, match="newer"):
        archive_once(isolated)
    assert file.read_bytes() == newer


def test_a_copy_the_state_doesn_t_know_is_recognised(isolated, projects, folder) -> None:
    """A run killed between putting a copy in place and saving the state."""
    path = conversation(projects)
    archive_once(isolated)
    old_state = (folder / archive.STATE_NAME).read_bytes()
    grow(path)
    conversation(projects, SID2)
    archive_once(isolated)
    (folder / archive.STATE_NAME).write_bytes(old_state)
    assert counts(archive_once(isolated)) == (0, 0, 2, 0)
    assert len(copies(folder)) == 2


def test_a_subfolder_the_user_renamed_is_followed(isolated, projects, folder) -> None:
    path = conversation(projects)
    archive_once(isolated)
    (folder / "proj").rename(folder / "My project")
    grow(path)
    assert counts(archive_once(isolated)) == (0, 1, 0, 0)
    name, files = the_copy(folder)
    assert name.startswith("My project/") and files == current(path)


def test_the_last_run_is_recorded(isolated, projects, folder) -> None:
    conversation(projects)
    archive_once(isolated)
    last = json.loads((folder / archive.STATE_NAME).read_bytes())["last_run"]
    assert (last["new"], last["updated"], last["unchanged"], last["failed"], last["stopped"]) == (1, 0, 0, 0, None)
    assert isinstance(last["finished_ms"], int)
