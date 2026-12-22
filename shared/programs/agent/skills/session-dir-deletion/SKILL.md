---
name: session-dir-deletion
description: Delete the current session directory after session-wrapup completes in ~/agent-sessions
user-invocable: true
trigger: After session-wrapup completes when working in ~/agent-sessions
version: 1.0.0
---

# Session Directory Deletion Skill

## When to Invoke

Run this skill after `session-wrapup` completes when working inside a session directory under `~/agent-sessions`.

## Background

In `~/agent-sessions`, each agent session works inside a dedicated directory named after the session's UUID:

```
~/agent-sessions/session-{SESSION_UUID}/
```

This skill deletes that directory once the session is complete.

## What This Skill Does

Deletes the current session directory (`session-{SESSION_UUID}`) after user confirmation.

## Procedure

1. Resolve the session directory from the current working directory and list its contents (below).
2. Ask the user in the conversation whether to delete it, naming the full path and what it holds. End the message with that question, and do not delete before they answer. The Bash tool has no stdin, so a `read` prompt in the script would see end-of-file instead of an answer.
3. After approval, run the deletion (below).

The current directory may be the session directory itself or any directory below it, such as a clone of a repository. The session directory is found from the path, so do not `cd ..` a fixed number of times.

## Safety Check

The path must be `~/agent-sessions/session-{UUID}` (or below it). Any other location aborts.

```bash
ROOT=$(cd ~/agent-sessions && pwd -P)
[[ "$(pwd -P)" =~ ^"$ROOT"/(session-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(/|$) ]] || {
  echo "ERROR: Not inside a session directory: $(pwd -P)"
  exit 1
}
SESSION_DIR="$ROOT/${BASH_REMATCH[1]}"
ls -A "$SESSION_DIR"
```

## Deletion

Run only after the user approved. Leave the directory first, so the shell is not deleted from under itself.

```bash
cd "$ROOT" && rm -rf -- "$SESSION_DIR" && echo "Deleted: $SESSION_DIR"
```

Run both blocks in one Bash call, since variables do not persist between calls.
