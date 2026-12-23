"""Pending wraps and saved wraps for the `wrap save`, `tasks` and `list` tests (docs/M2.md §3.2, §4.3).

`make_pending` builds the document `wrap verify` writes; `saved_wrap` saves one through the
real `plan_save` and `write_wrap`, so the tasks and list tests read rows written the real way.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from session_ledger import __version__
from session_ledger.wrap import SavePlan, load_pending_wrap, parse_decisions, plan_save, write_wrap

SID = "6a1175e6-5dda-42a6-bbc2-eb269d8f4ef0"
T_VERIFY = 1_797_000_000_000

_DETAIL = {
    "file_exists": {"exists": True},
    "file_created": {"in_baseline_commit": False, "dirty_at_baseline": False, "exists_now": True,
                     "born_before_baseline": False},
    "file_changed": {"status": "M", "dirty_at_baseline": False, "overlapping": []},
    "commit": {"sha": "c" * 40, "subject": "A commit", "after_baseline": True},
    "check_command": {"argv": ["python3", "-c", "pass"], "exit_code": 0, "duration_ms": 12, "timed_out": False,
                      "output_tail": ""},
}


def ev(kind: str = "file_changed", target: str = "README", result: str = "pass",
       attribution: str = "this_session", *, summary: str | None = None, reasons: Sequence[str] = (),
       detail: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """One evidence row as `wrap verify` writes it; `claims` and `claim_index` are filled by make_pending."""
    if kind == "file_exists":
        attribution = "n/a" if attribution == "this_session" else attribution
    return {
        "id": uuid.uuid4().hex,
        "kind": kind,
        "target": target,
        "result": result,
        "attribution": attribution,
        "attribution_reasons": list(reasons),
        "detail": dict(_DETAIL[kind] if detail is None else detail),
        "summary": summary if summary is not None else f"{kind} {result}",
        "created_ms": T_VERIFY,
    }


def make_pending(claims: Sequence[tuple[str, Sequence[Mapping[str, Any]]]], *, wrap_id: str | None = None,
                 session_id: str = SID, baseline_event_id: str | None = None, repo_root: str | None = "/r",
                 worktree_path: str | None = "/r", changes: Sequence[Mapping[str, Any]] | None = (),
                 overlapping: Sequence[Mapping[str, Any]] = (), attribution: tuple[str, Sequence[str]] =
                 ("this_session", ()), checks_status: str = "absent", verified_ms: int = T_VERIFY) -> dict[str, Any]:
    """A pending wrap with `claims` = [(text, [row, …]), …]; a row object given to two claims is one shared row."""
    evidence: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    out_claims = []
    for i, (text, rows) in enumerate(claims):
        ids = []
        for row in rows:
            if row["id"] not in by_id:
                stored = {**row, "claims": [i]}
                by_id[row["id"]] = stored
                evidence.append(stored)
            elif i not in by_id[row["id"]]["claims"]:
                by_id[row["id"]]["claims"].append(i)
            if row["id"] not in ids:
                ids.append(row["id"])
        out_claims.append({"claim_index": i, "text": text, "evidence_ids": ids})
    for row in evidence:
        row["claim_index"] = row["claims"][0] if len(row["claims"]) == 1 else None
    return {
        "format": 1,
        "wrap_id": wrap_id or uuid.uuid4().hex,
        "session_id": session_id,
        "verified_ms": verified_ms,
        "tool_version": __version__,
        "baseline": None if baseline_event_id is None else
        {"event_id": baseline_event_id, "quality": "complete", "occurred_ms": verified_ms - 60_000},
        "repo_root": repo_root,
        "git_common_dir": None if repo_root is None else f"{repo_root}/.git",
        "worktree_path": worktree_path,
        "head_sha": "d" * 40,
        "overlapping": [dict(o) for o in overlapping],
        "attribution": {"value": attribution[0], "reasons": list(attribution[1])},
        "checks": {"status": checks_status, "sha256": None, "problem": None},
        "claims": out_claims,
        "evidence": evidence,
        "changes": None if changes is None else [dict(c) for c in changes],
    }


def decisions(tasks: Sequence[Mapping[str, Any]], answers: Sequence[Mapping[str, Any]] | None = None) -> bytes:
    doc: dict[str, Any] = {"tasks": [dict(t) for t in tasks]}
    if answers is not None:
        doc["answers"] = [dict(a) for a in answers]
    return json.dumps(doc).encode()


def labels(*names: str) -> list[dict[str, Any]]:
    return [{"claim_index": i, "label": name} for i, name in enumerate(names)]


def plan_for(doc: Mapping[str, Any], raw: bytes, *, session_id: str = SID, now: int = T_VERIFY + 5_000) -> SavePlan:
    return plan_save(load_pending_wrap(json.loads(json.dumps(doc)), doc["wrap_id"]), parse_decisions(raw),
                     session_id, now)


def saved_wrap(conn: sqlite3.Connection, claims: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
               task_labels: Sequence[str], *, answers: Sequence[Mapping[str, Any]] | None = None,
               created_ms: int = T_VERIFY + 5_000, **pending: Any) -> SavePlan:
    """Save one wrap through the real code path and return its plan."""
    doc = make_pending(claims, verified_ms=created_ms - 5_000, **pending)
    plan = plan_for(doc, decisions(labels(*task_labels), answers), session_id=doc["session_id"], now=created_ms)
    write_wrap(conn, plan)
    return plan


def row_counts(conn: sqlite3.Connection) -> tuple[int, int, int]:
    return tuple(conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("wraps", "evidence", "tasks"))
