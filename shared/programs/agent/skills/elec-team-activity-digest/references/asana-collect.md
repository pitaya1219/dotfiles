# Asana collection (run by a Haiku subagent)

You collect facts. You do not judge, rank or summarise across tasks — the caller
does that. Write everything to `<RUN_DIR>/asana.md` in the format at the bottom
and reply with only `done: <changed count> changed, <stalled count> stalled`
(or `failed: <reason>`).

Inputs, given in your prompt: `RUN_DIR`, `START_UTC`, and the project gid.

Before the first call, read
`~/.agent/skills/asana-board-digest/references/asana-queries.md`. It is the
recipe book for this board and records the ways the API quietly loses tasks;
follow it where it differs from anything below. Tools are on the
`claude_ai_Asana` server; call them by full name.

## 1. Lanes

`get_project(project_id, include_sections = true)`. Classify sections by name,
case-insensitively:

- **work**: contains `Doing` or `Code Review`
- **wait**: contains `Checking with`, `In develop` or `Waiting for`

Everything else is unclassified; list those names in the notes.

## 2. Changed tasks

- Pass 1: `search_tasks(projects_any = <gid>, modified_at_after = START_UTC, limit = 100)`
  with the `opt_fields` from the reference.
- Pass 2: `get_tasks(section = <gid>, completed_since = <today 00:00Z>)` for every
  work and wait lane; drop `completed == true`.
- Changed set = pass 1 ∪ pass-2 tasks with `modified_at >= START_UTC`.

For each changed task: `get_task(task_id, include_comments = true, comment_limit = 5,
include_subtasks = false)`. Keep comments created at or after `START_UTC`. A task
with no such comment and not completed in the window is a **quiet change** (a
field edit or reorder) — list it under quiet changes with its name only.

Detect bulk sweeps the way the reference describes (many `modified_at` within
the same minute or two) and list a sweep as one line rather than reading every task.

## 3. Stalled tasks

From pass 2, the tasks whose last update is old, counted in business days with:

```bash
python3 ~/.agent/skills/asana-board-digest/scripts/bizdays.py elapsed <modified_at>
```

- work lanes: 5 or more business days
- wait lanes: 10 or more business days

Skip anything at 20 or more; count those per lane instead.

## Output format (`asana.md`)

Excerpts verbatim, cut at 300 characters with `…`. Times in JST, `MM-DD HH:MM`.

```
## changed
### <task name> | <permalink_url>
- lane: <current lane> | assignee: <name or 未割当> | completed in window: yes/no
- comments in window:
  - <author> <time> — <excerpt>

## quiet changes
- <task name> | <permalink_url>

## sweeps
- <who> changed <field> on <n> tasks around <time>, e.g. <task name>

## stalled
- <lane> | <business days> | <assignee> | <task name> | <permalink_url>

## long-stalled (20+ business days)
- <lane>: <count>

## collection notes
- pass 1 rows: <n> (truncated: yes/no); pass 2 lanes: <names>
- unclassified sections: <names>
- call failures: <what, or none>
```
