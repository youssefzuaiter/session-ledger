"""Run-kind detection (docs/M1.md §5.4).

Pure: reads only the environment mapping it is given and never starts a
process. Only the mapped result is returned; the value of
`CLAUDE_CODE_ENTRYPOINT` is never stored or logged.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from session_ledger import log

OVERRIDE_ENV = "SESSION_LEDGER_RUN_KIND"
ENTRYPOINT_ENV = "CLAUDE_CODE_ENTRYPOINT"

_OVERRIDES = frozenset({"interactive", "headless"})
_ENTRYPOINTS = {
    "cli": "interactive",
    "claude-desktop": "interactive",
    "sdk-cli": "headless",
}


@dataclass(frozen=True)
class RunKind:
    kind: str  # interactive | headless | unknown
    basis: str  # env_override | entrypoint | none


def detect_run_kind(env: Mapping[str, str]) -> RunKind:
    """§5.4: override, then entrypoint, then `unknown`. Never guesses."""
    override = env.get(OVERRIDE_ENV)
    if override:
        if override in _OVERRIDES:
            return RunKind(override, "env_override")
        log.warn("invalid_run_kind_override", "ignored; expected interactive or headless")
    mapped = _ENTRYPOINTS.get(env.get(ENTRYPOINT_ENV) or "")
    if mapped is not None:
        return RunKind(mapped, "entrypoint")
    return RunKind("unknown", "none")
