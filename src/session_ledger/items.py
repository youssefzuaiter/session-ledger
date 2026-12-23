"""Open items: what earlier wraps left open in a repository (docs/M3.md §3.1, §3.3).

An open item is a task labelled `open` or `failed` in its session's current wrap that no
later wrap has closed. This module only reads; `wrap save` writes the closings. `start-note`
loads it inside its 600 ms budget, so it imports nothing beyond the standard library and `db`.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from session_ledger import db

ITEM_ID_CHARS = 8
_ITEM_ID = re.compile(r"[0-9a-f]{8,32}")
ITEM_LABELS = ("open", "failed")
CLOSING_LABELS = ("verified", "confirmed_by_user", "dropped")  # a claim with any other label closes nothing (ND2)

# Conditions on `tasks t JOIN wraps w`, shared with the `tasks` command.
CURRENT_WRAP = """NOT EXISTS (SELECT 1 FROM wraps n WHERE n.session_id = w.session_id
                  AND (n.created_ms > w.created_ms OR (n.created_ms = w.created_ms AND n.id > w.id)))"""
IS_OPEN = f"""t.label IN ('open', 'failed')
  AND {CURRENT_WRAP}
  AND NOT EXISTS (SELECT 1 FROM closures c WHERE c.task_id = t.id)"""
# "The same repository" is M2's rule (docs/M2.md §3.1): equal `git_common_dir`, or equal
# `repo_root` when either side has no `git_common_dir`. A NULL never equals anything in SQL,
# so a folder outside git (both values NULL) matches nothing.
SAME_REPOSITORY = """(w.git_common_dir = :common
       OR ((w.git_common_dir IS NULL OR :common IS NULL) AND w.repo_root = :root))"""

_ITEMS_SQL = f"""
SELECT t.id, t.session_id, t.label, t.claim, t.note, t.evidence_ids_json, w.created_ms
FROM tasks t JOIN wraps w ON w.id = t.wrap_id
WHERE {IS_OPEN}
  AND {{where}}
ORDER BY w.created_ms DESC, w.id DESC, t.claim_index
"""
_OPEN_ITEMS_SQL = _ITEMS_SQL.format(where=SAME_REPOSITORY)
_SESSION_ITEMS_SQL = _ITEMS_SQL.format(where="w.session_id = :session")


class ItemIdError(ValueError):
    """An item id that names no single open item. `reason`: `format`, `no_match` or `ambiguous`."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class OpenItem:
    task_id: str
    session_id: str
    label: str  # "open" | "failed"
    claim: str
    note: str | None
    evidence_ids: tuple[str, ...]
    wrapped_ms: int  # when its wrap was saved

    @property
    def item_id(self) -> str:
        return self.task_id[:ITEM_ID_CHARS]


def open_items(conn: sqlite3.Connection, *, git_common_dir: str | None, repo_root: str | None) -> list[OpenItem]:
    """The repository's open items: newest wrap first, then in claim order.

    Raises `LedgerDBError` on any database failure, a ledger older than version 3 included.
    """
    return _items(conn, _OPEN_ITEMS_SQL, {"common": git_common_dir, "root": repo_root})


def session_items(conn: sqlite3.Connection, session_id: str) -> list[OpenItem]:
    """What this session's current wrap left open, in any folder: its next wrap replaces that one."""
    return _items(conn, _SESSION_ITEMS_SQL, {"session": session_id})


def _items(conn: sqlite3.Connection, sql: str, params: Mapping[str, str | None]) -> list[OpenItem]:
    with db.mapped():
        rows = conn.execute(sql, params).fetchall()
    return [
        OpenItem(task_id, session_id, label, claim, note, tuple(json.loads(evidence_ids)), wrapped_ms)
        for task_id, session_id, label, claim, note, evidence_ids, wrapped_ms in rows
    ]


def is_item_id(given: str) -> bool:
    """Whether `given` has the form of an item id: 8 to 32 lowercase hexadecimal characters."""
    return _ITEM_ID.fullmatch(given) is not None


def find_item(given: str, items: Sequence[OpenItem]) -> OpenItem:
    """The one item whose id starts with `given`; `ItemIdError` if there isn't exactly one."""
    if not is_item_id(given):
        raise ItemIdError("format", "an item id is 8 to 32 lowercase hexadecimal characters")
    found = [item for item in items if item.task_id.startswith(given)]
    if not found:
        raise ItemIdError("no_match", "no open item of this repository has this id; it may have been closed already")
    if len(found) > 1:
        raise ItemIdError("ambiguous", f"{len(found)} open items start with this id; give more characters")
    return found[0]


@dataclass(frozen=True)
class NamedItem:
    """A task that a pending wrap names in `closes`, as the ledger has it now."""

    task_id: str
    session_id: str
    label: str
    claim: str
    git_common_dir: str | None
    repo_root: str | None
    current: bool  # its session hasn't saved a newer wrap
    closed: bool

    @property
    def item_id(self) -> str:
        return self.task_id[:ITEM_ID_CHARS]


def named_item(conn: sqlite3.Connection, task_id: str) -> NamedItem | None:
    """The task with exactly this id, open or not; None if there is none."""
    with db.mapped():
        row = conn.execute(
            f"SELECT t.id, t.session_id, t.label, t.claim, w.git_common_dir, w.repo_root, {CURRENT_WRAP}, "
            "EXISTS (SELECT 1 FROM closures c WHERE c.task_id = t.id) "
            "FROM tasks t JOIN wraps w ON w.id = t.wrap_id WHERE t.id = ?", (task_id,)
        ).fetchone()
    return None if row is None else NamedItem(*row[:6], bool(row[6]), bool(row[7]))


@dataclass(frozen=True)
class Failure:
    """The check or answer that a `failed` item failed on."""

    kind: str  # the evidence row's kind, e.g. "check_command"
    target: str  # its check name, path, commit or question
    answer: str | None = None  # the user's answer, for `user_answer` only


def first_failure(conn: sqlite3.Connection, item: OpenItem) -> Failure | None:
    """The first evidence row linked to `item`, in the task's own order, whose result is `fail`."""
    for evidence_id in item.evidence_ids:
        with db.mapped():
            row = conn.execute(
                "SELECT kind, target, detail_json FROM evidence WHERE id = ? AND result = 'fail'", (evidence_id,)
            ).fetchone()
        if row is not None:
            kind, target, detail = row
            return Failure(kind, target, json.loads(detail).get("answer") if kind == "user_answer" else None)
    return None
