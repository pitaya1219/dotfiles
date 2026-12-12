# Prints a bearer token for the homelab inference endpoint, for pi's
# `apiKey: "!command"` (and anything else that wants one: the homelab eval
# suite's --engine pi runs this too).
#
# The token belongs to the person signed in with pi-pitaya-login, through
# Zitadel's public ai-cli client: no client secret exists to store. This only
# renews it with the refresh token that login left in the cache.
#
# pi runs the command on every request and caches nothing, so the access token
# is reused until a minute before it expires. Zitadel rotates the refresh token
# on every use, so two requests renewing at once would each spend the same one
# and the loser would be signed out: the renewal holds a lock on the cache.

cache="${XDG_CACHE_HOME:-$HOME/.cache}/pi/pitaya-token.json"
now=$(date +%s)

fresh() {
  [ -f "$cache" ] && jq -e --argjson now "$now" '.expires_at > $now + 60' "$cache" >/dev/null 2>&1
}

if fresh; then
  jq -r .access_token "$cache"
  exit 0
fi

if ! jq -e '.refresh_token // empty' "$cache" >/dev/null 2>&1; then
  echo "pi-pitaya-token: not signed in to $PI_PITAYA_TOKEN_URL; run pi-pitaya-login" >&2
  exit 1
fi

exec 9>>"$cache.lock"
flock 9

# Another process may have renewed it while this one waited for the lock.
if fresh; then
  jq -r .access_token "$cache"
  exit 0
fi

if ! reply=$(curl --silent --show-error --fail \
  --data-urlencode "grant_type=refresh_token" \
  --data-urlencode "client_id=$PI_PITAYA_CLIENT_ID" \
  --data-urlencode "refresh_token=$(jq -r .refresh_token "$cache")" \
  "$PI_PITAYA_TOKEN_URL"); then
  echo "pi-pitaya-token: the sign-in has expired or was revoked; run pi-pitaya-login" >&2
  exit 1
fi

(umask 077 && jq --argjson now "$now" --slurpfile old "$cache" \
  '{access_token, expires_at: ($now + .expires_in), refresh_token: (.refresh_token // $old[0].refresh_token)}' \
  <<<"$reply" > "$cache.new" && mv "$cache.new" "$cache")
jq -r .access_token "$cache"
