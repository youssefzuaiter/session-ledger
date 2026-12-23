"""Schema and migrations (docs/M1.md §3.2; docs/M2.md §3.2 for version 2; docs/M3.md §3.2 for version 3).

Statements are kept separate and executed one by one inside an explicit
transaction. `executescript` is never used: it commits on its own.
"""

from __future__ import annotations

SCHEMA_VERSION = 3

V1_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS events (
      id                   TEXT PRIMARY KEY,
      session_id           TEXT NOT NULL,
      event_type           TEXT NOT NULL CHECK (event_type IN
                             ('session_start','session_end','reconcile_discovered')),
      source               TEXT,
      end_reason           TEXT,
      occurred_ms          INTEGER NOT NULL,
      capture_quality      TEXT NOT NULL CHECK (capture_quality IN ('complete','partial')),
      missing_fields_json  TEXT NOT NULL DEFAULT '[]',
      is_git_repo          INTEGER,
      cwd                  TEXT,
      project_dir          TEXT,
      worktree_path        TEXT,
      repo_root            TEXT,
      git_common_dir       TEXT,
      head_sha             TEXT,
      branch               TEXT,
      head_state           TEXT CHECK (head_state IN ('branch','detached','unborn') OR head_state IS NULL),
      dirty_count          INTEGER,
      dirty_files_json     TEXT,
      dirty_truncated      INTEGER NOT NULL DEFAULT 0,
      transcript_path      TEXT,
      run_kind             TEXT NOT NULL CHECK (run_kind IN ('interactive','headless','unknown')),
      run_kind_basis       TEXT,
      timings_json         TEXT NOT NULL DEFAULT '{}',
      payload_json         TEXT NOT NULL DEFAULT '{}',
      idempotency_key      TEXT NOT NULL UNIQUE,
      ingested_from_spool  INTEGER NOT NULL DEFAULT 0,
      tool_version         TEXT NOT NULL,
      created_ms           INTEGER NOT NULL
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
      BEGIN SELECT RAISE(ABORT, 'events are append-only'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
      BEGIN SELECT RAISE(ABORT, 'events are append-only'); END
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
      session_id               TEXT PRIMARY KEY,
      lifecycle_status         TEXT NOT NULL CHECK (lifecycle_status IN
                                 ('started','ended','recovery_candidate')),
      first_seen_ms            INTEGER NOT NULL,
      last_event_ms            INTEGER NOT NULL,
      ended_ms                 INTEGER,
      end_reason               TEXT,
      baseline_event_id        TEXT REFERENCES events(id),
      latest_start_event_id    TEXT REFERENCES events(id),
      latest_end_event_id      TEXT REFERENCES events(id),
      project_dir              TEXT,
      repo_root                TEXT,
      last_cwd                 TEXT,
      transcript_path          TEXT,
      run_kind                 TEXT NOT NULL,
      event_count              INTEGER NOT NULL,
      updated_ms               INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id, occurred_ms)",
    "CREATE INDEX IF NOT EXISTS idx_events_type_time ON events(event_type, occurred_ms)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_repo ON sessions(repo_root, last_event_ms)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_lifecycle ON sessions(lifecycle_status, last_event_ms)",
)


def _append_only(table: str) -> tuple[str, str]:
    return (
        f"""
        CREATE TRIGGER IF NOT EXISTS {table}_no_update BEFORE UPDATE ON {table}
          BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END
        """,
        f"""
        CREATE TRIGGER IF NOT EXISTS {table}_no_delete BEFORE DELETE ON {table}
          BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END
        """,
    )


# docs/M2.md §3.2: /wrap's tables. Append-only like `events`; a wrap is written in one
# transaction at save time (MD7).
V2_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS wraps (
      id                 TEXT PRIMARY KEY,
      session_id         TEXT NOT NULL,
      baseline_event_id  TEXT REFERENCES events(id),
      baseline_quality   TEXT,
      repo_root          TEXT,
      git_common_dir     TEXT,
      worktree_path      TEXT,
      head_sha           TEXT,
      overlapping_json   TEXT NOT NULL,
      checks_status      TEXT NOT NULL CHECK (checks_status IN
                           ('absent','no_entry','used','ignored_changed','invalid')),
      checks_sha256      TEXT,
      claim_count        INTEGER NOT NULL,
      verified_ms        INTEGER NOT NULL,
      tool_version       TEXT NOT NULL,
      created_ms         INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS evidence (
      id           TEXT PRIMARY KEY,
      wrap_id      TEXT NOT NULL REFERENCES wraps(id),
      claim_index  INTEGER,
      kind         TEXT NOT NULL CHECK (kind IN ('file_exists','file_created','file_changed',
                     'commit','check_command','user_answer')),
      target       TEXT NOT NULL,
      result       TEXT NOT NULL CHECK (result IN ('pass','fail','error','timeout','skipped')),
      attribution  TEXT NOT NULL CHECK (attribution IN ('this_session','mixed','unknown','n/a')),
      detail_json  TEXT NOT NULL,
      created_ms   INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tasks (
      id                 TEXT PRIMARY KEY,
      wrap_id            TEXT NOT NULL REFERENCES wraps(id),
      session_id         TEXT NOT NULL,
      repo_root          TEXT,
      claim_index        INTEGER NOT NULL,
      claim              TEXT NOT NULL,
      label              TEXT NOT NULL CHECK (label IN ('verified','confirmed_by_user',
                           'claimed_only','failed','open','dropped')),
      evidence_ids_json  TEXT NOT NULL,
      note               TEXT,
      created_ms         INTEGER NOT NULL,
      UNIQUE (wrap_id, claim_index)
    )
    """,
    *_append_only("wraps"),
    *_append_only("evidence"),
    *_append_only("tasks"),
    "CREATE INDEX IF NOT EXISTS idx_wraps_session ON wraps(session_id, created_ms)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_repo ON tasks(repo_root, created_ms)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_wrap ON evidence(wrap_id)",
)

# docs/M3.md §3.2: which items later wraps closed. At most one row per item (the primary key).
V3_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS closures (
      task_id            TEXT PRIMARY KEY REFERENCES tasks(id),
      closed_by_task_id  TEXT NOT NULL REFERENCES tasks(id),
      wrap_id            TEXT NOT NULL REFERENCES wraps(id),
      created_ms         INTEGER NOT NULL
    )
    """,
    *_append_only("closures"),
)

MIGRATIONS: tuple[tuple[int, tuple[str, ...]], ...] = ((1, V1_DDL), (2, V2_DDL), (3, V3_DDL))

EVENT_COLUMNS: tuple[str, ...] = (
    "id", "session_id", "event_type", "source", "end_reason", "occurred_ms",
    "capture_quality", "missing_fields_json", "is_git_repo", "cwd", "project_dir",
    "worktree_path", "repo_root", "git_common_dir", "head_sha", "branch", "head_state",
    "dirty_count", "dirty_files_json", "dirty_truncated", "transcript_path", "run_kind",
    "run_kind_basis", "timings_json", "payload_json", "idempotency_key",
    "ingested_from_spool", "tool_version", "created_ms",
)

SESSION_COLUMNS: tuple[str, ...] = (
    "session_id", "lifecycle_status", "first_seen_ms", "last_event_ms", "ended_ms",
    "end_reason", "baseline_event_id", "latest_start_event_id", "latest_end_event_id",
    "project_dir", "repo_root", "last_cwd", "transcript_path", "run_kind",
    "event_count", "updated_ms",
)
