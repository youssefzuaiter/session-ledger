"""T12: data dir 0700; DB, WAL, SHM and log 0600; hook umask applied."""

from __future__ import annotations

import json

import pytest
from helpers import run_python

CHILD = """
import json, os, stat, sys
from session_ledger import config, db, log
from helpers import make_event
if sys.argv[1] == "hook-umask":
    config.apply_hook_umask()
else:
    os.umask(0o022)
paths = config.resolve_paths()
conn = db.connect(paths.db, busy_timeout_ms=1000)
db.insert_event(conn, make_event())
log.configure(paths.log, "t12")
log.info("t12")
mode = lambda p: oct(stat.S_IMODE(os.stat(p).st_mode))
report = {
    "umask": oct(os.umask(0o077)),
    "data_dir": mode(paths.data_dir),
    "db": mode(paths.db),
    "wal": mode(f"{paths.db}-wal"),
    "shm": mode(f"{paths.db}-shm"),
    "log": mode(paths.log),
}
conn.close()
print(json.dumps(report))
"""


@pytest.mark.parametrize("variant", ["hook-umask", "umask-022"])
def test_t12_permissions(variant: str) -> None:
    result = run_python(CHILD, variant)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    expected_umask = "0o77" if variant == "hook-umask" else "0o22"
    assert report == {
        "umask": expected_umask,
        "data_dir": "0o700",
        "db": "0o600",
        "wal": "0o600",
        "shm": "0o600",
        "log": "0o600",
    }
