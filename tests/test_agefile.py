"""M5-CP-A: running `age` (docs/M5.md §2, §3.3, §4.1, §7)."""

from __future__ import annotations

import hashlib
import io
import os
import stat
import threading
import time
from pathlib import Path

import pytest
from agekeys import HEADER, age, both_kinds, fake_age, keys, opens, other_keys  # noqa: F401

from session_ledger import agefile

BLOCK = 65536


def locked(isolated, data: bytes, program: Path | None = None, size: int | None = None) -> Path:
    target = isolated.root / "out.age"
    sha = agefile.encrypt(program or age(), keys().public, io.BytesIO(data), len(data) if size is None else size, target)
    assert sha == hashlib.sha256(data).hexdigest()
    return target


# ------------------------------------------------------------------ there and back


@pytest.mark.parametrize("size", [0, 1, BLOCK - 1, BLOCK, BLOCK + 1, 3 * BLOCK, 3 * BLOCK + 7, 5_000_000])
def test_there_and_back_with_the_expected_size(isolated, size: int) -> None:
    data = os.urandom(size)
    target = locked(isolated, data)
    assert target.stat().st_size == agefile.encrypted_size(size, keys().public)
    assert target.read_bytes().startswith(HEADER)
    assert opens(target) == data


@pytest.mark.parametrize(("size", "more"), [(0, 16), (1, 16), (BLOCK, 16), (BLOCK + 1, 32)])
def test_the_size_rule(both_kinds: str, size: int, more: int) -> None:
    """docs/M5.md §3.3: 184 more, or 1,643 with the new kind of key, and 16 for each started 64 KiB, at least once."""
    assert agefile.encrypted_size(size, keys().public) == size + {"old": 184, "new": 1643}[both_kinds] + more


def test_a_private_file_stays_private(isolated) -> None:
    target = isolated.root / "out.age"
    os.close(os.open(target, os.O_CREAT | os.O_EXCL, 0o600))
    os.umask(0o022)
    agefile.encrypt(age(), keys().public, io.BytesIO(b"x"), 1, target)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600 and opens(target) == b"x"


def test_no_pipe_or_thread_stays_behind(isolated) -> None:
    before, threads = len(os.listdir("/dev/fd")), threading.active_count()
    for script in (None, "exit 1", "exit 0"):
        (isolated.root / "out.age").unlink(missing_ok=True)
        program = None if script is None else fake_age(isolated.root / "bin", script)
        try:
            locked(isolated, b"x" * 3_000_000, program)
        except agefile.AgeError:
            pass
    assert (len(os.listdir("/dev/fd")), threading.active_count()) == (before, threads)


# ------------------------------------------------------------------ when it goes wrong


@pytest.mark.parametrize(
    ("script", "code"),
    [
        ("echo PRIVATE-MESSAGE >&2; exit 1", "age_failed"),  # doesn't read its input: the pipe breaks
        ("cat >/dev/null; exit 3", "age_failed"),
        ("cat >/dev/null; kill -9 $$", "age_failed"),
        ("exit 0", "wrong_size"),
        ('cat >/dev/null; printf short >"$4"', "wrong_size"),
        ('cat >"$4"', "wrong_size"),  # not encrypted at all
    ],
)
def test_a_failing_age(isolated, script: str, code: str) -> None:
    with pytest.raises(agefile.AgeError) as info:
        locked(isolated, b"x" * 2_000_000, fake_age(isolated.root / "bin", script))
    assert info.value.code == code
    assert "PRIVATE" not in str(info.value)


def test_a_slow_age_is_stopped(isolated, monkeypatch) -> None:
    monkeypatch.setattr(agefile, "TIMEOUT_S", 0.3)
    started = time.monotonic()
    with pytest.raises(agefile.AgeError) as info:
        locked(isolated, b"x" * 100_000, fake_age(isolated.root / "bin", "exec sleep 60"))
    assert info.value.code == "age_timeout" and time.monotonic() - started < 10


def test_more_time_for_a_bigger_file() -> None:
    assert (agefile.timeout_s(0), agefile.timeout_s(100_000_000)) == (60, 160)


def test_a_program_that_can_t_be_started(isolated) -> None:
    program = fake_age(isolated.root / "bin", "exit 0")
    program.chmod(0o600)
    with pytest.raises(agefile.AgeError) as info:
        locked(isolated, b"x", program)
    assert info.value.code == "age_failed"


def test_an_input_that_can_t_be_read(isolated) -> None:
    class Broken(io.BytesIO):
        def read(self, n: int | None = -1) -> bytes:
            if self.tell():
                raise OSError(5, "input/output error")
            return super().read(n)

    with pytest.raises(OSError):
        agefile.encrypt(age(), keys().public, Broken(b"x" * 3_000_000), 3_000_000, isolated.root / "out.age")


def test_an_input_of_another_size_than_announced(isolated) -> None:
    with pytest.raises(agefile.AgeError) as info:
        locked(isolated, b"x" * 10, size=11)
    assert info.value.code == "wrong_size"


# ------------------------------------------------------------------ finding it


def test_where_age_is_looked_for(isolated, monkeypatch) -> None:
    """A background job has no Homebrew in its PATH (docs/M5.md §2)."""
    assert agefile.PLACES == ("/opt/homebrew/bin", "/usr/local/bin")
    first, second, on_path = (isolated.root / name for name in ("a", "b", "c"))
    monkeypatch.setattr(agefile, "PLACES", (str(first), str(second)))
    monkeypatch.setenv("PATH", str(on_path))
    assert agefile.find() is None
    for folder in (on_path, second, first):
        program = fake_age(folder, "exit 0")
        assert agefile.find() == program
    (first / "age").chmod(0o600)
    assert agefile.find() == second / "age"


def test_trying_it_out(isolated) -> None:
    agefile.try_out(age(), keys().public)
    bad_key = keys().public[:-1] + ("q" if keys().public[-1] != "q" else "p")
    assert len(bad_key) == len(keys().public)
    for program, key in (
        (age(), bad_key), (fake_age(isolated.root / "1", "exit 1"), keys().public),
        (fake_age(isolated.root / "2", "echo x"), keys().public),
    ):
        with pytest.raises(agefile.AgeError):
            agefile.try_out(program, key)


# ------------------------------------------------------------------ opening


def unlocked(source: Path, program: Path | None = None, secret: str | None = None) -> bytes:
    pieces: list[bytes] = []
    found = agefile.decrypt(program or age(), secret or keys().secret, source, source.stat().st_size, pieces.append)
    data = b"".join(pieces)
    assert found == (hashlib.sha256(data).hexdigest(), len(data))
    return data


@pytest.mark.parametrize("size", [0, 1, BLOCK - 1, BLOCK, BLOCK + 1, 3 * BLOCK, 5_000_000])
def test_opened_again(isolated, size: int) -> None:
    data = os.urandom(size)
    assert unlocked(locked(isolated, data)) == data


def test_in_pieces(isolated) -> None:
    sizes: list[int] = []
    source = locked(isolated, b"x" * 3_500_000)
    agefile.decrypt(age(), keys().secret, source, 0, lambda piece: sizes.append(len(piece)))
    assert max(sizes) <= agefile.PIECE and sum(sizes) == 3_500_000


def _spoil(path: Path, how: str) -> None:
    data = bytearray(path.read_bytes())
    if how == "one byte":
        data[len(data) // 2] ^= 1
    elif how == "the beginning":
        data[60] ^= 1
    elif how == "cut off":
        data = data[:-1000]
    elif how == "cut at a block":
        data = data[: agefile.encrypted_size(2 * BLOCK, keys().public)]
    elif how == "longer":
        data += b"x"
    path.write_bytes(data if how != "not age" else b"hello")


@pytest.mark.parametrize("how", ["one byte", "the beginning", "cut off", "cut at a block", "longer", "not age"])
def test_a_damaged_file_doesn_t_open(isolated, how: str) -> None:
    source = locked(isolated, os.urandom(300_000))
    _spoil(source, how)
    with pytest.raises(agefile.AgeError) as info:
        unlocked(source)
    assert info.value.code == "age_failed" and str(info.value) == "age_failed"


def test_another_key_doesn_t_open_it(isolated) -> None:
    with pytest.raises(agefile.AgeError) as info:
        unlocked(locked(isolated, b"x"), secret=other_keys().secret)
    assert info.value.code == "age_failed"


def test_the_secret_key_goes_through_a_pipe(isolated) -> None:
    """Not as an argument or a variable, which other programs can see."""
    seen = isolated.root / "seen"
    program = fake_age(isolated.root / "bin", f'{{ echo "$@"; env; }} > {seen}; read -r key; [ -n "$key" ] && printf ok')
    assert unlocked(locked(isolated, b"x"), program) == b"ok"
    text = seen.read_text()
    assert "-d -i - " in text and keys().secret[15:] not in text


def test_what_takes_the_content_can_fail(isolated) -> None:
    """As with a full disk. That is what counts, not that `age` then can't write."""
    def full(piece: bytes) -> None:
        raise OSError(28, "No space left on device")

    source = locked(isolated, b"x" * 5_000_000)
    with pytest.raises(OSError) as info:
        agefile.decrypt(age(), keys().secret, source, 5_000_000, full)
    assert info.value.errno == 28


def test_a_slow_age_is_stopped_while_opening(isolated, monkeypatch) -> None:
    monkeypatch.setattr(agefile, "TIMEOUT_S", 0.3)
    source, started = locked(isolated, b"x"), time.monotonic()
    with pytest.raises(agefile.AgeError) as info:
        unlocked(source, fake_age(isolated.root / "bin", "exec sleep 30"))
    assert info.value.code == "age_timeout" and time.monotonic() - started < 10


def test_no_pipe_or_thread_stays_behind_after_opening(isolated) -> None:
    source = locked(isolated, b"x" * 3_000_000)
    before, threads = len(os.listdir("/dev/fd")), threading.active_count()
    for program in (None, fake_age(isolated.root / "bin", "exit 1"), isolated.root / "missing"):
        try:
            unlocked(source, program)
        except agefile.AgeError:
            pass
    assert len(os.listdir("/dev/fd")) == before and threading.active_count() == threads


# ------------------------------------------------------------------ the public key


def key_file(isolated, text: str | bytes) -> Path:
    path = isolated.root / "backup.pub"
    path.write_bytes(text.encode() if isinstance(text, str) else text)
    return path


@pytest.mark.parametrize("end", ["\n", "", "\r\n", " \n\n"])
def test_the_public_key_is_one_line(isolated, end: str) -> None:
    assert agefile.read_public_key(key_file(isolated, keys().public + end)) == keys().public


def test_no_key_yet(isolated) -> None:
    with pytest.raises(agefile.AgeError) as info:
        agefile.read_public_key(isolated.home / "Library" / "Application Support" / "session-ledger" / "backup.pub")
    assert info.value.code == "no_key"
    assert ("age-keygen 2>/dev/null | tee /dev/tty | age-keygen -y > "
            "~/Library/Application\\ Support/session-ledger/backup.pub") in str(info.value)


def _secret_text(name: str) -> str:
    secret = keys().secret
    return {
        "alone": secret + "\n",
        "what-age-keygen-writes": f"# created: today\n# public key: {keys().public}\n{secret}\n",
        "small-letters": secret.lower(),
        "without-its-beginning": secret[-59:],
        "beside-the-public-key": f"{keys().public} {secret}",
        "cut-off": secret[:40],
    }[name]


@pytest.mark.parametrize(
    "name", ["alone", "what-age-keygen-writes", "small-letters", "without-its-beginning", "beside-the-public-key", "cut-off"],
)
def test_a_secret_key_is_refused_without_repeating_it(isolated, name: str) -> None:
    with pytest.raises(agefile.AgeError) as info:
        agefile.read_public_key(key_file(isolated, _secret_text(name)))
    assert info.value.code == "secret_key"
    message = str(info.value)
    assert "Delete" in message and "age-keygen -y >" in message
    body = keys().body
    assert not any(body[i:i + 6].lower() in message.lower() for i in range(len(body) - 5))


@pytest.mark.parametrize(
    "text",
    ["", "\n", "hello", "age1", "age1short", "AGE1" + "q" * 58, "age1" + "b" * 58, "age1" + "q" * 59, "age1pq1" + "q" * 60,
     "age1pq1" + "q" * 1951, "age1pq1" + "q" * 1953, "age1pq1" + "b" * 1952, "age1" + "q" * 1955, "AGE1PQ1" + "q" * 1952,
     "ssh-ed25519 AAAA", b"\xff\xfe\x00", "x" * 100_000],
)
def test_anything_else_isn_t_a_public_key(isolated, text: str | bytes) -> None:
    with pytest.raises(agefile.AgeError) as info:
        agefile.read_public_key(key_file(isolated, text))
    assert info.value.code == "bad_key" and "isn't a public key" in str(info.value)
    assert "xxx" not in str(info.value) and "qqq" not in str(info.value)


def test_two_public_keys_are_refused(isolated) -> None:
    with pytest.raises(agefile.AgeError) as info:
        agefile.read_public_key(key_file(isolated, f"{keys().public}\n{keys().public}\n"))
    assert info.value.code == "bad_key"


def test_a_key_file_that_can_t_be_read(isolated) -> None:
    folder = isolated.root / "backup.pub"
    folder.mkdir()
    with pytest.raises(agefile.AgeError) as info:
        agefile.read_public_key(folder)
    assert info.value.code == "bad_key"
