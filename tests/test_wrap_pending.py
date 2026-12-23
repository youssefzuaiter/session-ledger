"""M2-CP-A: pending-file storage between `wrap verify` and `wrap save` (docs/M2.md MD8, §4.2)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from session_ledger import wrap
from session_ledger.config import WRAP_PENDING_MAX_AGE_MS, ensure_private_dir
from session_ledger.wrap import (
    PendingError,
    delete_pending,
    new_wrap_id,
    prune_pending,
    read_pending,
    stale_pending,
    write_pending,
)

NOW = 1_797_000_000_000
DAY = 24 * 60 * 60 * 1000


@pytest.fixture
def pending(isolated) -> Path:
    return isolated.paths.pending_dir


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def _age(path: Path, mtime_ms: int) -> None:
    os.utime(path, ns=(mtime_ms * 1_000_000, mtime_ms * 1_000_000), follow_symlinks=False)


def test_pending_dir_lives_in_the_data_dir(isolated) -> None:
    assert isolated.paths.pending_dir == isolated.paths.data_dir / "wraps-pending"
    assert WRAP_PENDING_MAX_AGE_MS == DAY


def test_new_wrap_ids_are_uuid4_hex() -> None:
    ids = {new_wrap_id() for _ in range(50)}
    assert len(ids) == 50
    assert all(wrap.WRAP_ID_RE.fullmatch(i) for i in ids)


def test_round_trip_with_private_modes_and_no_temp_left(pending: Path) -> None:
    wrap_id = new_wrap_id()
    data = {"session_id": "s", "claims": [{"text": "Changed ünïcode.py", "checks": []}], "n": 3}
    path = write_pending(pending, wrap_id, data)
    assert path == pending / f"{wrap_id}.json"
    assert read_pending(pending, wrap_id) == data
    assert (_mode(pending), _mode(path)) == (0o700, 0o600)
    assert sorted(p.name for p in pending.iterdir()) == [f"{wrap_id}.json"]


def test_the_file_is_0600_even_under_a_loose_umask(pending: Path) -> None:
    old = os.umask(0o000)
    try:
        path = write_pending(pending, new_wrap_id(), {"a": 1})
    finally:
        os.umask(old)
    assert _mode(path) == 0o600


def test_writing_again_replaces_the_file(pending: Path) -> None:
    wrap_id = new_wrap_id()
    write_pending(pending, wrap_id, {"v": 1})
    write_pending(pending, wrap_id, {"v": 2})
    assert read_pending(pending, wrap_id) == {"v": 2}
    assert len(list(pending.iterdir())) == 1


@pytest.mark.parametrize("bad", ["../x", "../" + "a" * 32, "A" * 32, "a" * 31, "a" * 33, "", "g" * 32, "a" * 31 + "/"])
def test_bad_wrap_ids_are_refused_before_any_path_is_built(pending: Path, bad: str) -> None:
    for call in (
        lambda: write_pending(pending, bad, {}),
        lambda: read_pending(pending, bad),
        lambda: delete_pending(pending, bad),
    ):
        with pytest.raises(PendingError, match="not a valid wrap id"):
            call()
    assert not pending.exists()


def test_a_missing_pending_wrap(pending: Path) -> None:
    with pytest.raises(PendingError, match="no pending wrap"):
        read_pending(pending, new_wrap_id())


def test_a_symlink_is_refused(pending: Path, tmp_path: Path) -> None:
    ensure_private_dir(pending)
    target = tmp_path / "elsewhere.json"
    target.write_text('{"planted": true}')
    wrap_id = new_wrap_id()
    (pending / f"{wrap_id}.json").symlink_to(target)
    with pytest.raises(PendingError, match="symbolic link"):
        read_pending(pending, wrap_id)


def test_a_directory_is_refused(pending: Path) -> None:
    wrap_id = new_wrap_id()
    (pending / f"{wrap_id}.json").mkdir(parents=True)
    with pytest.raises(PendingError):
        read_pending(pending, wrap_id)


@pytest.mark.parametrize(("content", "message"), [(b"{not json", "not valid JSON"), (b"\xff\xfe", "not valid JSON"), (b"[1, 2]", "not a JSON object")])
def test_corrupt_content_is_refused(pending: Path, content: bytes, message: str) -> None:
    ensure_private_dir(pending)
    wrap_id = new_wrap_id()
    (pending / f"{wrap_id}.json").write_bytes(content)
    with pytest.raises(PendingError, match=message):
        read_pending(pending, wrap_id)


def test_delete(pending: Path) -> None:
    wrap_id = new_wrap_id()
    write_pending(pending, wrap_id, {"a": 1})
    assert delete_pending(pending, wrap_id) is True
    assert delete_pending(pending, wrap_id) is False
    assert list(pending.iterdir()) == []


def test_unwritable_data_is_a_pending_error(pending: Path) -> None:
    with pytest.raises(PendingError):
        write_pending(pending, new_wrap_id(), {"bad": object()})
    assert list(pending.iterdir()) == []


def test_prune_removes_only_old_pending_and_temp_files(pending: Path, tmp_path: Path) -> None:
    old_id, fresh_id, edge_id = new_wrap_id(), new_wrap_id(), new_wrap_id()
    old = write_pending(pending, old_id, {"a": 1})
    fresh = write_pending(pending, fresh_id, {"a": 2})
    edge = write_pending(pending, edge_id, {"a": 3})
    stale_tmp = pending / ".tmp-0123"
    stale_tmp.write_text("half")
    other = pending / "notes.txt"
    other.write_text("not ours")
    planted = tmp_path / "planted.json"
    planted.write_text("{}")
    link = pending / f"{new_wrap_id()}.json"
    link.symlink_to(planted)
    for path in (old, stale_tmp, other):
        _age(path, NOW - DAY - 1)
    _age(link, NOW - DAY - 1)
    _age(edge, NOW - DAY)
    _age(fresh, NOW - 60_000)

    names = sorted(p.name for p in pending.iterdir())
    assert stale_pending(pending, NOW) == (4, 2)  # doctor (D-E3): the same rule as prune; removes nothing
    assert sorted(p.name for p in pending.iterdir()) == names
    assert prune_pending(pending, NOW) == 2
    assert stale_pending(pending, NOW) == (2, 0)
    assert sorted(p.name for p in pending.iterdir()) == sorted([fresh.name, edge.name, other.name, link.name])
    assert planted.exists()


def test_prune_without_a_pending_dir(pending: Path) -> None:
    assert prune_pending(pending, NOW) == 0
    assert stale_pending(pending, NOW) == (0, 0)
    assert not pending.exists()
