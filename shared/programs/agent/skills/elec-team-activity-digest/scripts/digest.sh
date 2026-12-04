#!/usr/bin/env bash
# Deterministic half of the digest. The agent only reads and summarises; window
# bookkeeping, the GitHub pull and the Logseq write live here so the unattended
# run and an interactive /elec-team-activity-digest behave the same.
#
#   digest.sh prepare [YYYY-MM-DD|Nd]  open a run dir, collect GitHub, print the dir
#   digest.sh publish                  post every unposted report to Logseq
#   digest.sh daily                    prepare + headless agent + publish (launchd)
#
# Layout under $DIGEST_HOME (~/.config/elec-team-activity-digest):
#   config.json              team identifiers; kept off the dotfiles repo
#   state.json               end of the last committed window
#   runs/<run-id>/           window.env, github.json, slack.md, asana.md, report.md
#   runs/<run-id>/.published present once Logseq accepted report.md
#   logs/
# A run dir with report.md and no .published is the Logseq fallback: publish
# retries it on every invocation until the graph takes it.
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export DIGEST_HOME="${DIGEST_HOME:-$HOME/.config/elec-team-activity-digest}"
CONFIG="$DIGEST_HOME/config.json"
RUNS="$DIGEST_HOME/runs"
LOGSEQ_WRITE="$HOME/.agent/skills/logseq-write/logseq_write.py"
KEEP_DAYS=14

notify() {
  /usr/bin/osascript -e "display notification \"$1\" with title \"elec-team-activity-digest\"" 2>/dev/null || true
}

prepare() {
  [ -f "$CONFIG" ] || { echo "No config at $CONFIG" >&2; exit 2; }
  local env run_id dir
  env=$(python3 "$SKILL_DIR/scripts/window.py" open "${1:-}")
  eval "$env"
  run_id="$RUN_DATE-$(date +%H%M%S)"
  dir="$RUNS/$run_id"
  mkdir -p "$dir"
  printf '%s\n' "$env" > "$dir/window.env"
  if ! bash "$SKILL_DIR/scripts/collect-github.sh" "$CONFIG" "$START_UTC" > "$dir/github.json" 2> "$dir/github.err"; then
    echo '{"repos":[],"errors":[{"repo":"*","error":"collector failed, see github.err"}]}' > "$dir/github.json"
  fi
  echo "$dir"
}

publish_one() {
  local dir="$1" run_date start end
  # shellcheck disable=SC1091
  run_date=$(. "$dir/window.env"; echo "$RUN_DATE")
  start=$(. "$dir/window.env"; echo "$START_JST")
  end=$(. "$dir/window.env"; echo "$END_JST")
  python3 "$LOGSEQ_WRITE" "$run_date" --format markdown \
    --title "Elec Hub 概況 ($start – $end)" --tag elec-team-activity-digest \
    < "$dir/report.md"
}

publish() {
  [ -d "$RUNS" ] || return 0
  local dir failed=0
  for dir in "$RUNS"/*/; do
    dir="${dir%/}"
    [ -f "$dir/report.md" ] && [ ! -f "$dir/.published" ] || continue
    if publish_one "$dir"; then
      touch "$dir/.published"
      echo "published: $dir"
    else
      failed=1
      echo "pending (Logseq write failed): $dir/report.md" >&2
    fi
  done
  find "$RUNS" -mindepth 1 -maxdepth 1 -type d -mtime +"$KEEP_DAYS" \
    -exec test -f {}/.published \; -exec rm -rf {} + 2>/dev/null || true
  return "$failed"
}

commit_if_daily() {
  local dir="$1"
  # shellcheck disable=SC1091
  ( . "$dir/window.env"; [ "$COMMIT" = 1 ] && python3 "$SKILL_DIR/scripts/window.py" commit "$END_UNIX" ) || true
}

daily() {
  [ -f "$CONFIG" ] || exit 0
  mkdir -p "$DIGEST_HOME/logs"
  local dir log
  dir=$(prepare)
  log="$DIGEST_HOME/logs/$(basename "$dir").log"

  # Run from the digest home, not ~/agent-sessions, so the workspace's
  # session-directory hooks do not fire for an unattended job.
  ( cd "$DIGEST_HOME" && claude -p "/elec-team-activity-digest --run-dir $dir" \
      --model sonnet \
      --permission-mode acceptEdits \
      --allowedTools "Agent Read Write Edit Glob Grep ToolSearch Skill Bash(python3:*) \
mcp__claude_ai_Slack__slack_search_public_and_private mcp__claude_ai_Slack__slack_read_thread \
mcp__claude_ai_Slack__slack_read_channel mcp__claude_ai_Slack__slack_read_user_profile \
mcp__claude_ai_Asana__get_project mcp__claude_ai_Asana__search_tasks mcp__claude_ai_Asana__get_tasks \
mcp__claude_ai_Asana__get_task mcp__claude_ai_Asana__get_task_stories" ) > "$log" 2>&1 || true

  if [ ! -s "$dir/report.md" ]; then
    notify "Digest run failed; the window stays open for the next run. Log: $log"
    exit 1
  fi
  # The report exists, so the window is covered whether or not Logseq takes it
  # now; publish keeps retrying the run dir until it does.
  commit_if_daily "$dir"
  publish >> "$log" 2>&1 || notify "Logseq write failed; report kept in $dir and retried next run."
}

case "${1:-}" in
  prepare) shift; prepare "${1:-}" ;;
  publish) publish ;;
  commit) commit_if_daily "$2" ;;
  daily) daily ;;
  *) sed -n '2,18p' "$0"; exit 2 ;;
esac
