# session-ledger

A small command-line tool for macOS that remembers your Claude Code sessions: what changed in Git, what was left open, and everything that was said. It stores all of this on your Mac.

At the end of a session, `/wrap` checks what Claude says it did:

```text
Wrap 3f9c1a20 saved for session d6d2f2e1: 3 claims.

verified           Added the --since flag · file_changed src/cli.py pass, check_command unit tests pass
failed             Updated the README · file_changed README.md fail
open               Left the docs as a draft · no evidence

Labels: 1 verified, 1 failed, 1 open
Open items in this repository now: 2
Git evidence: this_session
Overlapping sessions: none
Changed files no file check names: none
Edits made outside Claude Code during the session can't be told apart from this session's work.
```

Weeks later, you find things again:

```text
$ session-ledger find learning rate
14 Dec 2026  proj  Loss goes up after epoch 3
  d6d2f2e1:2  Claude, 16:39  The learning rate is too high, so the loss jumps over the minimum.
  d6d2f2e1:4  Claude, 16:52  With a learning rate of 0.001 the loss goes down again in every epoch.

1 conversation, 2 messages (1 searched)
```

## What it does

| Part | What you get |
|---|---|
| **Recording** | Two hooks note the Git state when a session starts and when it ends |
| **`/wrap`** | A skill that checks Claude's claims against Git and your own test commands, and saves each one with a label |
| **Start note** | A new session is told what earlier ones left open in that repository |
| **Archive** | Every hour, a readable file and an exact copy of each conversation |
| **`find`** | Searches all archived conversations for words |
| **Backup** | Once a day, an encrypted copy for Google Drive that only your key opens |

Only the recording is needed. Everything else is optional.

A label says what the evidence is. It never says that work is done.

## What you need

- macOS. It was tried on Apple Silicon only.
- Claude Code, Git and [uv](https://docs.astral.sh/uv/). uv brings Python if you have none; 3.11 or newer works.
- Only for the backup: [age](https://age-encryption.org) and the Google Drive app.

It uses no other Python packages.

## Start

**1. Install it:**

```bash
uv tool install --python 3.12 git+https://github.com/youssefzuaiter/session-ledger
```

**2. Add the two hooks** to `~/.claude/settings.json`. Put your own user name in place of `USER`. If the file already has a `"hooks"` part, add the two entries to it:

```json
{
  "hooks": {
    "SessionStart": [
      { "hooks": [ { "type": "command", "command": "/Users/USER/.local/bin/session-ledger capture-start", "timeout": 5 } ] }
    ],
    "SessionEnd": [
      { "hooks": [ { "type": "command", "command": "/Users/USER/.local/bin/session-ledger capture-end" } ] }
    ]
  }
}
```

**3. Start a Claude Code session, leave it with `/exit`, and look:**

```bash
session-ledger list
```

```bash
session-ledger doctor
```

`doctor` checks the setup and says what is missing. For `/wrap`, the archive and everything else, go on with the [guide](docs/INSTALL.md).

## Your data

- **Where it is:** the records in `~/Library/Application Support/session-ledger`, the archive in `~/Claude archive`, the backup in `~/Claude backup`. Only your user can open them.
- **What leaves your Mac:** session-ledger itself never uses the network. Google Drive uploads the encrypted backup, if you set it up. What `/wrap`, the start note or `find` show inside a Claude Code session becomes part of that session, and so goes to Anthropic.
- **The archive holds everything that was said, passwords and keys included.** The readable files hide the kinds of keys they know, but they can miss some. The exact copies hide nothing. Don't put the archive in a Git repository or a synced folder.

## Limits

- Only macOS.
- It reads files whose format Claude Code can change at any time. It was last tried with Claude Code 2.1.334.
- `find` looks for words, not for meaning.
- This is a personal project. I can't promise help or updates.

## How it was built

I built it with Claude Code, one milestone at a time. Each milestone has a spec that was written first, and the tests came before the code. The specs are in [docs](docs/), from [M1](docs/M1.md) to [M7](docs/M7.md). They also name reports and a `CLAUDE.md` that aren't published, because they describe my own Mac.

Two features were tried and dropped, because they missed a mark that was fixed before the test:

| Tried | Result | Needed |
|---|---|---|
| A small local model that answers questions about old conversations | 8 of 20 right | 16 |
| A search by meaning | 13 of 20 found | 15 |

To run the tests, you need `age` (`brew install age`) and pytest. They use only made-up conversations in temporary folders. If session-ledger is already installed, don't start or end a Claude Code session meanwhile, because the tests also check that your real records didn't change:

```bash
python3 -m venv .venv && .venv/bin/pip install pytest && .venv/bin/python -m pytest
```

## Not from Anthropic

This is an independent project. Anthropic didn't make it and doesn't support it. Claude and Claude Code are products of Anthropic.

## Licence

[MIT](LICENSE)
