#!/usr/bin/env bash
# Phase-oriented probe of a GitHub-hosted macOS runner's iOS simulator stack.
# Usage: probe-ios.sh <phase>
# Phases: inventory boot screenshot servesim ax input record teardown
set -uo pipefail

OUT=probe-out
mkdir -p "$OUT"
SUM="$OUT/summary.txt"
: > "$SUM"
RWT="python3 scripts/run_with_timeout.py"
log() { echo "[$(date -u +%H:%M:%S)] $*" | tee -a "$SUM"; }

udid() { cat "$OUT/udid" 2>/dev/null; }

phase="${1:-inventory}"
case "$phase" in
inventory)
  log "uname: $(uname -mrs)"
  log "sw_vers: $(sw_vers | tr '\n' ' ')"
  log "xcode-select: $(xcode-select -p)"
  log "xcodebuild: $(xcodebuild -version 2>&1 | tr '\n' ' ')"
  log "xcodes: $(ls -d /Applications/Xcode*.app 2>/dev/null | tr '\n' ' ')"
  log "node: $(node -v 2>&1)  npm: $(npm -v 2>&1)  python3: $(python3 -V 2>&1)"
  log "cpus: $(sysctl -n hw.ncpu) mem_gb: $(( $(sysctl -n hw.memsize) / 1073741824 )) disk_free: $(df -h / | tail -1 | awk '{print $4}')"
  $RWT 120 -- xcrun simctl list -j runtimes > "$OUT/runtimes.json" 2>&1
  $RWT 120 -- xcrun simctl list -j devicetypes > "$OUT/devicetypes.json" 2>&1
  $RWT 180 -- xcrun simctl list -j devices available > "$OUT/devices.json" 2>&1
  python3 - "$OUT" <<'PY' | tee -a "$SUM"
import json, os, sys
out = sys.argv[1]
r = json.load(open(os.path.join(out, "runtimes.json")))
print("RUNTIMES:")
for x in r.get("runtimes", []):
    print(f"  {x.get('identifier')} available={x.get('isAvailable')} ver={x.get('version')}")
d = json.load(open(os.path.join(out, "devices.json")))
print("DEVICES:")
for rt, devs in d.get("devices", {}).items():
    if devs:
        print(f"  {rt}: {len(devs)} -> {sorted({x['name'] for x in devs})[:6]}")
PY
  python3 - <<'PY' | tee -a "$SUM"
import json
d = json.load(open("probe-out/devices.json"))
cands = []
for rt, devs in d.get("devices", {}).items():
    for x in devs:
        if x.get("isAvailable") and x["name"].startswith("iPhone"):
            cands.append((rt, x["name"], x["udid"]))
import os
want_name = os.environ.get("DEVICE_NAME", "").strip()
want_rt = os.environ.get("RUNTIME_HINT", "").strip()
def ok(rt, name):
    if want_name and name != want_name: return False
    if want_rt and want_rt not in rt: return False
    return True
cands = [c for c in cands if "26" in c[0] and ok(c[0], c[1])] or cands
for rt, name, u in cands:
    if "26" in rt:
        print(f"pick {rt} {name} {u}")
        open("probe-out/udid", "w").write(u)
        info = f"udid={u}\nmodel={name}\nruntime={rt}\n"
        open("probe-out/device.txt", "w").write(info)
        break
else:
    raise SystemExit("no iPhone on an iOS 26 runtime")
PY
  cat "$OUT/device.txt" >> "$GITHUB_ENV" 2>/dev/null || true
  ;;

boot)
  U=$(udid); [ -n "$U" ] || { log "no udid"; exit 1; }
  log "booting $U"
  T0=$(date +%s)
  $RWT 60 -- xcrun simctl boot "$U" >>"$SUM" 2>&1
  log "boot cmd rc=$? after $(( $(date +%s) - T0 ))s"
  $RWT 240 -- xcrun simctl bootstatus "$U" -b >>"$SUM" 2>&1
  log "bootstatus rc=$? total=$(( $(date +%s) - T0 ))s"
  log "state: $(xcrun simctl list devices | grep "$U" | head -1)"
  ;;

screenshot)
  U=$(udid); [ -n "$U" ] || exit 1
  T0=$(date +%s%N)
  $RWT 120 -- xcrun simctl io "$U" screenshot "$OUT/boot.png" 2>&1 | tee -a "$SUM"
  log "screenshot rc=$? ms=$(( ($(date +%s%N) - T0) / 1000000 ))"
  python3 - <<'PY' | tee -a "$SUM"
import struct
b = open("probe-out/boot.png", "rb").read()
assert b[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG"
w, h = struct.unpack(">II", b[16:24])
print(f"SCREENSHOT_OK bytes={len(b)} size={w}x{h}")
PY
  log "windowserver: $(pgrep -x WindowServer >/dev/null && echo yes || echo no) console_user: $(stat -f%Su /dev/console 2>/dev/null)"
  $RWT 60 -- xcrun simctl io "$U" enumerate 2>&1 | head -12 | tee -a "$SUM"
  ;;

servesim)
  U=$(udid); [ -n "$U" ] || exit 1
  T0=$(date +%s)
  SS_VER="${SERVE_SIM_VERSION:-0.1.50-beta.189}"
  npm i -g "serve-sim@$SS_VER" >>"$SUM" 2>&1
  log "npm install serve-sim rc=$? in $(( $(date +%s) - T0 ))s"
  command -v serve-sim && serve-sim --version 2>&1 | tail -2
  # Simulator.app must be up: without a display attachment, serve-sim's capture
  # dies with "Incorrect actor executor assumption" within seconds.
  open -ga Simulator >/dev/null 2>&1 || true
  for _ in $(seq 1 30); do pgrep -x Simulator >/dev/null && break; sleep 1; done
  log "Simulator.app: $(pgrep -x Simulator >/dev/null && echo running || echo absent)"
  log "starting preview server (codec=${SERVE_SIM_CODEC:-h264}) on :3200"
  nohup serve-sim -p 3200 --codec "${SERVE_SIM_CODEC:-h264}" "$U" > "$OUT/serve-sim.log" 2>&1 &
  echo $! > "$OUT/serve-sim.pid"
  for i in $(seq 1 60); do
    if curl -sf -m 2 http://127.0.0.1:3200/helper/"$U"/health >/dev/null 2>&1; then
      log "server healthy after ${i}s"; break
    fi
    sleep 1
  done
  curl -s -m 5 http://127.0.0.1:3200/helper/"$U"/health | tee -a "$SUM"; echo
  curl -s -m 5 http://127.0.0.1:3200/helper/"$U"/config | tee -a "$SUM"; echo
  log "--- serve-sim.log (tail) ---"; tail -25 "$OUT/serve-sim.log" | tee -a "$SUM"
  # real frames: read 3 seconds of the MJPEG stream and count JPEG SOI markers
  $RWT 30 -- bash -c "curl -s -m 6 http://127.0.0.1:3200/helper/$U/stream.mjpeg -o $OUT/stream.mjpeg.bin || true"
  python3 - "$OUT/stream.mjpeg.bin" <<'PY' | tee -a "$SUM"
import sys
b = open(sys.argv[1], "rb").read()
n = b.count(b"\xff\xd8\xff")
print(f"MJPEG_OK bytes={len(b)} jpeg_frames={n}")
PY
  $RWT 60 -- curl -s -m 20 -o "$OUT/ss-screenshot.png" "http://127.0.0.1:3200/helper/$U/screenshot" && \
    python3 -c "b=open('probe-out/ss-screenshot.png','rb').read(); print('SS_SCREENSHOT_OK', len(b), b[:4].hex())" | tee -a "$SUM"
  ;;

ax)
  U=$(udid); [ -n "$U" ] || exit 1
  log "GET /ax/snapshot"
  $RWT 120 -- curl -s -m 60 -o "$OUT/ax-snapshot.json" -w "http=%{http_code} bytes=%{size_download}\n" "http://127.0.0.1:3200/helper/$U/ax/snapshot" | tee -a "$SUM"
  head -c 1200 "$OUT/ax-snapshot.json" | tee -a "$SUM"; echo
  log "serve-sim ax --refs (CLI)"
  $RWT 120 -- serve-sim ax --refs -d "$U" > "$OUT/ax-refs.txt" 2>&1
  log "ax --refs rc=$?"; head -25 "$OUT/ax-refs.txt" | tee -a "$SUM"
  ;;

input)
  U=$(udid); [ -n "$U" ] || exit 1
  log "tap via serve-sim CLI (official path)"
  $RWT 60 -- serve-sim tap 0.5 0.5 -d "$U" 2>&1 | tail -5 | tee -a "$SUM"
  log "tap rc=$?"
  log "type via serve-sim CLI"
  $RWT 90 -- serve-sim type "mobilelab probe" -d "$U" 2>&1 | tail -5 | tee -a "$SUM"
  log "type rc=$?"
  log "button home"
  $RWT 60 -- serve-sim button home -d "$U" 2>&1 | tail -3 | tee -a "$SUM"
  log "settle"
  $RWT 90 -- serve-sim settle --timeout 8000 -d "$U" 2>&1 | tail -5 | tee -a "$SUM"
  log "screenshot after input"
  $RWT 60 -- curl -s -m 20 -o "$OUT/after-input.png" "http://127.0.0.1:3200/helper/$U/screenshot" && \
    python3 -c "
import hashlib
a=open('probe-out/boot.png','rb').read(); b=open('probe-out/after-input.png','rb').read()
print('before_sha', hashlib.sha256(a).hexdigest()[:16], 'after_sha', hashlib.sha256(b).hexdigest()[:16], 'changed', a!=b)" | tee -a "$SUM"
  ;;

record)
  U=$(udid); [ -n "$U" ] || exit 1
  log "record 4s via serve-sim"
  $RWT 120 -- serve-sim record -d "$U" -t 4 -o "$OUT/rec.mp4" 2>&1 | tail -5 | tee -a "$SUM"
  log "record rc=$?"
  ls -l "$OUT"/rec* 2>&1 | tee -a "$SUM"
  ;;

teardown)
  U=$(udid); [ -n "$U" ] || exit 1
  [ -f "$OUT/serve-sim.pid" ] && kill "$(cat "$OUT/serve-sim.pid")" 2>/dev/null
  $RWT 60 -- serve-sim --kill 2>&1 | tail -3 | tee -a "$SUM"
  $RWT 120 -- xcrun simctl shutdown "$U" 2>&1 | tee -a "$SUM"
  log "shutdown rc=$? state=$(xcrun simctl list devices | grep "$U" | head -1)"
  ;;

*)
  echo "unknown phase $phase" >&2; exit 2 ;;
esac

if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  { echo "### iOS probe: $phase"; echo '```'; cat "$SUM"; echo '```'; } >> "$GITHUB_STEP_SUMMARY"
fi
