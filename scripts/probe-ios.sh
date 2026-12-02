#!/usr/bin/env bash
# Probe a GitHub-hosted macOS runner for iOS simulator capability.
# Writes machine-readable facts to probe-out/ and a summary to GITHUB_STEP_SUMMARY.
set -uo pipefail

OUT=probe-out
mkdir -p "$OUT"
SUM="$OUT/summary.txt"
: > "$SUM"

log() { echo "$*" | tee -a "$SUM"; }

log "== host =="
log "uname: $(uname -a)"
log "arch: $(uname -m)"
log "sw_vers: $(sw_vers | tr '\n' ' ')"
log "cpus: $(sysctl -n hw.ncpu)  mem_gb: $(( $(sysctl -n hw.memsize) / 1073741824 ))"
log "disk_free: $(df -h / | tail -1 | awk '{print $4}')"

log "== toolchain =="
log "xcode-select: $(xcode-select -p 2>&1)"
log "xcodebuild: $(xcodebuild -version 2>&1 | tr '\n' ' ')"
log "installed_xcodes: $(ls -d /Applications/Xcode*.app 2>/dev/null | tr '\n' ' ')"
for t in node npm npx python3 cloudflared ffmpeg scrcpy bun; do
  if command -v "$t" >/dev/null 2>&1; then
    ver=$("$t" --version 2>/dev/null | head -1)
    log "tool $t: $(command -v "$t") ${ver:-<no --version>}"
  else
    log "tool $t: MISSING"
  fi
done

log "== simulator inventory =="
xcrun simctl list -j runtimes > "$OUT/runtimes.json" 2>&1
xcrun simctl list -j devicetypes > "$OUT/devicetypes.json" 2>&1
xcrun simctl list -j devices available > "$OUT/devices.json" 2>&1
python3 - "$OUT" <<'PY' | tee -a "$SUM"
import json, sys, os
out = sys.argv[1]
r = json.load(open(os.path.join(out, "runtimes.json")))
print("runtimes:")
for x in r.get("runtimes", []):
    print(f"  {x.get('identifier')} available={x.get('isAvailable')} "
          f"version={x.get('version')} runtimeRoot={os.path.isdir(x.get('runtimeRoot',''))}")
d = json.load(open(os.path.join(out, "devices.json")))
print("booted/available devices per runtime:")
for rt, devs in d.get("devices", {}).items():
    if not devs:
        continue
    names = sorted({x["name"] for x in devs})
    print(f"  {rt}: {len(devs)} devices, sample={names[:4]}")
PY

UDID=$(python3 - <<'PY'
import json
d = json.load(open("probe-out/devices.json"))
best = None
for rt, devs in d.get("devices", {}).items():
    for x in devs:
        if x.get("isAvailable") and x["name"].startswith("iPhone"):
            if best is None or x["name"] > best["name"]:
                best = x
print(best["udid"] if best else "")
PY
)
log "selected_udid: ${UDID:-<none>}"

if [ -z "$UDID" ]; then
  log "FATAL: no available iPhone simulator; aborting boot test"
  exit 1
fi

log "== boot timeline =="
T0=$(python3 -c 'import time;print(time.time())')
xcrun simctl boot "$UDID" 2>&1 | tee -a "$SUM"
xcrun simctl bootstatus "$UDID" -b 2>&1 | tail -3 | tee -a "$SUM"
T1=$(python3 -c 'import time;print(time.time())')
log "boot_seconds: $(python3 -c "print(round($T1-$T0,2))")"

log "== screenshot =="
xcrun simctl io "$UDID" screenshot "$OUT/boot.png" 2>&1 | tee -a "$SUM"
python3 - <<'PY' | tee -a "$SUM"
import struct
p = "probe-out/boot.png"
b = open(p, "rb").read()
assert b[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG"
w, h = struct.unpack(">II", b[16:24])
print(f"screenshot_ok bytes={len(b)} size={w}x{h}")
PY

log "== gui/headless facts =="
log "WindowServer running: $(pgrep -x WindowServer >/dev/null && echo yes || echo no)"
log "Console session user: $(stat -f%Su /dev/console 2>/dev/null)"
log "screencapture available: $(command -v screencapture || echo no)"
log "hw model: $(sysctl -n hw.model)"

log "== simctl io capabilities =="
xcrun simctl io "$UDID" enumerate 2>&1 | head -20 | tee -a "$SUM"

log "== app container sanity =="
xcrun simctl listapps "$UDID" 2>&1 | head -5 | tee -a "$SUM"

log "== device log =="
xcrun simctl spawn "$UDID" log show --last 10s --style compact 2>&1 | tail -3 | tee -a "$SUM"

log "== shutdown =="
time xcrun simctl shutdown "$UDID" 2>&1 | tee -a "$SUM"

if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  {
    echo "### iOS runner probe"
    echo '```'
    cat "$SUM"
    echo '```'
  } >> "$GITHUB_STEP_SUMMARY"
fi
