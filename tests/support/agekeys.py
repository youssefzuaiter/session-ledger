"""Throwaway keys and the real `age` for the backup tests (docs/M5.md §7).

There are two kinds of key: `age-keygen` made the old one until 1.3 and makes the new one, which should also withstand
quantum computers, since 1.4. The tests make both themselves, so they don't depend on the installed version.
Without `age` these tests fail; they are never skipped.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

import pytest

from session_ledger import agefile

HEADER = b"age-encryption.org/v1\n"
STARTS = {"old": "AGE-SECRET-KEY-", "new": "AGE-SECRET-KEY-PQ-"}
_LETTERS = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


@dataclass(frozen=True)
class Keys:
    public: str
    secret: str = field(repr=False)

    @property
    def body(self) -> str:
        """The part that is secret: everything after the beginning and its 1."""
        return self.secret[-58:]


def age() -> Path:
    found = agefile.find()
    assert found is not None, "these tests need the program age: brew install age"
    return found


def _run(argv: list[str], data: bytes | None = None) -> bytes:
    done = subprocess.run(argv, input=data, capture_output=True, timeout=60, shell=False, check=False)
    assert done.returncode == 0, "age failed"
    return done.stdout


def _bech32(start: str, data: bytes) -> str:
    """How both kinds of secret key are written (BIP 173, without its limit for the length)."""
    bits = "".join(f"{byte:08b}" for byte in data)
    values = [int(bits[i:i + 5].ljust(5, "0"), 2) for i in range(0, len(bits), 5)]
    check = 1
    for value in [ord(c) >> 5 for c in start] + [0] + [ord(c) & 31 for c in start] + values + [0] * 6:
        top, check = check >> 25, (check & 0x1FFFFFF) << 5 ^ value
        for bit, factor in enumerate((0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)):
            check ^= factor if top >> bit & 1 else 0
    values += [(check ^ 1) >> 5 * (5 - i) & 31 for i in range(6)]
    return start + "1" + "".join(_LETTERS[value] for value in values)


def new_keys(kind: str) -> Keys:
    secret = _bech32(STARTS[kind].lower(), os.urandom(32)).upper()
    return Keys(_run([str(age().with_name("age-keygen")), "-y"], secret.encode()).decode().strip(), secret)


class _Now:
    kind = other = "new"


def _use(request: pytest.FixtureRequest) -> Iterator[str]:
    _Now.kind, _, other = request.param.partition(" to ")
    _Now.other = other or _Now.kind
    yield _Now.kind
    _Now.kind = _Now.other = "new"


# A test file that imports one of these runs each of its tests with both kinds of key. The second one adds
# the change from the old kind to the new one: then `other_keys` are of the new kind.
both_kinds = pytest.fixture(_use, autouse=True, params=["old", "new"], name="both_kinds")
both_kinds_and_a_change = pytest.fixture(_use, autouse=True, params=["old", "new", "old to new"], name="both_kinds")


@cache
def _pair(kind: str, which: int) -> Keys:
    return new_keys(kind)


def keys() -> Keys:
    """One pair of each kind for the whole run."""
    return _pair(_Now.kind, 1)


def other_keys() -> Keys:
    return _pair(_Now.other, 2)


def opens(path: Path, pair: Keys | None = None) -> bytes | None:
    """What an encrypted file holds, or None if this key doesn't open it."""
    done = subprocess.run(
        [str(age()), "-d", "-i", "-", str(path)], input=(pair or keys()).secret.encode(), capture_output=True,
        timeout=60, shell=False, check=False,
    )
    return done.stdout if done.returncode == 0 else None


def fake_age(folder: Path, script: str) -> Path:
    """A shell script in the place of `age`. It is called as `age -r KEY -o FILE`, or `age -r KEY` by `try_out`."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "age"
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(0o700)
    return path
