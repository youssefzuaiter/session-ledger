"""`/wrap`'s verify and save (docs/M2.md §4.2, §4.3, MD6, MD7, MD8).

M2-CP-A: pending files. `wrap verify` writes its results to
`<data dir>/wraps-pending/<wrap id>.json` (0600) and `wrap save` consumes them.
M2-CP-C: `wrap verify` (the claims' input, one evidence row per check, the §3.1
label rules) and the pending wrap it writes.
M2-CP-D: `wrap save` (the decisions' input, the label rules enforced on the evidence
the CLI links to each claim, one transaction, the summary).
M2-CP-E: the packaged skill text (`skill-text`, docs/M2.md §4.6) and the stale pending files
`doctor` reports (§4.7).
M3-CP-C: a claim may name earlier open items in `closes`; `wrap save` closes them if the claim's
label settles it (docs/M3.md §4.3, §4.4). Never imported by the hook path.
"""

from __future__ import annotations

import errno
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from session_ledger import __version__, checks, db, gitsnap, log, spool, wrapctx
from session_ledger.config import CLI_BUSY_TIMEOUT_MS, WRAP_PENDING_MAX_AGE_MS, ensure_private_dir, resolve_paths
from session_ledger.deadline import now_ms
from session_ledger.items import (
    CLOSING_LABELS,
    ITEM_LABELS,
    ItemIdError,
    NamedItem,
    OpenItem,
    find_item,
    is_item_id,
    named_item,
    open_items,
)
from session_ledger.listing import LABEL_SHOWN, iso_local, label_counts_text

WRAP_ID_RE = re.compile(r"[0-9a-f]{32}")
PENDING_SUFFIX = ".json"
TMP_PREFIX = ".tmp-"
MAX_PENDING_BYTES = 16 * 1024 * 1024


class PendingError(Exception):
    """A pending wrap can't be written, found or read."""


class PendingMissing(PendingError):
    """No pending wrap has this id: saved already, removed after 24 hours, or never written."""


def new_wrap_id() -> str:
    return uuid.uuid4().hex


def _pending_path(pending_dir: Path, wrap_id: str) -> Path:
    """The file for `wrap_id`; the id is checked first, so it can never leave the folder."""
    if not isinstance(wrap_id, str) or not WRAP_ID_RE.fullmatch(wrap_id):
        raise PendingError("not a valid wrap id")
    return Path(pending_dir) / f"{wrap_id}{PENDING_SUFFIX}"


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_pending(pending_dir: Path, wrap_id: str, data: Mapping[str, Any]) -> Path:
    """Atomically write a pending wrap (temp → fsync → replace), mode 0600 in a 0700 folder."""
    final = _pending_path(pending_dir, wrap_id)
    pending_dir = Path(pending_dir)
    tmp: Path | None = None
    try:
        ensure_private_dir(pending_dir)
        blob = json.dumps(dict(data), sort_keys=True, ensure_ascii=False).encode("utf-8")
        candidate = pending_dir / f"{TMP_PREFIX}{uuid.uuid4().hex}"
        fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        tmp = candidate
        try:
            _write_all(fd, blob)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, final)
        tmp = None
    except (OSError, TypeError, ValueError) as exc:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise PendingError(f"cannot write pending wrap: {log.describe_exception(exc)}") from exc
    _fsync_dir(pending_dir)
    return final


def read_pending(pending_dir: Path, wrap_id: str) -> dict[str, Any]:
    """The pending wrap's JSON object. Refuses symlinks, non-regular files and bad JSON."""
    path = _pending_path(pending_dir, wrap_id)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError as exc:
        raise PendingMissing(f"no pending wrap {wrap_id[:8]}: run wrap verify first") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PendingError("pending wrap file is a symbolic link") from exc
        raise PendingError(f"cannot open pending wrap: {log.describe_exception(exc)}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PendingError("pending wrap is not a regular file")
        if st.st_size > MAX_PENDING_BYTES:
            raise PendingError("pending wrap is too large")
        chunks: list[bytes] = []
        while chunk := os.read(fd, 1 << 20):
            chunks.append(chunk)
    except OSError as exc:
        raise PendingError(f"cannot read pending wrap: {log.describe_exception(exc)}") from exc
    finally:
        os.close(fd)
    try:
        doc = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PendingError("pending wrap is not valid JSON") from exc
    if not isinstance(doc, dict):
        raise PendingError("pending wrap is not a JSON object")
    return doc


def delete_pending(pending_dir: Path, wrap_id: str) -> bool:
    """Remove a pending wrap. True if removed, False if it was already gone."""
    path = _pending_path(pending_dir, wrap_id)
    try:
        os.unlink(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise PendingError(f"cannot remove pending wrap: {log.describe_exception(exc)}") from exc
    return True


def _is_ours(name: str) -> bool:
    if name.startswith(TMP_PREFIX):
        return True
    return name.endswith(PENDING_SUFFIX) and WRAP_ID_RE.fullmatch(name[: -len(PENDING_SUFFIX)]) is not None


def _pending_files(pending_dir: Path, now_ms: int, max_age_ms: int) -> list[tuple[os.DirEntry[str], bool]]:
    """Our regular files in the pending folder, each with whether it is older than `max_age_ms`.

    The one rule `prune_pending` removes by and `doctor` reports with: our own names, regular
    files only (never a symlink), age from the mtime.
    """
    try:
        entries = list(os.scandir(pending_dir))
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise PendingError(f"cannot list pending wraps: {log.describe_exception(exc)}") from exc
    found = []
    for entry in entries:
        if not _is_ours(entry.name):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            found.append((entry, now_ms - st.st_mtime_ns // 1_000_000 > max_age_ms))
    return found


class PendingAges(NamedTuple):
    total: int
    stale: int  # older than the age limit


def stale_pending(pending_dir: Path, now_ms: int, max_age_ms: int = WRAP_PENDING_MAX_AGE_MS) -> PendingAges:
    """How many pending files there are, and how many `prune_pending` would remove. Removes nothing."""
    found = _pending_files(pending_dir, now_ms, max_age_ms)
    return PendingAges(len(found), sum(1 for _, old in found if old))


def prune_pending(pending_dir: Path, now_ms: int, max_age_ms: int = WRAP_PENDING_MAX_AGE_MS) -> int:
    """Remove pending wraps and temp files older than `max_age_ms` (§4.2). Returns the count.

    Only regular files with our own names are removed; anything else is left alone.
    """
    removed = 0
    for entry, old in _pending_files(pending_dir, now_ms, max_age_ms):
        if not old:
            continue
        try:
            os.unlink(entry.path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            log.warn("pending_prune_failed", log.describe_exception(exc))
            continue
        removed += 1
    return removed


# ---------------------------------------------------------------- wrap verify: the claims (§4.2)

MAX_CLAIMS = 30
MAX_CHECKS_PER_CLAIM = 10
MAX_CLOSES_PER_CLAIM = 10  # docs/M3.md §4.3
CLAIM_MAX = 500
PATH_MAX = 4096
CHECK_NAME_INPUT_MAX = 200
STDIN_MAX_BYTES = 1024 * 1024
SHA_INPUT_RE = re.compile(r"[0-9a-fA-F]{7,64}")
CHECK_KEYS = {"file_exists": "path", "file_created": "path", "file_changed": "path", "commit": "sha",
              "check_command": "name"}
FILE_KINDS = ("file_exists", "file_created", "file_changed")


class InvalidInput(Exception):
    """The input breaks a rule of §4.2 or §4.3; the message names the first one, `code` says which kind."""

    def __init__(self, message: str, code: str = "input") -> None:
        super().__init__(message)
        self.code = code


def _load_json(raw: bytes) -> Any:
    if len(raw) > STDIN_MAX_BYTES:
        raise InvalidInput("the input is larger than 1 MiB")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise InvalidInput("the input is not UTF-8 JSON") from None


@dataclass(frozen=True)
class CheckRequest:
    kind: str
    value: str  # the path as given, the sha in lowercase, or the check name


@dataclass(frozen=True)
class Claim:
    text: str
    checks: tuple[CheckRequest, ...]
    closes: tuple[str, ...] = ()  # item ids as given


def _check_request(item: Any, where: str) -> CheckRequest:
    if not isinstance(item, dict):
        raise InvalidInput(f"{where} must be an object")
    kind = item.get("kind")
    if kind not in CHECK_KEYS:
        raise InvalidInput(f"{where}.kind must be one of {', '.join(CHECK_KEYS)}")
    key = CHECK_KEYS[kind]
    extra = sorted(set(item) - {"kind", key})
    if extra:
        raise InvalidInput(f"{where} has an unknown key {extra[0]!r} (a {kind} check has only kind and {key})")
    value = item.get(key)
    if kind in FILE_KINDS:
        if not isinstance(value, str) or not value or len(value) > PATH_MAX or "\x00" in value:
            raise InvalidInput(f"{where}.path must be a non-empty string of at most {PATH_MAX} characters")
        return CheckRequest(kind, value)
    if kind == "commit":
        if not isinstance(value, str) or not SHA_INPUT_RE.fullmatch(value):
            raise InvalidInput(f"{where}.sha must be 7 to 64 hexadecimal characters")
        return CheckRequest(kind, value.lower())
    if not isinstance(value, str) or not value.strip() or len(value) > CHECK_NAME_INPUT_MAX:
        raise InvalidInput(f"{where}.name must be a non-empty string of at most {CHECK_NAME_INPUT_MAX} characters")
    return CheckRequest(kind, value)


def _closes(value: Any, where: str) -> tuple[str, ...]:
    """The item ids a claim names; an empty list means none (docs/M3.md §4.3)."""
    if not isinstance(value, list):
        raise InvalidInput(f"{where} must be a list of item ids")
    if len(value) > MAX_CLOSES_PER_CLAIM:
        raise InvalidInput(f"{where} names more than {MAX_CLOSES_PER_CLAIM} items")
    for j, given in enumerate(value):
        if not isinstance(given, str):
            raise InvalidInput(f"{where}[{j}] must be an item id")
        if not is_item_id(given):
            raise InvalidInput(f"{where}[{j}]: {_cut(repr(given), 40)} is not an item id "
                               "(8 to 32 lowercase hexadecimal characters)")
    return tuple(value)


def parse_claims(raw: bytes) -> tuple[Claim, ...]:
    """The claims from `wrap verify`'s stdin (§4.2). Raises `InvalidInput` naming the first rule broken."""
    doc = _load_json(raw)
    if not isinstance(doc, dict) or set(doc) != {"claims"}:
        raise InvalidInput('the input must be a JSON object with exactly one key, "claims"')
    items = doc["claims"]
    if not isinstance(items, list):
        raise InvalidInput("claims must be a list")
    if len(items) > MAX_CLAIMS:
        raise InvalidInput(f"more than {MAX_CLAIMS} claims")
    claims: list[Claim] = []
    for i, item in enumerate(items):
        where = f"claims[{i}]"
        if not isinstance(item, dict):
            raise InvalidInput(f"{where} must be an object")
        extra = sorted(set(item) - {"text", "checks", "closes"})
        if extra:
            raise InvalidInput(f"{where} has an unknown key {extra[0]!r}")
        text = item.get("text")
        if not isinstance(text, str) or not text.strip() or "\x00" in text:
            raise InvalidInput(f"{where}.text must be a non-empty string")
        text = text.strip()
        if len(text) > CLAIM_MAX:
            raise InvalidInput(f"{where}.text is longer than {CLAIM_MAX} characters")
        requests = item.get("checks", [])
        if not isinstance(requests, list):
            raise InvalidInput(f"{where}.checks must be a list")
        if len(requests) > MAX_CHECKS_PER_CLAIM:
            raise InvalidInput(f"{where} has more than {MAX_CHECKS_PER_CLAIM} checks")
        parsed: list[CheckRequest] = []
        for j, request in enumerate(requests):
            req = _check_request(request, f"{where}.checks[{j}]")
            if req not in parsed:
                parsed.append(req)
        claims.append(Claim(text, tuple(parsed), _closes(item.get("closes", []), f"{where}.closes")))
    return tuple(claims)


def resolve_closes(claims: Sequence[Claim], found: Sequence[OpenItem], session_id: str,
                   unavailable: str | None) -> tuple[tuple[OpenItem, ...], ...]:
    """The items each claim names, from the repository's open items `found` (docs/M3.md §4.3).

    `unavailable` says why there is no repository to look in. Raises `InvalidInput`, naming the item.
    """
    seen: set[str] = set()
    resolved: list[tuple[OpenItem, ...]] = []
    for i, claim in enumerate(claims):
        where = f"claims[{i}].closes"
        named: list[OpenItem] = []
        for given in claim.closes:
            if unavailable is not None:
                raise InvalidInput(f"{where}: {given}: open items are not available ({unavailable})", "items")
            try:
                item = find_item(given, found)
            except ItemIdError as exc:
                raise InvalidInput(f"{where}: {given}: {exc}", "items") from None
            if item.session_id == session_id:
                raise InvalidInput(f"{where}: {item.item_id}: this session's own earlier wrap left it open, and the "
                                   "new wrap replaces that wrap; state it again as a claim if it still holds", "items")
            if item.task_id in seen:
                raise InvalidInput(f"{where}: {item.item_id} is named twice in this wrap", "items")
            seen.add(item.task_id)
            named.append(item)
        resolved.append(tuple(named))
    return tuple(resolved)


# ---------------------------------------------------------------- label rules (§3.1)

LABELS = ("verified", "confirmed_by_user", "claimed_only", "failed", "open", "dropped")
SUPPORTING_KINDS = frozenset({"file_created", "file_changed", "commit", "check_command"})
NEEDS_AN_ANSWER = ("confirmed_by_user", "dropped")


def label_problem(label: str, rows: Sequence[Mapping[str, Any]]) -> str | None:
    """Why `label` isn't allowed for a task with these linked evidence rows (§3.1), or None."""
    if label == "verified":
        if any(r["result"] == "fail" for r in rows):
            return "a linked check failed"
        if not any(r["kind"] in SUPPORTING_KINDS and r["result"] == "pass" and r["attribution"] == "this_session"
                   for r in rows):
            return "no linked git or check-command evidence passed with attribution this_session"
        return None
    if label == "confirmed_by_user":
        return None if any(r["kind"] == "user_answer" and r["result"] == "pass" for r in rows) \
            else "no linked answer from the user confirms it"
    if label == "failed":
        return None if any(r["result"] == "fail" for r in rows) else "no linked check failed"
    if label == "dropped":
        return None if any(r["kind"] == "user_answer" for r in rows) else "no linked answer from the user"
    if label in ("claimed_only", "open"):
        return None
    return f"unknown label {label!r}"


def allowed_labels(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    return [label for label in LABELS if label_problem(label, rows) is None]


# ---------------------------------------------------------------- evidence (§3.3, §3.4, §4.2)

MIN_CHECK_TIME_S = 1.0  # less budget than this left: the check is skipped
DETAIL_LINE_MAX = 200
_STATUS_WORDS = {"M": "modified", "A": "added", "D": "deleted", "R": "renamed", "untracked": "new, not added to git"}


@dataclass(frozen=True)
class VerifyInputs:
    session_id: str
    baseline: wrapctx.Baseline | None
    facts: wrapctx.GitFacts
    overlaps: tuple[wrapctx.Overlap, ...]
    basis: wrapctx.AttributionBasis
    checks: checks.ChecksView
    deadline: float  # time.monotonic() at which the check commands' budget ends
    env: Mapping[str, str] | None = None  # for git and the check commands; None: this process's


@dataclass
class Row:
    """One evidence row being built; `claims` lists every claim that cites it."""

    id: str
    kind: str
    target: str
    claims: list[int]
    skip: str | None = None  # set before evaluation when the request can't be checked at all
    result: str = "skipped"
    attribution: str = "n/a"
    reasons: tuple[str, ...] = ()
    detail: dict[str, Any] = field(default_factory=dict)
    summary: str = ""
    created_ms: int = 0

    def as_pending(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "claim_index": self.claims[0] if len(self.claims) == 1 else None,
            "claims": list(self.claims),
            "kind": self.kind,
            "target": self.target,
            "result": self.result,
            "attribution": self.attribution,
            "attribution_reasons": list(self.reasons),
            "detail": self.detail,
            "summary": self.summary,
            "created_ms": self.created_ms,
        }


def _relative_to(path: str, base: str) -> str | None:
    base = base.rstrip(os.sep) or os.sep
    if path == base:
        return "."
    prefix = base if base.endswith(os.sep) else base + os.sep
    return path[len(prefix):] if path.startswith(prefix) else None


def resolve_path(raw: str, base: str | None) -> tuple[str | None, str | None]:
    """(the path relative to `base`, None) or (None, why it can't be checked)."""
    if base is None:
        return None, "the worktree root is not known"
    if os.path.isabs(raw):
        rel = _relative_to(os.path.normpath(raw), base)
        if rel is None:
            try:
                rel = _relative_to(os.path.realpath(raw), base)
            except (OSError, ValueError):
                rel = None
        if rel is None:
            return None, "the path is outside the worktree"
    else:
        rel = os.path.normpath(raw)
        if rel == os.pardir or rel.startswith(os.pardir + os.sep):
            return None, "the path is outside the worktree"
    if rel == ".":
        return None, "the path names the worktree root, not a file"
    return rel, None


def _born_before(path: str, baseline_ms: int) -> bool | None:
    """D-C3: was the file created before the baseline? None where the OS has no birth time."""
    try:
        born = getattr(os.lstat(path), "st_birthtime", None)
    except OSError:
        return None
    return None if born is None else int(born * 1000) < baseline_ms


def _seconds(ms: int | None) -> str:
    return "?" if ms is None else f"{ms / 1000:.1f} s"


def _last_line(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    return wrapctx.clean_text(lines[-1].strip())[:DETAIL_LINE_MAX] if lines else ""


class _Git:
    """Read-only git calls for single checks (§2): CP-B's flags, 10 s each. After a timeout, or
    if git can't run, no further call is made and the checks that need git are `error`."""

    def __init__(self, worktree: str | None, env: Mapping[str, str] | None) -> None:
        self.worktree = worktree
        self.env = gitsnap.git_env(os.environ if env is None else env)
        self.problem: str | None = None

    def run(self, args: list[str]) -> subprocess.CompletedProcess[bytes] | None:
        if self.problem is not None or self.worktree is None:
            return None
        try:
            return subprocess.run(
                ["git", "-C", self.worktree, "--no-optional-locks", *args],
                shell=False,
                timeout=wrapctx.GIT_TIMEOUT_S,
                capture_output=True,
                check=False,
                env=self.env,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            self.problem = f"git {args[0]} timed out"
            log.warn("wrap_git_timeout", f"{args[0]} verify")
        except OSError as exc:
            self.problem = "git could not run"
            log.warn("wrap_git_unavailable", log.describe_exception(exc))
        return None

    def answer(self, args: list[str]) -> bool | None:
        """Exit 0 → True, 1 → False, anything else → None (rev-parse --verify --quiet, merge-base --is-ancestor)."""
        cp = self.run(args)
        if cp is None:
            return None
        if cp.returncode not in (0, 1):
            log.warn("wrap_git_failed", f"{args[0]} exit={cp.returncode}")
            return None
        return cp.returncode == 0

    def why(self) -> str:
        return self.problem or "git could not answer"


class _Evaluator:
    def __init__(self, vi: VerifyInputs) -> None:
        self.vi = vi
        facts = vi.facts
        self.base_dir = facts.worktree or (os.path.realpath(facts.workdir) if facts.workdir else None)
        self.base_sha = wrapctx.usable_sha(vi.baseline.head_sha) if vi.baseline is not None else None
        self.git = _Git(facts.worktree, vi.env)
        self.overlap_ids = [o.session_id for o in vi.overlaps]
        self.ran = 0

    # -- targets, results

    def target(self, req: CheckRequest) -> tuple[str, str | None]:
        if req.kind in FILE_KINDS:
            rel, why = resolve_path(req.value, self.base_dir)
            return (req.value, why) if rel is None else (rel, None)
        return req.value, None

    def _attribute(self, row: Row, *paths: str | None) -> None:
        first = wrapctx.attribute(self.vi.basis, row.kind, paths[0] if paths else None)
        reasons = list(first.reasons)
        if first.value not in ("unknown", "n/a"):
            for path in paths[1:]:
                for reason in wrapctx.attribute(self.vi.basis, row.kind, path).reasons:
                    if reason not in reasons:
                        reasons.append(reason)
            value = "mixed" if reasons else "this_session"
        else:
            value = first.value
        row.attribution, row.reasons = value, tuple(reasons)

    @staticmethod
    def _set(row: Row, result: str, summary: str) -> None:
        row.result, row.summary = result, summary

    def fill(self, row: Row) -> None:
        row.created_ms = now_ms()
        path = row.target if row.kind in ("file_created", "file_changed") and row.skip is None else None
        self._attribute(row, path)
        getattr(self, f"_{row.kind}")(row)

    # -- kinds

    def _file_exists(self, row: Row) -> None:
        row.detail = {"exists": None}
        if row.skip is not None:
            return self._set(row, "skipped", f"not checked: {row.skip}")
        exists = os.path.lexists(os.path.join(self.base_dir or "", row.target))
        row.detail["exists"] = exists
        self._set(row, "pass" if exists else "fail", "exists" if exists else "does not exist")

    def _file_created(self, row: Row) -> None:
        basis = self.vi.basis
        row.detail = {"in_baseline_commit": None, "dirty_at_baseline": None, "exists_now": None,
                      "born_before_baseline": None}
        if row.skip is not None:
            return self._set(row, "skipped", f"not checked: {row.skip}")
        path = os.path.join(self.base_dir or "", row.target)
        exists = os.path.lexists(path)
        row.detail.update(dirty_at_baseline=wrapctx.dirty_at_baseline(row.target, basis.dirty_paths), exists_now=exists)
        if basis.unknown_reason is not None or self.vi.baseline is None or self.base_sha is None:
            return self._set(row, "skipped", f"not checked: {basis.unknown_reason or 'no baseline'}")
        inside = self.git.answer(["rev-parse", "--verify", "--quiet", f"{self.base_sha}:{row.target}"])
        if inside is None:
            return self._set(row, "error", f"git could not check the baseline's commit ({self.git.why()})")
        born = _born_before(path, self.vi.baseline.occurred_ms) if exists else None
        row.detail.update(in_baseline_commit=inside, born_before_baseline=born)
        if not exists:
            self._set(row, "fail", "does not exist now")
        elif inside:
            self._set(row, "fail", "was already in the baseline's commit")
        elif born:
            self._set(row, "fail", "existed before the baseline (git doesn't track it)")
        else:
            self._set(row, "pass", "created since the baseline")

    def _file_changed(self, row: Row) -> None:
        facts, basis = self.vi.facts, self.vi.basis
        row.detail = {"status": None, "dirty_at_baseline": None, "overlapping": list(self.overlap_ids)}
        if row.skip is not None:
            return self._set(row, "skipped", f"not checked: {row.skip}")
        row.detail["dirty_at_baseline"] = wrapctx.dirty_at_baseline(row.target, basis.dirty_paths)
        if facts.changes is None:
            why = wrapctx.unavailable_reason(facts, basis, ("diff", "status"))
            return self._set(row, "skipped", f"not checked: {why}")
        match = next((c for c in facts.changes if c.path == row.target), None) \
            or next((c for c in facts.changes if c.orig == row.target), None)
        if match is not None:
            other = match.orig if match.path == row.target else match.path
            if other:
                self._attribute(row, row.target, other)
                row.detail["dirty_at_baseline"] = row.detail["dirty_at_baseline"] or \
                    wrapctx.dirty_at_baseline(other, basis.dirty_paths)
            row.detail["status"] = match.status
            words = _STATUS_WORDS.get(match.status, match.status)
            if match.status == "R":
                words = f"renamed from {wrapctx.clean_text(match.orig or '')}" if match.path == row.target \
                    else f"renamed to {wrapctx.clean_text(match.path)}"
            return self._set(row, "pass", f"changed since the baseline ({words})")
        if os.path.lexists(os.path.join(self.base_dir or "", row.target)):
            head = wrapctx.usable_sha(facts.head_sha)
            tracked = self.git.answer(["rev-parse", "--verify", "--quiet", f"{head}:{row.target}"]) if head else False
            if tracked is None:
                return self._set(row, "error", f"git could not check the file ({self.git.why()})")
            if not tracked:
                return self._set(row, "skipped", "not checked: git ignores this file, so it can't show a change")
        self._set(row, "fail", "no change since the baseline")

    def _subject(self, sha: str) -> str | None:
        cp = self.git.run(["log", "-1", "-z", "--no-color", "--no-decorate", "--no-show-signature",
                           "--format=%s", sha, "--"])
        if cp is None or cp.returncode != 0:
            return None
        return cp.stdout.rstrip(b"\x00\n").decode("utf-8", "replace")[: wrapctx.SUBJECT_MAX]

    def _commit(self, row: Row) -> None:
        facts, basis = self.vi.facts, self.vi.basis
        row.detail = {"sha": None, "subject": None, "after_baseline": None}
        if facts.commits is None:
            why = wrapctx.unavailable_reason(facts, basis, ("log",))
            return self._set(row, "skipped", f"not checked: {why}")
        matches = [c for c in facts.commits if c.sha.startswith(row.target)]
        if len(matches) > 1:
            return self._set(row, "error", "the prefix matches several of the session's commits")
        if matches:
            commit = matches[0]
            row.target = commit.sha
            row.detail.update(sha=commit.sha, subject=commit.subject[: wrapctx.SUBJECT_MAX], after_baseline=True)
            return self._set(row, "pass", f"committed since the baseline: {wrapctx.clean_text(commit.subject)[:120]}")
        cp = self.git.run(["rev-parse", "--verify", "--quiet", f"{row.target}^{{commit}}"])
        if cp is None or cp.returncode not in (0, 1):
            return self._set(row, "error", f"git could not look up the commit ({self.git.why()})")
        if cp.returncode == 1:
            row.detail["after_baseline"] = False
            return self._set(row, "fail", "no single commit matches this sha")
        sha = cp.stdout.decode("ascii", "replace").strip()
        row.target = sha
        row.detail.update(sha=sha, subject=self._subject(sha))
        in_base = self.git.answer(["merge-base", "--is-ancestor", sha, self.base_sha]) if self.base_sha else None
        if facts.commits_capped:
            on_head = self.git.answer(["merge-base", "--is-ancestor", sha, facts.head_sha or "HEAD"])
            if on_head is None or in_base is None:
                return self._set(row, "error", f"git could not place the commit ({self.git.why()})")
            after = on_head and not in_base
        else:
            after = False
        row.detail["after_baseline"] = after
        if after:
            return self._set(row, "pass", "committed since the baseline")
        self._set(row, "fail", "already in the baseline's history" if in_base
                  else "not on the current branch since the baseline")

    def _check_command(self, row: Row) -> None:
        view = self.vi.checks
        row.detail = {"argv": None, "exit_code": None, "duration_ms": None, "timed_out": False, "output_tail": ""}
        why = checks.unavailable_reason(view)
        if why is not None:
            return self._set(row, "skipped", f"not run: {why}")
        spec = view.find(row.target)
        if spec is None:
            return self._set(row, "skipped", "not run: checks.toml has no check with this name for this repository")
        row.detail["argv"] = list(spec.argv)
        if self.vi.deadline - time.monotonic() < MIN_CHECK_TIME_S:
            return self._set(row, "skipped", "not run: the time budget for check commands is used up")
        result = checks.run_check(spec, self.vi.facts.worktree or "", self.vi.deadline, env=self.vi.env)
        self.ran += 1
        row.detail.update(exit_code=result.exit_code, duration_ms=result.duration_ms, timed_out=result.timed_out,
                          output_tail=result.output_tail)
        if result.error is not None:
            return self._set(row, "error", f"could not start: {wrapctx.clean_text(result.error)}")
        if result.timed_out:
            why = "the time budget for check commands ran out" if result.budget_cut else f"its timeout is {spec.timeout_s} s"
            return self._set(row, "timeout", f"timed out after {_seconds(result.duration_ms)} ({why})")
        took = _seconds(result.duration_ms)
        if result.exit_code == 0:
            return self._set(row, "pass", f"exit 0 in {took}")
        last = _last_line(result.output_tail)
        self._set(row, "fail", f"exit {result.exit_code} in {took}" + (f": {last}" if last else ""))


def evaluate(claims: Sequence[Claim], vi: VerifyInputs) -> tuple[list[Row], list[list[str]], int]:
    """One evidence row per distinct check, in order of first citation; check commands run last,
    each at most once (§3.5). Returns the rows, each claim's evidence ids, and how many commands ran."""
    ev = _Evaluator(vi)
    rows: dict[tuple[str, str, bool], Row] = {}
    order: list[Row] = []
    claim_ids: list[list[str]] = []
    for i, claim in enumerate(claims):
        ids: list[str] = []
        for req in claim.checks:
            target, skip = ev.target(req)
            key = (req.kind, target, skip is None)
            row = rows.get(key)
            if row is None:
                row = Row(id=uuid.uuid4().hex, kind=req.kind, target=target, claims=[], skip=skip)
                rows[key] = row
                order.append(row)
            if i not in row.claims:
                row.claims.append(i)
            if row.id not in ids:
                ids.append(row.id)
        claim_ids.append(ids)
    for row in order:
        if row.kind != "check_command":
            ev.fill(row)
    for row in order:
        if row.kind == "check_command":
            ev.fill(row)
    return order, claim_ids, ev.ran


# ---------------------------------------------------------------- the pending wrap and the output

PENDING_FORMAT = 1


def git_evidence_text(basis: wrapctx.AttributionBasis) -> str:
    if basis.unknown_reason is not None:
        return f"unknown ({basis.unknown_reason}); no claim can be verified"
    if basis.mixed_reasons:
        return f"mixed ({'; '.join(basis.mixed_reasons)})"
    return "this_session"


def pending_doc(wrap_id: str, vi: VerifyInputs, claims: Sequence[Claim], rows: Sequence[Row],
                claim_ids: Sequence[Sequence[str]], closes: Sequence[Sequence[OpenItem]],
                verified_ms: int) -> dict[str, Any]:
    facts, basis, base = vi.facts, vi.basis, vi.baseline
    if basis.unknown_reason is not None:
        attribution = {"value": "unknown", "reasons": [basis.unknown_reason]}
    else:
        attribution = {"value": "mixed" if basis.mixed_reasons else "this_session", "reasons": list(basis.mixed_reasons)}
    return {
        "format": PENDING_FORMAT,
        "wrap_id": wrap_id,
        "session_id": vi.session_id,
        "verified_ms": verified_ms,
        "tool_version": __version__,
        "baseline": None if base is None else
        {"event_id": base.id, "quality": base.capture_quality, "occurred_ms": base.occurred_ms},
        "repo_root": facts.repo_root,
        "git_common_dir": facts.git_common_dir,
        "worktree_path": facts.worktree,
        "head_sha": facts.head_sha,
        "overlapping": [{"session_id": o.session_id, "run_kind": o.run_kind, "first_ms": o.first_ms,
                         "last_ms": o.last_ms} for o in vi.overlaps],
        "attribution": attribution,
        "checks": {"status": vi.checks.status, "sha256": vi.checks.sha256, "problem": vi.checks.problem},
        "claims": [{"claim_index": i, "text": c.text, "evidence_ids": list(ids),
                    **({"closes": [item.task_id for item in named]} if named else {})}
                   for i, (c, ids, named) in enumerate(zip(claims, claim_ids, closes, strict=True))],
        "evidence": [row.as_pending() for row in rows],
        "changes": None if facts.changes is None else
        [{"status": c.status, "path": c.path, "orig": c.orig} for c in facts.changes],
    }


def verify_output(doc: Mapping[str, Any], vi: VerifyInputs, ran: int,
                  closes: Sequence[Sequence[OpenItem]]) -> dict[str, Any]:
    """What `wrap verify` prints for the model (§4.2): evidence in one line each, and the labels it allows."""
    by_id = {row["id"]: row for row in doc["evidence"]}
    claims_out = []
    for claim in doc["claims"]:
        rows = [by_id[i] for i in claim["evidence_ids"]]
        evidence = []
        for row in rows:
            item = {"id": row["id"], "kind": row["kind"], "target": row["target"], "result": row["result"],
                    "attribution": row["attribution"], "detail": row["summary"]}
            if row["attribution_reasons"]:
                item["attribution_reasons"] = row["attribution_reasons"]
            evidence.append(item)
        allowed = allowed_labels(rows)
        claims_out.append({
            "claim_index": claim["claim_index"],
            "text": claim["text"],
            "evidence": evidence,
            "allowed_labels": allowed,
            "labels_needing_an_answer": [label for label in NEEDS_AN_ANSWER if label not in allowed],
        })
        named = closes[claim["claim_index"]]
        if named:
            claims_out[-1]["closes"] = [{"id": i.item_id, "label": i.label, "text": i.claim} for i in named]
    return {
        "wrap_id": doc["wrap_id"],
        "git_evidence": git_evidence_text(vi.basis),
        "checks": {"status": vi.checks.status, "note": checks.unavailable_reason(vi.checks), "ran": ran},
        "overlapping_sessions": [
            {"session": o.session_id[:8], "run_kind": o.run_kind,
             "folder": log.shorten_home(o.folder) if o.folder else None,
             "first": iso_local(o.first_ms), "last": iso_local(o.last_ms)} for o in vi.overlaps],
        "claims": claims_out,
        "reminder": "Choose each label from allowed_labels, or from labels_needing_an_answer after asking the user. "
                    "A label names the evidence behind a claim. Edits made outside Claude Code can't be told apart "
                    "from this session's work. A claim closes its items only if it is saved as "
                    "verified, confirmed_by_user or dropped.",
    }


# ---------------------------------------------------------------- the `wrap verify` command (§4.2, §2, D-C5)

STOP_IDENTIFY = "Stop: /wrap can't identify this session."
STOP_LEDGER = "Stop: /wrap can't read the ledger; tell the user."
STOP_FAILED = "Stop: /wrap failed; tell the user."
FIX_INPUT = "Fix the claims and run wrap verify again."


class _UsageError(Exception):
    pass


class _HelpShown(Exception):
    pass


def _step_parser(step: str):  # -> argparse.ArgumentParser
    import argparse

    from session_ledger.cli import WRAP_SAVE_HELP, WRAP_VERIFY_HELP, add_wrap_save_arguments, add_wrap_session_arguments

    class Parser(argparse.ArgumentParser):
        """Raises instead of exiting, so usage errors exit 2 with one line (§2)."""

        def error(self, message: str):  # type: ignore[override]
            raise _UsageError(message)

        def exit(self, status: int = 0, message: str | None = None):  # type: ignore[override]
            if message:
                raise _UsageError(message.strip())
            raise _HelpShown()

    parser = Parser(prog=f"session-ledger wrap {step}", description=WRAP_SAVE_HELP if step == "save" else WRAP_VERIFY_HELP)
    add_wrap_session_arguments(parser)
    if step == "save":
        add_wrap_save_arguments(parser)
    return parser


def _fail(code: int, message: str, step: str = "verify") -> int:
    """One line on stderr; a closed stderr is not an error."""
    text = wrapctx.clean_text(" ".join(message.split()))
    try:
        sys.stderr.write(f"wrap-{step}-error: {text}\n")
        sys.stderr.flush()
    except (OSError, ValueError, AttributeError):
        pass
    return code


def _read_stdin(what: str = "claims") -> bytes:
    message = f"the {what} must come as JSON on stdin"
    stdin = sys.stdin
    if stdin is None:
        raise InvalidInput(message)
    try:
        if stdin.isatty():
            raise InvalidInput(message)
        return stdin.buffer.read(STDIN_MAX_BYTES + 1)
    except (OSError, ValueError, AttributeError):
        raise InvalidInput(message) from None


def verify_main(argv: Sequence[str]) -> int:
    """`session-ledger wrap verify --session ID` with the claims on stdin (§4.2).

    Exit 0 with JSON on stdout; 2 on invalid input, before the ledger is read or anything
    runs; 1 when the ledger or the pending file can't be read or written (D-C5).
    """
    started = time.monotonic()
    try:
        log.configure(resolve_paths().log, "wrap-verify")
        try:
            opts = _step_parser("verify").parse_args(list(argv))
        except _HelpShown:
            return 0
        except _UsageError as exc:
            log.warn("wrap_verify_refused", "usage")
            return _fail(2, f"invalid arguments ({exc}).")
        paths = resolve_paths(data_dir=opts.data_dir, db=opts.db)
        log.configure(paths.log, "wrap-verify")
        try:
            session_id = wrapctx.check_session(opts.session, os.environ)
        except wrapctx.SessionCheckError as exc:
            log.warn("wrap_verify_refused", exc.code)
            return _fail(2, f"{exc} {STOP_IDENTIFY}")
        log.set_session(session_id)
        try:
            claims = parse_claims(_read_stdin())
        except InvalidInput as exc:
            log.warn("wrap_verify_refused", "input")
            return _fail(2, f"invalid input: {exc}. {FIX_INPUT}")
        verified_ms = now_ms()
        conn = db.connect(paths.db, busy_timeout_ms=CLI_BUSY_TIMEOUT_MS)
        try:
            spool.ingest_pending(conn, paths.spool_dir)
            baseline, overlaps, _, _ = wrapctx.build_context(session_id, conn, verified_ms)
        finally:
            conn.close()
        workdir = gitsnap.choose_workdir(os.environ.get("CLAUDE_PROJECT_DIR"), wrapctx._cwd())
        facts = wrapctx.collect_git_facts(workdir, baseline)
        basis = wrapctx.attribution_basis(baseline, facts, overlaps)
        closes: tuple[tuple[OpenItem, ...], ...] = ((),) * len(claims)
        if any(claim.closes for claim in claims):  # before any check runs
            why = wrapctx.no_repository_reason(facts, basis)
            here = [] if why is not None else wrapctx.read_items(paths.db, facts, session_id)[0]
            try:
                closes = resolve_closes(claims, here, session_id, why)
            except InvalidInput as exc:
                log.warn("wrap_verify_refused", exc.code)
                return _fail(2, f"invalid input: {exc}. {FIX_INPUT}")
        found = checks.load_checks(paths.checks_file, baseline.occurred_ms if baseline is not None else None)
        view = checks.checks_for(found, facts.worktree, facts.repo_root)
        vi = VerifyInputs(session_id, baseline, facts, overlaps, basis, view, started + checks.CHECKS_BUDGET_S)
        rows, claim_ids, ran = evaluate(claims, vi)
        wrap_id = new_wrap_id()
        doc = pending_doc(wrap_id, vi, claims, rows, claim_ids, closes, verified_ms)
        try:
            prune_pending(paths.pending_dir, now_ms())
        except PendingError as exc:
            log.warn("pending_prune_failed", log.describe_exception(exc))
        write_pending(paths.pending_dir, wrap_id, doc)
        wrapctx._write(json.dumps(verify_output(doc, vi, ran, closes), indent=2, ensure_ascii=False) + "\n")
        counts = {r: sum(1 for row in rows if row.result == r) for r in ("pass", "fail", "error", "timeout", "skipped")}
        log.info(
            "wrap_verify",
            f"claims={len(claims)} evidence={len(rows)} "
            + " ".join(f"{k}={v}" for k, v in counts.items())
            + f" checks={view.status} ran={ran} closes={sum(len(named) for named in closes)} "
            f"baseline={'yes' if baseline else 'no'} "
            f"ms={int((time.monotonic() - started) * 1000)}",
        )
        return 0
    except db.SchemaTooNewError as exc:
        log.error("wrap_verify_failed", log.describe_exception(exc))
        return _fail(1, f"the ledger database is newer than this session-ledger (schema too new: {exc}). {STOP_LEDGER}")
    except db.LedgerDBError as exc:
        log.error("wrap_verify_failed", log.describe_exception(exc))
        return _fail(1, f"cannot open the ledger database: {log.shorten_home(str(exc))}. {STOP_LEDGER}")
    except PendingError as exc:
        log.error("wrap_verify_failed", log.describe_exception(exc))
        return _fail(1, f"{log.shorten_home(str(exc))}. {STOP_FAILED}")
    except BaseException as exc:  # the outermost boundary of the command
        log.error("wrap_verify_failed", log.describe_exception(exc))
        return _fail(1, f"{log.describe_exception(exc)}. {STOP_FAILED}")


# ---------------------------------------------------------------- wrap save: the decisions (§4.3, D-D3)

ANSWERS_MAX = 4
QUESTION_MAX = 300
ANSWER_MAX = 300
NOTE_MAX = 500
ANSWER_RESULTS = ("pass", "fail")


@dataclass(frozen=True)
class Answer:
    question: str
    answer: str
    result: str  # pass | fail
    claims: tuple[int, ...]


@dataclass(frozen=True)
class TaskDecision:
    claim_index: int
    label: str
    note: str | None


@dataclass(frozen=True)
class Decisions:
    answers: tuple[Answer, ...]
    tasks: tuple[TaskDecision, ...]


def _is_index(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _short_text(value: Any, limit: int) -> str | None:
    """The stripped text if it is a non-blank string of at most `limit` characters with no NUL."""
    if not isinstance(value, str) or "\x00" in value:
        return None
    text = value.strip()
    return text if text and len(text) <= limit else None


def _answer(item: Any, where: str) -> Answer:
    if not isinstance(item, dict):
        raise InvalidInput(f"{where} must be an object")
    extra = sorted(set(item) - {"question", "answer", "result", "claims"})
    if extra:
        raise InvalidInput(f"{where} has an unknown key {extra[0]!r}")
    texts: list[str] = []
    for key, limit in (("question", QUESTION_MAX), ("answer", ANSWER_MAX)):
        text = _short_text(item.get(key), limit)
        if text is None:
            raise InvalidInput(f"{where}.{key} must be a non-empty string of at most {limit} characters")
        texts.append(text)
    result = item.get("result")
    if not isinstance(result, str) or result not in ANSWER_RESULTS:
        raise InvalidInput(f'{where}.result must be "pass" or "fail"')
    claims = item.get("claims")
    if not isinstance(claims, list) or not claims or not all(_is_index(c) for c in claims):
        raise InvalidInput(f"{where}.claims must be a non-empty list of claim indexes")
    seen: set[int] = set()
    for claim in claims:
        if claim in seen:
            raise InvalidInput(f"{where}.claims names claim {claim} twice")
        seen.add(claim)
    return Answer(texts[0], texts[1], result, tuple(claims))


def _task(item: Any, where: str) -> TaskDecision:
    if not isinstance(item, dict):
        raise InvalidInput(f"{where} must be an object")
    extra = sorted(set(item) - {"claim_index", "label", "note"})
    if extra:
        hint = " (wrap save links each claim's evidence itself)" if extra[0] == "evidence_ids" else ""
        raise InvalidInput(f"{where} has an unknown key {extra[0]!r}{hint}")
    index = item.get("claim_index")
    if not _is_index(index):
        raise InvalidInput(f"{where}.claim_index must be a whole number from 0")
    label = item.get("label")
    if not isinstance(label, str) or label not in LABELS:
        raise InvalidInput(f"{where}.label must be one of {', '.join(LABELS)}")
    note = item.get("note")
    if note is not None:
        if not isinstance(note, str) or "\x00" in note or len(note.strip()) > NOTE_MAX:
            raise InvalidInput(f"{where}.note must be null or a string of at most {NOTE_MAX} characters")
        note = note.strip() or None
    return TaskDecision(index, label, note)


def parse_decisions(raw: bytes) -> Decisions:
    """The answers and labels from `wrap save`'s stdin (§4.3, D-D1, D-D3). Raises `InvalidInput`."""
    doc = _load_json(raw)
    if not isinstance(doc, dict) or "tasks" not in doc or set(doc) - {"tasks", "answers"}:
        raise InvalidInput('the input must be a JSON object with the key "tasks" and, optionally, "answers"')
    items = doc.get("answers", [])
    if not isinstance(items, list):
        raise InvalidInput("answers must be a list")
    if len(items) > ANSWERS_MAX:
        raise InvalidInput(f"more than {ANSWERS_MAX} answers")
    answers = tuple(_answer(item, f"answers[{i}]") for i, item in enumerate(items))
    items = doc["tasks"]
    if not isinstance(items, list):
        raise InvalidInput("tasks must be a list")
    if len(items) > MAX_CLAIMS:
        raise InvalidInput(f"more than {MAX_CLAIMS} tasks")
    return Decisions(answers, tuple(_task(item, f"tasks[{i}]") for i, item in enumerate(items)))


# ---------------------------------------------------------------- wrap save: the pending wrap, checked (§10)

VERIFY_KINDS = (*FILE_KINDS, "commit", "check_command")
EVIDENCE_RESULTS = ("pass", "fail", "error", "timeout", "skipped")
ATTRIBUTIONS = ("this_session", "mixed", "unknown", "n/a")
WRAP_ATTRIBUTIONS = ("this_session", "mixed", "unknown")
CHECKS_STATUSES = ("absent", "no_entry", "used", "ignored_changed", "invalid")
BASELINE_QUALITIES = ("complete", "partial")
_OVERLAP_KEYS = {"session_id", "run_kind", "first_ms", "last_ms"}


@dataclass(frozen=True)
class PendingClaim:
    index: int
    text: str
    evidence_ids: tuple[str, ...]
    closes: tuple[str, ...] = ()  # full task ids


@dataclass(frozen=True)
class PendingWrap:
    wrap_id: str
    session_id: str
    verified_ms: int
    tool_version: str
    baseline_event_id: str | None
    baseline_quality: str | None
    repo_root: str | None
    git_common_dir: str | None
    worktree_path: str | None
    head_sha: str | None
    overlapping: tuple[dict[str, Any], ...]
    attribution: str
    attribution_reasons: tuple[str, ...]
    checks_status: str
    checks_sha256: str | None
    claims: tuple[PendingClaim, ...]
    evidence: tuple[dict[str, Any], ...]
    changes: tuple[wrapctx.Change, ...] | None


def _malformed(what: str) -> PendingError:
    return PendingError(f"pending wrap is malformed: {what}")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_opt_str(value: Any) -> bool:
    return value is None or isinstance(value, str)


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _is_closes(value: Any) -> bool:
    """What `verify` writes for a claim's items: 1 to 10 full task ids."""
    return _is_str_list(value) and 1 <= len(value) <= MAX_CLOSES_PER_CLAIM and all(WRAP_ID_RE.fullmatch(v) for v in value)


def _one_of(choices: Sequence[str]):
    return lambda value: isinstance(value, str) and value in choices


def _overlap_ok(item: Any) -> bool:
    return (isinstance(item, dict) and set(item) == _OVERLAP_KEYS and isinstance(item["session_id"], str)
            and isinstance(item["run_kind"], str) and _is_int(item["first_ms"]) and _is_int(item["last_ms"]))


def load_pending_wrap(doc: Any, wrap_id: str) -> PendingWrap:
    """The pending wrap `verify` wrote, with every field `save` uses checked (it could have been edited)."""
    if not isinstance(doc, dict):
        raise _malformed("not an object")

    def need(name: str, ok) -> Any:
        if name not in doc or not ok(doc[name]):
            raise _malformed(name)
        return doc[name]

    if not (_is_int(doc.get("format")) and doc["format"] == PENDING_FORMAT):
        raise _malformed(f"format is not {PENDING_FORMAT}")
    if doc.get("wrap_id") != wrap_id:
        raise _malformed("its wrap id is not the one asked for")
    session_id = need("session_id", lambda v: isinstance(v, str) and bool(v))
    verified_ms = need("verified_ms", _is_int)
    tool_version = need("tool_version", lambda v: isinstance(v, str))
    baseline = need("baseline", lambda v: v is None or isinstance(v, dict))
    if baseline is not None:
        if not isinstance(baseline.get("event_id"), str) or not baseline["event_id"]:
            raise _malformed("baseline.event_id")
        if not _one_of(BASELINE_QUALITIES)(baseline.get("quality")):
            raise _malformed("baseline.quality")
    where_now = {name: need(name, _is_opt_str) for name in ("repo_root", "git_common_dir", "worktree_path", "head_sha")}
    overlapping = need("overlapping", lambda v: isinstance(v, list) and all(_overlap_ok(o) for o in v))
    attribution = need("attribution", lambda v: isinstance(v, dict) and _one_of(WRAP_ATTRIBUTIONS)(v.get("value"))
                       and _is_str_list(v.get("reasons")))
    checks_doc = need("checks", lambda v: isinstance(v, dict) and _one_of(CHECKS_STATUSES)(v.get("status"))
                      and _is_opt_str(v.get("sha256")))
    claims_doc = need("claims", lambda v: isinstance(v, list) and len(v) <= MAX_CLAIMS)
    evidence_doc = need("evidence", lambda v: isinstance(v, list))
    changes_doc = need("changes", lambda v: v is None or isinstance(v, list))

    ids: set[str] = set()
    row_checks = (
        ("id", lambda v: isinstance(v, str) and bool(v) and v not in ids),
        ("kind", _one_of(VERIFY_KINDS)),
        ("target", lambda v: isinstance(v, str)),
        ("result", _one_of(EVIDENCE_RESULTS)),
        ("attribution", _one_of(ATTRIBUTIONS)),
        ("attribution_reasons", _is_str_list),
        ("detail", lambda v: isinstance(v, dict)),
        ("summary", lambda v: isinstance(v, str)),
        ("created_ms", _is_int),
        ("claim_index", lambda v: v is None or (_is_int(v) and 0 <= v < len(claims_doc))),
    )
    evidence: list[dict[str, Any]] = []
    for i, row in enumerate(evidence_doc):
        if not isinstance(row, dict):
            raise _malformed(f"evidence[{i}]")
        for key, ok in row_checks:
            if key not in row or not ok(row[key]):
                raise _malformed(f"evidence[{i}].{key}")
        ids.add(row["id"])
        evidence.append(row)

    claims: list[PendingClaim] = []
    closed: set[str] = set()
    for i, item in enumerate(claims_doc):
        if not isinstance(item, dict) or not _is_int(item.get("claim_index")) or item["claim_index"] != i:
            raise _malformed(f"claims[{i}].claim_index")
        text = item.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > CLAIM_MAX or "\x00" in text:
            raise _malformed(f"claims[{i}].text")
        linked = item.get("evidence_ids")
        if not _is_str_list(linked) or len(set(linked)) != len(linked) or any(e not in ids for e in linked):
            raise _malformed(f"claims[{i}].evidence_ids")
        closes: list[str] = []
        if "closes" in item:  # absent in a wrap that 0.2.0 verified
            closes = item["closes"]
            if not _is_closes(closes) or len(set(closes)) != len(closes) or closed.intersection(closes):
                raise _malformed(f"claims[{i}].closes")
            closed.update(closes)
        claims.append(PendingClaim(i, text, tuple(linked), tuple(closes)))

    changes: tuple[wrapctx.Change, ...] | None = None
    if changes_doc is not None:
        found: list[wrapctx.Change] = []
        for i, item in enumerate(changes_doc):
            if (not isinstance(item, dict) or not isinstance(item.get("status"), str)
                    or not isinstance(item.get("path"), str) or not _is_opt_str(item.get("orig"))):
                raise _malformed(f"changes[{i}]")
            found.append(wrapctx.Change(item["status"], item["path"], item.get("orig")))
        changes = tuple(found)

    return PendingWrap(
        wrap_id=wrap_id,
        session_id=session_id,
        verified_ms=verified_ms,
        tool_version=tool_version,
        baseline_event_id=None if baseline is None else baseline["event_id"],
        baseline_quality=None if baseline is None else baseline["quality"],
        repo_root=where_now["repo_root"],
        git_common_dir=where_now["git_common_dir"],
        worktree_path=where_now["worktree_path"],
        head_sha=where_now["head_sha"],
        overlapping=tuple(dict(o) for o in overlapping),
        attribution=attribution["value"],
        attribution_reasons=tuple(attribution["reasons"]),
        checks_status=checks_doc["status"],
        checks_sha256=checks_doc.get("sha256"),
        claims=tuple(claims),
        evidence=tuple(evidence),
        changes=changes,
    )


# ---------------------------------------------------------------- wrap save: the plan (§3.1, §3.2, D-D1, D-D2)


@dataclass(frozen=True)
class PlannedTask:
    claim_index: int
    claim: str
    label: str
    note: str | None
    rows: tuple[Mapping[str, Any], ...]  # the linked evidence: kind, target, result, attribution
    closes: tuple[str, ...] = ()  # the full task ids of the items it names


@dataclass(frozen=True)
class SavePlan:
    pending: PendingWrap
    created_ms: int
    wrap_row: dict[str, Any]
    evidence_rows: tuple[dict[str, Any], ...]
    task_rows: tuple[dict[str, Any], ...]
    tasks: tuple[PlannedTask, ...]
    answer_count: int


def _claims_text(count: int) -> str:
    return "no claims" if count == 0 else f"{count} claim" if count == 1 else f"{count} claims"


def plan_save(pending: PendingWrap, decisions: Decisions, session_id: str, now: int) -> SavePlan:
    """Check the decisions against the pending wrap and build every row to insert (pure).

    Each task is linked to every row `verify` recorded for its claim and to the answers that
    name the claim (D-D1); its label must meet §3.1 on that evidence. Raises `InvalidInput`.
    """
    if pending.session_id != session_id:
        raise InvalidInput(f"the pending wrap {pending.wrap_id[:8]} belongs to another session", "other_session")
    count = len(pending.claims)
    by_claim: dict[int, tuple[int, TaskDecision]] = {}
    for pos, task in enumerate(decisions.tasks):
        if task.claim_index >= count:
            raise InvalidInput(f"tasks[{pos}].claim_index {task.claim_index} is not a claim of this wrap "
                               f"(it has {_claims_text(count)})")
        if task.claim_index in by_claim:
            raise InvalidInput(f"tasks[{pos}] is a second task for claim {task.claim_index}")
        by_claim[task.claim_index] = (pos, task)
    for claim in range(count):
        if claim not in by_claim:
            raise InvalidInput(f"no task for claim {claim}")
    for pos, answer in enumerate(decisions.answers):
        for claim in answer.claims:
            if claim >= count:
                raise InvalidInput(f"answers[{pos}].claims names claim {claim}, which this wrap doesn't have "
                                   f"(it has {_claims_text(count)})")

    wrap_id = pending.wrap_id
    views: dict[str, Mapping[str, Any]] = {}
    evidence_rows: list[dict[str, Any]] = []
    for row in pending.evidence:
        detail = {**row["detail"], "summary": row["summary"], "attribution_reasons": list(row["attribution_reasons"])}
        evidence_rows.append({
            "id": row["id"], "wrap_id": wrap_id, "claim_index": row["claim_index"], "kind": row["kind"],
            "target": row["target"], "result": row["result"], "attribution": row["attribution"],
            "detail_json": db.canonical_json(detail), "created_ms": row["created_ms"],
        })
        views[row["id"]] = row
    answers_of: dict[int, list[str]] = {}
    for answer in decisions.answers:
        answer_id = uuid.uuid4().hex
        row = {
            "id": answer_id, "wrap_id": wrap_id, "claim_index": answer.claims[0] if len(answer.claims) == 1 else None,
            "kind": "user_answer", "target": answer.question, "result": answer.result, "attribution": "n/a",
            "detail_json": db.canonical_json({"question": answer.question, "answer": answer.answer}),
            "created_ms": now,
        }
        evidence_rows.append(row)
        views[answer_id] = row
        for claim in answer.claims:
            answers_of.setdefault(claim, []).append(answer_id)

    linked = {c.index: [*c.evidence_ids, *answers_of.get(c.index, [])] for c in pending.claims}
    for pos, task in enumerate(decisions.tasks):
        problem = label_problem(task.label, [views[i] for i in linked[task.claim_index]])
        if problem is not None:
            raise InvalidInput(f"tasks[{pos}] (claim {task.claim_index}): label {task.label!r} isn't allowed: "
                               f"{problem}", "labels")

    task_rows: list[dict[str, Any]] = []
    planned: list[PlannedTask] = []
    for claim in pending.claims:
        _, task = by_claim[claim.index]
        ids = linked[claim.index]
        task_rows.append({
            "id": uuid.uuid4().hex, "wrap_id": wrap_id, "session_id": pending.session_id,
            "repo_root": pending.repo_root, "claim_index": claim.index, "claim": claim.text, "label": task.label,
            "evidence_ids_json": db.canonical_json(ids), "note": task.note, "created_ms": now,
        })
        planned.append(PlannedTask(claim.index, claim.text, task.label, task.note, tuple(views[i] for i in ids),
                                   claim.closes))

    wrap_row = {
        "id": wrap_id, "session_id": pending.session_id, "baseline_event_id": pending.baseline_event_id,
        "baseline_quality": pending.baseline_quality, "repo_root": pending.repo_root,
        "git_common_dir": pending.git_common_dir, "worktree_path": pending.worktree_path,
        "head_sha": pending.head_sha, "overlapping_json": db.canonical_json(list(pending.overlapping)),
        "checks_status": pending.checks_status, "checks_sha256": pending.checks_sha256, "claim_count": count,
        "verified_ms": pending.verified_ms, "tool_version": pending.tool_version, "created_ms": now,
    }
    return SavePlan(pending, now, wrap_row, tuple(evidence_rows), tuple(task_rows), tuple(planned),
                    len(decisions.answers))


# ---------------------------------------------------------------- wrap save: one transaction (MD7)

_COLUMNS = {
    "wraps": ("id", "session_id", "baseline_event_id", "baseline_quality", "repo_root", "git_common_dir",
              "worktree_path", "head_sha", "overlapping_json", "checks_status", "checks_sha256", "claim_count",
              "verified_ms", "tool_version", "created_ms"),
    "evidence": ("id", "wrap_id", "claim_index", "kind", "target", "result", "attribution", "detail_json",
                 "created_ms"),
    "tasks": ("id", "wrap_id", "session_id", "repo_root", "claim_index", "claim", "label", "evidence_ids_json",
              "note", "created_ms"),
    "closures": ("task_id", "closed_by_task_id", "wrap_id", "created_ms"),
}


class AlreadySaved(Exception):
    """The ledger already has a wrap with this id."""


def _insert(conn: sqlite3.Connection, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
    if not rows:
        return
    columns = _COLUMNS[table]
    conn.executemany(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        [tuple(row[c] for c in columns) for row in rows],
    )


@dataclass(frozen=True)
class ItemOutcome:
    """What saving a claim did to one item it names (docs/M3.md §4.4)."""

    item_id: str
    label: str
    claim: str  # the item's own text
    state: str  # closes | still_open | already_closed | replaced


@dataclass(frozen=True)
class SaveResult:
    items: Mapping[int, tuple[ItemOutcome, ...]]  # by claim index, only for claims that name items
    open_now: int | None  # the repository's open items after this wrap; None without a repository


def _checked_item(conn: sqlite3.Connection, plan: SavePlan, claim_index: int, task_id: str) -> NamedItem:
    """The item, if `verify` could have accepted it; the pending file could have been edited since."""
    item, wrap_row = named_item(conn, task_id), plan.wrap_row
    if (item is None or item.label not in ITEM_LABELS or item.session_id == wrap_row["session_id"]
            or not wrapctx.same_repository(item.git_common_dir, item.repo_root,
                                           wrap_row["git_common_dir"], wrap_row["repo_root"])):
        raise _malformed(f"claims[{claim_index}].closes")
    return item


def _close_items(conn: sqlite3.Connection, plan: SavePlan) -> tuple[dict[int, tuple[ItemOutcome, ...]], list[dict[str, Any]]]:
    """What happens to each item the claims name, and the `closures` rows to insert. Only reads."""
    outcomes: dict[int, tuple[ItemOutcome, ...]] = {}
    rows: list[dict[str, Any]] = []
    for task, task_row in zip(plan.tasks, plan.task_rows, strict=True):
        found: list[ItemOutcome] = []
        for task_id in task.closes:
            item = _checked_item(conn, plan, task.claim_index, task_id)
            if item.closed:
                state = "already_closed"
            elif not item.current:
                state = "replaced"
            elif task.label not in CLOSING_LABELS:
                state = "still_open"
            else:
                state = "closes"
                rows.append({"task_id": task_id, "closed_by_task_id": task_row["id"],
                             "wrap_id": plan.wrap_row["id"], "created_ms": plan.created_ms})
            found.append(ItemOutcome(item.item_id, item.label, item.claim, state))
        if found:
            outcomes[task.claim_index] = tuple(found)
    return outcomes, rows


def write_wrap(conn: sqlite3.Connection, plan: SavePlan) -> SaveResult:
    """The wrap, its evidence, its tasks and what they close, in one `BEGIN IMMEDIATE` transaction; all or nothing."""
    common, root = plan.wrap_row["git_common_dir"], plan.wrap_row["repo_root"]
    with db.transaction(conn):
        if conn.execute("SELECT 1 FROM wraps WHERE id = ?", (plan.wrap_row["id"],)).fetchone() is not None:
            raise AlreadySaved(plan.wrap_row["id"])
        baseline = plan.wrap_row["baseline_event_id"]
        if baseline is not None and conn.execute("SELECT 1 FROM events WHERE id = ?", (baseline,)).fetchone() is None:
            raise _malformed("its baseline event is not in the ledger")
        outcomes, closure_rows = _close_items(conn, plan)
        _insert(conn, "wraps", [plan.wrap_row])
        _insert(conn, "evidence", plan.evidence_rows)
        _insert(conn, "tasks", plan.task_rows)
        _insert(conn, "closures", closure_rows)
        open_now = None if common is None and root is None else \
            len(open_items(conn, git_common_dir=common, repo_root=root))
    return SaveResult(outcomes, open_now)


# ---------------------------------------------------------------- wrap save: the summary (§4.3, D-D5)

SUMMARY_TARGET_MAX = 60
UNCOVERED_SHOWN = 50
OUTSIDE_EDITS = "Edits made outside Claude Code during the session can't be told apart from this session's work."
_LABEL_WIDTH = max(len(shown) for shown in LABEL_SHOWN.values())


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _evidence_word(row: Mapping[str, Any]) -> str:
    if row["kind"] == "user_answer":
        word = f"answer {row['result']}"
    else:
        target = row["target"][: wrapctx.SHORT_SHA] if row["kind"] == "commit" else row["target"]
        word = f"{row['kind']} {_cut(wrapctx.clean_text(target), SUMMARY_TARGET_MAX)} {row['result']}"
    if row["attribution"] in ("mixed", "unknown"):
        word += f" ({row['attribution']})"
    return word


def _uncovered(pending: PendingWrap) -> list[wrapctx.Change] | None:
    if pending.changes is None:
        return None
    named = {row["target"] for row in pending.evidence if row["kind"] in FILE_KINDS}
    return [c for c in pending.changes if c.path not in named and (c.orig is None or c.orig not in named)]


def _outcome_line(outcome: ItemOutcome, label: str) -> str:
    """One item under the claim that names it, with the item's own text, so that a wrong match shows."""
    text = f'"{wrapctx.clean_text(outcome.claim)}"'
    if outcome.state == "closes":
        return f"  closes {outcome.item_id} ({outcome.label}): {text}"
    if outcome.state == "already_closed":
        return f"  already closed {outcome.item_id}: {text} (by another wrap)"
    if outcome.state == "replaced":
        return f"  replaced {outcome.item_id}: {text} (its session saved a new wrap)"
    article = "an" if label == "open" else "a"
    return f"  still open {outcome.item_id}: {text} ({article} {LABEL_SHOWN[label]} claim closes nothing)"


def format_summary(plan: SavePlan, result: SaveResult) -> str:
    """What `wrap save` prints (§4.3): it names labels and evidence, never says that work is done."""
    pending = plan.pending
    lines = [f"Wrap {pending.wrap_id[:8]} saved for session {pending.session_id[:8]}: "
             f"{_claims_text(len(plan.tasks))}.", ""]
    for task in plan.tasks:
        words = ", ".join(_evidence_word(row) for row in task.rows) or "no evidence"
        line = f"{LABEL_SHOWN[task.label]:<{_LABEL_WIDTH}}  {wrapctx.clean_text(task.claim)} · {words}"
        if task.note:
            line += f" · note: {wrapctx.clean_text(task.note)}"
        lines.append(line)
        lines.extend(_outcome_line(outcome, task.label) for outcome in result.items.get(task.claim_index, ()))
    if plan.tasks:
        lines.append("")
    counts: dict[str, int] = {}
    for task in plan.tasks:
        counts[task.label] = counts.get(task.label, 0) + 1
    lines.append(f"Labels: {label_counts_text(counts)}")
    open_now = "not available (no git repository found)" if result.open_now is None else result.open_now
    lines.append(f"Open items in this repository now: {open_now}")
    reasons = f" ({'; '.join(pending.attribution_reasons)})" if pending.attribution_reasons else ""
    lines.append(f"Git evidence: {pending.attribution}{reasons}")
    if pending.overlapping:
        lines.append(f"Overlapping sessions: {len(pending.overlapping)}")
        lines.extend(f"  {o['session_id'][:8]}  {o['run_kind']}  {iso_local(o['first_ms'])} → {iso_local(o['last_ms'])}"
                     for o in pending.overlapping)
    else:
        lines.append("Overlapping sessions: none")
    header = "Changed files no file check names:"
    uncovered = _uncovered(pending)
    if uncovered is None:
        lines.append(f"{header} not available (git facts were not available)")
    elif not uncovered:
        lines.append(f"{header} none")
    else:
        lines.append(f"{header} {len(uncovered)}")
        for change in uncovered[:UNCOVERED_SHOWN]:
            line = f"  {change.status:<9}  {wrapctx.clean_text(change.path)}"
            if change.orig:
                line += f" (from {wrapctx.clean_text(change.orig)})"
            lines.append(line)
        if len(uncovered) > UNCOVERED_SHOWN:
            lines.append(f"  … and {len(uncovered) - UNCOVERED_SHOWN} more")
    lines.append(OUTSIDE_EDITS)
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- the `wrap save` command (§4.3, D-D4)

FIX_DECISIONS = "Fix the decisions and run wrap save again."
RERUN_VERIFY = "Run wrap verify again."


def save_main(argv: Sequence[str]) -> int:
    """`session-ledger wrap save --session ID --wrap WRAP_ID` with the decisions on stdin (§4.3).

    Exit 0 with the summary on stdout; 2 on invalid input, with nothing written; 1 when the
    ledger or the pending file can't be read or written, or the pending file is malformed (D-D4).
    """
    started = time.monotonic()

    def fail(code: int, message: str) -> int:
        return _fail(code, message, "save")

    try:
        log.configure(resolve_paths().log, "wrap-save")
        try:
            opts = _step_parser("save").parse_args(list(argv))
        except _HelpShown:
            return 0
        except _UsageError as exc:
            log.warn("wrap_save_refused", "usage")
            return fail(2, f"invalid arguments ({exc}).")
        paths = resolve_paths(data_dir=opts.data_dir, db=opts.db)
        log.configure(paths.log, "wrap-save")
        try:
            session_id = wrapctx.check_session(opts.session, os.environ)
        except wrapctx.SessionCheckError as exc:
            log.warn("wrap_save_refused", exc.code)
            return fail(2, f"{exc} {STOP_IDENTIFY}")
        log.set_session(session_id)
        wrap_id = opts.wrap if isinstance(opts.wrap, str) else ""
        if not WRAP_ID_RE.fullmatch(wrap_id):
            log.warn("wrap_save_refused", "wrap_id")
            return fail(2, f"--wrap must be the wrap id that wrap verify printed. {RERUN_VERIFY}")
        try:
            decisions = parse_decisions(_read_stdin("decisions"))
            try:
                doc = read_pending(paths.pending_dir, wrap_id)
            except PendingMissing:
                log.warn("wrap_save_refused", "no_pending")
                return fail(2, f"no pending wrap {wrap_id[:8]}: it was saved already, is older than 24 hours, "
                               f"or the id is wrong. {RERUN_VERIFY}")
            plan = plan_save(load_pending_wrap(doc, wrap_id), decisions, session_id, now_ms())
        except InvalidInput as exc:
            log.warn("wrap_save_refused", exc.code)
            if exc.code == "other_session":
                return fail(2, f"{exc}. {RERUN_VERIFY}")
            return fail(2, f"invalid input: {exc}. {FIX_DECISIONS}")
        conn = db.connect(paths.db, busy_timeout_ms=CLI_BUSY_TIMEOUT_MS)
        try:
            result = write_wrap(conn, plan)
        except AlreadySaved:
            try:
                delete_pending(paths.pending_dir, wrap_id)
            except PendingError as exc:
                log.warn("pending_delete_failed", log.describe_exception(exc))
            log.warn("wrap_save_refused", "already_saved")
            return fail(2, f"wrap {wrap_id[:8]} is already saved; its leftover pending file is removed. "
                           "Stop: tell the user it was saved before.")
        finally:
            conn.close()
        try:
            delete_pending(paths.pending_dir, wrap_id)
        except PendingError as exc:
            log.warn("pending_delete_failed", log.describe_exception(exc))
        wrapctx._write(format_summary(plan, result))
        counts = {label: sum(1 for t in plan.tasks if t.label == label) for label in LABELS}
        states = [outcome.state for found in result.items.values() for outcome in found]
        log.info(
            "wrap_save",
            f"tasks={len(plan.tasks)} answers={plan.answer_count} "
            + " ".join(f"{k}={v}" for k, v in counts.items())
            + f" closed={states.count('closes')} "
            + " ".join(f"{s}={states.count(s)}" for s in ("still_open", "already_closed", "replaced"))
            + f" ms={int((time.monotonic() - started) * 1000)}",
        )
        return 0
    except db.SchemaTooNewError as exc:
        log.error("wrap_save_failed", log.describe_exception(exc))
        return fail(1, f"the ledger database is newer than this session-ledger (schema too new: {exc}). {STOP_LEDGER}")
    except db.LedgerDBError as exc:
        log.error("wrap_save_failed", log.describe_exception(exc))
        return fail(1, f"cannot open the ledger database: {log.shorten_home(str(exc))}. {STOP_LEDGER}")
    except PendingError as exc:
        log.error("wrap_save_failed", log.describe_exception(exc))
        return fail(1, f"{log.shorten_home(str(exc))}. {STOP_FAILED}")
    except BaseException as exc:  # the outermost boundary of the command
        log.error("wrap_save_failed", log.describe_exception(exc))
        return fail(1, f"{log.describe_exception(exc)}. {STOP_FAILED}")


# ---------------------------------------------------------------- `skill-text` (§4.6, MD2, D-E4)

SKILL_RESOURCE = ("skill", "SKILL.md")


def skill_bytes() -> bytes:
    """The packaged `/wrap` skill, exactly as shipped."""
    import importlib.resources

    return importlib.resources.files("session_ledger").joinpath(*SKILL_RESOURCE).read_bytes()


def skill_text_main(opts: Any) -> int:
    """`session-ledger skill-text`: the packaged SKILL.md on stdout, byte for byte. Logs nothing."""
    try:
        data = skill_bytes()
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"session-ledger skill-text: cannot read the packaged SKILL.md "
                         f"({log.describe_exception(exc)}); reinstall session-ledger\n")
        return 1
    try:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    except OSError as exc:
        sys.stderr.write(f"session-ledger skill-text: cannot write to stdout ({log.describe_exception(exc)})\n")
        return 1
    return 0
