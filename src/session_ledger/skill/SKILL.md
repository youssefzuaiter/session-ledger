---
name: wrap
description: Check what this session says it did against git, checks.toml and your answers, and save the result in session-ledger. Only you can start it.
disable-model-invocation: true
allowed-tools: Bash(session-ledger wrap *)
---

# /wrap

session-ledger's facts about this session, filled in by Claude Code before you read this:

!`session-ledger wrap context --session ${CLAUDE_SESSION_ID}`

Follow these steps in order. The session-ledger CLI runs every check and enforces the label rules. Your part: state the claims, choose the checks, ask the user, and pick labels the CLI allows.

## 1. Read the facts

- If any line above starts with `wrap-context-error:` or `Stop:`, tell the user what it says and stop. Run nothing else.
- Note the baseline, the "Git evidence" line, the commits and changed files since the baseline, the overlapping sessions, the checks available, any earlier wraps, the open items from earlier sessions, and this session's own earlier items.

## 2. List the claims

From this conversation, list what this session did or changed, and what it left unfinished:
- at most 30 claims, one sentence each, at most 500 characters;
- concrete: name the file, commit, command or behaviour;
- only this session's work: nothing an overlapping session or the user did by hand, except to close an earlier item (below);
- include work left unfinished, so it can be labelled `open`;
- if this session has its own earlier items, state again each one that still holds: the new wrap replaces the earlier one.

**Closing an earlier item.** If this session settled an open item from an earlier session, or the user says it is settled or no longer wanted, state that as a claim and put the item's id in `closes`, at most 10 ids per claim:

`{"text": "Pushed main to origin", "checks": [], "closes": ["1a2b3c4d"]}`

Use an id only if the claim is about the same thing. Don't restate an earlier item that is still open: it is already recorded. The item closes only if its claim is saved as `verified`, `confirmed_by_user` or `dropped`. Choose the label from the evidence, never to close an item.

If this conversation was compacted, tell the user that claims from before the compaction rest on its summary.

## 3. Choose checks

For each claim, pick at most 10 checks, using the paths, commits and check names in the facts above. Paths are relative to the repository's root.
- `{"kind": "file_created", "path": "…"}`: the file didn't exist at the baseline and exists now.
- `{"kind": "file_changed", "path": "…"}`: git shows the file changed since the baseline (also new, deleted or renamed).
- `{"kind": "file_exists", "path": "…"}`: the file exists now. It can show a claimed file is missing, never who made it.
- `{"kind": "commit", "sha": "…"}`: a commit made since the baseline; 7 to 64 hexadecimal characters.
- `{"kind": "check_command", "name": "…"}`: a check listed under "Checks" above, by its exact name. Never invent one.

A claim with no fitting check gets `"checks": []`.

## 4. Run wrap verify

Run this as one Bash command with the Bash timeout set to 600000 ms, your claims as JSON between the two heredoc lines:

```
session-ledger wrap verify --session ${CLAUDE_SESSION_ID} <<'EOF'
{"claims": [{"text": "Added the --since flag to the list command", "checks": [{"kind": "file_changed", "path": "src/listing.py"}, {"kind": "check_command", "name": "unit tests"}]}]}
EOF
```

Claude Code asks the user to approve it; that is expected. It prints JSON with the `wrap_id` and, for each claim, its evidence, `allowed_labels` and `labels_needing_an_answer`. If it fails, its last line on stderr says what to do: fix the claims and run it again (at most twice), or stop and tell the user.

## 5. Ask the user

Pick at most 4 questions about what the evidence can't settle: mixed or unknown evidence and failed checks first, then claims with no evidence. Ask about an earlier item only if this conversation touched it or the user mentioned it. One question may cover several items. Ask them all in one message, numbered, each naming the claims it is about, and wait for the answers. Skip this step if nothing needs asking.

Record each answer: `question` and `answer` (each at most 300 characters, the user's words as closely as you can), `result` ("pass" if the user confirms the claims, "fail" if the user says they don't hold), and `claims` (their indexes). An answer changes what its claims allow: "pass" allows `confirmed_by_user`; any answer allows `dropped`; "fail" allows `failed` and rules out `verified`.

## 6. Run wrap save

Choose one label for every claim, from its `allowed_labels`, or from `labels_needing_an_answer` when an answer allows it:
- `verified` whenever it is allowed;
- otherwise `confirmed_by_user` when the user confirmed it;
- `failed` when a linked check or answer failed;
- `open` for work this session left unfinished;
- `dropped` when the user decided not to do it;
- `claimed_only` when nothing above settles it.

Never choose a label that isn't allowed; the CLI refuses it. A `note` (at most 500 characters, or null) may say why, for example what an open claim still needs.

Run this as one Bash command, with the `wrap_id` from step 4 in place of WRAP_ID, one task per claim, and no `answers` key if you asked nothing:

```
session-ledger wrap save --session ${CLAUDE_SESSION_ID} --wrap WRAP_ID <<'EOF'
{"answers": [{"question": "Does the --since flag work for you?", "answer": "Yes, I tried it.", "result": "pass", "claims": [0]}],
 "tasks": [{"claim_index": 0, "label": "confirmed_by_user", "note": null}]}
EOF
```

Claude Code asks the user to approve it too. If it fails, its last line on stderr says what to do: fix the decisions and run it again (at most twice), run `wrap verify` again, or stop and tell the user.

## 7. Show the summary

Show the summary `wrap save` printed, as it is, in a code block. Add no words that say the work is done, complete or finished: the labels and the evidence speak for it. It shows which items closed, next to the claim that closed them, and how many are still open in this repository. If any claim is `open` or `failed`, you may name them in one sentence.
