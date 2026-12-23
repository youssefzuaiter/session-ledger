"""`session-ledger tasks` (docs/M2.md §4.4, D-D7): the claims `/wrap` saved, with their labels.

By default, the tasks of each session's latest wrap, newest wrap first; with `--open`, only the
open items (docs/M3.md §4.5). Read-only apart from the migration that opening the ledger runs.
Never imported by the hook path.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from session_ledger import db, gitsnap, log
from session_ledger.config import CLI_BUSY_TIMEOUT_MS, LIST_DEFAULT_LIMIT, resolve_paths
from session_ledger.deadline import Deadline, now_ms
from session_ledger.items import CURRENT_WRAP, IS_OPEN, ITEM_ID_CHARS, SAME_REPOSITORY
from session_ledger.listing import LABEL_SHOWN, iso_local, iso_utc, relative
from session_ledger.wrapctx import clean_text

EXIT_OK = 0
EXIT_FAILURE = 1
CLAIM_SHOWN = 70
RESULTS = ("pass", "fail", "error", "timeout", "skipped")
TASK_KEYS = ("task_id", "wrap_id", "session_id", "wrap_created_ms", "wrap_created_iso", "repo_root", "worktree_path",
             "claim_index", "claim", "label", "note", "evidence", "closed")
GIT_LIMIT_MS = 10_000


@dataclass(frozen=True)
class TaskFilters:
    session_prefix: str | None = None
    repo: str | None = None  # an absolute, resolved path
    labels: tuple[str, ...] = ()
    since_ms: int | None = None  # a duration: only wraps saved in the last `since_ms`
    limit: int = LIST_DEFAULT_LIMIT
    all_wraps: bool = False
    open_only: bool = False
    repository: tuple[str | None, str | None] | None = None  # only this one: (git_common_dir, repo_root)


@dataclass(frozen=True)
class TaskListing:
    tasks: list[dict[str, Any]]
    more: bool  # more tasks match than `limit`


def _inside(column: str) -> str:
    """SQL: the path `:repo` is `column` or lies under it."""
    return f"({column} = :repo OR substr(:repo, 1, length({column}) + 1) = {column} || '/')"


def _where(f: TaskFilters, now: int) -> tuple[str, dict[str, Any]]:
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if f.open_only:
        clauses.append(IS_OPEN)
    elif not f.all_wraps:
        clauses.append(CURRENT_WRAP)
    if f.repository is not None:
        clauses.append(SAME_REPOSITORY)
        params["common"], params["root"] = f.repository
    if f.session_prefix:
        clauses.append("substr(w.session_id, 1, length(:session)) = :session")
        params["session"] = f.session_prefix
    if f.since_ms is not None:
        clauses.append("w.created_ms >= :since")
        params["since"] = now - f.since_ms
    if f.labels:
        names = {f"label{i}": label for i, label in enumerate(f.labels)}
        clauses.append(f"t.label IN ({', '.join(f':{name}' for name in names)})")
        params.update(names)
    if f.repo:
        clauses.append(f"({_inside('t.repo_root')} OR {_inside('w.worktree_path')})")
        params["repo"] = f.repo
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def _rows(conn: sqlite3.Connection, sql: str, params: Sequence[Any] | Mapping[str, Any]) -> list[dict[str, Any]]:
    with db.mapped():
        cur = conn.execute(sql, params)
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]


def _evidence(conn: sqlite3.Connection, wrap_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    if not wrap_ids:
        return {}
    marks = ", ".join("?" for _ in wrap_ids)
    rows = _rows(conn, f"SELECT id, kind, target, result, attribution, detail_json FROM evidence "
                       f"WHERE wrap_id IN ({marks})", wrap_ids)
    return {r["id"]: {"id": r["id"], "kind": r["kind"], "target": r["target"], "result": r["result"],
                      "attribution": r["attribution"], "detail": json.loads(r["detail_json"])} for r in rows}


def query_tasks(conn: sqlite3.Connection, f: TaskFilters, now: int) -> TaskListing:
    where, params = _where(f, now)
    found = _rows(
        conn,
        "SELECT t.id AS task_id, t.wrap_id, t.session_id, w.created_ms AS wrap_created_ms, t.repo_root, "
        "w.worktree_path, t.claim_index, t.claim, t.label, t.note, t.evidence_ids_json, "
        "x.closed_by_task_id, x.wrap_id AS closed_wrap_id, x.created_ms AS closed_ms "
        f"FROM tasks t JOIN wraps w ON w.id = t.wrap_id LEFT JOIN closures x ON x.task_id = t.id{where} "
        "ORDER BY w.created_ms DESC, w.id DESC, t.claim_index LIMIT :limit",
        {**params, "limit": f.limit + 1},
    )
    more = len(found) > f.limit
    found = found[: f.limit]
    evidence = _evidence(conn, sorted({t["wrap_id"] for t in found}))
    tasks = []
    for t in found:
        ids = json.loads(t.pop("evidence_ids_json"))
        t["wrap_created_iso"] = iso_utc(t["wrap_created_ms"])
        t["evidence"] = [evidence[i] for i in ids if i in evidence]
        t["closed"] = None if t["closed_by_task_id"] is None else {
            "by_task_id": t["closed_by_task_id"], "wrap_id": t["closed_wrap_id"], "created_ms": t["closed_ms"],
            "created_iso": iso_utc(t["closed_ms"])}
        tasks.append({key: t[key] for key in TASK_KEYS})
    return TaskListing(tasks, more)


# ------------------------------------------------------------ output


def evidence_counts_text(rows: Sequence[Mapping[str, Any]]) -> str:
    """`2 pass, 1 skipped · 1 answer`, or `none`."""
    checks = [r for r in rows if r["kind"] != "user_answer"]
    answers = len(rows) - len(checks)
    parts = [", ".join(f"{n} {result}" for result in RESULTS if (n := sum(1 for r in checks if r["result"] == result)))]
    if answers:
        parts.append(f"{answers} answer" if answers == 1 else f"{answers} answers")
    return " · ".join(p for p in parts if p) or "none"


def _short(text: str) -> str:
    text = clean_text(text)
    return text if len(text) <= CLAIM_SHOWN else text[: CLAIM_SHOWN - 1] + "…"


_HEADERS = ("SESSION", "WRAPPED", "LABEL", "CLAIM", "EVIDENCE")


def format_text(listing: TaskListing, now: int, *, items: bool = False) -> str:
    """The table; `items` adds the item ids that `/wrap` can close."""
    if not listing.tasks:
        return "no tasks match\n"
    rows = [_HEADERS]
    for t in listing.tasks:
        rows.append((
            t["session_id"][:8],
            f"{relative(now, t['wrap_created_ms'])}  {iso_local(t['wrap_created_ms'])}",
            LABEL_SHOWN.get(t["label"], t["label"]) + (" (closed)" if t["closed"] else ""),
            _short(t["claim"]),
            evidence_counts_text(t["evidence"]),
        ))
    if items:
        ids = ["ITEM", *(t["task_id"][:ITEM_ID_CHARS] for t in listing.tasks)]
        rows = [(item, *row) for item, row in zip(ids, rows, strict=True)]
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(cell.ljust(w) for cell, w in zip(r, widths)).rstrip() for r in rows]
    if listing.more:
        lines.append(f"more tasks match; showing the newest {len(listing.tasks)} (--limit)")
    return "\n".join(lines) + "\n"


def format_json(listing: TaskListing, now: int) -> str:
    return json.dumps({"generated_ms": now, "more": listing.more, "tasks": listing.tasks}, indent=2,
                      ensure_ascii=False) + "\n"


# ------------------------------------------------------------ CLI


def _fail(message: str, logged: str | None = None) -> int:
    clean = log.shorten_home(message)
    log.error("tasks_failed", clean if logged is None else logged)
    sys.stderr.write(f"session-ledger tasks: {clean}\n")
    return EXIT_FAILURE


def main(opts: Any) -> int:
    """`session-ledger tasks` (parsed by cli.build_parser). Exit 0, or 1 on a database failure."""
    paths = resolve_paths(data_dir=opts.data_dir, db=opts.db)
    log.configure(paths.log, "tasks")
    now = now_ms()
    repo = os.path.realpath(os.path.expanduser(opts.repo)) if opts.repo else None
    repository = None
    if opts.open and repo is not None:  # the note's rule, so the two lists match from any worktree
        place = gitsnap.locate(Path(repo), Deadline(GIT_LIMIT_MS), GIT_LIMIT_MS)
        if place.is_git_repo is None:
            return _fail(f"cannot tell which repository {repo} is in: git failed", logged="git failed for --repo")
        repository, repo = (place.git_common_dir, place.repo_root), None
    f = TaskFilters(opts.session, repo, tuple(opts.label or ()), opts.since, opts.limit, opts.all_wraps, opts.open,
                    repository)
    try:
        conn = db.connect(paths.db, busy_timeout_ms=CLI_BUSY_TIMEOUT_MS)
    except db.SchemaTooNewError as exc:
        return _fail(f"database refused, schema too new ({exc}); nothing read")
    except db.LedgerDBError as exc:
        return _fail(f"cannot open database {paths.db}: {exc}")
    try:
        listing = query_tasks(conn, f, now)
    except db.LedgerDBError as exc:
        return _fail(f"database error: {exc}")
    finally:
        conn.close()
    sys.stdout.write(format_json(listing, now) if opts.json else format_text(listing, now, items=opts.open))
    return EXIT_OK
