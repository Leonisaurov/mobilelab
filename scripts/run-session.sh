#!/usr/bin/env bash
# Runner-side session orchestrator used by the reusable workflows.
#
#   MODE=ci           boot, verify end-to-end, tear down
#   MODE=interactive  boot, publish an authenticated tunnel, hold until TTL
#   MODE=agentic      same as interactive, plus MCP/CLI connection details
#
# Everything runs on the runner; the only thing that leaves is the authenticated
# MobileLab HTTP surface (and, when asked, a cloudflared quick tunnel in front
# of it).
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="${ROOT}/packages/mobilelab${PYTHONPATH:+:${PYTHONPATH}}"
ML=(python3 -m mobilelab.cli)

MODE="${MODE:-ci}"
PLATFORM="${PLATFORM:-ios}"
DEVICE="${DEVICE:-}"
RUNTIME="${RUNTIME:-}"
TTL="${TTL:-25m}"
FPS="${FPS:-8}"
RUN_TUNNEL="${RUN_TUNNEL:-1}"
RUN_RECORDING="${RUN_RECORDING:-0}"
RUN_E2E="${RUN_E2E:-1}"
APP_PATH="${APP_PATH:-}"
APP_BUNDLE_ID="${APP_BUNDLE_ID:-}"
E2E_DEVICE_WAIT="${E2E_DEVICE_WAIT:-420}"
RUNS_DIR="${RUNS_DIR:-$ROOT/runs}"

mkdir -p "$RUNS_DIR"

PORT="${MOBILELAB_PORT:-8787}"
TOKEN="${MOBILELAB_TOKEN:-$(python3 -c 'import secrets;print("ml_" + secrets.token_hex(16))')}"
export MOBILELAB_TOKEN="$TOKEN"
echo "::add-mask::$TOKEN"

cleanup() {
  echo "== cleanup =="
  # Every call here is bounded: a wedged device (bootstatus that never returns)
  # used to leave the job running until GitHub's 60-minute timeout, which also
  # blocked the concurrency group for the next run.
  ( cd "$ROOT" && timeout 60 "${ML[@]}" --server "$SERVER_URL" --token "$TOKEN" sessions --json ) \
    >"$RUNS_DIR/sessions-final.json" 2>/dev/null || true
  for sid in $(python3 - "$RUNS_DIR/sessions-final.json" <<'PY' 2>/dev/null
import json,sys
try:
    data = json.load(open(sys.argv[1]))
except Exception:
    sys.exit(0)
for s in data.get("sessions", []):
    print(s["id"])
PY
  ); do
    ( cd "$ROOT" && timeout 120 "${ML[@]}" --server "$SERVER_URL" --token "$TOKEN" stop --session "$sid" --json ) \
      >/dev/null 2>&1 || true
  done
  if [ -n "${DAEMON_PID:-}" ] && kill -0 "$DAEMON_PID" 2>/dev/null; then
    kill -TERM "$DAEMON_PID" 2>/dev/null || true
    # `wait` has no timeout: a daemon stuck in a subprocess would hang the job.
    for _ in $(seq 1 15); do
      kill -0 "$DAEMON_PID" 2>/dev/null || break
      sleep 1
    done
    if kill -0 "$DAEMON_PID" 2>/dev/null; then
      echo "daemon still alive after 15s; killing it"
      kill -KILL "$DAEMON_PID" 2>/dev/null || true
      pkill -KILL -f "mobilelab.cli daemon" 2>/dev/null || true
    fi
    wait "$DAEMON_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT

echo "== starting daemon (mode=$MODE platform=$PLATFORM) =="
DAEMON_ARGS=(daemon --port "$PORT" --root "$RUNS_DIR" "--token=$TOKEN" --verbose)
case "${RUN_TUNNEL:-1}" in
  0|no|none|false|"")
    : ;;
  ssh|relay)
    DAEMON_ARGS+=(--tunnel --tunnel-mode ssh)
    # Cloudflare throttles quick-tunnel *provisioning* per IP, and the relay's IP
    # gets throttled too if sessions are created back to back. CI still proves the
    # device path on loopback; interactive/agentic modes must fail loudly instead.
    if [ "${MODE:-ci}" = "ci" ] && [ "${TUNNEL_REQUIRED:-0}" != "1" ]; then
      DAEMON_ARGS+=(--tunnel-optional)
    fi
    ;;
  *)
    DAEMON_ARGS+=(--tunnel)
    # In CI mode a public URL is a bonus (it is proven by e2e-remote.yml); in
    # interactive/agentic mode it is the point, so only ci may continue without it.
    if [ "${MODE:-ci}" = "ci" ] && [ "${TUNNEL_REQUIRED:-0}" != "1" ]; then
      DAEMON_ARGS+=(--tunnel-optional)
    fi
    ;;
esac
( cd "$ROOT" && "${ML[@]}" "${DAEMON_ARGS[@]}" >"$RUNS_DIR/daemon.out" 2>&1 ) &
DAEMON_PID=$!

for i in $(seq 1 240); do
  if curl -sf -m 2 "http://127.0.0.1:$PORT/v1/health" >/dev/null 2>&1; then
    break
  fi
  if ! kill -0 "$DAEMON_PID" 2>/dev/null; then
    echo "daemon died during startup:"; tail -40 "$RUNS_DIR/daemon.out"; exit 1
  fi
  sleep 1
done
curl -sf -m 5 "http://127.0.0.1:$PORT/v1/health" >/dev/null || { tail -40 "$RUNS_DIR/daemon.out"; exit 1; }

SERVER_URL="http://127.0.0.1:$PORT"
PUBLISH_URL="$(python3 - "$RUNS_DIR" <<'PY'
import json, os, sys
root = sys.argv[1]
path = os.path.join(root, "connection.json")
if os.path.isfile(path):
    print(json.load(open(path))["base_url"])
else:
    print("http://127.0.0.1:8787")
PY
)"
echo "local_control_url=$SERVER_URL"
echo "publish_url=$PUBLISH_URL"
# Local control never goes through the tunnel: the runner can always talk to
# 127.0.0.1, and a proxy in the path only adds failure modes. The public URL is
# what clients get (and what e2e-remote.yml proves end to end).
python3 - "$RUNS_DIR" "$TOKEN" "$PUBLISH_URL" "$SERVER_URL" "$MODE" <<'PY'
import json, os, sys
root, token, public, local, mode = sys.argv[1:6]
bundle = {"base_url": public, "local_url": local, "token": token, "mode": mode,
          "viewer": f"{public}/#token={token}"}
open(os.path.join(root, "client.json"), "w").write(json.dumps(bundle, indent=2))
PY

# Tunnel URLs need a moment to resolve publicly; wait for the API to answer
# through the real hostname before any session work starts.
if [ -n "${RUN_TUNNEL:-}" ] && [ "$RUN_TUNNEL" != "0" ]; then
  for i in $(seq 1 30); do
    if curl -sf -m 5 "$PUBLISH_URL/v1/health" >/dev/null 2>&1; then
      echo "public API reachable after ${i} tries"
      break
    fi
    sleep 2
  done
  if ! curl -sf -m 5 "$PUBLISH_URL/v1/health" >/dev/null 2>&1; then
    echo "WARNING: public API not reachable yet; continuing (loopback still works)"
  fi
fi

echo "== creating session =="
START_ARGS=(--server "$SERVER_URL" --token "$TOKEN" start "$PLATFORM"
            --ttl "$TTL" --fps "$FPS" --wait 0 --json)
[ -n "$DEVICE" ] && START_ARGS+=(--device "$DEVICE")
[ -n "$RUNTIME" ] && START_ARGS+=(--runtime "$RUNTIME")
[ -n "$APP_PATH" ] && START_ARGS+=(--app "$APP_PATH")
[ -n "$APP_BUNDLE_ID" ] && START_ARGS+=(--bundle-id "$APP_BUNDLE_ID")
[ "$RUN_RECORDING" = "1" ] && START_ARGS+=(--recording)

set +e
( cd "$ROOT" && "${ML[@]}" "${START_ARGS[@]}" ) | tee "$RUNS_DIR/start.json"
START_RC=${PIPESTATUS[0]}
set -e
# rc 0 = ready already, rc 6 = created but still booting (that is what --wait 0
# returns); anything else is a real failure.
if [ "$START_RC" -ne 0 ] && [ "$START_RC" -ne 6 ]; then
  echo "session start failed (rc=$START_RC)"; tail -60 "$RUNS_DIR/daemon.out"; exit "$START_RC"
fi

SESSION_ID="$(python3 - "$RUNS_DIR/start.json" <<'PY'
import json, sys
raw = open(sys.argv[1]).read()
dec, idx = json.JSONDecoder(), 0
while idx < len(raw):
    ch = raw[idx:idx+1].strip()
    if not ch:
        idx += 1
        continue
    if ch == "{":
        obj, end = dec.raw_decode(raw, idx)
        if isinstance(obj, dict) and "session" in obj:
            print(obj["session"]["id"]); break
        idx = end
    else:
        idx += 1
PY
)"
echo "session_id=$SESSION_ID"
if [ -z "$SESSION_ID" ]; then echo "could not parse session id"; exit 1; fi

# Creating a session returns immediately (a device that takes four minutes to
# boot must not hold a request open through a proxy). Wait for it here instead,
# with a single budget covering boot + install + launch: boot alone measured
# 225 s on an Intel runner and install another 60 s, which overran the old
# `start --wait` window and was reported as a failed session.
READY_TIMEOUT="${DEVICE_READY_TIMEOUT:-900}"
ready_start=$(date +%s)
while :; do
  STATUS_OUT="$( cd "$ROOT" && "${ML[@]}" --server "$SERVER_URL" --token "$TOKEN" \
    status --session "$SESSION_ID" --json 2>/dev/null || true )"
  STATUS="$(printf '%s' "$STATUS_OUT" | python3 -c 'import json,sys
try:
    print(json.load(sys.stdin)["session"]["status"])
except Exception:
    print("unknown")')"
  elapsed=$(( $(date +%s) - ready_start ))
  echo "  device: $STATUS (${elapsed}s)"
  case "$STATUS" in
    ready) break ;;
    failed|stopped)
      echo "session ended as $STATUS"
      printf '%s' "$STATUS_OUT" | python3 -c 'import json,sys
try:
    err=json.load(sys.stdin)["session"].get("error") or {}
    print("  reason:", err.get("message") or err.get("error") or "unknown")
except Exception: pass'
      tail -40 "$RUNS_DIR/daemon.out"; exit 6 ;;
  esac
  if [ "$elapsed" -ge "$READY_TIMEOUT" ]; then
    echo "device did not become ready within ${READY_TIMEOUT}s"
    tail -60 "$RUNS_DIR/daemon.out"; exit 7
  fi
  sleep 5
done

# A fact other jobs can wait on. Guessing readiness from a partial JSON file cost
# e2e-remote 20 minutes of waiting for a string that never appears.
printf 'ready %s\n' "$(date -u +%FT%TZ)" > "$RUNS_DIR/ready"

if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  {
    echo "## MobileLab session"
    echo ""
    echo "| field | value |"
    echo "| --- | --- |"
    echo "| mode | \`$MODE\` |"
    echo "| platform | \`$PLATFORM\` |"
    echo "| session | \`$SESSION_ID\` |"
    echo "| device | \`${DEVICE:-auto}\` |"
    echo "| runtime | \`${RUNTIME:-auto}\` |"
    echo "| api | \`$PUBLISH_URL\` |"
    echo "| tunnel | \`$RUN_TUNNEL\` |"
    echo ""
    echo "Connect from any machine:"
    echo ""
    echo '```sh'
    echo "export MOBILELAB_URL=$PUBLISH_URL"
    echo "export MOBILELAB_TOKEN=<token from the client.json artifact or step log>"
    echo "export MOBILELAB_SESSION=$SESSION_ID"
    echo "mobilelab status"
    echo '```'
  } >>"$GITHUB_STEP_SUMMARY"
fi

# Interactive viewers: publish the clickable URL (with token) while the session
# is up. Opt-in (PUBLISH_CONNECTION=1) because a public repo means a public token.
if [ "${PUBLISH_CONNECTION:-0}" = "1" ]; then
  VIEWER="${PUBLISH_URL}/#token=${TOKEN}"
  echo "VIEWER_URL=${VIEWER}"
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    {
      echo ""
      echo "### Live viewer"
      echo ""
      echo "Open (session \`$SESSION_ID\`, expires with the run):"
      echo ""
      echo "$VIEWER"
      echo ""
      echo "CLI:"
      echo ""
      echo '```sh'
      echo "export MOBILELAB_URL=$PUBLISH_URL"
      echo "export MOBILELAB_TOKEN=$TOKEN"
      echo "export MOBILELAB_SESSION=$SESSION_ID"
      echo '```'
    } >> "$GITHUB_STEP_SUMMARY"
  fi
fi

E2E_RC=0
if [ "$RUN_E2E" = "1" ]; then
  echo "== end-to-end verification =="
  E2E_ARGS=(--server "$SERVER_URL" --token "$TOKEN" --session "$SESSION_ID"
            --platform "$PLATFORM" --report "$RUNS_DIR/e2e-report.json")
  [ -n "$APP_BUNDLE_ID" ] && E2E_ARGS+=(--bundle-id "$APP_BUNDLE_ID")
  ( cd "$ROOT" && python3 -m mobilelab.e2e "${E2E_ARGS[@]}" ) | tee "$RUNS_DIR/e2e.log"
  E2E_RC=${PIPESTATUS[0]}
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    python3 - "$RUNS_DIR/e2e-report.json" >>"$GITHUB_STEP_SUMMARY" <<'PY'
import json, sys
try:
    r = json.load(open(sys.argv[1]))
except Exception:
    sys.exit(0)
print("\n### E2E checks\n")
print("| check | ok | detail |")
print("| --- | --- | --- |")
for c in r.get("checks", []):
    detail = c.get("detail") or c.get("message") or ""
    if isinstance(detail, (dict, list)):
        detail = json.dumps(detail)[:120].replace("|", "\\|")
    print(f"| {c['check']} | {'yes' if c['ok'] else 'NO'} | {str(detail)[:140]} |")
print(f"\nTotal duration: {r.get('duration_seconds')}s")
PY
  fi
fi

if [ "$MODE" = "interactive" ] || [ "$MODE" = "agentic" ]; then
  HOLD_SECONDS="$(python3 - "$TTL" <<'PY'
import sys
v = sys.argv[1]
units = {"s": 1, "m": 60, "h": 3600}
if v and v[-1] in units:
    print(int(float(v[:-1]) * units[v[-1]]) - 45)
else:
    print(int(float(v)) - 45)
PY
)"
  [ "$HOLD_SECONDS" -lt 30 ] && HOLD_SECONDS=30
  echo "== holding session for up to ${HOLD_SECONDS}s (mode=$MODE) =="
  end=$(( $(date +%s) + HOLD_SECONDS ))
  misses=0
  while [ "$(date +%s)" -lt "$end" ]; do
    status="$( cd "$ROOT" && "${ML[@]}" --server "$SERVER_URL" --token "$TOKEN" \
      status --session "$SESSION_ID" --json 2>/dev/null \
      | python3 -c 'import json,sys
try:
    print(json.load(sys.stdin)["session"]["status"])
except Exception:
    print("unknown")' )"
    # One failed poll is not a dead session: a stream client, a GC pause or a
    # dropped packet all look like "unknown" for a moment. Only three misses in
    # a row mean the session is really gone.
    if [ "$status" = "ready" ]; then
      misses=0
    elif [ "$status" = "unknown" ]; then
      misses=$((misses + 1))
      echo "poll failed (${misses}/3)"
      if [ "$misses" -lt 3 ]; then
        sleep 20
        continue
      fi
      echo "lost contact with the session; ending hold"
      break
    else
      echo "session is $status; ending hold"
      break
    fi
    sleep 20
  done
fi

echo "== stopping session =="
( cd "$ROOT" && "${ML[@]}" --server "$SERVER_URL" --token "$TOKEN" \
  stop --session "$SESSION_ID" --json ) | tee "$RUNS_DIR/stop.json" || true

exit "$E2E_RC"
