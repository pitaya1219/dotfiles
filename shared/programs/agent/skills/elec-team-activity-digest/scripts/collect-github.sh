#!/usr/bin/env bash
# Collect pull-request activity in the configured repositories since START_UTC,
# as one JSON document on stdout:
#   { repos: [ { repo, updated: [...], open: [...], comments: [...],
#                review_comments: [...], reviews: [...] } ], errors: [...] }
# Bodies are cut to 400 characters; the digest needs what was said, and a
# pasted log or SQL dump in a comment would otherwise dominate the run.
#
# Usage: collect-github.sh <config.json> <START_UTC>
set -uo pipefail

CONFIG="$1"
START="$2"
BODY_MAX=400

repo_json() {
  local repo="$1"
  local updated open comments review_comments reviews numbers

  updated=$(gh pr list -R "$repo" --state all --search "updated:>=${START%%T*}" -L 100 \
    --json number,title,author,state,isDraft,url,createdAt,updatedAt,mergedAt,closedAt,reviewDecision \
    | jq --arg s "$START" '[.[] | select(.updatedAt >= $s) | .author = .author.login]') || return 1

  # All open PRs regardless of the window, so a PR nobody has touched for a
  # week still reaches the "stuck" list instead of vanishing for being quiet.
  open=$(gh pr list -R "$repo" --state open -L 100 \
    --json number,title,author,isDraft,url,createdAt,updatedAt,reviewDecision \
    | jq '[.[] | .author = .author.login]') || return 1

  comments=$(gh api "repos/$repo/issues/comments?since=$START&per_page=100" --paginate \
    | jq -s --arg s "$START" --argjson n "$BODY_MAX" '[add // [] | .[]
        | select(.created_at >= $s and (.html_url | test("/pull/")) and .user.type != "Bot")
        | {pr: (.html_url | capture("/pull/(?<n>[0-9]+)").n | tonumber),
           author: .user.login, at: .created_at, url: .html_url, body: .body[:$n]}]') || return 1

  review_comments=$(gh api "repos/$repo/pulls/comments?since=$START&per_page=100" --paginate \
    | jq -s --arg s "$START" --argjson n "$BODY_MAX" '[add // [] | .[]
        | select(.created_at >= $s and .user.type != "Bot")
        | {pr: (.pull_request_url | capture("/pulls/(?<n>[0-9]+)").n | tonumber),
           author: .user.login, at: .created_at, path, url: .html_url,
           reply: (.in_reply_to_id != null), body: .body[:$n]}]') || return 1

  reviews='[]'
  numbers=$(jq -r '.[].number' <<<"$updated")
  for n in $numbers; do
    reviews=$(jq -s --arg s "$START" --argjson n "$BODY_MAX" --argjson pr "$n" \
      '.[0] + [.[1][] | select(.submitted_at != null and .submitted_at >= $s and .user.type != "Bot")
        | {pr: $pr, author: .user.login, at: .submitted_at, state, body: .body[:$n]}]' \
      <(echo "$reviews") <(gh api "repos/$repo/pulls/$n/reviews?per_page=100")) || return 1
  done

  jq -n --arg repo "$repo" --argjson updated "$updated" --argjson open "$open" \
    --argjson comments "$comments" --argjson review_comments "$review_comments" \
    --argjson reviews "$reviews" \
    '{repo: $repo, updated: $updated, open: $open, comments: $comments,
      review_comments: $review_comments, reviews: $reviews}'
}

results='[]'
errors='[]'
errfile=$(mktemp)
trap 'rm -f "$errfile"' EXIT
for repo in $(jq -r '.github.repos[]' "$CONFIG"); do
  if out=$(repo_json "$repo" 2>"$errfile") && jq -e . >/dev/null 2>&1 <<<"$out"; then
    results=$(jq --argjson r "$out" '. + [$r]' <<<"$results")
  else
    errors=$(jq --arg repo "$repo" --arg e "$(head -c 300 "$errfile")" '. + [{repo: $repo, error: $e}]' <<<"$errors")
  fi
done

jq -n --argjson repos "$results" --argjson errors "$errors" '{repos: $repos, errors: $errors}'
