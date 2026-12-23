"""CP-B hook input tests (T13–T19). Per the approved CP-B test-level note, the
stdin cases run `hookio` in a guarded child process that reads its real fd 0;
"no event" means no HookInput is returned. CP-C re-runs them end to end."""

from __future__ import annotations

import json
import os
import pty
import subprocess
from pathlib import Path
from typing import Any

import pytest
from helpers import ROOM, child_env, python_argv

from session_ledger import log
from session_ledger.config import MAX_STDIN_BYTES, PAYLOAD_JSON_MAX_BYTES, STDIN_BUDGET_MS
from session_ledger.db import canonical_json
from session_ledger.hookio import WHITELIST, HookInput, Rejected, parse_payload, read_stdin

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "payloads"
ALL_FIXTURES = sorted(FIXTURES.glob("*.json"))
CP0_UNKNOWN_NAMES = {
    "scratchpad_dir",
    "prompt_id",
    "seconds_since_last_response",
    "context_tokens",
    "prompt_cache_likely_expired",
    "estimated_cache_write_usd",
}
VALID = {"session_id": "abc-123", "cwd": "/tmp/x", "hook_event_name": "SessionStart", "source": "startup"}

CHILD = """
import dataclasses, json, os, sys
from pathlib import Path
from session_ledger import hookio, log
from session_ledger.deadline import Deadline
out, log_path, mode = sys.argv[1], sys.argv[2], sys.argv[3]
log.configure(Path(log_path), "capture-start")
if mode == "close0":
    os.close(0)
inp, raw = hookio.read_hook_input(0, Deadline(800))
Path(out).write_text(json.dumps({
    "status": raw.status,
    "nbytes": len(raw.data),
    "elapsed_ms": raw.elapsed_ms,
    "input": None if inp is None else dataclasses.asdict(inp),
}))
"""


def _run_child(tmp_path: Path, stdin: Any, data: bytes | None = None, mode: str = "-") -> tuple[dict[str, Any], str]:
    """Run CHILD with `stdin` as fd 0; returns its result and the log text."""
    out, log_path = tmp_path / "result.json", tmp_path / "child.log"
    proc = subprocess.Popen(
        python_argv(CHILD, str(out), str(log_path), mode),
        env=child_env(),
        stdin=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
    )
    stdout, stderr = proc.communicate(input=data, timeout=30)
    assert (proc.returncode, stdout, stderr) == (0, b"", b""), stderr.decode(errors="replace")
    return json.loads(out.read_text()), (log_path.read_text() if log_path.exists() else "")


def _pipe_child(tmp_path: Path, data: bytes) -> tuple[dict[str, Any], str]:
    return _run_child(tmp_path, subprocess.PIPE, data)


# ------------------------------------------------------------------ T13


def test_t13_all_cp0_fixtures_present() -> None:
    assert len(ALL_FIXTURES) == 62


@pytest.mark.parametrize("path", ALL_FIXTURES, ids=[p.stem for p in ALL_FIXTURES])
def test_t13_cp0_fixture_is_whitelisted(path: Path) -> None:
    raw = json.loads(path.read_bytes())
    got = parse_payload(path.read_bytes())
    assert isinstance(got, HookInput)
    expected = {k: v for k, v in raw.items() if k in WHITELIST}
    assert dict(got.stored_payload) == expected
    assert got.unknown_fields == tuple(sorted(k for k in raw if k not in WHITELIST))
    assert set(got.unknown_fields) <= CP0_UNKNOWN_NAMES
    assert (got.session_id, got.cwd, got.transcript_path) == (raw["session_id"], raw["cwd"], raw["transcript_path"])
    assert (got.source, got.reason, got.model) == (raw.get("source"), raw.get("reason"), raw.get("model"))


def test_t13_unknown_names_across_fixtures_match_cp0() -> None:
    seen: set[str] = set()
    for path in ALL_FIXTURES:
        got = parse_payload(path.read_bytes())
        assert isinstance(got, HookInput)
        seen.update(got.unknown_fields)
    assert seen == CP0_UNKNOWN_NAMES


def test_t13_resume_fields_dropped_and_only_names_logged(tmp_path: Path) -> None:
    log_path = tmp_path / "t13.log"
    log.configure(log_path, "capture-start")
    data = (FIXTURES / "s4-run1-start-resume.json").read_bytes()
    raw = json.loads(data)
    got = parse_payload(data)
    assert isinstance(got, HookInput)
    assert got.unknown_fields == (
        "context_tokens",
        "estimated_cache_write_usd",
        "prompt_cache_likely_expired",
        "scratchpad_dir",
        "seconds_since_last_response",
    )
    assert set(got.stored_payload) == {"session_id", "transcript_path", "cwd", "hook_event_name", "source"}
    (line,) = log_path.read_text().splitlines()
    assert " DEBUG capture-start 8d908865 payload_unknown_fields " in line
    assert line.endswith(
        "context_tokens,estimated_cache_write_usd,prompt_cache_likely_expired,scratchpad_dir,seconds_since_last_response"
    )
    for value in (raw["scratchpad_dir"], str(raw["context_tokens"]), str(raw["seconds_since_last_response"]), "0.4593"):
        assert value not in line


def test_t13_valid_payload_through_real_stdin(tmp_path: Path) -> None:
    data = (FIXTURES / "s11b-end-prompt-input-exit.json").read_bytes()
    result, log_text = _pipe_child(tmp_path, data)
    assert result["status"] == "eof"
    raw = json.loads(data)
    assert result["input"]["stored_payload"] == {k: v for k, v in raw.items() if k in WHITELIST}
    assert result["input"]["unknown_fields"] == ["prompt_id", "scratchpad_dir"]
    assert "payload_unknown_fields prompt_id,scratchpad_dir" in log_text
    assert raw["prompt_id"] not in log_text


def test_unknown_field_names_are_sanitised_in_the_log(tmp_path: Path) -> None:
    log_path = tmp_path / "names.log"
    log.configure(log_path, "c")
    payload = dict(VALID)
    payload["tok en=\nX"] = "secret-value-1"
    payload["z" * 200] = "secret-value-2"
    got = parse_payload(json.dumps(payload).encode())
    assert isinstance(got, HookInput)
    text = log_path.read_text()
    assert len(text.splitlines()) == 1
    assert "tok?en??X" in text and "z" * 64 in text and "z" * 65 not in text
    assert "secret-value" not in text


# ------------------------------------------------------------------ T14–T16


def test_t14_empty_stdin_gives_no_input(tmp_path: Path) -> None:
    result, log_text = _pipe_child(tmp_path, b"")
    assert (result["status"], result["input"]) == ("eof", None)
    assert " stdin_empty" in log_text


def test_t14_devnull_stdin_gives_no_input(tmp_path: Path) -> None:
    result, log_text = _run_child(tmp_path, subprocess.DEVNULL)
    assert (result["status"], result["input"]) == ("eof", None)
    assert " stdin_empty" in log_text


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"   \n\t ", "stdin_empty"),
        (b'{"session_id": "abc"', "stdin_malformed_json"),
        (b"not json at all", "stdin_malformed_json"),
        (b"[1, 2]", "stdin_not_object"),
        (b'"a string"', "stdin_not_object"),
        (b"null", "stdin_not_object"),
        (b'{"session_id": "abc\xff\xfe"}', "stdin_invalid_utf8"),
        (b"[" * 100_000 + b"]" * 100_000, "stdin_malformed_json"),
    ],
    ids=["whitespace", "truncated", "garbage", "array", "string", "null", "bad-utf8", "deep-nesting"],
)
def test_t15_bad_input_gives_no_input_and_logs_code(tmp_path: Path, data: bytes, code: str) -> None:
    result, log_text = _pipe_child(tmp_path, data)
    assert result["input"] is None
    assert f" {code}" in log_text


def test_t15_parse_payload_codes_in_process() -> None:
    assert parse_payload(b"") == Rejected("stdin_empty")
    assert parse_payload(b"\xc3\x28") == Rejected("stdin_invalid_utf8")
    assert isinstance(parse_payload(b"{"), Rejected) and parse_payload(b"{").code == "stdin_malformed_json"
    assert parse_payload(b"42") == Rejected("stdin_not_object", "int")


def test_t16_oversize_stdin_is_dropped_at_the_cap(tmp_path: Path) -> None:
    payload = dict(VALID, cwd="/x" * 150_000)  # ~300 KB of otherwise valid JSON
    data = json.dumps(payload).encode()
    assert len(data) > MAX_STDIN_BYTES
    result, log_text = _pipe_child(tmp_path, data)
    assert (result["status"], result["input"], result["nbytes"]) == ("oversize", None, 0)
    assert " stdin_oversize read=0B" in log_text


def test_t16_read_stops_after_cap_plus_one() -> None:
    r, w = os.pipe()
    try:
        os.set_blocking(w, False)
        written = 0
        try:
            while True:
                written += os.write(w, b"x" * 4096)
        except BlockingIOError:
            pass  # the pipe buffer is full
        raw = read_stdin(r, 2000, max_bytes=1000)
        assert raw.status == "oversize" and raw.data == b""
        os.set_blocking(r, False)
        left = len(os.read(r, written + 1))
        assert written - left == 1001  # it read max_bytes + 1, then stopped
    finally:
        os.close(r)
        os.close(w)


# ------------------------------------------------------------------ T17–T18


def _open_pipe_child(tmp_path: Path, data: bytes) -> tuple[dict[str, Any], str]:
    r, w = os.pipe()
    try:
        if data:
            os.write(w, data)
        return _run_child(tmp_path, r)  # the write end stays open in this process
    finally:
        os.close(r)
        os.close(w)


def test_t17_stdin_never_closes_with_nothing_written(tmp_path: Path) -> None:
    result, log_text = _open_pipe_child(tmp_path, b"")
    assert (result["status"], result["input"]) == ("timeout", None)
    assert STDIN_BUDGET_MS <= result["elapsed_ms"] <= (STDIN_BUDGET_MS + 100) * ROOM
    assert " stdin_timeout read=0B" in log_text


def test_t17_stdin_never_closes_after_a_complete_payload(tmp_path: Path) -> None:
    data = (FIXTURES / "s3c-start-startup.json").read_bytes()
    result, log_text = _open_pipe_child(tmp_path, data)
    assert result["status"] == "timeout"
    assert STDIN_BUDGET_MS <= result["elapsed_ms"] <= (STDIN_BUDGET_MS + 100) * ROOM
    assert result["input"]["session_id"] == json.loads(data)["session_id"]
    assert f" stdin_timeout read={len(data)}B" in log_text


def test_t18_tty_stdin_is_not_read(tmp_path: Path) -> None:
    master, slave = pty.openpty()
    try:
        os.write(master, b'{"session_id": "from-the-tty"}\n')
        result, log_text = _run_child(tmp_path, slave)
    finally:
        os.close(master)
        os.close(slave)
    assert (result["status"], result["nbytes"], result["input"]) == ("tty", 0, None)
    assert " stdin_tty" in log_text


def test_t18_closed_stdin_fd(tmp_path: Path) -> None:
    result, log_text = _run_child(tmp_path, subprocess.PIPE, b"", mode="close0")
    assert (result["status"], result["input"]) == ("closed", None)
    assert " stdin_closed" in log_text


# ------------------------------------------------------------------ T19


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        (None, "missing"),
        ("", "empty"),
        ("a" * 129, "too_long"),
        ("a/b", "bad_chars"),
        ("x y", "bad_chars"),
        ("abc\n", "bad_chars"),
        ("ünïcode", "bad_chars"),
        (123, "not_string"),
        (None, "not_string"),
    ],
    ids=["missing", "empty", "too-long", "slash", "space", "newline", "non-ascii", "number", "null"],
)
def test_t19_invalid_session_id_gives_no_input(tmp_path: Path, value: Any, kind: str, request: pytest.FixtureRequest) -> None:
    payload = {k: v for k, v in VALID.items() if k != "session_id"}
    if request.node.callspec.id != "missing":
        payload["session_id"] = value
    assert parse_payload(json.dumps(payload).encode()) == Rejected("invalid_session_id", kind)


def test_t19_boundaries_are_accepted() -> None:
    for sid in ("a" * 128, "A.b_c-9", "8d908865-92b1-4233-9bbc-6b7d84ce4c24"):
        got = parse_payload(json.dumps(dict(VALID, session_id=sid)).encode())
        assert isinstance(got, HookInput) and got.session_id == sid


def test_t19_invalid_session_id_through_real_stdin_never_logs_the_value(tmp_path: Path) -> None:
    bad = "secret token=abcdef/../x"
    result, log_text = _pipe_child(tmp_path, json.dumps(dict(VALID, session_id=bad)).encode())
    assert result["input"] is None
    assert " invalid_session_id bad_chars" in log_text
    assert "secret" not in log_text and "abcdef" not in log_text


# ------------------------------------------------------------------ whitelist types and cap


def test_non_string_whitelisted_value_is_dropped_and_named(tmp_path: Path) -> None:
    log_path = tmp_path / "types.log"
    log.configure(log_path, "c")
    got = parse_payload(json.dumps(dict(VALID, cwd=["/a"], model=7, reason=None)).encode())
    assert isinstance(got, HookInput)
    assert got.cwd is None and got.model is None and got.reason is None
    assert set(got.stored_payload) == {"session_id", "hook_event_name", "source"}
    text = log_path.read_text()
    assert "payload_bad_type cwd,model,reason" in text and "/a" not in text


def test_stored_payload_is_capped_at_8_kb(tmp_path: Path) -> None:
    log_path = tmp_path / "cap.log"
    log.configure(log_path, "c")
    long_cwd = "/" + "d" * 9000
    got = parse_payload(json.dumps(dict(VALID, cwd=long_cwd, model="claude-opus-5-5")).encode())
    assert isinstance(got, HookInput)
    assert len(canonical_json(dict(got.stored_payload))) <= PAYLOAD_JSON_MAX_BYTES
    assert "cwd" not in got.stored_payload and "model" not in got.stored_payload
    assert got.stored_payload["session_id"] == "abc-123" and got.stored_payload["source"] == "startup"
    assert got.cwd == long_cwd and got.model == "claude-opus-5-5"  # typed fields keep the values
    assert "payload_capped cwd,model" in log_path.read_text()


def test_non_ascii_counts_as_escaped_bytes_for_the_cap() -> None:
    cwd = "/" + "é" * 1500  # 1.5k chars, ~9 KB once \u-escaped
    got = parse_payload(json.dumps(dict(VALID, cwd=cwd), ensure_ascii=False).encode())
    assert isinstance(got, HookInput)
    assert "cwd" not in got.stored_payload and got.cwd == cwd
