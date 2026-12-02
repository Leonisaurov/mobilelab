#!/usr/bin/env bash
# Build the MobileLab demo iOS app for the simulator, without an Xcode project.
#
# swiftc + a hand-written .app bundle is deliberate: no xcodegen/CocoaPods/
# SwiftPM resolution, no project file to drift, ~10 s cold build. The result is
# a real simulator app bundle that `simctl install` accepts.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="${SRC:-$ROOT/examples/ios-demo}"
OUT="${OUT:-$ROOT/build/ios}"
BUNDLE_ID="${BUNDLE_ID:-com.mobilelab.demo}"
MIN_IOS="${MIN_IOS:-17.0}"

mkdir -p "$OUT"
APP="$OUT/MobileLabDemo.app"
rm -rf "$APP"
mkdir -p "$APP"

SDK_PATH="$(xcrun --sdk iphonesimulator --show-sdk-path)"
ARCH="$(uname -m)"
[ "$ARCH" = "arm64" ] || ARCH="x86_64"
echo "building for iphonesimulator $ARCH (sdk: $SDK_PATH)"

swiftc \
  -sdk "$SDK_PATH" \
  -target "${ARCH}-apple-ios${MIN_IOS}-simulator" \
  -swift-version 5 \
  -parse-as-library \
  -O \
  -o "$APP/MobileLabDemo" \
  "$SRC/Sources/App.swift"

cat > "$APP/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key><string>en</string>
  <key>CFBundleExecutable</key><string>MobileLabDemo</string>
  <key>CFBundleIdentifier</key><string>${BUNDLE_ID}</string>
  <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
  <key>CFBundleName</key><string>MobileLabDemo</string>
  <key>CFBundleDisplayName</key><string>MobileLab Demo</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSRequiresIPhoneOS</key><true/>
  <key>MinimumOSVersion</key><string>${MIN_IOS}</string>
  <key>UIDeviceFamily</key><array><integer>1</integer><integer>2</integer></array>
  <key>UILaunchScreen</key><dict/>
  <key>UISupportedInterfaceOrientations</key>
  <array>
    <string>UIInterfaceOrientationPortrait</string>
    <string>UIInterfaceOrientationLandscapeLeft</string>
    <string>UIInterfaceOrientationLandscapeRight</string>
  </array>
  <key>CFBundleURLTypes</key>
  <array>
    <dict>
      <key>CFBundleURLName</key><string>com.mobilelab.demo</string>
      <key>CFBundleURLSchemes</key><array><string>mobilelab</string></array>
    </dict>
  </array>
</dict>
</plist>
PLIST

plutil -lint "$APP/Info.plist" >/dev/null
# Ad-hoc signature is enough for the simulator and keeps codesign happy on newer Xcode.
codesign --force --sign - --timestamp=none "$APP" 2>&1 | tail -2 || true

cd "$OUT"
ditto -c -k --sequesterRsrc --keepParent MobileLabDemo.app MobileLabDemo.app.zip
ls -l "$OUT" | sed 's/^/  /'
echo "APP_DIR=$APP"
echo "APP_ZIP=$OUT/MobileLabDemo.app.zip"
