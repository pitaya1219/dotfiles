---
name: elec-team-activity-digest
description: Daily overview of what the Elec Hub team did — the team Slack channel and mentions of the team or the user elsewhere, the team's Asana board, and pull requests in the team's repositories — written to the Logseq journal for an advisor who no longer follows the team day to day. Runs unattended from launchd every weekday; invoke by hand to catch up or to look back further.
when_to_use: Trigger phrases include "チームの概況", "Elec Hubの動き", "電力Hubチームで何が起きてる", "digestを回して". Not for the user's own activity (daily-report) or a board-only standup view (asana-board-digest).
argument-hint: "[YYYY-MM-DD | Nd] | --run-dir <dir>"
user-invocable: true
version: 1.0.0
---

Paths below (`scripts/`, `references/`, `assets/`) are relative to this skill's
own directory. Team identifiers live in `~/.config/elec-team-activity-digest/config.json`,
outside the dotfiles repository on purpose; the skill itself names no one.

The reader is an advisor with little time on the team. The report exists to
answer "where should I say something", so it leads with that and keeps the rest
short.

The unattended run allows shell commands only in the form `python3 <args>`:
no `cd`, `;`, `&&`, pipes or loops, which the allowlist rejects. Read files with
`Read`, write them with `Write`, and compute with a single `python3` call. The
subagents are started in the background, and their completion arrives as a
notification; wait for it instead of polling their files.

## Step 1: Run directory

- `--run-dir <dir>` (the unattended run): the window and GitHub data are already
  in `<dir>`. Use it as is.
- Otherwise, prepare one. GitHub through `gh` needs the sandbox off:

  ```bash
  bash scripts/digest.sh prepare "$ARGUMENTS"   # prints the run dir
  ```

  An empty argument continues from the last committed run; `YYYY-MM-DD` or `Nd`
  (business days) is an ad-hoc look-back that leaves the daily chain alone.

Read `<dir>/window.env` and `~/.config/elec-team-activity-digest/config.json`.

## Step 2: Collect Slack and Asana in parallel

Spawn two `Agent` calls in **one message**, both with `model: "haiku"`. They
gather facts into files; they do not summarise, so a cheap model is enough and
their raw tool output stays out of this context.

- **Slack**: "Follow `<absolute path of references/slack-collect.md>`." plus
  `RUN_DIR`, `START_UNIX`, `END_UNIX`, `slack.teamChannelId`,
  `slack.teamUsergroupId`, `slack.selfUserId`.
- **Asana**: "Follow `<absolute path of references/asana-collect.md>`." plus
  `RUN_DIR`, `START_UTC`, `asana.projectGid`.

Copy the shell rule above into both prompts verbatim; the subagents run under the
same allowlist and do not see this file.

If an agent reports `failed`, or its file is missing, note it in the report header
and carry on with what you have. Do not retry it yourself in this context.

## Step 3: Read the inputs

`<dir>/slack.md`, `<dir>/asana.md`, `<dir>/github.json`. For GitHub, the PRs of
interest are `updated` (anything in the window) plus `open` PRs that are not
drafts and have not been updated for 5 or more business days:

```bash
python3 ~/.agent/skills/asana-board-digest/scripts/bizdays.py elapsed <updatedAt>
```

## Step 4: Write the report

Fill `assets/report-template.md` and write it to `<dir>/report.md`. Japanese,
plain `- ` bullets only — no checkboxes or `TODO` (logseq-write turns those
into tasks on the user's list).

**要注目** is the point of the report: at most about seven lines, each one a place
where an advisor's word could change something. Look across all three sources for:

- a question or request in Slack with no answer from the person asked
- a decision made, or a direction changing (record who decided)
- a topic coming back that was supposedly settled, or the same failure again
- a ticket or PR stuck past the thresholds, especially one the team is waiting on
- an incident, alert or production deploy
- a Slack thread and an Asana task or PR that are the same work but disagree
  (the ticket says done, the thread is still arguing)

Empty is a valid answer; write `- 特になし`.

The rest of the report:

- **#team-elec-hub**: one bullet per thread — what it is about, where it stands,
  who moves next. Report the conclusion, not the conversation. Chatter and
  greetings (lunch, jokes, absence notices) collapse into one closing line
  with a count, or are dropped.
- **他チャンネルのメンション**: one bullet per thread, marked 自分宛て or チーム宛て.
- **Asana**: closed, moved (with what happened), stalled. Quiet changes and sweeps
  are not activity; leave them out unless a sweep is itself news.
- **GitHub**: merged, moved (with the gist of reviews), stuck. Dependency bots
  (renovate, dependabot) never get a row; one line with a count is enough. In
  stuck, list PRs at 5–19 business days one per line and fold anything older into
  a count per repository, the same way the Asana long-stalled line works. A PR linked from a
  Slack thread or Asana task already in the report gets a cross-reference rather
  than a second description.
- Keep the permalink on every item. Keep each section heading even when empty,
  with `- なし`, so "nothing happened" reads differently from "not collected".

## Step 5: Publish

- `--run-dir` given: stop here. The runner publishes and commits the window.
- Interactive: publish, then commit the window (a no-op for ad-hoc look-backs):

  ```bash
  bash scripts/digest.sh publish
  bash scripts/digest.sh commit <dir>
  ```

  `publish` posts every run dir with a report not yet in Logseq, oldest first, so a
  report left behind by a failed write goes in on the next attempt. If it fails,
  tell the user the report is safe at `<dir>/report.md` and will be retried, and
  show the report in the conversation.

## Unattended run

`scripts/digest.sh daily`, started by launchd on weekday mornings, runs
`prepare`, then this skill through `claude -p --model sonnet` with a fixed
tool allowlist, then `publish`. It advances the window only once `report.md`
exists, and raises a macOS notification when the agent run or the Logseq write
fails. Logs are in `~/.config/elec-team-activity-digest/logs/`.
