from __future__ import annotations

import os
import stat
from pathlib import Path

from session_ledger.config import ensure_private_dir, resolve_paths

H = "/h"


def test_macos_defaults() -> None:
    p = resolve_paths({"HOME": H}, platform="darwin")
    data = Path(H, "Library", "Application Support", "session-ledger")
    assert p.data_dir == data
    assert p.db == data / "ledger.db"
    assert p.log == data / "ledger.log"
    assert p.spool_dir == data / "spool"
    assert p.projects_dir == Path(H, ".claude", "projects")
    assert p.claude_settings == Path(H, ".claude", "settings.json")


def test_linux_defaults_and_xdg() -> None:
    assert resolve_paths({"HOME": H}, platform="linux").data_dir == Path(H, ".local", "share", "session-ledger")
    p = resolve_paths({"HOME": H, "XDG_DATA_HOME": "/x"}, platform="linux")
    assert p.data_dir == Path("/x/session-ledger")


def test_claude_config_dir_moves_projects_and_settings() -> None:
    p = resolve_paths({"HOME": H, "CLAUDE_CONFIG_DIR": "/c"}, platform="darwin")
    assert p.projects_dir == Path("/c/projects")
    assert p.claude_settings == Path("/c/settings.json")


def test_env_overrides_defaults_and_derive_from_data_dir() -> None:
    env = {"HOME": H, "SESSION_LEDGER_HOME": "/d"}
    p = resolve_paths(env, platform="darwin")
    assert (p.data_dir, p.db, p.log, p.spool_dir) == (
        Path("/d"), Path("/d/ledger.db"), Path("/d/ledger.log"), Path("/d/spool"),
    )
    env |= {
        "SESSION_LEDGER_DB": "/e/x.db",
        "SESSION_LEDGER_LOG": "/e/x.log",
        "SESSION_LEDGER_SPOOL": "/e/sp",
        "SESSION_LEDGER_PROJECTS_DIR": "/e/projects",
    }
    p = resolve_paths(env, platform="darwin")
    assert (p.db, p.log, p.spool_dir, p.projects_dir) == (
        Path("/e/x.db"), Path("/e/x.log"), Path("/e/sp"), Path("/e/projects"),
    )


def test_flags_beat_env() -> None:
    env = {
        "HOME": H,
        "SESSION_LEDGER_HOME": "/d",
        "SESSION_LEDGER_DB": "/e/x.db",
        "SESSION_LEDGER_PROJECTS_DIR": "/e/projects",
    }
    p = resolve_paths(
        env, data_dir="/f", db="/f/y.db", projects_dir="/f/projects",
        claude_settings="/f/settings.json", platform="darwin",
    )
    assert (p.data_dir, p.db, p.projects_dir, p.claude_settings) == (
        Path("/f"), Path("/f/y.db"), Path("/f/projects"), Path("/f/settings.json"),
    )
    assert p.log == Path("/f/ledger.log")


def test_archive_dir_is_flag_then_env_then_home() -> None:
    """docs/M4.md §4.1."""
    assert resolve_paths({"HOME": H}, platform="darwin").archive_dir == Path(H, "Claude archive")
    env = {"HOME": H, "SESSION_LEDGER_ARCHIVE": "~/elsewhere"}
    assert resolve_paths(env, platform="darwin").archive_dir == Path("/h/elsewhere")
    assert resolve_paths(env, archive_dir="/f/archive", platform="darwin").archive_dir == Path("/f/archive")


def test_backup_dir_is_flag_then_env_then_home() -> None:
    """docs/M5.md §4.1."""
    assert resolve_paths({"HOME": H}, platform="darwin").backup_dir == Path(H, "Claude backup")
    env = {"HOME": H, "SESSION_LEDGER_BACKUP": "~/elsewhere"}
    assert resolve_paths(env, platform="darwin").backup_dir == Path("/h/elsewhere")
    assert resolve_paths(env, backup_dir="/f/backup", platform="darwin").backup_dir == Path("/f/backup")


def test_the_backup_s_own_files_are_in_the_data_dir() -> None:
    p = resolve_paths({"HOME": H, "SESSION_LEDGER_HOME": "/d"}, platform="darwin")
    assert (p.backup_key, p.backup_state, p.backup_tmp) == (
        Path("/d/backup.pub"), Path("/d/backup-state.json"), Path("/d/backup-tmp"),
    )


def test_tilde_expands_against_env_home() -> None:
    p = resolve_paths({"HOME": H, "SESSION_LEDGER_HOME": "~/ledger"}, platform="darwin")
    assert p.data_dir == Path("/h/ledger")


def test_empty_env_values_are_ignored() -> None:
    p = resolve_paths({"HOME": H, "SESSION_LEDGER_HOME": ""}, platform="darwin")
    assert p.data_dir == Path(H, "Library", "Application Support", "session-ledger")


def test_ensure_private_dir_creates_0700_and_leaves_existing(tmp_path: Path) -> None:
    target = tmp_path / "a" / "data"
    ensure_private_dir(target)
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o700
    existing = tmp_path / "existing"
    existing.mkdir(mode=0o755)
    os.chmod(existing, 0o755)
    ensure_private_dir(existing)
    assert stat.S_IMODE(os.stat(existing).st_mode) == 0o755
