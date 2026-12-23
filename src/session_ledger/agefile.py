"""Running `age`, the one outside program of the backup (docs/M5.md §2, §3.3, §4.1, §4.2).

Only `backup` and `restore` import this. `age` gets what it locks through a pipe, and the
secret key too, so nothing readable is written. Its messages are never shown or logged,
and neither is any key.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple

from session_ledger import log

# A background job has no Homebrew in its PATH, so these come first.
PLACES = ("/opt/homebrew/bin", "/usr/local/bin")
PIECE = 1 << 20
TIMEOUT_S = 60.0  # and 1 s per MB

_BLOCK, _BLOCK_BYTES = 1 << 16, 16
_MAX_KEY_FILE_BYTES = 1 << 16
_LETTERS = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"  # of public and secret keys


class _Kind(NamedTuple):
    public: re.Pattern[str]
    header_bytes: int  # what `age` puts before the content, for one key
    secret_start: str  # the same in every key


# `age-keygen` makes the second kind since `age` 1.4. It should also withstand quantum computers.
_KINDS = (
    _Kind(re.compile(rf"age1[{_LETTERS}]{{58}}"), 184, "AGE-SECRET-KEY-"),
    _Kind(re.compile(rf"age1pq1[{_LETTERS}]{{1952}}"), 1643, "AGE-SECRET-KEY-PQ-"),
)
_SECRET_START = _KINDS[0].secret_start
_SECRET_CHARS = 59  # after the beginning, in both kinds
_TYPED_START = re.compile(r"(?:AGESECRETKEY)?(?:PQ(?=1))?")
# Also without its beginning, which a double-click leaves out.
_SECRET_RE = re.compile(rf"AGE-SECRET-KEY-|(?<![A-Z0-9])1[{_LETTERS}]{{58}}(?![A-Z0-9])", re.IGNORECASE)


class AgeError(Exception):
    """`age` or the key can't be used, or one file failed. The message is for the user; only `code` is logged."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


def find() -> Path | None:
    for place in (*PLACES, *os.get_exec_path()):
        program = Path(place) / "age"
        if program.is_file() and os.access(program, os.X_OK):
            return program
    return None


def encrypted_size(size: int, key: str) -> int:
    """The size `age` makes of `size` bytes with this public key: each started 64 KiB adds 16, at least once."""
    (header_bytes,) = [kind.header_bytes for kind in _KINDS if kind.public.fullmatch(key)]
    return size + header_bytes + _BLOCK_BYTES * max(1, -(-size // _BLOCK))


def timeout_s(size: int) -> float:
    return TIMEOUT_S + size / 1e6


# ------------------------------------------------------------------ the public key (§4.1)


def _new_pair(path: Path) -> str:
    """The command that makes a new pair and stores only the public key."""
    target = re.sub(r"([^\w@%+=:,./~-])", r"\\\1", log.shorten_home(str(path)))
    return f"make a pair of keys in the Terminal app with: age-keygen 2>/dev/null | tee /dev/tty | age-keygen -y > {target}"


def read_public_key(path: Path) -> str:
    """The one line of `backup.pub`. Raises AgeError, whose message never repeats what the file holds."""
    try:
        with open(path, "rb") as f:
            text = f.read(_MAX_KEY_FILE_BYTES).decode("utf-8", "replace")
    except FileNotFoundError:
        raise AgeError("no_key", f"there is no key yet, {path} is missing; {_new_pair(path)}") from None
    except OSError:
        raise AgeError("bad_key", f"{path} can't be read, so it isn't a public key") from None
    if _SECRET_RE.search(text):
        raise AgeError("secret_key", f"{path} holds a secret key, or part of one, which must not be stored on this Mac. "
                                     f"Delete that file, don't use that key any more, and {_new_pair(path)}")
    key = text.strip()
    if not any(kind.public.fullmatch(key) for kind in _KINDS):
        raise AgeError("bad_key", f"{path} isn't a public key, which is one line that begins with age1; {_new_pair(path)}")
    return key


# ------------------------------------------------------------------ encrypting (§3.3)


def _run(argv: list[str], size: int, *, stdout: int = subprocess.PIPE, **stdin: Any) -> bytes:
    try:
        done = subprocess.run(
            argv, shell=False, timeout=timeout_s(size), stdout=stdout, stderr=subprocess.PIPE, check=False, **stdin)
    except subprocess.TimeoutExpired:
        raise AgeError("age_timeout") from None
    except OSError:
        raise AgeError("age_failed") from None
    if done.returncode != 0:
        raise AgeError("age_failed")
    return done.stdout


def try_out(age: Path, key: str) -> None:
    """Encrypt nothing at all: shows whether the program works, accepts the key and follows the size rule."""
    if len(_run([str(age), "-r", key], 0, input=b"")) != encrypted_size(0, key):
        raise AgeError("wrong_size")


def encrypt(age: Path, key: str, source: BinaryIO, size: int, target: Path) -> str:
    """Encrypt the `size` bytes of `source` into the file `target`, and return their SHA-256.

    A thread writes into the pipe, because `age` must be read from at the same time.
    Raises AgeError, or what reading `source` raised.
    """
    digest = hashlib.sha256()
    failure: list[BaseException] = []
    read_end, write_end = os.pipe()

    def feed() -> None:
        try:
            with os.fdopen(write_end, "wb") as pipe:
                while piece := source.read(PIECE):
                    digest.update(piece)
                    pipe.write(piece)
        except BrokenPipeError:
            pass  # `age` stopped early; its exit code or the size shows it
        except BaseException as exc:
            failure.append(exc)

    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()
    try:
        _run([str(age), "-r", key, "-o", str(target)], size, stdin=read_end)
    finally:
        os.close(read_end)  # ends the thread if `age` didn't read everything
        feeder.join()
    if failure:
        raise failure[0]
    try:
        made = os.stat(target).st_size
    except FileNotFoundError:
        made = None
    if made != encrypted_size(size, key):
        raise AgeError("wrong_size")
    return digest.hexdigest()


# ------------------------------------------------------------------ the secret key (§4.2)


def _count(number: int, rest: str) -> str:
    return f"{number} character{'' if number == 1 else 's'} {rest}"


def _checksum_fits(chars: str, start: str) -> bool:
    """Whether the key's own checksum fits (Bech32, as `age` uses it). `chars` is the part after the beginning,
    `start`. The checksum covers both, so it fits for one kind of key only."""
    if len(chars) != _SECRET_CHARS or chars[0] != "1" or set(chars[1:].lower()) - set(_LETTERS):
        return False
    start = start.lower()
    values = [ord(c) >> 5 for c in start] + [0] + [ord(c) & 31 for c in start] + [_LETTERS.index(c) for c in chars[1:].lower()]
    check = 1
    for value in values:
        top = check >> 25
        check = (check & 0x1FFFFFF) << 5 ^ value
        for bit, factor in enumerate((0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)):
            if top >> bit & 1:
                check ^= factor
    return check == 1


def complete_secret_key(text: str) -> str:
    """The key as `age` wants it, from what was typed or pasted: spaces, small letters or a missing beginning
    don't matter. Raises AgeError with a sentence that says what is wrong and never repeats any of it."""
    typed = "".join(c for c in text.upper() if c.isalnum())
    for kind in _KINDS:
        if _checksum_fits(typed[-_SECRET_CHARS:], kind.secret_start):
            return kind.secret_start + typed[-_SECRET_CHARS:]
    chars = _TYPED_START.sub("", typed, count=1)
    if not typed:
        problem = "Nothing was entered."
    elif typed.startswith("AGE1"):
        problem = f"This is the public key. The secret one begins with {_SECRET_START}."
    elif len(chars) < _SECRET_CHARS:
        missing = _SECRET_CHARS - len(chars)
        problem = (f"This isn't a complete key: {_count(missing, 'is' if missing == 1 else 'are')} missing. "
                   "Select its whole line with a triple-click.")
    elif len(chars) > _SECRET_CHARS:
        problem = f"This is {_count(len(chars) - _SECRET_CHARS, 'longer than a key')}."
    elif never := set(chars[1:].lower()) - set(_LETTERS):
        problem = "This has a character that never occurs in a key."
        if never & set("bio"):
            problem += " There is no B, I or O in one: look for 8, L or 0 instead."
        elif "1" in never:
            problem += " There is only one 1, at the beginning: look for L instead."
    else:
        problem = "There is a typing mistake somewhere in this key."
    raise AgeError("bad_secret", problem)


# ------------------------------------------------------------------ opening (§4.2)


class Opened(NamedTuple):
    sha256: str
    size: int


def decrypt(age: Path, secret: str, source: Path, size: int, sink: Callable[[bytes], object]) -> Opened:
    """Open the file `source` of `size` bytes and give its content to `sink`, piece by piece.

    `sink` also gets what comes before a damaged place, so its result counts only if this returns.
    Raises AgeError, or what `sink` raised. `age` fails in the same way for a wrong key and for a damaged file.
    """
    digest = hashlib.sha256()
    total = 0
    failure: list[BaseException] = []
    read_end, write_end = os.pipe()

    def take() -> None:
        nonlocal total
        try:
            with os.fdopen(read_end, "rb") as pipe:
                while piece := pipe.read(PIECE):
                    digest.update(piece)
                    sink(piece)
                    total += len(piece)
        except BaseException as exc:
            failure.append(exc)  # the pipe is closed now, which ends `age`

    taker = threading.Thread(target=take, daemon=True)
    taker.start()
    stopped: AgeError | None = None
    try:
        _run([str(age), "-d", "-i", "-", str(source)], size, stdout=write_end, input=secret.encode("ascii") + b"\n")
    except AgeError as exc:
        stopped = exc
    finally:
        os.close(write_end)  # ends the thread
        taker.join()
    if failure or stopped:
        raise failure[0] if failure else stopped  # if `sink` failed, that is why `age` did too
    return Opened(digest.hexdigest(), total)
