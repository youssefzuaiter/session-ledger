"""The readable file keeps tables, code and tool calls, and hides credentials (docs/M4.md §3.4, §5).

Every credential here is made up in the test.
"""

from __future__ import annotations

import base64
import hashlib

import pytest
from test_readable import body, claude, full, result, set_zone, use, user  # noqa: F401 (set_zone: times in UTC)

from session_ledger import readable, redact

KEY = base64.urlsafe_b64encode(bytes(range(7, 39))).decode()  # 32 bytes, as an encryption key is usually written
DIGEST = "".join(f"{b:02x}" for b in range(90, 122))
ODD = "Zk3vQ9xT1mB7rW2pLs8NcY4hJd6GfA0e"


def test_a_table_stays_a_table() -> None:
    table = ["| Name | Count | Note |", "|:---|---:|:---:|", "| a \\| b | 1 | `x | y` |", "| **c** |  | two<br/>lines |"]
    reply = body(claude("Here:\n\n" + "\n".join(table) + "\n\nDone."))
    assert "\nHere:\n\n" + "\n".join(table).replace("<br/>", "\\<br/>") + "\n\nDone.\n" in reply

    typed = body(user("\n".join(table[:3]))).split("\n")[1:4]
    assert [line.rstrip() for line in typed] == table[:3]


def test_code_blocks_keep_their_fences_and_language() -> None:
    blocks = ["```python\n# not a heading\nx = a < b  # <tag>\n```", "~~~sh\n```\necho *_*\n~~~",
              "1. step\n\n   ```json\n   {\"a\": 1}\n   ```"]
    assert body(claude("\n\n".join(blocks))) == "## Claude, 16:39\n" + "\n\n".join(blocks) + "\n"

    log = "  File \"<stdin>\", line 1\n    a  b    c\n    ~~~^^^\n```\n# x\n*y*"
    got = body(user(f'see\n<pasted_content id="a1">\n{log}\n</pasted_content id="a1">\nwhy?'), claude("ok"))
    assert got == f"## You, 16:38\nsee\n\n[pasted]\n````\n{log}\n````\n\nwhy?\n\n## Claude, 16:39\nok\n"


def test_tool_calls_are_grouped_in_order_within_one_turn() -> None:
    got = body(
        claude(use("Read", "a", file_path="/x/a.py"), use("Bash", "b", description="Run the tests")),
        result("text of the file", "a"),
        result("Exit code 1\n3 passed\n\nValueError: bad <input>\n", "b", error=True),
        claude(use("Edit", "c", file_path="/x/a.py"), minute=3),
        result("<tool_use_error>File has been modified since read</tool_use_error>\nmore", "c", error=True),
        claude("Fixed.", minute=4),
        claude(use("Bash", "d", command="ls"), minute=5),
        user("go on", 6),
        claude(use("Bash", "e", command="pwd"), minute=7),
    )
    assert got == """\
## Claude, 16:39
> Read: /x/a.py\x20\x20
> Bash: Run the tests (failed)\x20\x20
> ↳ Exit code 1: ValueError: bad \\<input>\x20\x20
> Edit: /x/a.py (failed)\x20\x20
> ↳ File has been modified since read

Fixed.

> Bash: ls

## You, 16:44
go on

## Claude, 16:45
> Bash: pwd
"""


def test_credentials_are_redacted() -> None:
    made_up = {
        "sk": "sk-" + "test0Synthetic" * 2, "ant": "sk-ant-api03-" + "Ab1x_9" * 8, "ghp": "ghp_" + "S1nthetic" * 4,
        "gho": "gho_" + "S1nthetic" * 4, "aws": "AKIA" + "SYNTHETIC0TEST00", "word": "correct-horse", "url": "pa55-w0rd!",
        "secret": "Synth3tic/Va+lue9", "pat": "github_pat_" + "S1nthetic" * 3, "kaggle": "KGAT_" + "0123456789abcdef" * 2, "pem": "MIISynthetic0" * 5 + "\n" + "AbC1" * 16 + "\nshort=",
    }
    texts = [
        f"use {made_up['sk']}, {made_up['ant']} or `{made_up['ghp']}`", f"git clone https://me:{made_up['gho']}@host/x.git",
        f"id {made_up['aws']} {made_up['pat']}.", "DB_PASSWORD=12345678 PGPASSWORD=my-old-password API_KEY=Q7x5YoUr9Zk3vT1m",
        f"echo {base64.b64encode(bytes(range(150, 214))).decode()} > key", f"DB_PASSWORD={made_up['word']} ./run --fast", f"DATABASE_URL=\"postgres://app:{made_up['url']}@db:5432/x\"",
        f"export AUTH_SECRET='{made_up['secret']}' && npm start", f'{{"WEBHOOK_SECRET": "{made_up["secret"]}"}}',
        f"-----BEGIN PRIVATE KEY-----\n{made_up['pem']}\n-----END PRIVATE KEY-----", f'KeyError: "{made_up["kaggle"]}"',
        'curl -H "Authorization: Bearer my.synthetic-t0ken/a+b=" https://x.test/api', '{"authorization": "bearer synthetic-t0ken"}', "Authorization: Bearer synthetic-t0ken.",
    ]
    shown = [
        "use [redacted], [redacted] or `[redacted]`", "git clone https://me:[redacted]@host/x.git",
        "id [redacted] [redacted].", "DB_PASSWORD=[redacted] PGPASSWORD=[redacted] API_KEY=[redacted]",
        "echo [redacted] > key", "DB_PASSWORD=[redacted] ./run --fast", 'DATABASE_URL="postgres://app:[redacted]@db:5432/x"',
        "export AUTH_SECRET='[redacted]' && npm start", '{"WEBHOOK_SECRET": "[redacted]"}',
        "-----BEGIN PRIVATE KEY-----\n[redacted]\n-----END PRIVATE KEY-----", 'KeyError: "[redacted]"',
        'curl -H "Authorization: Bearer [redacted]" https://x.test/api', '{"authorization": "bearer [redacted]"}', "Authorization: Bearer [redacted].",
    ]
    for text, want in zip(texts, shown, strict=True):
        assert body(claude(f"```\n{text}\n```")) == f"## Claude, 16:39\n```\n{want}\n```\n"
        assert body(user(text)).replace("  \n", "\n") == f"## You, 16:38\n{want}\n"

    # A key recognised in one place is hidden in the others too, also before it, escaped, or cut at the end of a line.
    around = body(
        user(f"what is {KEY}?"),
        claude(f"The value `{KEY}`:", use("Bash", "b", command=f"printf '%s' '{KEY}' | shasum -a 256")),
        claude(use("Bash", "c", command="x" * 160 + f" {KEY}"), minute=3),
        result(f"Exit code 1\nbad key {KEY}", "c", error=True),
    )
    assert KEY[:8] not in around and around.count("[redacted]") == 5
    assert "what is [redacted]?" in around and "The value `[redacted]`:" in around
    assert "> Bash: printf '%s' '[redacted]' | shasum -a 256" in around and "bad key [redacted]" in around
    longer = f"{ODD}Xy9"
    got = full(user(f"{ODD} {longer} admin12"), claude(f"API_KEY={ODD} API_TOKEN={longer} DB_PASSWORD=admin12"))
    assert "\n[redacted] [redacted] admin12\n" in got  # a value like a word is only hidden where it's given
    assert "API_KEY=[redacted] API_TOKEN=[redacted] DB_PASSWORD=[redacted]\n" in got
    assert got.startswith("# [redacted] [redacted] admin12\n")  # the title too
    got = body(user(f"$ openssl rand -base64 24\n{ODD}"), claude(f"```\ncurl -H 'Authorization: Bearer {ODD}'\n```"))
    assert ODD not in got and got.count("[redacted]") == 2 and "Not redacted" not in got
    header = readable.Header("~/x", "s", "x.zip", (f"- **Git:** API_KEY={made_up['sk']}",))
    assert "- **Git:** API_KEY=[redacted]\n" in "".join(readable.render(readable.Conversation(), header))
    assert "Not redacted" not in around


AGE = "1" + "QPZRY9X8GF2TVDW0S3JN54KHCE6MUA7L"[::-1] + "SYNTHET9C0KEY0VALUE2345ZZZ"  # 59 characters, as in a real one


@pytest.mark.parametrize(("text", "shown"), [
    (f"AGE-SECRET-KEY-{AGE}", "AGE-SECRET-KEY-[redacted]"),
    (f"age-secret-key-{AGE.lower()}", "age-secret-key-[redacted]"),
    (f"AGE-SECRET-KEY-PQ-{AGE}", "AGE-SECRET-KEY-PQ-[redacted]"),  # the newer kind
    (f"AGE-SECRET-KEY-{AGE[:40]}", "AGE-SECRET-KEY-[redacted]"),  # not copied to its end
    (f"AGE-SECRET-KEY-{AGE.replace('SYNTHE', 'XXXXXX')}", "AGE-SECRET-KEY-[redacted]"),  # looks like a placeholder
    (AGE, "[redacted]"),  # what a double-click copies
    (AGE.lower(), "[redacted]"),
])
def test_age_secret_keys_are_redacted(text: str, shown: str) -> None:
    """docs/M5.md §1: the key that opens the backup."""
    assert len(AGE) == 59
    got = body(user(f"is it {text}?"), claude(f"```\necho '{text}' | age -d\n```", use("Bash", command=f"echo {text}")))
    assert got == (f"## You, 16:38\nis it {shown}?\n\n## Claude, 16:39\n```\necho '{shown}' | age -d\n```\n\n"
                   f"> Bash: echo {shown}\n")


def test_a_shortened_age_key_is_hidden_too() -> None:
    got = body(user(f"AGE-SECRET-KEY-{AGE}"), claude(use("Bash", command="x" * 160 + f" AGE-SECRET-KEY-{AGE}")))
    assert AGE[:12] not in got and got.count("[redacted]") == 2


def test_what_only_resembles_an_age_secret_key_stays() -> None:
    plain = ["AGE-SECRET-KEY-1… begins a key", "AGE-SECRET-KEY-1...", "AGE-SECRET-KEY-<yours>", f"age{AGE.lower()}",
             f"age-recipient age{AGE.lower()}", "1" + "0" * 58, f"{AGE}X", f"{AGE[:-1]}", f"x{AGE}", AGE[:30] + AGE[30:].lower()]
    for text in plain:
        assert body(claude(f"```\n{text}\n```")) == f"## Claude, 16:39\n```\n{text}\n```\n"


def test_ordinary_technical_text_is_not_redacted() -> None:
    plain = [
        "commit bc15bbd, " + DIGEST[:40], "session 5198ad7f-2ae0-4b71-afa9-675fe8d893fb", f"sha256 {DIGEST}",
        f"printf '%s' '{DIGEST}'", f'integrity="sha256-{KEY}"', f"echo sha256-{KEY}", "SHA256:" + KEY[:43],
        "src/components/Button2/IndexPage3/useToken.ts", "PRIVATE_KEY=/etc/ssl/private/key1.pem", "TOKEN_FILE=~/.config/token",
        "NODE_ENV=production PORT=8080", "MAX_TOKEN=128000", "CACHE_KEY=users-2024-v1", "key=value1234567", "token = read_token()",
        "ENCRYPTION_KEY= ", "AUTH_SECRET=...", "AUTH_SECRET=change-me-to-32-random-characters", "API_KEY=$API_KEY",
        'AUTH_SECRET="$(openssl rand -base64 32)"', "API_KEY=process.env.API_KEY", 'DB_PASSWORD="password"', "API_KEY=<your key>",
        "postgres://postgres:postgres@localhost:5432/x", "postgres://user:password@host/x", "http://localhost:3000/a@2x.png",
        "sk-learn-1-5-migration-guide-for-teams", "sk-learn-hyperparameterSearchForTeams", "AKIASYNTHETIC0TEST00X is longer",
        "test_Step2ThatChecksTheReadableFile", 'grep "AUTH_SECRET=" x.txt "some file"', "AKIA is how those ids begin", "-----BEGIN PRIVATE KEY----- starts such a block",
        "the password is long", "ghp_ and sk- are prefixes",
        "Authorization: Bearer authentication is used", "Authorization: Bearer <token-123456>", "Authorization: Bearer $TOKEN_1234567",
        'headers["Authorization"] = f"Bearer {token1234567}"', "Authorization: Bearer YOUR_TOKEN_123", "KGAT_ is how those begin",
        "/Users/me/Library/Application Support/Claude/Sessions-2/1a2b3c4d-5e6f-4a1b-8c2d-3e4f5a6b7c8d/9f8e7d6c-5b4a-4c3d-2e1f-0a9b8c7d6e5f/venv313",
        'grep -c "ENCRYPTION_KEY=" ~/.zsh_history | tail -5', 'grep "AUTH_SECRET=" "some file"',
    ]
    for text in plain:
        assert body(claude(f"```\n{text}\n```")) == f"## Claude, 16:39\n```\n{text}\n```\n"

    # The start of a key is no credential, even where the whole key is known.
    short = body(claude(f"`sk-synth-…`, not sk-synth-{ODD}"))
    assert short == "## Claude, 16:39\n`sk-synth-…`, not [redacted]\n"

    # Random-looking, but nothing says what it is: kept, and the last line says where to look.
    got = body(user(f"is {ODD} ours?"), claude(f"echo ok; {KEY} is", use("Bash", command=f"ls {ODD}"), minute=2))
    assert got == (f"## You, 16:38\nis {ODD} ours?\n\n## Claude, 16:40\necho ok; {KEY} is\n\n> Bash: ls {ODD}\n\n---\n\n"
                   "*Not redacted, please check: 3 random-looking values that may be credentials "
                   "(You, 14 Dec 2026, 16:38; Claude, 14 Dec 2026, 16:40).*\n")


def test_new_redaction_rules_come_with_a_new_number() -> None:
    """Without it, the readable files that are already there would keep what the new rules hide (docs/M4.md §4.1).

    If this fails because you changed a rule: raise `readable.RULES`, then put both new values here.
    """
    patterns = [rule.pattern for _needed, rule in redact._RULES]
    patterns += [rule.pattern for rule in (redact._PLACEHOLDER, redact._REFERENCE, redact._COMMAND)]
    assert (readable.RULES, hashlib.sha256("\n".join(patterns).encode()).hexdigest()[:16]) == (4, "f07c7791ae808334")
