#!/usr/bin/env bash
# Serve examples/insights_quality on loopback with a local password account.
#
# Settings (environment):
#   PORT              launcher port on 127.0.0.1 (default 8320); the project gets PORT+1
#   INSIGHTS_USER     the owner account's email address (default admin@ragbits.local)
#   INSIGHTS_PASSWORD its password (default: generated once, kept in .ragbits/password)
#   INSIGHTS_JUDGE_MODEL  a live judge model (e.g. openai:gpt-4.1-mini) with its key in the
#                     environment; unset keeps the offline judge
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
cd "$here"

PORT="${PORT:-8320}"
INSIGHTS_USER="${INSIGHTS_USER:-admin@ragbits.local}"
state="$here/.ragbits"
mkdir -p "$state"
chmod 700 "$state"

if [[ -z "${INSIGHTS_PASSWORD:-}" ]]; then
  if [[ ! -s "$state/password" ]]; then
    (umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(12))' > "$state/password")
  fi
  INSIGHTS_PASSWORD="$(cat "$state/password")"
fi

public_url="http://127.0.0.1:$PORT"

# No developer sign-in provider here (ragbits.toml's is for `mise run dev`): only the launcher's
# password accounts, plus this run's address.
export RAGBITS_CONFIG="$state/ragbits.toml"
printf '[server]\nbind = "127.0.0.1"\nport = %s\npublic_url = "%s"\n' "$PORT" "$public_url" > "$RAGBITS_CONFIG"
export RAGBITS_PORT="$PORT" RAGBITS_PROJECT_PORT="$((PORT + 1))" INSIGHTS_SIGN_IN=accounts

(cd "$repo" && cargo build -q -p ragbits)
log="$state/launcher.log"
"$repo/target/debug/ragbits" up > "$log" 2>&1 &
launcher=$!
cleanup() {
  if [[ -n "${log_reader:-}" ]]; then
    kill "$log_reader" 2>/dev/null || true
    wait "$log_reader" 2>/dev/null || true
  fi
  kill "$launcher" 2>/dev/null || true
  wait "$launcher" 2>/dev/null || true
}
log_reader=""
trap cleanup EXIT
trap 'exit 143' TERM HUP INT

# Wait for the launcher. On the first start it logs a one-time owner setup link; claim it with
# the account above, as the setup page would.
for _ in $(seq 1 120); do
  curl -fsS -o /dev/null "http://127.0.0.1:$PORT/api/session" 2>/dev/null && break
  kill -0 "$launcher" 2>/dev/null || { cat "$log"; exit 1; }
  sleep 0.5
done
token="$(grep -o 'ragbits/setup?token=[A-Za-z0-9_-]*' "$log" | tail -1 | cut -d= -f2 || true)"
if [[ -n "$token" ]]; then
  status=""
  for _ in $(seq 1 60); do
    status="$(curl -sS -o "$state/setup.out" -w '%{http_code}' -X POST "http://127.0.0.1:$PORT/api/setup" \
      -H "Origin: $public_url" -H 'Content-Type: application/json' \
      -b "ragbits_owner_setup=$token" \
      --data "$(python3 -c 'import json,sys; print(json.dumps({"subject": sys.argv[1], "password": sys.argv[2]}))' "$INSIGHTS_USER" "$INSIGHTS_PASSWORD")")"
    [[ "$status" == 204 ]] && { echo "serve.sh: created $INSIGHTS_USER" >&2; break; }
    sleep 1  # the project may still be starting: setup asks it to admit the account
  done
  [[ "$status" == 204 ]] || { echo "serve.sh: account setup answered $status: $(cat "$state/setup.out")" >&2; }
fi

cat <<INFO

  Insights quality example
    server     $public_url
    console    $public_url/admin/
    user       $INSIGHTS_USER
    password   in $state/password
    log        $log

INFO
tail -n +1 -f "$log" &
log_reader=$!
wait "$launcher"
