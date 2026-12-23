"""Raw rows in /wrap's tables and `closures`, for tests of the schema and of reading them.

Plain INSERTs with valid defaults, so a test can set any id, time or NULL. Tests of what
`/wrap` itself writes use `wrapdata.saved_wrap`, which goes through the real code.
"""

from __future__ import annotations

import sqlite3
from typing import Any


def _insert(conn: sqlite3.Connection, table: str, row: dict[str, Any]) -> None:
    conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})", list(row.values()))


def insert_wrap(conn: sqlite3.Connection, wrap_id: str = "w1", **over: Any) -> None:
    _insert(conn, "wraps", {
        "id": wrap_id, "session_id": "sess-a", "baseline_event_id": None, "baseline_quality": None,
        "repo_root": "/r", "git_common_dir": "/r/.git", "worktree_path": "/r", "head_sha": "b" * 40,
        "overlapping_json": "[]", "checks_status": "absent", "checks_sha256": None, "claim_count": 1,
        "verified_ms": 1, "tool_version": "test", "created_ms": 2, **over,
    })


def insert_evidence(conn: sqlite3.Connection, evidence_id: str = "e1", **over: Any) -> None:
    _insert(conn, "evidence", {
        "id": evidence_id, "wrap_id": "w1", "claim_index": 0, "kind": "file_changed", "target": "a.py",
        "result": "pass", "attribution": "this_session", "detail_json": "{}", "created_ms": 2, **over,
    })


def insert_task(conn: sqlite3.Connection, task_id: str = "t1", **over: Any) -> None:
    _insert(conn, "tasks", {
        "id": task_id, "wrap_id": "w1", "session_id": "sess-a", "repo_root": "/r", "claim_index": 0,
        "claim": "Changed a.py", "label": "verified", "evidence_ids_json": '["e1"]', "note": None,
        "created_ms": 2, **over,
    })


def insert_closure(conn: sqlite3.Connection, task_id: str = "t1", **over: Any) -> None:
    _insert(conn, "closures", {
        "task_id": task_id, "closed_by_task_id": "t2", "wrap_id": "w2", "created_ms": 3, **over,
    })
