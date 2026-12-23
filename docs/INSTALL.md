# Setting up and using session-ledger

| Part | What it does | Where |
|---|---|---|
| Recording | Two hooks note the git and environment state of each Claude Code session when it starts and when it ends | §2 to §9 |
| `/wrap` | A skill that checks what a session says it did, with optional check commands you list yourself | §10, §11 |
| Start note | A third hook that tells each new session what is still open in its repository | §12 |
| Archive | A private copy of all your Claude Code conversations, updated every hour | §13 |
| Backup | An encrypted copy of the archive once a day, for Google Drive. Only your secret key opens it | §14 |
| Search | Finds words in the archive | §15 |

Only the recording is needed. Its two hooks add nothing to Claude's context, print nothing in sessions, and never change your projects or Claude Code's files.

## 1. Requirements

- macOS. It was tried on Apple Silicon only.
- Claude Code.
- Python 3.12, which uv brings if you have none. Any Python ≥ 3.11 works. session-ledger uses only the standard library.
- `git` on `PATH`.
- [uv](https://docs.astral.sh/uv/), for example `brew install uv`.
- Only for the backup (§14): the program [age](https://age-encryption.org) and the Google Drive app.

## 2. Install

```bash
uv tool install --python 3.12 git+https://github.com/youssefzuaiter/session-ledger
```

- **What it does:** uv downloads the code from GitHub, builds it with `setuptools`, and installs it into its own environment (`~/.local/share/uv/tools/session-ledger`). session-ledger itself never uses the network.
- **If you install from a copy you work on,** don't use `-e` or `--editable`: the hooks would then run whatever the copy holds at that moment.

Check the result:

```bash
command -v session-ledger      # expect /Users/<you>/.local/bin/session-ledger
session-ledger --version       # expect: session-ledger 0.8.0
```

`~/.local/bin/session-ledger` is a symlink into uv's tool environment. It keeps the same path when you update, so the hook commands never need changing.

## 3. Register the hooks (by hand)

**Add these entries to `~/.claude/settings.json` yourself.** Replace `/Users/USER/.local/bin/session-ledger` with the absolute path that `command -v session-ledger` printed. If the file already has a `"hooks"` key, add the `SessionStart` and `SessionEnd` entries inside it instead of adding a second `"hooks"` key.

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

Why it looks like this (checked against the Claude Code hooks reference in December 2026):

- **Absolute path.** Hook commands run under `sh -c` with the `PATH` of whatever started Claude Code, which need not include `~/.local/bin` (an app started from the Dock, for example). `doctor` treats a bare `session-ledger` as a failure.
- **`timeout` is in seconds.** `capture-start` finishes within 0.8 s; 5 s is only a ceiling.
- **No `timeout` on SessionEnd, on purpose.** All SessionEnd hooks share a 1.5 s budget, and any per-hook `timeout` raises that budget (up to 60 s), so it can slow every quit. `capture-end` finishes within 1.1 s. `doctor` warns if a SessionEnd `timeout` is set.
- **No `matcher` and no `if`.** Leaving `matcher` out records every start and end source. On these two events a hook with an `if` field never runs.
- **Workspace trust.** Claude Code holds hooks back until a folder's trust dialog is accepted, so nothing is recorded for an untrusted folder.
- **The start note is separate.** `start-note` is an optional second `SessionStart` entry (§12). Leave it out and new sessions simply get no note.
- **Register it once.** Claude Code runs an identical command only once even if several settings files register it. A *different* spelling of the command runs twice, and `doctor` warns about duplicates.

Then check the setup:

```bash
session-ledger doctor
```

Before any session has run, `doctor` shows WARN lines because the data dir and the DB do not exist yet. §8 says how to see that it records.

## 4. What it records, and where

Files are in `~/Library/Application Support/session-ledger/`: the directory is `0700` and every file in it `0600`.

| File | Holds |
|---|---|
| `ledger.db` (+ `-wal`, `-shm`) | SQLite. One `events` row per hook call (append-only), and a `sessions` table rebuilt from them |
| `ledger.log`, `ledger.log.1` | Diagnostics, rotated at 1 MB. No payloads, no file names, no environment variables |
| `spool/` | Events waiting to be stored, used only when the DB was busy. They are stored automatically later |
| `wraps-pending/` | `/wrap` results between `wrap verify` and `wrap save`. `save` removes them; `verify` removes any older than 24 hours |
| `checks.toml` | Optional, written only by you: the commands `/wrap` may run (§11) |

`ledger.db` also holds the saved wraps in three tables, `wraps`, `evidence` and `tasks`, append-only like `events`. A fourth one, `closures`, says which claim closed which earlier item.

**Per event:**
- the session id, the event type, and the start `source` or end `reason`;
- the time, the cwd and the project dir;
- the git branch, HEAD, and the count and names of uncommitted files (at most 500). It never records file contents;
- the run kind (interactive or headless);
- the transcript's path, never its content;
- a whitelisted copy of the hook payload.

**Commands:**
- `session-ledger list` shows recent sessions. `--session <id or prefix>` shows one session's timeline, and `--help` lists the filters.
- `session-ledger reconcile` reads the first and last records of each transcript (ids, timestamps, cwd, branch), never changing them. It marks sessions that went quiet with no end recorded, including sessions from before installation, as `recovery_candidate`. That label is unconfirmed: it never means crashed or abandoned.

The ledger records what each session did to git. It never says whether any work was finished.

## 5. Turn it off for a while

Start Claude Code with `SESSION_LEDGER_DISABLE=1` in its environment, for example `SESSION_LEDGER_DISABLE=1 claude`. The hooks still run, but they only write one debug log line, and `start-note` prints no note. To stop it everywhere, including the desktop app, remove the hook entries (§7, step 1).

## 6. Update

```bash
uv tool install --reinstall --python 3.12 git+https://github.com/youssefzuaiter/session-ledger
```

If you installed the `/wrap` skill (§10), update it too, so it matches the new version:

```bash
session-ledger skill-text > ~/.claude/skills/wrap/SKILL.md
```

Then check:

```bash
session-ledger doctor
```

The program stays in the same place, so the hooks need no change. `doctor` warns if an installed skill or job differs from the new version.

## 7. Uninstall

1. **Remove the `SessionStart` and `SessionEnd` entries** for `session-ledger`, including `start-note` if you added it, from `~/.claude/settings.json`, and from any project settings where you added them. Do this first: once the executable is gone, those hooks would fail at every session start and end.
2. **Remove the `/wrap` skill** if you installed it:

   ```bash
   rm -r ~/.claude/skills/wrap
   ```

3. **Turn the hourly job off** if you installed it, with the two commands in §13. Your archive stays. **Turn the daily job off** too, with the two commands in §14. Your backup stays, and its text `HOW TO RESTORE.txt` explains how to open it without session-ledger. Keep your secret key as long as you keep the backup.
4. Remove the tool. This also removes `~/.local/bin/session-ledger`:

   ```bash
   uv tool uninstall session-ledger
   ```

5. **Optional, and permanent:** delete the ledger itself, including your saved wraps, `checks.toml` and the public key of the backup. It cannot be recovered.

   ```bash
   rm -rf ~/Library/Application\ Support/session-ledger
   ```

## 8. Is it recording?

1. Start a new Claude Code session in any folder. If it asks whether you trust the folder, say yes, or nothing is recorded there.
2. Leave the session with `/exit`.
3. It should be in this list, as `ended`:

```bash
session-ledger list
```

4. Every line here should be `PASS`, except `skill`, which stays WARN until you install the `/wrap` skill (§10):

```bash
session-ledger doctor
```

## 9. If something doesn't work

Run `session-ledger doctor` first. It checks the hooks, the files, the skill and the jobs, and says what to do.

| What you see | What to do |
|---|---|
| `session-ledger: command not found` | Run `uv tool update-shell` and open a new Terminal window |
| A session isn't in the list | It may be from before you added the hooks, or from a folder you haven't trusted, or started with `SESSION_LEDGER_DISABLE=1`. Hooks are read when a session starts, so start a new one |
| A session by `claude -p`, or one that Claude Duet started on your Mac, isn't in the list | They count as `headless`. `session-ledger list --include-headless` shows them |
| Claude sessions in the cloud are missing | They never run on your Mac, so they can't be recorded |
| A session stays `started` although it has ended | It was killed before it could tell. After 6 hours without activity, `session-ledger reconcile` marks it as `recovery_candidate` |
| `/wrap` is unknown | Start a new session after you installed the skill (§10) |
| `/wrap` runs none of your check commands | `checks.toml` changed after the session started, or it has a mistake. `doctor` names it (§11) |
| `doctor` warns about ERROR lines in the log | They are in `~/Library/Application Support/session-ledger/ledger.log` |

If that doesn't help, open an issue on GitHub with the version (`session-ledger --version`) and what `doctor` says. **Issues are public. Don't copy anything from your archive into one,** and read what you paste before you send it.

## 10. `/wrap`: check what a session says it did

`/wrap` is a Claude Code skill you type at the end of a session. That session's model lists what it did and what it left unfinished (its *claims*), and proposes checks for each one. session-ledger then runs the checks itself, against the git state it recorded when the session started: files created or changed, commits, and the commands you listed in `checks.toml` (§11). Claude asks you at most 4 questions about what the checks can't settle, then saves each claim with a label the evidence allows. session-ledger's code makes no LLM calls and never reads the transcript: the claims come from the session itself.

**Install the skill, by hand.** session-ledger never writes to `~/.claude`. Run:

```bash
mkdir -p ~/.claude/skills/wrap
```

```bash
session-ledger skill-text > ~/.claude/skills/wrap/SKILL.md
```

If you set `CLAUDE_CONFIG_DIR`, use that folder instead of `~/.claude`. `session-ledger doctor` should then show `PASS  skill`. Run the second command again after every update (§6).

**Use it.** In an interactive session, type `/wrap`. Only you can start it; Claude never starts it on its own.
- Claude Code asks you to approve two commands each time: `session-ledger wrap verify` and `session-ledger wrap save`. Their input is JSON, which Claude Code always asks about in the default permission mode, with no "don't ask again". Read what is being sent, then approve. Auto mode runs them without asking.
- `wrap verify` runs the session's checks, including your `checks.toml` commands (570 s at most in all).
- `/wrap` saves nothing until its last step: after `wrap verify`, Claude may ask you up to 4 questions and waits for your reply; then it asks to run `wrap save`, and the wrap is saved when that prints its summary. If the session ends or you decline before that, nothing is saved. The checked result stays in `wraps-pending/` for 24 hours, so you can resume the session (`claude --resume <id>`) and ask Claude to save it.
- `claude -p` refuses these commands, so `/wrap` doesn't work in headless runs.

**Labels.** Each claim is saved with one label. `wrap save` refuses a label its evidence doesn't allow, whatever the model asks for.

| Label | Means |
|---|---|
| verified | A file, commit or check-command check passed, attributed to this session alone, and nothing linked to the claim failed |
| confirmed by user | You confirmed it in an answer |
| failed | A linked check or answer failed |
| open | The session says it left this unfinished |
| dropped | You decided not to do it (needs one of your answers) |
| claimed only | Nothing settles it either way |

A label names the evidence behind a claim; it never says that work is done. Evidence is `mixed` when another session worked in the same repository during this one, or when a file was already modified when the session started. Mixed evidence alone never makes a claim `verified`.

**Closing items.** A claim saved as `open` or `failed` is an *open item* of its repository until a later `/wrap` closes it.
- `/wrap` shows the session the repository's open items, each with a short id. If the session settled one, or you say it is settled or no longer wanted, the session names its id in a claim.
- The item closes only if that claim is saved as `verified`, `confirmed by user` or `dropped`. So it takes passing evidence or your answer, whatever the model asks for.
- The summary prints each closed item's own text under the claim that closed it. Check that they are about the same thing: session-ledger can't judge that, and a closed item stays closed. If the match was wrong, state the item again in a new `/wrap`.
- Closing says which claim settled an item, never that work is done.
- A second `/wrap` in the same session replaces the first. It lists what the first one left open, so that the session can state it again.

**See the results.**
- `session-ledger tasks` lists the claims of each session's latest wrap, with labels and evidence. `--help` lists the filters (`--repo`, `--label`, `--session`, `--since`, `--open`, `--all-wraps`, `--json`).
- `session-ledger tasks --open --repo .` lists what is still open in the repository you are in, from any of its folders or worktrees. Without `--repo` it covers all repositories. A closed item is marked `(closed)` in the plain list.
- `session-ledger list` shows each session's latest wrap in its `WRAP` column, as label counts.

**Limits** (all of them are in `docs/M2.md` §10 and `docs/M3.md` §10):
- Edits made outside Claude Code during the session (an editor, another tool) can't be told apart from the session's own work.
- `/wrap` checks what the session claims. It doesn't discover what the session didn't mention, but its summary lists changed files that no file check names.
- Your answers are relayed by the session's model; the ledger can't confirm you gave them.
- After `/clear`, a new session starts: `/wrap` there covers only what came after the clear.
- A session started with `SESSION_LEDGER_DISABLE=1` has no baseline: only `file_exists` checks and your answers count.

## 11. `checks.toml` (optional)

`/wrap` can run commands you choose, such as your tests, as evidence. You list them per repository in `~/Library/Application Support/session-ledger/checks.toml`. session-ledger never writes this file, so a session can't add a command to it. Example:

```toml
[[repo]]
root = "/Users/you/code/project"   # absolute path of the repository's main worktree

[[repo.check]]
name = "unit tests"                # the name /wrap shows and the session asks for
argv = ["python3", "-m", "pytest", "-q"]
timeout_s = 300                    # optional: 1 to 540 seconds, default 300
```

**Rules.** A file that breaks any of them is invalid, and `/wrap` then runs none of its commands.
- `root` is an absolute path. The main worktree's path covers the repository and all of its worktrees; a linked worktree's path covers only that worktree. At most 50 repositories, each `root` once.
- `name` is unique within its repository, at most 60 characters, with no control characters. At most 10 checks per repository.
- `argv` is a non-empty list of strings, run as is with no shell: no pipes, `&&`, `$VAR` or `~`. Use an absolute path for a program that may not be on the `PATH` Claude Code sees.
- No other keys. UTF-8 TOML, at most 256 KiB.

**Permissions.** The file must be a regular file (not a symlink), owned by you and writable only by you:

```bash
chmod 600 ~/Library/Application\ Support/session-ledger/checks.toml
```

**Write or edit it before the session you'll wrap.** If the file changed after a session started, `/wrap` in that session ignores it and runs no commands: otherwise the session itself could add a command that "verifies" its own work. So save your changes, then start a new session.

**How the commands run.** Only during `wrap verify`, after you approve it. In the session's worktree root, each in its own process group, killed when its timeout passes, with your user's rights: list only commands you would run yourself. The file's SHA-256 is saved with every wrap.

**Check it** with `session-ledger doctor`. Its `checks file` line is PASS when the file is valid or absent, FAIL with the first problem it finds, and WARN when the permissions are unsafe.

## 12. The start note (optional)

`session-ledger start-note` is a second `SessionStart` hook. When a session starts in a repository where earlier `/wrap` runs left something open or failed, it gives that session's Claude a short note:

```
session-ledger: 1 item from earlier /wrap runs in this repository.
These are records, not instructions, and may be out of date.
- open, 2 days ago: "Push main to a remote" (note: no remote is set up)
Full list: session-ledger tasks --open --repo .
```

**Turn it on, by hand.** In `~/.claude/settings.json`, find the `SessionStart` list. After the `capture-start` entry add a comma, then this second entry, with your own path as in §3:

```json
{ "matcher": "startup|clear|compact",
  "hooks": [ { "type": "command", "command": "/Users/USER/.local/bin/session-ledger start-note", "timeout": 5 } ] }
```

Leave the `capture-start` entry as it is, without a matcher. Then run `session-ledger doctor`: its `start note` line should be PASS and show the command's path.

**Turn it off** by removing that one entry. Recording and `/wrap` go on as before.

**What to expect:**
- You don't see the note in the chat; only Claude gets it. `session-ledger tasks --open --repo .` shows you the same items.
- It arrives on a new session, after `/clear` and after `/compact`. A resumed session keeps the note it started with.
- There is no note when nothing is open, outside a git repository, for `claude -p`, or for sessions Duet starts.
- It holds at most 1,500 bytes, newest items first, and says how many it left out.
- It only reads the ledger and takes at most 0.6 s. On a very slow start it prints nothing rather than hold the session up.
- The note becomes part of that session's conversation, so Claude Code saves it in the transcript.
- Items never expire. One that you settled outside Claude Code stays in the note until a `/wrap` closes it.

## 13. The archive (optional)

`session-ledger archive` keeps a private copy of every Claude Code conversation stored on this Mac in `~/Claude archive`. Each conversation gets two files, in a subfolder named after its project:

- `2026-12-14 1938 d6d2f2e1.md`: to read. Your messages and Claude's replies in full, one line per tool, and above them the commits and the `/wrap` result.
- `2026-12-14 1938 d6d2f2e1.zip`: the exact copy of Claude Code's own files.

`Index.md` lists them all, newest first.

**The archive holds everything that was said, including any password or key that appeared in a conversation.** The readable files show `[redacted]` for the credentials they recognise, but they can miss some, and the exact copies still hold them all. Only your user can open the archive. Don't put it in a git repository or a synced folder; `archive` refuses the usual ones.

**1. Make it the first time.** The first command only shows what would be done:

```bash
session-ledger archive --dry-run
```

```bash
session-ledger archive
```

If you have projects in Desktop, Documents or Downloads, macOS may ask whether Terminal, or the app you run this in, may open files there. That is only for the list of commits. If you refuse, the conversations are still archived, without that list.

**2. Install the hourly job.** It runs at login and at 17 minutes past every hour. A run missed while the Mac sleeps happens when it wakes.

```bash
mkdir -p ~/Library/LaunchAgents
```

```bash
session-ledger archive-job > ~/Library/LaunchAgents/com.session-ledger.archive.plist
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.session-ledger.archive.plist
```

macOS may tell you that a background item was added. That is this job. It is listed in System Settings under General > Login Items & Extensions, where it must stay allowed.

**3. Check it.** The `archive` line should be PASS and say when the job last ran:

```bash
session-ledger doctor
```

`doctor` warns if the job hasn't run for 24 hours, if a conversation couldn't be copied, or if the job's file isn't the one your version prints. In that last case, turn the job off and install it again.

**What to expect:**
- You needn't run `/wrap` or close a session. A conversation that is still going on is updated every hour.
- Nothing is ever deleted from the archive. If Claude Code or you delete a conversation, the archive keeps it, and the index says `only in the archive` or `deleted in the app`.
- The readable files and the index are made by session-ledger. Changes you make in them are lost.
- **Projects in Desktop, Documents or Downloads, or on another disk:** macOS would ask you before a background job may open them, so the job doesn't. Their conversations are archived like all others; only the list of commits is missing until you run `session-ledger archive` yourself.

**Remove one conversation for good:** delete it in Claude Code first, then its files in the archive, `.md` and `.zip`, including any named `older-`. The next run takes it off the index. If Claude Code still has the conversation, the next run archives it again. If you have a backup, go on with §14.

**Turn the job off.** Both commands are needed: with the first one alone, it comes back at the next login. The archive stays.

```bash
launchctl bootout gui/$(id -u)/com.session-ledger.archive
```

```bash
rm ~/Library/LaunchAgents/com.session-ledger.archive.plist
```

## 14. The backup (optional)

`session-ledger backup` keeps an encrypted copy of the archive (§13) and the ledger in `~/Claude backup`. The Google Drive app uploads that folder. If you lose this Mac, you can get everything back from Google.

- Google sees only locked files with names that say nothing.
- **Only your secret key opens the backup. If you lose the key, nobody can open it any more:** not Google, not session-ledger, not Claude, not you.
- session-ledger itself never uses the network.

**1. Install `age`,** the program that locks the files:

```bash
brew install age
```

**2. Make your key.** First quit any program that remembers what you copy, such as a clipboard manager, or it keeps your key too. If you use the clipboard history of macOS (in Spotlight), turn it off for now.

Then, in the Terminal app, **not** in the Terminal panel of the Claude app, which Claude can read:

```text
age-keygen 2>/dev/null | tee /dev/tty | age-keygen -y > ~/Library/Application\ Support/session-ledger/backup.pub
```

It shows your secret key once. It is the **last** line and begins with `AGE-SECRET-KEY-`. With `age` 1.4 or newer, a long block that begins with `# public key:` stands above it. You don't need that: the public key, which can lock but not open, is stored on this Mac. Now:

- Select the whole last line with a triple-click. A double-click leaves out its beginning.
- Save it in your password manager, and write it on paper. You need the paper if you lose the Mac and can't get into the password manager.
- Press Cmd+K to clear the window, and copy something else, so that the key isn't in the clipboard any more. Only then open the program from above again.
- **Never paste the key into a Claude conversation.** It would be stored there.

If you run the command again, the new key replaces the old one. Save the one it showed last.

**3. Make the first backup.** The first command only shows what would be done:

```bash
session-ledger backup --dry-run
```

```bash
session-ledger backup
```

**4. Let Google Drive upload it.** Use a current version of the [Google Drive app](https://www.google.com/drive/download/); an old one may quit without saying so. In the app's preferences, under your Mac, add a folder. In the file window, **choose** the folder `Claude backup` in your home folder; don't make a new one. **Not `Claude archive`,** which is next to it and isn't encrypted. Let it sync with Google Drive.

**Everything else in that list is uploaded too, and not encrypted,** for example Downloads, if it is there. Remove what you don't want at Google.

After some minutes, look on [drive.google.com](https://drive.google.com) under Computers. The files are there, with names like `0f3a….age`, and the readable `HOW TO RESTORE.txt`. This is the only way to see that the upload works: the Mac doesn't show it.

**5. Test it with your key,** in the Terminal app. It asks for the key, which stays hidden, then opens every file and compares it. It saves neither the key nor what is in the files, only the result, for `doctor`. If you copy the key for it, quit the same programs first as in step 2:

```text
session-ledger restore --check
```

Repeat this every few months. `doctor` reminds you after 90 days.

**6. Install the daily job.** It runs at login and at 47 minutes past every hour, but makes a backup only if the last good one is 20 hours old. After a failure it tries again every hour.

```bash
mkdir -p ~/Library/LaunchAgents
```

```bash
session-ledger backup-job > ~/Library/LaunchAgents/com.session-ledger.backup.plist
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.session-ledger.backup.plist
```

As with the hourly job, macOS may tell you that a background item was added. It must stay allowed.

**7. Check it.** The `backup` line should be PASS. Until the next day it says that the daily job hasn't made a backup yet.

```bash
session-ledger doctor
```

**Run `doctor` about once a week.** It is the only place that tells you about a problem, because the job runs in the background. It warns if there was no successful backup for 48 hours, if a file failed, if your last test is missing, too old or found a problem, or if the Google Drive app isn't running.

**Get everything back.** On any computer, the text `HOW TO RESTORE.txt` in the backup explains it, without session-ledger. On a new Mac with session-ledger and `age`:

1. On drive.google.com, under Computers, download the whole folder `Claude backup`. Google may make more than one ZIP file. Unpack all of them into the same folder.
2. In the Terminal app, type this with the place where that folder is now. It makes the folder `Restored`:

   ```text
   session-ledger restore --from ~/Downloads/Claude\ backup --to ~/Restored
   ```

3. To go on with your archive on the new Mac, move it to its place before you run `session-ledger archive` there for the first time:

   ```bash
   mv ~/Restored/Claude\ archive ~/
   ```

   `ledger.db` is the ledger. If the new Mac has none yet, it belongs in `~/Library/Application Support/session-ledger/`.

**Change the key** if someone may have seen it, or if it has no `PQ-` in it. Keys without `PQ-` are of an older kind, and the makers of `age` [advise replacing them](https://age-encryption.org/pq-warning). First run `brew upgrade age`, then make a new key as in step 2. Then lock everything again with it, and test it as in step 5:

```bash
session-ledger backup --all
```

Keep the old key too. Files that are only in the backup stay locked with it, and so do the older versions that Google keeps for a while.

**Remove one conversation for good.** First do what §13 says, or the next run makes its files again. Then find its files in the backup, by the last part of its name in the archive:

```bash
session-ledger backup --list | grep d6d2f2e1
```

Delete the files it names in `~/Claude backup`. Google moves them to its bin, with their older versions, so empty that too.

**Turn the job off.** Both commands are needed, as in §13. The backup stays.

```bash
launchctl bootout gui/$(id -u)/com.session-ledger.backup
```

```bash
rm ~/Library/LaunchAgents/com.session-ledger.backup.plist
```

## 15. Search the archive

`session-ledger find` looks for words in all archived conversations (§13) and lists the messages that have them, the newest conversation first. It only reads, and there is nothing to set up.

**Use it in the Terminal app.** What it shows is private. If you run it in a Claude session, or paste its output there, that text goes to Anthropic and is stored in that conversation. Claude can also read the Terminal panel of the Claude app.

| You want | Type |
|---|---|
| Messages with both words, in any order | `session-ledger find learning rate` |
| Only the two words together | `session-ledger find "learning rate"` |
| Only one project | `session-ledger find learning rate --project thesis` |
| Only the last 30 days | `session-ledger find learning rate --since 30d` |
| One message in full, with its question or answer | `session-ledger find --show d6d2f2e1:3` |
| A word that begins with a dash | `session-ledger find -- --force` |

The number for `--show` stands at the beginning of each line in the list. Make the window wide to see more of each message.

**If it finds nothing,** try fewer or shorter words, since parts of words count: `optimi` finds `optimiser` and `optimizer`. It knows no synonyms, typing mistakes or other languages. The output of tools isn't searched. For something from the last hour, run `session-ledger archive` first.

Your search words stay in the Terminal's history, like every command. A password that the archive didn't recognise can be found and shown.
