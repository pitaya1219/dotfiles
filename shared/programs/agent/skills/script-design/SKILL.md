---
name: script-design
description: How to structure a script or small tool that talks to the outside world (a CLI, an HTTP API, a database, files) so its decisions are pure, typed and testable - an impureim sandwich (functional core, imperative shell) with closed sets as enums and plans as data. Use when writing, refactoring or reviewing such a script, in Python or shell, or when asked to rate how functional or testable one is.
---

# Script design: a pure core in an impure shell

A script that reads from and writes to other systems tends to braid its
decisions into its I/O: a query, an `if`, a write, another query. That shape
is hard to test without mocks, hard to dry-run, and fails half way through.
This skill is the set of viewpoints for pulling it apart. It is
language-neutral; [references/python.md](references/python.md) and
[references/shell.md](references/shell.md) carry the idioms, and
[references/sources.md](references/sources.md) the reading behind each
viewpoint.

## The shape

Every operation is an **impureim sandwich**:

1. **Gather** (impure): read everything the decision needs.
2. **Decide** (pure): turn what was read into a value: an answer, or a
   **plan** of what to write.
3. **Act** (impure): carry the plan out.

The pure middle does not call I/O, read the clock, draw random numbers, read
the environment, or print. A function that needs one of those takes its
result as an argument: `now`, a `new_uuid` callable, the file's text.

Put the pure functions in their own module (`<tool>core`), the I/O in
another. The split is then visible in imports and can be enforced (see
*Enforce it*). The shell module may re-export core names that callers already
use, so the refactor does not break them.

## Viewpoints

Go through these when writing or reviewing. Each names what to look for and
what to do about it.

### 1. Find the decisions hidden in I/O code

Look for: an `if` on the result of a call, then another call. A loop whose
body reads, decides and writes. A retry or poll loop whose stop condition is
inline.

Do: lift the condition into a pure function over the data read, e.g.
`sync_phase(status) -> Phase`, `track_divergence(phase, since, now, grace)`.
The loop, the sleep and the clock stay in the shell; what they mean moves to
the core.

### 2. Gather first, even at a small cost

When the pure step seems to need more data half way, fetch it up front
instead, and accept a few extra reads. Batch them: one query for every name
rather than one per item. When a later read truly depends on an earlier
decision (the type of a property decides what its value needs), stack
sandwiches, one per level of dependency, each still gather → decide → act.
Do not let the core call back into I/O.

### 3. Separate finding from creating

"Find or create" in one call (command-query mixing) hides writes inside
reads. Split it: find all → compute what is missing (pure) → create the
missing → find again. Keep a single call only when the external system
offers an atomic idempotent upsert that does more than create (e.g. it also
restores a deleted record); say so in that function's docstring.

### 4. Make the plan a value

Have the core return the writes as data, a list of commands, and give the
shell one small interpreter (`apply(commands)`) that carries them out.
Tests then compare commands instead of mocking clients, a dry run is "print
the plan", and the order of writes is reviewable in one place. Refer to
things that do not exist yet (a row about to be inserted) by a placeholder
the interpreter resolves (`NewBlock(uuid)`), not by an id you do not have.

### 5. Validate before the first write

Parse every input, and every value the external system will reject, before
anything is written. When a check needs data from the system, do it in the
gather step, before the act step. The failure mode to avoid: half the rows
inserted, then a bad value, then a cleanup that may itself fail.

### 6. Parse, don't validate, at the boundary

Turn external text into precise types once, where it enters: a status
string into `TaskStatus`, a date string into a `(y, m, d)`, a JSON row into
a named record. Do not pass the raw string inward and check it again
elsewhere. A value the external system may grow (a new property type) gets
an explicit catch-all member (`OTHER`) plus the raw name for messages,
rather than a crash or a silent `str`.

### 7. Make illegal states unrepresentable

- A closed set of values (statuses, priorities, phases, outcomes) is an
  **enum**; two or three fixed strings that never leave the module may be a
  **literal type**.
- "One of several shapes" is a **sum type** (a union of small immutable
  records) matched exhaustively, with the type checker proving no case is
  missing. Not a string tag plus a payload tuple.
- A tuple with meaning gets a name (a record or named tuple).
- Two booleans that cannot both be true are one enum.

### 8. Immutable values

Records are frozen, collections in them are tuples, frozensets or read-only
mappings. The shell may build a dict while gathering, then freeze it into the
value it hands to the core.

### 9. Keep the shell thin and boring

The shell holds what only it can: locks, sessions, retries, sleeps, cleanup
on failure, process exit codes. It should read like a list of steps. If a
shell function has a branch that is not about I/O succeeding or failing, that
branch is a decision and belongs in the core.

### 10. Errors

Raising from the core is fine when it happens before any write (viewpoint 5).
Return an error value instead when the caller must choose between several
outcomes (e.g. `download_error(confirmation) -> Error | None`, then the
shell decides to clean up). Full result types are optional; do not add them
where an exception already fails early and clearly.

## Enforce it

Viewpoints decay unless something checks them.

- A test that parses the core module and fails if it imports anything that
  does I/O (an allow-list of modules).
- A strict type check of the core (and the shell if it is feasible) in the
  same place the tests run: the package build, CI, or a task.
- A lint pass for unused names.

## Refactoring an existing script without changing it

1. Run its tests first; note the count.
2. Move pure helpers to the core unchanged, then extract decisions one
   operation at a time. Keep the public API; re-export.
3. For every read-only command, diff the new output against the installed
   version on real data.
4. For write paths, run the gather and decide steps against the real system
   with every write blocked (wrap the client so writes raise), and inspect
   the plan. Do not write to a real system to test a refactor without asking.
5. List what was not exercised for real, and any behaviour change (e.g.
   "now fails before inserting instead of after"), in the PR description.

## Rating a script

When asked how functional or testable a script is, score out of 10 and name
what costs each point. A rough scale:

| Score | What it looks like |
|---|---|
| 3 | Decisions, I/O and parsing interleaved throughout; tests need mocks of every client. |
| 5 | Pure helpers exist, but the main operations still read, decide and write in turns. |
| 6-7 | A core module with no I/O; most operations are one sandwich; the main write path still interleaves. |
| 8 | Every operation is gather → decide → act; writes are a plan of commands; validation precedes writes. |
| 9 | Plus closed sets as enums, sum types matched exhaustively, immutable values, find/create separated, and a strict type check and purity test that run with the tests. |
| 10 | Rarely worth it for a script: effects themselves as data everywhere, including sessions, retries and polling. |

Say which remaining deductions you would not fix and why; a 9 that stays
readable beats a 10 that does not.

## Worked example

`tools/logseq-db` in the dotfiles repository (`lib/logseqcore.py`,
`lib/logseqdb.py`) went from interleaved to a typed core through these
steps. Its write path (`gather` → `block_commands` → `apply`), its sync
polling and its download outcome are the patterns above in Python.
