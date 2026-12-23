"""Text made safe to print. Small and import-free: `start-note` loads it inside its 600 ms (docs/M3.md §8)."""

from __future__ import annotations


def clean_text(text: str) -> str:
    """One printable line: undecodable bytes as `\\xNN`, control and format characters escaped."""
    try:
        raw = text.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        raw = text.encode("utf-8", "backslashreplace")
    decoded = raw.decode("utf-8", "backslashreplace")
    out: list[str] = []
    for ch in decoded:
        if ch.isprintable():
            out.append(ch)
        elif ch in "\n\t\r":
            out.append({"\n": "\\n", "\t": "\\t", "\r": "\\r"}[ch])
        else:
            out.append(ch.encode("unicode_escape").decode("ascii"))
    return "".join(out)
