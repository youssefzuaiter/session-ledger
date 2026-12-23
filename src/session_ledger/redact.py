"""Credentials in the readable file (docs/M4.md §5). The exact copy keeps them.

A few general rules, no list of known values. They can miss things, so they only lower the risk.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator

MARK = "[redacted]"

_NAME = (r"(?<![A-Za-z0-9_])(?P<name>[A-Z0-9_]*"
         r"(?:TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|(?:ACCESS|API|AUTH|ENCRYPTION|MASTER|PRIVATE|SECRET|SIGNING)_?KEY))")
_B64 = r"[A-Za-z0-9+/_-]"
_NAMES = ("TOKEN", "SECRET", "PASS", "KEY")
# Each rule, after the texts of which one must be there: a conversation is mostly tool output without any.
_RULES = tuple((needed, re.compile(rule)) for needed, rule in (
    # the formats of well-known keys
    (("sk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "KGAT_", "AKIA", "ASIA"), r"(?<![\w-])(?P<v>sk-(?=[\w-]*\w{16})(?=[\w-]*\d)[\w-]{20,}|gh[pousr]_\w{20,}|(?:github_pat|KGAT)_\w{20,}|(?:AKIA|ASIA)[0-9A-Z]{16}(?!\w))"),
    # the secret key of `age`, also in small letters, and without its beginning, which a double-click leaves out
    (("SECRET-KEY-", "secret-key-"), r"(?i:(?P<age>AGE-SECRET-KEY-(?:PQ-)?))(?P<v>1[0-9A-Za-z]{20,})"),
    (("1",), r"(?<![0-9A-Za-z])(?P<v>(?P<age>1(?=\d*[A-Za-z])(?:[02-9AC-HJ-NP-Z]{58}|[02-9ac-hj-np-z]{58})))(?![0-9A-Za-z])"),
    (("PRIVATE KEY-----",), r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:\s|\\n)+(?P<v>[A-Za-z0-9+/=]{16,}(?:(?:\s|\\n)+[A-Za-z0-9+/=]{16,})*"
    r"(?:(?:\s|\\n)+[A-Za-z0-9+/=]+(?=(?:\s|\\n)*-----END))?)"),
    # SOME_TOKEN=value, and SOME_TOKEN="value" or "SOME_TOKEN": "value"
    (_NAMES, _NAME + r"""=(?P<v>[^\s"'`;|&()<>\\]{5,}[^\s"'`;|&()<>\\.,:])"""),
    (_NAMES, _NAME + r"""\\?["']?\s{0,3}[:=]\s{0,3}\\?(?P<q>["'])(?P<v>(?!\s)(?:(?!(?P=q))[^\n\\]){6,})\\?(?P=q)"""),
    # Authorization: Bearer value
    (("Bearer ", "bearer "), r"""[Aa]uthorization\\?["']?\s{0,3}[:=]\s{0,3}\\?["'`]?[Bb]earer\s{1,3}(?=[\w.~+/=-]*\d)(?P<v>[\w.~+/=-]{7,}[\w~+/=-])"""),
    # scheme://user:password@host
    (("://",), r"""(?<![\w+.-])[a-z][a-z0-9+.-]{1,20}://(?P<user>[^\s:/@"'`<>]*):(?P<v>[^\s/@"'`<>]{4,})@"""),
    # a key of 32 or 64 bytes in Base64, if a command gets it
    (("printf", "echo", "export"), rf"(?<!{_B64})(?P<v>(?P<key>{_B64}{{43}}=|{_B64}{{86}}==))(?![\w=])"),
))
_PLACEHOLDER = re.compile(r"(?i)your|change|paste|example|sample|placeholder|replace|insert|dummy|redact|generat|random|x{5}|\.\.\.|…|\*{3}"
                          r"|\A(?:password|passwd|secret|string|required|optional|undefined|hidden)\Z")
_REFERENCE = re.compile(r"[$<{\[%@].*|(?:process|os|self|config|settings|import)\.[\w.\[\]]*|(?:~|\.{1,2})?(?:/[\w.@-]+)+/?")
_COMMAND = re.compile(r"(?:printf|echo|export)\b[^|;&\n]*\Z")
_LONG = re.compile(rf"(?<![\w+/=.:@%-])(?!sha\d){_B64}{{32,200}}={{0,2}}(?![\w/.%-])")


def _kind(char: str) -> int:
    return 0 if char.isdigit() else 1 if char.isupper() else 2 if char.islower() else 3


def random_looking(value: str) -> bool:
    """Digits, capitals and small letters in a mix that names and words don't have."""
    kinds = [_kind(c) for c in value]
    return {0, 1, 2} <= set(kinds) and sum(a != b for a, b in zip(kinds, kinds[1:])) >= 0.45 * len(value)


def _genuine(found: re.Match[str]) -> bool:
    """Not a placeholder, a variable, a path, a number, or a default password that repeats the user's name."""
    value, name = found["v"], found.groupdict().get("name")
    if found.groupdict().get("age"):
        return True  # nothing else has this form
    if found.groupdict().get("key") and not _COMMAND.search(found.string[max(0, found.start() - 300) : found.start()]):
        return False
    if found.groupdict().get("user") == value or _REFERENCE.fullmatch(value):
        return False
    if name and value.isdigit() and "PASS" not in name:
        return False
    return random_looking(value) or not _PLACEHOLDER.search(value)


def _spans(text: str) -> Iterator[tuple[int, int]]:
    for needed, rule in _RULES:
        if any(part in text for part in needed):
            for found in rule.finditer(text):
                if _genuine(found):
                    yield found.span("v")


def find(text: str) -> set[str]:
    """The credentials in a text that are unlike any ordinary word, so that they can be hidden elsewhere too."""
    values = {text[start:end] for start, end in _spans(text)}
    return {v for v in values if len(v) >= 12 and re.search(r"\d", v) and re.search(r"[A-Za-z]", v)}


def hide(text: str, known: Iterable[str] = ()) -> str:
    """The text with `[redacted]` for every credential a rule finds, and for the known ones."""
    for value in sorted(known, key=len, reverse=True):
        start = value[:16]  # a shorter one is no credential yet, such as `sk-ant-…`
        if start in text:
            text = re.sub(re.escape(start) + rf"{_B64}*…", MARK + "…", text.replace(value, MARK))  # cut at the end of a line
    done, out = 0, []
    for start, end in sorted(_spans(text)):
        if start >= done:
            out += [text[done:start], MARK]
        done = max(done, end)
    return "".join(out) + text[done:]


def unsure(text: str) -> int:
    """How many other values look random enough to be a credential. In a path, no part between two slashes does."""
    return sum(random_looking(found[0]) and any(map(random_looking, found[0].split("/"))) for found in _LONG.finditer(text))
