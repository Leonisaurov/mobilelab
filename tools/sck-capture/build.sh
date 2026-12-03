#!/usr/bin/env bash
# Build the ScreenCaptureKit spikes. No dependencies beyond Xcode's tools.
#
#   build.sh [out-dir]   → <out-dir>/sck-spike and <out-dir>/sck-stream
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="${1:-$HERE/../../build/sck}"
mkdir -p "$OUT"

TARGET="$(uname -m)-apple-macos13.0"
# -parse-as-library: @main needs it, and without it swiftc treats the file as a
# script with top-level code (the demo app hit exactly this).
compile() {
  local source="$1" binary="$2"
  swiftc -O -parse-as-library -target "$TARGET" \
    -framework ScreenCaptureKit -framework VideoToolbox \
    -framework AVFoundation -framework AppKit \
    -o "$OUT/$binary" "$HERE/$source"
  echo "built $OUT/$binary"
}

compile spike.swift sck-spike
compile stream.swift sck-stream
