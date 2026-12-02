#!/usr/bin/env bash
# Probe a GitHub-hosted Ubuntu runner for Android emulator capability.
set -uo pipefail

OUT=probe-out
mkdir -p "$OUT"
SUM="$OUT/summary.txt"
: > "$SUM"
log() { echo "$*" | tee -a "$SUM"; }

log "== host =="
log "uname: $(uname -a)"
log "cpus: $(nproc)  mem: $(free -g | awk '/^Mem:/{print $2}')G  disk_free_root: $(df -h / | tail -1 | awk '{print $4}')"
log "disk_free_mnt: $(df -h /mnt 2>/dev/null | tail -1 | awk '{print $4}')"

log "== kvm =="
ls -l /dev/kvm 2>&1 | tee -a "$SUM"
log "kvm_gid: $(stat -c %G /dev/kvm 2>/dev/null || echo none)"
log "user_groups: $(id)"
log "nested_virt: $(grep -cE '(vmx|svm)' /proc/cpuinfo) cpus with vmx/svm"
log "kvm_devices: $(ls /dev/kvm >/dev/null 2>&1 && echo present || echo absent)"

log "== toolchain =="
for t in java adb sdkmanager avdmanager emulator node npm python3 ffmpeg scrcpy; do
  if command -v "$t" >/dev/null 2>&1; then
    log "tool $t: $(command -v "$t")"
  else
    log "tool $t: MISSING"
  fi
done
log "java_version: $(java -version 2>&1 | head -2 | tr '\n' ' ')"
log "ANDROID_HOME=${ANDROID_HOME:-<unset>} ANDROID_SDK_ROOT=${ANDROID_SDK_ROOT:-<unset>}"

SDK="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-/usr/local/lib/android/sdk}}"
log "sdk_path_guess: $SDK exists=$([ -d "$SDK" ] && echo yes || echo no)"
if [ -d "$SDK" ]; then
  ls "$SDK" | tee -a "$SUM"
  log "installed_system_images:"
  ls "$SDK/system-images" 2>/dev/null | tee -a "$SUM"
  log "sdkmanager_list_installed:"
  "$SDK/cmdline-tools/latest/bin/sdkmanager" --list_installed 2>/dev/null | head -40 | tee -a "$SUM"
  log "emulator_version: $("$SDK/emulator/emulator" -version 2>&1 | head -1)"
fi

if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  { echo "### Android runner probe"; echo '```'; cat "$SUM"; echo '```'; } >> "$GITHUB_STEP_SUMMARY"
fi
