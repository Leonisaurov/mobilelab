#!/usr/bin/env bash
# Measure what the runner can actually do for streaming, before changing anything.
#
#   probe-stream.sh caps     CPU/GPU, VideoToolbox encoders, ScreenCaptureKit, TCC
#   probe-stream.sh stream   fps and bytes/frame for MJPEG, AVCC and the rolling buffer
#
# Expects a booted simulator ($OUT/udid from probe-ios.sh) and serve-sim serving
# the middleware on :3200. Writes probe-out/stream-*.json and appends to
# probe-out/summary.txt.
set -uo pipefail

OUT="${OUT:-probe-out}"
mkdir -p "$OUT"
SUM="$OUT/summary.txt"
RWT="python3 scripts/run_with_timeout.py"
log() { echo "[$(date -u +%H:%M:%S)] $*" | tee -a "$SUM"; }
udid() { cat "$OUT/udid" 2>/dev/null; }
BASE="http://127.0.0.1:3200/helper"

caps() {
  local U; U=$(udid)
  log "cpus: $(sysctl -n hw.ncpu)  mem_gb: $(( $(sysctl -n hw.memsize) / 1073741824 ))  arch: $(uname -m)"
  log "gpu: $(system_profiler SPDisplaysDataType 2>/dev/null | awk -F': ' '/Chipset Model|VRAM|Metal/ {printf "%s; ", $2}')"

  # VideoToolbox: which H.264 encoders exist, and is one hardware-accelerated?
  cat > "$OUT/vt_probe.swift" <<'SWIFT'
import CoreMedia
import VideoToolbox

print("vt_hw_decode_h264=\(VTIsHardwareDecodeSupported(kCMVideoCodecType_H264))")
var list: CFArray?
let status = VTCopyVideoEncoderList(nil, &list)
print("vt_encoder_list_status=\(status)")
for entry in (list as? [[String: Any]] ?? []) {
    let name = entry[kVTVideoEncoderList_EncoderName as String] as? String ?? "?"
    let codec = entry[kVTVideoEncoderList_CodecName as String] as? String ?? "?"
    let hw = entry[kVTVideoEncoderList_IsHardwareAccelerated as String] ?? "?"
    let id = entry[kVTVideoEncoderList_EncoderID as String] as? String ?? "?"
    print("vt_encoder codec=\(codec) hw=\(hw) name=\(name) id=\(id)")
}
SWIFT
  $RWT 180 -- swiftc -O -o "$OUT/vt_probe" "$OUT/vt_probe.swift" >>"$SUM" 2>&1
  if [ -x "$OUT/vt_probe" ]; then
    $RWT 120 -- "$OUT/vt_probe" 2>&1 | tee -a "$SUM"
  else
    log "vt probe did not compile"
  fi

  # ScreenCaptureKit: does TCC let a headless runner enumerate windows?
  cat > "$OUT/sck_probe.swift" <<'SWIFT'
import ScreenCaptureKit

@main
struct Probe {
    static func main() async {
        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
            print("sck_displays=\(content.displays.count) sck_windows=\(content.windows.count)")
            for window in content.windows.prefix(6) {
                let app = window.owningApplication?.applicationName ?? "?"
                print("sck_window app=\(app) frame=\(window.frame.width)x\(window.frame.height)")
            }
        } catch {
            print("sck_error=\(error)")
        }
    }
}
SWIFT
  $RWT 180 -- swiftc -O -parse-as-library -o "$OUT/sck_probe" "$OUT/sck_probe.swift" >>"$SUM" 2>&1
  if [ -x "$OUT/sck_probe" ]; then
    $RWT 120 -- "$OUT/sck_probe" 2>&1 | tee -a "$SUM"
  else
    log "sck probe did not compile"
  fi

  # A one-shot screen capture: the cheapest evidence that Screen Recording works.
  $RWT 60 -- screencapture -x "$OUT/caps-screen.png" 2>&1 | tee -a "$SUM"
  if [ -s "$OUT/caps-screen.png" ]; then
    log "screencapture_ok bytes=$(wc -c < "$OUT/caps-screen.png" | tr -d ' ')"
  else
    log "screencapture_produced_nothing (TCC or no window server)"
  fi
  log "windowserver: $(pgrep -x WindowServer >/dev/null && echo yes || echo no) console: $(stat -f%Su /dev/console 2>/dev/null)"

  # Does this serve-sim build have thumbnail buffers at all?
  curl -s -m 20 -o "$OUT/buffer-status.json" -w "buffer_status_http=%{http_code}\n" "$BASE/$U/buffer" | tee -a "$SUM"
  head -c 400 "$OUT/buffer-status.json" | tee -a "$SUM"; echo
}

# ── stream measurements ────────────────────────────────────────────────────
measure_mjpeg() {
  local U="$1" seconds="${2:-6}"
  $RWT 60 -- python3 scripts/measure_stream_window.py mjpeg "$BASE/$U/stream.mjpeg" "$seconds" \
    > "$OUT/stream-mjpeg.json" 2>>"$SUM"
  log "MJPEG: $(cat "$OUT/stream-mjpeg.json" 2>/dev/null | tr -d '\n' | head -c 300)"
}

measure_avcc() {
  local U="$1" seconds="${2:-6}"
  $RWT 60 -- python3 scripts/measure_stream_window.py avcc "$BASE/$U/stream.avcc" "$seconds" \
    > "$OUT/stream-avcc.json" 2>>"$SUM"
  log "AVCC:  $(cat "$OUT/stream-avcc.json" 2>/dev/null | tr -d '\n' | head -c 300)"
}

measure_buffer() {
  local U="$1" size="${2:-640}" fps="${3:-10}" seconds="${4:-6}"
  log "buffer start size=$size fps=$fps quality=0.6"
  curl -s -m 20 -X POST \
    "$BASE/$U/buffer/start?fps=$fps&size=$size&quality=0.6&seconds=20&maxMB=24" \
    | head -c 300 | tee -a "$SUM"; echo
  $RWT 60 -- python3 scripts/measure_stream_window.py buffer "$BASE/$U/buffer/frame" "$seconds" \
    > "$OUT/stream-buffer-$size.json" 2>>"$SUM"
  curl -s -m 20 -X POST "$BASE/$U/buffer/stop" >/dev/null 2>&1
  log "BUFFER($size): $(cat "$OUT/stream-buffer-$size.json" 2>/dev/null | tr -d '\n' | head -c 300)"
}

ensure_server() {
  local U="$1"
  curl -sf -m 5 "$BASE/$U/health" >/dev/null && return 0
  # The previous step's server can be gone by the time we get here; start one
  # ourselves rather than skipping the measurement.
  log "no serve-sim on :3200; starting one"
  local ver="${SERVE_SIM_VERSION:-0.1.50-beta.189}"
  open -ga Simulator >/dev/null 2>&1 || true
  for _ in $(seq 1 30); do pgrep -x Simulator >/dev/null && break; sleep 1; done
  command -v serve-sim >/dev/null || npm i -g "serve-sim@$ver" >>"$SUM" 2>&1
  nohup serve-sim -p 3200 --codec "${SERVE_SIM_CODEC:-h264}" "$U" > "$OUT/serve-sim-stream.log" 2>&1 &
  echo $! > "$OUT/serve-sim-stream.pid"
  for i in $(seq 1 60); do
    if curl -sf -m 2 "$BASE/$U/health" >/dev/null 2>&1; then
      log "server healthy after ${i}s"
      # A capture crash (serve-sim 0.1.50-beta.189: "Incorrect actor executor
      # assumption" in FrameCapture) kills it seconds later, so require stability.
      sleep 5
      if curl -sf -m 2 "$BASE/$U/health" >/dev/null 2>&1; then
        return 0
      fi
      log "server died right after starting; see serve-sim-stream.log"
      tail -6 "$OUT/serve-sim-stream.log" | tee -a "$SUM"
      cp -f ~/Library/Logs/DiagnosticReports/serve-sim*.ips "$OUT/" 2>/dev/null || true
      return 1
    fi
    sleep 1
  done
  log "server did not come up; log follows"
  tail -20 "$OUT/serve-sim-stream.log" >>"$SUM"
  return 1
}

stream() {
  local U; U=$(udid)
  [ -n "$U" ] || { log "no udid"; return 1; }
  ensure_server "$U" || return 1

  # Rotate every 400 ms so a change-gated encoder cannot look idle.
  (
    for _ in $(seq 1 40); do
      serve-sim rotate portrait -d "$U" >/dev/null 2>&1
      sleep 0.2
      serve-sim rotate portrait_upside_down -d "$U" >/dev/null 2>&1
      sleep 0.2
    done
  ) &
  local anim=$!
  sleep 1

  measure_mjpeg "$U" 6
  curl -sf -m 3 "$BASE/$U/health" >/dev/null || { log "server died during MJPEG measurement"; tail -6 "$OUT/serve-sim-stream.log" | tee -a "$SUM"; return 1; }
  measure_avcc "$U" 6
  measure_buffer "$U" 640 10 6
  measure_buffer "$U" 960 10 6

  kill "$anim" 2>/dev/null || true
  wait "$anim" 2>/dev/null || true
  serve-sim rotate portrait -d "$U" >/dev/null 2>&1 || true
  python3 - "$OUT" <<'PY' | tee -a "$SUM"
import json, os, sys
out = sys.argv[1]
rows = []
for name in ("stream-mjpeg", "stream-avcc", "stream-buffer-640", "stream-buffer-960"):
    path = os.path.join(out, name + ".json")
    if not os.path.exists(path):
        continue
    try:
        data = json.load(open(path))
    except Exception as exc:
        rows.append((name, f"unreadable: {exc}")); continue
    rows.append((name,
                 f"frames={data.get('frames')} seconds={data.get('seconds')} "
                 f"fps={data.get('fps')} kb_per_frame={data.get('kb_per_frame')} "
                 f"kb_per_s={data.get('kb_per_s')}"))
print("STREAM SUMMARY")
for name, line in rows:
    print(f"  {name}: {line}")
PY
}

backend() {
  # Production path: let the backend boot the device and start serve-sim, then
  # measure the helper it produced. The standalone middleware server crashes on
  # this image; this is what we actually ship.
  local ss; ss="$(command -v serve-sim || true)"
  if [ -z "$ss" ]; then
    npm i -g "serve-sim@${SERVE_SIM_VERSION:-0.1.50-beta.189}" >>"$SUM" 2>&1
    ss="$(command -v serve-sim || true)"
  fi
  if [ -n "$ss" ]; then export MOBILELAB_SERVE_SIM="$ss"; fi
  log "serve-sim: ${ss:-NOT FOUND} (PATH=$PATH)"
  if [ "${RESET_DEVICE:-0}" = "1" ]; then
    # Every probe since ~02:30 reuses the same simulator, and serve-sim has died in
    # all of them; a wedged device is the last untested variable.
    local U; U=$(udid)
    if [ -n "$U" ]; then
      log "erasing $U before measuring"
      xcrun simctl shutdown "$U" >/dev/null 2>&1 || true
      xcrun simctl erase "$U" >/dev/null 2>&1 || true
    fi
  fi
  (
    for _ in $(seq 1 90); do
      serve-sim rotate portrait -d "$(udid)" >/dev/null 2>&1
      sleep 0.2
      serve-sim rotate portrait_upside_down -d "$(udid)" >/dev/null 2>&1
      sleep 0.2
    done
  ) &
  local anim=$!
  log "measuring through IOSBackend.prepare() (screen rotating)"
  $RWT 600 -- python3 scripts/measure_backend_stream.py "$OUT/backend" 6 \
    > "$OUT/stream-backend.json" 2>>"$SUM"
  kill "$anim" 2>/dev/null || true
  python3 - "$OUT" <<'IPY' | tee -a "$SUM"
import json, os, sys
path = os.path.join(sys.argv[1], "stream-backend.json")
if not os.path.exists(path):
    print("backend measurement produced no output"); raise SystemExit(0)
raw = open(path).read().strip().splitlines()
data = json.loads(raw[-1]) if raw else {}
if "error" in data:
    print(f"BACKEND ERROR: {data['error']}")
for key in ("mjpeg", "avcc", "buffer_640", "buffer_960"):
    entry = data.get(key)
    if not entry:
        continue
    if isinstance(entry, dict) and "mode" in entry:
        print(f"  {key}: frames={entry.get('frames')} fps={entry.get('fps')} "
              f"kb_per_frame={entry.get('kb_per_frame')} kb_per_s={entry.get('kb_per_s')}")
    else:
        print(f"  {key}: {json.dumps(entry)[:200]}")
print("  routes:", data.get("routes"))
IPY
}

sck() {
  local U; U=$(udid)
  log "building the ScreenCaptureKit spike"
  bash tools/sck-capture/build.sh "$OUT/sck" >>"$SUM" 2>&1
  if [ ! -x "$OUT/sck/sck-spike" ]; then
    log "spike did not build; see the log above"
    return 1
  fi
  open -ga Simulator >/dev/null 2>&1 || true
  for _ in $(seq 1 20); do pgrep -x Simulator >/dev/null && break; sleep 1; done

  # 1) Motion. The first measurement was on a still screen, so 23.4 fps was the
  #    cadence it chose, not a ceiling: rotate the device while capturing so the
  #    encoder has to keep up with real change. serve-sim's CLI is the only host
  #    way to rotate, and it needs a live helper (start one if the earlier step
  #    left none).
  ensure_server "$U" >/dev/null 2>&1 || true
  (
    for _ in $(seq 1 40); do
      serve-sim rotate portrait -d "$U" >/dev/null 2>&1
      sleep 0.25
      serve-sim rotate portrait_upside_down -d "$U" >/dev/null 2>&1
      sleep 0.25
    done
  ) &
  local anim=$!
  sleep 1
  log "spike with motion (device rotating)"
  # `bash -e` wraps this step: a low-fps or failed run must not abort before the
  # second measurement and the window restore.
  $RWT 180 -- "$OUT/sck/sck-spike" 5 "$OUT/sck/motion.mp4" 2>&1 | tee -a "$SUM" || true
  kill "$anim" 2>/dev/null || true
  wait "$anim" 2>/dev/null || true

  # 2) Resolution. The window rendered at 299x681 points, so we captured 598x1362
  #    against a 1206x2622 device. "Physical Size" (Cmd+1) asks for 1:1; whether
  #    ScreenCaptureKit still sees the whole window is exactly what we want to know,
  #    and UI scripting needs the Accessibility permission, so the attempt itself is
  #    the answer either way.
  log "asking System Events for Physical Size (Cmd+1)"
  osascript -e 'tell application "System Events" to keystroke "1" using command down' \
    >>"$SUM" 2>&1 || log "osascript refused (TCC or System Events unavailable)"
  sleep 3
  log "spike after Cmd+1 (the tool prints the window size it found)"
  $RWT 180 -- "$OUT/sck/sck-spike" 4 "$OUT/sck/physical.mp4" 2>&1 | tee -a "$SUM" || true

  # Leave the window fitted again: a 1:1 window does not fit the virtual display and
  # silently breaks any ScreenCaptureKit capture that follows (measured: 0 frames).
  killall Simulator >/dev/null 2>&1 || true
  sleep 2
  open -ga Simulator >/dev/null 2>&1 || true

  for f in motion physical; do
    [ -s "$OUT/sck/$f.mp4" ] && log "$f.mp4: $(wc -c < "$OUT/sck/$f.mp4" | tr -d ' ') bytes"
  done
} 

sckstream() {
  # Serve the window as H.264 through serve-sim's envelope and measure it with the
  # same counter we use for serve-sim, so the numbers are comparable.
  local U; U=$(udid)
  bash tools/sck-capture/build.sh "$OUT/sck" >>"$SUM" 2>&1 || { log "spike build failed"; return 1; }
  if [ ! -x "$OUT/sck/sck-stream" ]; then
    log "sck-stream was not built"
    return 1
  fi
  open -ga Simulator >/dev/null 2>&1 || true
  for _ in $(seq 1 20); do pgrep -x Simulator >/dev/null && break; sleep 1; done

  # A previous Cmd+1 leaves the window at Physical Size (1368x2792 points), which
  # does not fit the virtual display (1024x768 here) and makes ScreenCaptureKit
  # deliver zero frames. Restarting Simulator restores the fitted window.
  killall Simulator >/dev/null 2>&1 || true
  sleep 2
  open -ga Simulator >/dev/null 2>&1 || true
  for _ in $(seq 1 20); do pgrep -x Simulator >/dev/null && break; sleep 1; done
  sleep 4
  log "Simulator window reset to its default (fitted) size"

  nohup "$OUT/sck/sck-stream" --port 3210 --fps 30 >"$OUT/sck/stream.log" 2>&1 &
  local pid=$!
  local healthy=no
  for _ in $(seq 1 30); do
    if curl -sf -m 2 http://127.0.0.1:3210/health >/dev/null 2>&1; then healthy=yes; break; fi
    sleep 1
  done
  log "sck-stream health: $healthy"
  curl -s -m 5 http://127.0.0.1:3210/health | tee -a "$SUM"; echo

  if [ "$healthy" = "yes" ]; then
    # The server answers as soon as it listens; the capture may still be looking for
    # the window. Wait for the first encoded frame so the window we measure is real.
    for _ in $(seq 1 60); do
      frames=$(curl -s -m 2 http://127.0.0.1:3210/health 2>/dev/null | sed -n 's/.*"frames":\([0-9]*\).*/\1/p')
      if [ -n "$frames" ] && [ "$frames" -gt 0 ]; then
        log "helper has $frames frames encoded"
        break
      fi
      sleep 1
    done
    log "measuring the helper's /stream.avcc (screen still)"
    $RWT 60 -- python3 scripts/measure_stream_window.py avcc \
      http://127.0.0.1:3210/stream.avcc 4 | tee -a "$SUM" || true

    ensure_server "$U" >/dev/null 2>&1 || true
    (
      for _ in $(seq 1 20); do
        serve-sim rotate portrait -d "$U" >/dev/null 2>&1; sleep 0.25
        serve-sim rotate portrait_upside_down -d "$U" >/dev/null 2>&1; sleep 0.25
      done
    ) &
    local anim=$!
    log "measuring the helper's /stream.avcc (device rotating)"
    $RWT 60 -- python3 scripts/measure_stream_window.py avcc \
      http://127.0.0.1:3210/stream.avcc 4 | tee -a "$SUM" || true
    kill "$anim" 2>/dev/null || true
    wait "$anim" 2>/dev/null || true
  fi

  kill "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
  log "--- sck-stream log (tail) ---"
  tail -8 "$OUT/sck/stream.log" | tee -a "$SUM"
}

case "${1:-all}" in
  caps) caps ;;
  sck) sck ;;
  sckstream) sckstream ;;
  backend) backend ;;
  stream) stream ;;
  all) caps; stream; backend ;;
  *) echo "usage: probe-stream.sh [caps|stream|backend|sck|sckstream|all]" >&2; exit 2 ;;
esac
