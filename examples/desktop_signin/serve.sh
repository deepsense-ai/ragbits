#!/usr/bin/env bash
# Serve examples/desktop_signin on loopback with a local password account.
#
# Settings (environment):
#   PORT            launcher port on 127.0.0.1 (default 8310); the project gets PORT+1
#   DESKTOP_USER    the account's email address (default demo@ragbits.local)
#   DESKTOP_PASSWORD  its password (default: generated once, kept in .ragbits/password)
#   ENV_FILE        a .env with model keys (default: the repository's .env); none → offline `test` model
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
cd "$here"

PORT="${PORT:-8310}"
DESKTOP_USER="${DESKTOP_USER:-demo@ragbits.local}"
state="$here/.ragbits"
mkdir -p "$state"
chmod 700 "$state"

if [[ -z "${DESKTOP_PASSWORD:-}" ]]; then
  if [[ ! -s "$state/password" ]]; then
    (umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(12))' > "$state/password")
  fi
  DESKTOP_PASSWORD="$(cat "$state/password")"
fi

env_file="${ENV_FILE:-$repo/.env}"
if [[ -f "$env_file" ]]; then
  set -a; source "$env_file"; set +a
fi

public_url="http://127.0.0.1:$PORT"

# The checked-in ragbits.toml plus this run's public address.
export RAGBITS_CONFIG="$state/ragbits.toml"
{ cat ragbits.toml; printf '\n[server]\nbind = "127.0.0.1"\nport = %s\npublic_url = "%s"\n' "$PORT" "$public_url"; } > "$RAGBITS_CONFIG"
export RAGBITS_PORT="$PORT" RAGBITS_PROJECT_PORT="$((PORT + 1))"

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
  for _ in $(seq 1 60); do
    status="$(curl -sS -o "$state/setup.out" -w '%{http_code}' -X POST "http://127.0.0.1:$PORT/api/setup" \
      -H "Origin: $public_url" -H 'Content-Type: application/json' \
      -b "ragbits_owner_setup=$token" \
      --data "$(python3 -c 'import json,sys; print(json.dumps({"subject": sys.argv[1], "password": sys.argv[2]}))' "$DESKTOP_USER" "$DESKTOP_PASSWORD")")"
    [[ "$status" == 204 ]] && { echo "serve.sh: created $DESKTOP_USER" >&2; break; }
    sleep 1  # the project may still be starting: setup asks it to admit the account
  done
  [[ "$status" == 204 ]] || { echo "serve.sh: account setup answered $status: $(cat "$state/setup.out")" >&2; }
fi

cat <<INFO

  Desktop sign-in example
    server     $public_url
    user       $DESKTOP_USER
    password   $DESKTOP_PASSWORD
    app        cargo run --manifest-path channels/rb2-desktop/app/Cargo.toml -- --setup --server $public_url
    log        $log

INFO
tail -n +1 -f "$log" &
log_reader=$!
wait "$launcher"
