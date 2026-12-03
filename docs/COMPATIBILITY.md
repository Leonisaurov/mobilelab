# Compatibility matrix

Measured on GitHub-hosted runners in December 2026, with the exact versions the
workflows pin. "Verified" means observed in a run of this repository, not read
from a changelog.

## iOS

| Layer | Version | Status |
| --- | --- | --- |
| Runner image | `macos-26` (macOS 15/26 arm64 hosted image) | ✅ verified |
| Xcode | image default (16.x–26.x depending on the image) | ✅ verified (`xcodebuild -version` in the probe artifact) |
| Simulator runtime | `iOS 26.5` (`com.apple.CoreSimulator.SimRuntime.iOS-26-5`) | ✅ verified |
| Device type | `iPhone 17` (auto-selected if present) | ✅ verified boot |
| CoreSimulator headless boot | `simctl boot` + `bootstatus -b`, no Simulator.app | ✅ verified (113 s cold) |
| Framebuffer capture | serve-sim native IOSurface capture, 1206×2622 | ✅ verified (`Framebuffer: ... direct IOSurface, zero-copy`) |
| MJPEG stream | 60 fps fan-out, relayed to clients | ✅ verified (7.1 MB in 6 s) |
| Recording | native H.264 MP4, ~37.9 Mbps at 60 fps | ✅ verified (`ftyp mp42` artifact) |
| Accessibility | serve-sim `/ax` (raw) and `/ax/snapshot` (0.1.50+) | ✅ verified |
| HID input over WS | touch / button / key / orientation / scroll | ✅ verified via the relay + CLI |

### serve-sim version support

| Route | 0.1.49 (stable) | 0.1.50-beta.189 (pinned default) |
| --- | --- | --- |
| `/helper/<udid>/stream.mjpeg` | ✅ | ✅ |
| `/helper/<udid>/ax` | ✅ | ✅ |
| `/helper/<udid>/recording/{start,stop}` | ✅ | ✅ |
| `/helper/<udid>/screenshot` | ❌ | ✅ |
| `/helper/<udid>/ax/snapshot`, `/ax/act`, `/ax/settle` | ❌ | ✅ |
| `/pasteboard` (Unicode typing) | ❌ | ✅ |
| `/buffer` (rolling recent frames) | ❌ | ✅ |

When a route is missing the backend degrades explicitly instead of failing at
the first use: screenshots go through `simctl`, the tree comes from `/ax`,
typing goes through `serve-sim type` (US keyboard, non-ASCII refused), and
element-ref taps report `unsupported_operation`. `session.info.serve_sim_routes`
records what was available in that run.

## Android

| Layer | Version | Status |
| --- | --- | --- |
| Runner image | `ubuntu-24.04` (4 vCPU, 16 GB, x86_64) | ✅ verified |
| KVM | present at `/dev/kvm`, needs the udev rule for the runner user | ✅ verified |
| Emulator runtime libs | `libpulse0` and friends must be installed | ✅ verified (missing → exit 127) |
| System image | `system-images;android-35;google_apis;x86_64` | ✅ verified |
| AVD profile | `pixel_7` (configurable) | ✅ verified |
| ADB | platform-tools from the preinstalled SDK | ✅ verified |
| Screenshot | `adb exec-out screencap -p` | ✅ verified |
| UI tree | `uiautomator dump` | ✅ verified |
| Recording | `adb shell screenrecord` (device encoder) | ✅ verified |
| APK build | aapt2 + javac(1.8) + d8 + apksigner, no Gradle | ✅ verified in CI |

## Client side

| Requirement | Notes |
| --- | --- |
| Python ≥ 3.8, stdlib only | the CLI, MCP server and E2E client have no dependencies |
| Any OS | developed and exercised from Arch Linux against runners |
| Network | outbound HTTPS; a quick tunnel is a plain TLS endpoint |
| Node ≥ 20, macOS arm64 | only needed **on the runner** for serve-sim (not on the client) |

## Deliberately not supported

| Case | Why |
| --- | --- |
| Physical iOS devices | Different stack (usbmuxd/devicectl, signing, trust); a CI runner cannot pair one. |
| Device `.ipa` installs | `simctl` installs simulator bundles only; the backend refuses `.ipa` with a clear message instead of failing mysteriously. |
| iOS H.264 in the browser path | The relay uses serve-sim's MJPEG output so one widget serves both platforms; H.264 remains available by opening serve-sim's own viewer. On VMs without hardware H.264 encode, `--codec mjpeg` is the reliable choice anyway. |
| Non-ASCII typing on Android | `input text` is ASCII-only; a guest IME (ADBKeyboard) would be a separate, unverified dependency. |
| Two Android sessions per runner | The emulator binds `emulator-5554`; a second session would collide with the first. One session per job is enforced in practice by the port. |

## serve-sim 0.1.50-beta.189 crashes on this Intel image (observed)

On `macos-15-intel` with the `iPhone 17 Pro` / iOS 26.1 runtime, the helper died
about nine seconds after `/health` answered, with:

```
[capture] Framebuffer: 1206x2622 (direct IOSurface, zero-copy)
[capture] Frame callbacks registered (event-driven) + 5fps idle floor
SimNative/FrameCapture.swift:264: Fatal error: Incorrect actor executor assumption;
Expected same executor as SimNative.FrameCapture.
```

`SIGILL` is Swift's `fatalError`, i.e. a race inside the helper, not a crash of
ours. Sessions with `iPhone 17` / iOS 26.2 on the same runner image have streamed
for 20+ minutes without it, so it looks runtime/device-dependent rather than
universal. Not worked around yet; recorded here so it is not mistaken for a bug in the relay.

Update after seven further probes: it reproduces with `--codec h264`, with
Simulator.app running, with a different device/runtime, after `simctl erase`, and
through `IOSBackend.prepare()` itself — while the same image streamed normally at
23:5x the previous evening. `0.1.50-beta.189` is the newest published beta. Treat
iOS sessions on `macos-15-intel` as broken until the image or serve-sim changes, and
prefer `macos-26`.
