#!/usr/bin/env bash
# Rotates your Discord server tag (clan identity) through a list of guilds.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GUILDS_FILE="${GUILDS_FILE:-$SCRIPT_DIR/guilds.txt}"
DELAY="${DELAY:-10}"
USER_AGENT='Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:137.0) Gecko/20100101 Firefox/137.0'

if [[ -z "${DISCORD_TOKEN:-}" ]]; then
  echo "DISCORD_TOKEN is not set." >&2
  exit 1
fi

# Guild list: GUILD_IDS env var (comma-separated) wins over guilds.txt.
if [[ -n "${GUILD_IDS:-}" ]]; then
  IFS=', ' read -ra RAW_IDS <<< "$GUILD_IDS"
else
  [[ -f "$GUILDS_FILE" ]] || { echo "Missing $GUILDS_FILE" >&2; exit 1; }
  mapfile -t RAW_IDS < <(grep -Ev '^[[:space:]]*(#|$)' "$GUILDS_FILE" | awk '{print $1}')
fi

GUILDS=()
for id in "${RAW_IDS[@]}"; do
  if [[ "$id" =~ ^[0-9]+$ ]]; then
    GUILDS+=("$id")
  else
    echo "Skipping invalid guild ID: '$id'" >&2
  fi
done

if [[ ${#GUILDS[@]} -eq 0 ]]; then
  echo "No valid guild IDs found." >&2
  exit 1
fi

# Sets the tag for one guild. Retries on rate limits, exits on auth failure.
set_tag() {
  local guild_id=$1 response code body retry

  while true; do
    response=$(curl -s -w '\n%{http_code}' -X PUT \
      'https://discord.com/api/v9/users/@me/clan' \
      -H "Authorization: $DISCORD_TOKEN" \
      -H 'Content-Type: application/json' \
      -H "User-Agent: $USER_AGENT" \
      -H 'Accept: */*' \
      --data-raw "{\"identity_guild_id\":\"$guild_id\",\"identity_enabled\":true}") || return 1

    code=${response##*$'\n'}
    body=${response%$'\n'*}

    case "$code" in
      2??)
        return 0
        ;;
      429)
        retry=$(printf '%s' "$body" | sed -n 's/.*"retry_after": *\([0-9.]*\).*/\1/p')
        retry=${retry%%.*}
        echo "[rate limited] waiting ${retry:-5}s" >&2
        sleep "${retry:-5}"
        ;;
      401|403)
        echo "[auth] HTTP $code. Check DISCORD_TOKEN. Exiting." >&2
        exit 1
        ;;
      *)
        echo "[error] guild $guild_id: HTTP $code $body" >&2
        return 1
        ;;
    esac
  done
}

trap 'echo "Stopping..."; exit 0' INT TERM

echo "Rotating tag across ${#GUILDS[@]} guild(s), ${DELAY}s apart."

while true; do
  for guild_id in "${GUILDS[@]}"; do
    if set_tag "$guild_id"; then
      echo "[ok] tag set to $guild_id"
    fi
    # Background sleep + wait lets SIGTERM from Railway interrupt immediately.
    sleep "$DELAY" &
    wait $!
  done
done