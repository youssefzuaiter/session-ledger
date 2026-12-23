"""Helpers for the `restore` tests (docs/M5.md §4.2, §7).

Every run goes through `restore_once` or `restore_cli`, which fail the test if the run
changed the backup, the archive or the ledger, or wrote readable content anywhere but
into the target folder.
"""

from __future__ import annotations

import io
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from agekeys import Keys, age, keys
from backups import LIST, Line, readable_outside, the_list, untouched
from conversations import fingerprint
from terminal import Shown, in_terminal

from session_ledger import agefile, backup, restore
from session_ledger.config import resolve_paths


class Typed:
    """In place of the terminal."""

    def __init__(self, *answers: str) -> None:
        self.answers, self.said = list(answers), []

    def __enter__(self) -> Typed:
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def ask(self) -> str:
        assert self.answers, "asked more often than expected"
        return self.answers.pop(0)

    def say(self, text: str) -> None:
        self.said.append(text)


def _checked(isolated: Any, folder: Path, target: Path | None, run: Callable[[], Any]) -> Any:
    before, earlier = (untouched(isolated), fingerprint(folder)), readable_outside(isolated)
    result = run()
    assert (untouched(isolated), fingerprint(folder)) == before, "the backup, the archive or the ledger was changed"
    new = [isolated.root / name for name in readable_outside(isolated) if name not in earlier]
    assert all(target is not None and path.is_relative_to(target) for path in new), "readable content outside the target"
    return result


def restore_once(
    isolated: Any, to: Path | None = None, *, pair: Keys | None = None, source: Path | None = None, typed: Typed | None = None
) -> restore.Report:
    typed = typed or Typed((pair or keys()).secret)
    return _checked(isolated, source or isolated.paths.backup_dir, to, lambda: restore.run(
        resolve_paths(), isolated.home, lambda: typed, to=to, source=source))


def restore_cli(
    isolated: Any, args: Sequence[str], answers: Sequence[str] | None = None, *, target: Path | None = None,
    folder: Path | None = None, **options: Any,
) -> Shown:
    answers = [f"{keys().secret}\r"] if answers is None else answers
    return _checked(isolated, folder or isolated.paths.backup_dir, target,
                    lambda: in_terminal(["restore", *args], answers, **options))


def kinds(report: restore.Report) -> dict[str, int]:
    return dict(Counter(kind for kind, _path in report.problems))


def restored(target: Path) -> dict[str, bytes]:
    return {str(p.relative_to(target)): p.read_bytes() for p in target.rglob("*") if p.is_file()}


def lock(path: Path, data: bytes, pair: Keys | None = None) -> None:
    """Make an encrypted file by hand."""
    path.unlink(missing_ok=True)
    agefile.encrypt(age(), (pair or keys()).public, io.BytesIO(data), len(data), path)


def change_list(isolated: Any, change: Callable[[dict[str, Line]], object], pair: Keys | None = None) -> None:
    """Replace the list by a changed one, as someone could who has the public key."""
    lines = the_list(isolated, pair)
    lines = change(lines) or lines
    lock(isolated.paths.backup_dir / LIST, "".join("\t".join(line) + "\n" for line in lines.values()).encode(), pair)


def spoil(path: Path, at: int | None = None) -> None:
    data = bytearray(path.read_bytes())
    data[len(data) // 2 if at is None else at] ^= 1
    path.write_bytes(data)


__all__ = [name for name in globals() if not name.startswith("_")] + ["backup"]
