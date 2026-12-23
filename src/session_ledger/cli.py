"""Command-line entry point.

The hook commands (`capture-start`, `capture-end`, `start-note`) take a fast path
before argparse is imported: argparse costs startup time and writes to stderr on
bad arguments. The capture hooks must write nothing (docs/M1.md §4.1, §4.2, §5.8),
and `start-note` nothing but one complete note (docs/M3.md §2).
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Sequence
from typing import NoReturn

START_NOTE = "start-note"
HOOK_COMMANDS = ("capture-start", "capture-end", START_NOTE)
_VALUE_FLAGS = ("--data-dir", "--db")
WRAP_CONTEXT_HELP = "Print what /wrap needs to know about this session (run by the /wrap skill; always exits 0)"
WRAP_VERIFY_HELP = ("Check this session's claims, given as JSON on stdin, against its baseline and the checks "
                    "in checks.toml (run by the /wrap skill)")
WRAP_SAVE_HELP = ("Save a verified wrap: the answers and a label per claim, given as JSON on stdin; refuses a label "
                  "the evidence doesn't allow (run by the /wrap skill)")
TASKS_HELP = "Show the claims /wrap saved, with their labels and evidence, newest first (each session's latest wrap)"
SKILL_TEXT_HELP = ("Print the /wrap skill's SKILL.md that ships with this version, to install it by hand: "
                   "session-ledger skill-text > ~/.claude/skills/wrap/SKILL.md")
ARCHIVE_JOB_HELP = ("Print the launchd job that runs `archive` at login and every hour, to install it by hand: "
                    "see docs/INSTALL.md")
BACKUP_JOB_HELP = ("Print the launchd job that runs `backup` once a day, to install it by hand: "
                   "see docs/INSTALL.md")
TASK_LABELS = ("verified", "confirmed_by_user", "claimed_only", "failed", "open", "dropped")


def add_wrap_session_arguments(parser) -> None:  # argparse.ArgumentParser
    """`wrap context` and `wrap verify` options, shared by `--help` here and by their own parsers."""
    parser.add_argument("--session", metavar="ID",
                        help="this session's id; the /wrap skill passes ${CLAUDE_SESSION_ID}")
    parser.add_argument("--data-dir")
    parser.add_argument("--db")


def add_wrap_save_arguments(parser) -> None:  # argparse.ArgumentParser
    parser.add_argument("--wrap", metavar="WRAP_ID", help="the wrap id that wrap verify printed")


def _positionals(args: Sequence[str]) -> list[str]:
    """The positional tokens, skipping options and the values of --data-dir and --db."""
    found: list[str] = []
    skip_value = False
    for arg in args:
        if skip_value:
            skip_value = False
        elif arg in _VALUE_FLAGS:
            skip_value = True
        elif not arg.startswith("-"):
            found.append(arg)
    return found


def hook_command(args: Sequence[str]) -> str | None:
    """The hook command if it is the first positional token, else None."""
    skip_value = False
    for arg in args:
        if skip_value:
            skip_value = False
            continue
        if arg in _VALUE_FLAGS:
            skip_value = True
            continue
        if arg.startswith("-"):
            continue
        return arg if arg in HOOK_COMMANDS else None
    return None


def _silence_stdio() -> bool:
    """Point fd 1 and fd 2 at /dev/null, leaving a closed fd 0 closed. False if that failed."""
    try:
        import fcntl

        fd = os.open(os.devnull, os.O_WRONLY)
        try:
            high = fcntl.fcntl(fd, fcntl.F_DUPFD, 3)
        finally:
            os.close(fd)
        try:
            os.dup2(high, 1)
            os.dup2(high, 2)
        finally:
            os.close(high)
        return True
    except BaseException:
        return False


def _private_stdout() -> int | None:
    """A copy of stdout that child processes don't inherit, or None if stdout is closed."""
    try:
        import fcntl

        return fcntl.fcntl(1, fcntl.F_DUPFD_CLOEXEC, 3)
    except BaseException:
        return None


def _run_start_note(args: Sequence[str]) -> NoReturn:
    """Like `_run_hook`, but the finished note can still go to the real stdout (docs/M3.md §2)."""
    start_ns = time.monotonic_ns()
    out_fd = _private_stdout()
    if not _silence_stdio():
        os._exit(0)  # a stray write could reach stdout: print nothing at all
    try:
        from session_ledger.startnote import note_main
    except BaseException:
        os._exit(0)
    note_main(args, start_ns, out_fd)


def _run_hook(args: Sequence[str]) -> NoReturn:
    start_ns = time.monotonic_ns()
    _silence_stdio()
    try:
        from session_ledger.capture import hook_main
    except BaseException:
        os._exit(0)
    hook_main(args, start_ns)


def _run_wrap_context(args: Sequence[str]) -> int:
    """`wrap context` runs from a skill's `!` line: it must exit 0 and keep stderr empty, so it
    skips the shared argparse parser (whose errors exit 1 on stderr), like the hook fast path."""
    rest = list(args)
    rest.remove("wrap")
    rest.remove("context")
    try:
        from session_ledger.wrapctx import context_main
    except BaseException as exc:
        try:
            sys.stdout.write(f"wrap-context-error: cannot load session-ledger ({type(exc).__name__}). "
                             "Stop: /wrap failed; tell the user.\n")
            sys.stdout.flush()
        except BaseException:
            pass
        return 0
    return context_main(rest)


def build_parser(usage_exit: int = 1):  # -> argparse.ArgumentParser (imported lazily)
    import argparse

    from session_ledger import __version__
    from session_ledger.config import LIST_DEFAULT_LIMIT

    class Parser(argparse.ArgumentParser):
        def error(self, message: str) -> NoReturn:
            # Usage errors exit 1: for `reconcile`, 2 means "unreadable transcripts" (§4.3).
            # For `archive`, `backup`, `restore` and `find` they exit 2 (docs/M4.md §2, docs/M5.md §4, docs/M6.md §3.4).
            self.print_usage(sys.stderr)
            self.exit(usage_exit, f"{self.prog}: error: {message}\n")

    def hours(value: str) -> float:
        try:
            parsed = float(value)
        except ValueError:
            parsed = -1.0
        if not parsed >= 0 or parsed == float("inf"):
            raise argparse.ArgumentTypeError(f"not a number of hours >= 0: {value!r}")
        return parsed

    def since(value: str) -> int:
        from session_ledger.listing import parse_since

        try:
            return parse_since(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None

    def positive(value: str) -> int:
        try:
            parsed = int(value)
        except ValueError:
            parsed = 0
        if parsed < 1:
            raise argparse.ArgumentTypeError(f"not a whole number >= 1: {value!r}")
        return parsed

    parser = Parser(prog="session-ledger")
    parser.add_argument("--version", action="version", version=f"session-ledger {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    for name, text in (
        ("capture-start", "SessionStart hook: record the session's starting state (prints nothing)"),
        ("capture-end", "SessionEnd hook: record the session's state at its end (prints nothing)"),
        (START_NOTE, "SessionStart hook, optional: tell a new session what earlier /wrap runs left open "
                     "in this repository (prints one note or nothing)"),
    ):
        cmd = sub.add_parser(name, help=text, description=text)
        cmd.add_argument("--data-dir")
        cmd.add_argument("--db")
        cmd.add_argument("--verbose", action="store_true")

    text = "Scan transcripts read-only and record sessions with no recorded end as unconfirmed recovery candidates"
    rec = sub.add_parser("reconcile", help=text, description=text)
    rec.add_argument("--data-dir")
    rec.add_argument("--db")
    rec.add_argument("--projects-dir")
    rec.add_argument("--inactive-hours", type=hours, default=6.0, metavar="H",
                     help="inactivity threshold in hours (default 6)")
    rec.add_argument("--json", action="store_true", help="print the summary as JSON")
    rec.add_argument("--verbose", action="store_true", help="also list each transcript's result")

    text = "Show recorded sessions, newest first (headless sessions are hidden unless --include-headless)"
    lst = sub.add_parser("list", help=text, description=text)
    lst.add_argument("--data-dir")
    lst.add_argument("--db")
    lst.add_argument("--since", type=since, metavar="DURATION",
                     help="only sessions with activity in the last DURATION: 30m, 12h, 7d, 2w")
    lst.add_argument("--project", metavar="TEXT", help="only sessions whose project, repo root or cwd contains TEXT")
    lst.add_argument("--status", choices=("started", "ended", "recovery_candidate"))
    lst.add_argument("--include-headless", action="store_true", help="also show headless (claude -p) sessions")
    lst.add_argument("--limit", type=positive, default=LIST_DEFAULT_LIMIT, metavar="N",
                     help=f"show at most N sessions (default {LIST_DEFAULT_LIMIT})")
    lst.add_argument("--json", action="store_true", help="print JSON")
    lst.add_argument("--session", metavar="ID", help="show one session's event timeline (full id or unique prefix)")
    lst.add_argument("--verbose", action="store_true", help="show full session ids")

    text = "/wrap's steps, run by the /wrap skill"
    wrp = sub.add_parser("wrap", help=text, description=text)
    wrap_sub = wrp.add_subparsers(dest="wrap_command", metavar="STEP", required=True)
    add_wrap_session_arguments(wrap_sub.add_parser("context", help=WRAP_CONTEXT_HELP, description=WRAP_CONTEXT_HELP))
    add_wrap_session_arguments(wrap_sub.add_parser("verify", help=WRAP_VERIFY_HELP, description=WRAP_VERIFY_HELP))
    save = wrap_sub.add_parser("save", help=WRAP_SAVE_HELP, description=WRAP_SAVE_HELP)
    add_wrap_session_arguments(save)
    add_wrap_save_arguments(save)

    tsk = sub.add_parser("tasks", help=TASKS_HELP, description=TASKS_HELP)
    tsk.add_argument("--data-dir")
    tsk.add_argument("--db")
    tsk.add_argument("--session", metavar="PREFIX", help="only sessions whose id starts with PREFIX")
    tsk.add_argument("--repo", metavar="PATH", help="only tasks of the repository or worktree at or around PATH")
    tsk.add_argument("--label", nargs="+", choices=TASK_LABELS, metavar="LABEL",
                     help=f"only these labels: {', '.join(TASK_LABELS)}")
    tsk.add_argument("--since", type=since, metavar="DURATION",
                     help="only wraps saved in the last DURATION: 30m, 12h, 7d, 2w")
    tsk.add_argument("--limit", type=positive, default=LIST_DEFAULT_LIMIT, metavar="N",
                     help=f"show at most N tasks (default {LIST_DEFAULT_LIMIT})")
    which = tsk.add_mutually_exclusive_group()
    which.add_argument("--open", action="store_true",
                       help="only open items: tasks labelled open or failed that no later wrap has closed, with the "
                            "item ids /wrap uses")
    which.add_argument("--all-wraps", action="store_true", help="also show tasks of each session's earlier wraps")
    tsk.add_argument("--json", action="store_true", help="print JSON")

    sub.add_parser("skill-text", help=SKILL_TEXT_HELP, description=SKILL_TEXT_HELP)

    text = "Keep an exact copy and a readable file of every Claude Code conversation in a private folder"
    arc = sub.add_parser("archive", help=text, description=text)
    arc.add_argument("--archive-dir", metavar="PATH",
                     help="the archive folder (default $SESSION_LEDGER_ARCHIVE, else ~/Claude archive)")
    arc.add_argument("--dry-run", action="store_true", help="print what would be done and write nothing")
    how = arc.add_mutually_exclusive_group()
    how.add_argument("--rebuild", action="store_true",
                     help="make every readable file and the index again, from the exact copies only")
    how.add_argument("--job", action="store_true",
                     help="run as the hourly job: open no repository in a folder macOS protects, such as Desktop")

    sub.add_parser("archive-job", help=ARCHIVE_JOB_HELP, description=ARCHIVE_JOB_HELP)

    text = "Search the archived conversations for messages that contain all the given words"
    fnd = sub.add_parser("find", help=text, description=text, epilog="Words that begin with a dash need -- before "
                         "them: session-ledger find -- --force. What is shown is private.")
    fnd.add_argument("words", nargs="*", metavar="WORD",
                     help="capitals don't matter, parts of words count; words in quotes must stand together")
    fnd.add_argument("--project", metavar="TEXT", help="only conversations whose folder contains TEXT")
    fnd.add_argument("--since", type=since, metavar="DURATION", help="only conversations with a message since then, e.g. 7d")
    fnd.add_argument("--session", metavar="ID", help="only this conversation (the beginning of its id), and all it has")
    fnd.add_argument("--limit", type=positive, metavar="N", help="show at most N conversations (default 10)")
    fnd.add_argument("--show", metavar="ID:NUMBER", help="show one message in full, with the question or answer beside it")
    fnd.add_argument("--archive-dir", metavar="PATH",
                     help="the archive folder (default $SESSION_LEDGER_ARCHIVE, else ~/Claude archive)")

    text = "Keep an encrypted copy of the archive and the ledger that only your secret key opens"
    bak = sub.add_parser("backup", help=text, description=text)
    bak.add_argument("--backup-dir", metavar="PATH",
                     help="the backup folder (default $SESSION_LEDGER_BACKUP, else ~/Claude backup)")
    bak.add_argument("--dry-run", action="store_true", help="print what would be done and write nothing")
    bak.add_argument("--all", action="store_true", help="encrypt everything again; needed after a new key")
    bak.add_argument("--list", action="store_true", help="print each name in the backup with the path it stands for")
    bak.add_argument("--job", action="store_true",
                     help="run as the daily job: do nothing unless the last successful run is 20 hours old")

    sub.add_parser("backup-job", help=BACKUP_JOB_HELP, description=BACKUP_JOB_HELP)

    text = "Test the backup, or bring everything back into a new folder; asks for your secret key in the terminal"
    res = sub.add_parser("restore", help=text, description=text)
    what = res.add_mutually_exclusive_group(required=True)
    what.add_argument("--check", action="store_true", help="open and compare every file, and write none")
    what.add_argument("--to", metavar="FOLDER", help="write everything into this new or empty folder")
    res.add_argument("--from", dest="source", metavar="PATH",
                     help="another backup folder, such as one downloaded from Google Drive")

    text = ("Check the install: permissions, database, hook registration, recent captures, log errors, spool, "
            "the /wrap skill, checks.toml, pending wraps, the archive and its hourly job, the backup and its daily job")
    doc = sub.add_parser("doctor", help=text, description=text)
    doc.add_argument("--data-dir")
    doc.add_argument("--db")
    doc.add_argument("--claude-settings", metavar="PATH",
                     help="user Claude settings file (default ${CLAUDE_CONFIG_DIR:-~/.claude}/settings.json)")
    doc.add_argument("--fix-spool", action="store_true", help="ingest pending spool files before checking")
    doc.add_argument("--verbose", action="store_true", help="also show the paths and settings files checked")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    hook = hook_command(args)
    if hook == START_NOTE:
        _run_start_note(args)
    if hook is not None:
        _run_hook(args)
    if _positionals(args)[:2] == ["wrap", "context"]:
        return _run_wrap_context(args)
    if _positionals(args)[:2] in (["wrap", "verify"], ["wrap", "save"]):
        step = _positionals(args)[1]
        rest = list(args)
        rest.remove("wrap")
        rest.remove(step)
        from session_ledger.wrap import save_main, verify_main

        return verify_main(rest) if step == "verify" else save_main(rest)
    parser = build_parser(usage_exit=2 if _positionals(args)[:1] in (["archive"], ["backup"], ["restore"], ["find"]) else 1)
    opts = parser.parse_args(args)
    if opts.command == "backup" and opts.list and (opts.dry_run or opts.all):
        parser.error("backup --list can't be used with --dry-run or --all")
    if opts.command == "backup" and opts.job and (opts.list or opts.all):
        parser.error("backup --job can't be used with --list or --all")
    if opts.command == "reconcile":
        from session_ledger.reconcile import main as reconcile_main

        return reconcile_main(opts)
    if opts.command == "list":
        from session_ledger.listing import main as list_main

        return list_main(opts)
    if opts.command == "tasks":
        from session_ledger.tasks import main as tasks_main

        return tasks_main(opts)
    if opts.command == "skill-text":
        from session_ledger.wrap import skill_text_main

        return skill_text_main(opts)
    if opts.command == "archive":
        from session_ledger.archive import main as archive_main

        return archive_main(opts)
    if opts.command == "find":
        from session_ledger.find import main as find_main
        from session_ledger.find import usage_error

        if problem := usage_error(opts):
            parser.error(problem)
        return find_main(opts)
    if opts.command == "archive-job":
        from session_ledger.archivejob import main as job_main

        return job_main(sys.argv[0])
    if opts.command == "backup-job":
        from session_ledger.archivejob import BACKUP
        from session_ledger.archivejob import main as backup_job_main

        return backup_job_main(sys.argv[0], BACKUP)
    if opts.command == "backup":
        from session_ledger.backup import main as backup_main

        return backup_main(opts)
    if opts.command == "restore":
        from session_ledger.restore import main as restore_main

        return restore_main(opts)
    if opts.command == "doctor":
        from session_ledger.doctor import main as doctor_main

        return doctor_main(opts)
    return 0
