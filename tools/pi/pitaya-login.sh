# Signs in to the homelab inference endpoint with Zitadel's device
# authorization flow and leaves the tokens where pi-pitaya-token renews them.
# Open the printed URL on any device, sign in, and approve; nothing secret is
# typed here.
#
#   pi-pitaya-login                 print the URL and wait
#   pi-pitaya-login --browser w3m   open it in that browser first, then wait
#
# Zitadel's v1 login pages are plain forms, so a text browser gets through a
# password and a one-time code; a passkey or security key needs a browser
# with WebAuthn.
#
# offline_access is what makes Zitadel issue the refresh token. Signing in
# again after its idle or absolute lifetime ends (Zitadel's defaults are 30
# and 90 days) is the only recurring step.

cache="${XDG_CACHE_HOME:-$HOME/.cache}/pi/pitaya-token.json"

browser="${PI_PITAYA_BROWSER:-}"
while [ $# -gt 0 ]; do
  case "$1" in
    -b | --browser)
      browser="${2:?--browser needs a command}"
      shift 2
      ;;
    *)
      echo "usage: pi-pitaya-login [--browser <command>]" >&2
      exit 2
      ;;
  esac
done

start=$(curl --silent --show-error --fail \
  --data-urlencode "client_id=$PI_PITAYA_CLIENT_ID" \
  --data-urlencode "scope=openid offline_access" \
  "$PI_PITAYA_DEVICE_URL")

device_code=$(jq -r .device_code <<<"$start")
interval=$(jq -r '.interval // 5' <<<"$start")
expires_in=$(jq -r '.expires_in // 600' <<<"$start")
deadline=$(( $(date +%s) + expires_in ))

url=$(jq -r '.verification_uri_complete // .verification_uri' <<<"$start")
echo "Open $url"
echo "and confirm the code $(jq -r .user_code <<<"$start")"

# The browser runs in the foreground (a text browser needs the terminal); the
# device code stays valid for expires_in, so polling after it closes is enough.
if [ -n "$browser" ]; then
  # Split on purpose, so the command can carry its own options.
  # shellcheck disable=SC2086
  $browser "$url" || true
fi

while [ "$(date +%s)" -lt "$deadline" ]; do
  sleep "$interval"
  # The pending answers come back as HTTP 400, so no --fail here.
  reply=$(curl --silent --show-error \
    --data-urlencode "grant_type=urn:ietf:params:oauth:grant-type:device_code" \
    --data-urlencode "client_id=$PI_PITAYA_CLIENT_ID" \
    --data-urlencode "device_code=$device_code" \
    "$PI_PITAYA_TOKEN_URL")
  case "$(jq -r '.error // empty' <<<"$reply")" in
    "")
      mkdir -p "$(dirname "$cache")"
      now=$(date +%s)
      (umask 077 && jq --argjson now "$now" '{access_token, expires_at: ($now + .expires_in), refresh_token}' \
        <<<"$reply" > "$cache")
      echo "Signed in."
      exit 0
      ;;
    authorization_pending) ;;
    slow_down) interval=$(( interval + 5 )) ;;
    *)
      echo "Sign-in failed: $(jq -r '.error_description // .error' <<<"$reply")" >&2
      exit 1
      ;;
  esac
done
echo "Sign-in timed out; run pi-pitaya-login again." >&2
exit 1
