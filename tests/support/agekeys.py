"""Throwaway keys and the real `age` for the backup tests (docs/M5.md §7).

Without `age` these tests fail; they are never skipped.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from session_ledger import agefile

HEADER = b"age-encryption.org/v1\n"


@dataclass(frozen=True)
class Keys:
    public: str
    secret: str = field(repr=False)


def age() -> Path:
    found = agefile.find()
    assert found is not None, "these tests need the program age: brew install age"
    return found


def _run(argv: list[str], data: bytes | None = None) -> bytes:
    done = subprocess.run(argv, input=data, capture_output=True, timeout=60, shell=False, check=False)
    assert done.returncode == 0, "age failed"
    return done.stdout


def new_keys() -> Keys:
    secret = _run([str(age().with_name("age-keygen"))]).decode().split("\n")[2]
    public = _run([str(age().with_name("age-keygen")), "-y"], secret.encode()).decode().strip()
    return Keys(public, secret)


@cache
def keys() -> Keys:
    """One pair for the whole run."""
    return new_keys()


@cache
def other_keys() -> Keys:
    return new_keys()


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
