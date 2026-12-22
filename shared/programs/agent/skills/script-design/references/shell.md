# Shell scripts

## First, should it be shell?

Shell is right when the script mostly calls other programs and moves little
data. Move to Python (or another structured language) once it passes about
100 lines, needs non-trivial control flow, or needs arrays beyond the
basics: scripts grow, and the rewrite only gets more expensive. A loop that
polls a service and decides what to do from its JSON answer is already past
that line.

## When it stays shell

The same sandwich applies; the unit is a function.

- **Pure functions read arguments and stdin and write stdout.** No files, no
  network, no `date`, no globals they change. A `jq` filter is a good pure
  core: give it the JSON and the facts it needs (`--argjson now "$now"`).
- **Impure functions are named for what they touch** (`fetch_status`,
  `start_sync`, `log`) and contain no decisions beyond "did it work".
- **The loop body reads in order: gather, decide, act.**

```bash
needs_start() {  # ws-state expires-at now-ms margin-ms -> exit status
  [ "$1" != open ] || [ $(($2 - $3)) -lt "$4" ]
}

summary() {      # sync status JSON on stdin -> one compact line
  jq -c '.data | {ws: ."ws-state", pending: ."pending-local", error: ."last-error".message}'
}

while true; do
  status=$(fetch_status)                       # gather
  expires_at=$(jq -r '."expires-at" // 0' "$auth_file")
  now_ms=$(($(date +%s) * 1000))

  state=$(summary <<<"$status")                # decide
  ws=$(jq -r '.data."ws-state" // "unknown"' <<<"$status")

  if needs_start "$ws" "$expires_at" "$now_ms" "$margin_ms"; then   # act
    start_sync
  fi
  log "$state"
  sleep "$interval"
done
```

- **Make it sourceable for tests:** end with
  `if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then main "$@"; fi`, so a test can
  `source` the file and call the pure functions alone.
- **Closed sets:** compare against named constants or a `case` with an
  explicit `*)` branch that fails loudly; never fall through silently.
- **Check:** `shellcheck` in the same place the tests run. `set -euo
  pipefail` in scripts that are not long-running loops (where one failed
  pass must not end the service).
