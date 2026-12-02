#!/usr/bin/env bash
# Build the MobileLab demo APK with the Android command-line tools only.
#
# aapt2 + javac + d8 + apksigner, no Gradle: a full APK in seconds, no network,
# no build-system version drift. The signing key is a throwaway debug keystore
# generated on first use (safe: it only ever signs a demo app installed into an
# emulator that lives for the length of one CI session).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="${SRC:-$ROOT/examples/android-demo}"
OUT="${OUT:-$ROOT/build/android}"
SDK="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-/usr/local/lib/android/sdk}}"
BUILD_TOOLS="${BUILD_TOOLS:-$(ls -d "$SDK"/build-tools/* 2>/dev/null | sort -V | tail -1)}"
PLATFORM="${PLATFORM_JAR:-$(ls -d "$SDK"/platforms/android-* 2>/dev/null | sort -V | tail -1)}"
ANDROID_JAR="$PLATFORM/android.jar"

[ -x "$BUILD_TOOLS/aapt2" ] || { echo "aapt2 not found in $BUILD_TOOLS" >&2; exit 1; }
[ -f "$ANDROID_JAR" ] || { echo "android.jar not found in $PLATFORM" >&2; exit 1; }
echo "build-tools: $BUILD_TOOLS"
echo "platform:    $PLATFORM"

rm -rf "$OUT"
mkdir -p "$OUT/gen" "$OUT/classes" "$OUT/dex"

# 1. link resources + manifest into an unsigned APK
"$BUILD_TOOLS/aapt2" link \
  -o "$OUT/base-unsigned.apk" \
  -I "$ANDROID_JAR" \
  --manifest "$SRC/AndroidManifest.xml" \
  --java "$OUT/gen" \
  --min-sdk-version 24 --target-sdk-version 35

# 2. compile against android.jar (Java 8 bytecode: d8 desugars for API 24+)
javac -source 1.8 -target 1.8 -nowarn \
  -bootclasspath "$ANDROID_JAR" \
  -d "$OUT/classes" \
  $(find "$SRC/src" "$OUT/gen" -name '*.java')

# 3. dex
"$BUILD_TOOLS/d8" --lib "$ANDROID_JAR" --min-api 24 --output "$OUT/dex" \
  $(find "$OUT/classes" -name '*.class')

# 4. package the dex into the APK
cp "$OUT/base-unsigned.apk" "$OUT/unsigned.apk"
(cd "$OUT/dex" && zip -q -j "$OUT/unsigned.apk" classes.dex)

# 5. align + sign
"$BUILD_TOOLS/zipalign" -f 4 "$OUT/unsigned.apk" "$OUT/aligned.apk"
KS="${MOBILELAB_DEBUG_KEYSTORE:-$HOME/.android/mobilelab-debug.keystore}"
if [ ! -f "$KS" ]; then
  mkdir -p "$(dirname "$KS")"
  keytool -genkeypair -keystore "$KS" -storepass android -keypass android \
    -alias androiddebugkey -keyalg RSA -keysize 2048 -validity 10000 \
    -dname "CN=MobileLab Debug,O=MobileLab,C=US" >/dev/null 2>&1
fi
"$BUILD_TOOLS/apksigner" sign --ks "$KS" --ks-pass pass:android \
  --key-pass pass:android --out "$OUT/MobileLabDemo.apk" "$OUT/aligned.apk"
"$BUILD_TOOLS/apksigner" verify --print-certs "$OUT/MobileLabDemo.apk" | head -3

ls -l "$OUT/MobileLabDemo.apk"
echo "APK=$OUT/MobileLabDemo.apk"
