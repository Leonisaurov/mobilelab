#!/usr/bin/env bash
# Build the ScreenCaptureKit capture spike. No dependencies beyond Xcode's tools.
#
#   build.sh [out-dir]      → <out-dir>/sck-spike (default: build/sck)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="${1:-$HERE/../../build/sck}"
mkdir -p "$OUT"

# -parse-as-library: @main needs it, and without it swiftc treats the file as a
# script with top-level code (the demo app hit exactly this).
swiftc -O -parse-as-library \
  -target "$(uname -m)-apple-macos13.0" \
  -framework ScreenCaptureKit -framework AVFoundation -framework AppKit \
  -o "$OUT/sck-spike" \
  "$HERE/spike.swift"

echo "built $OUT/sck-spike"
