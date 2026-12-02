# Evidence

What was actually observed, on which run, with the numbers that came out. If
something here is a claim without a run or a measurement, it does not belong in
this file.

Repository: <https://github.com/Leonisaurov/mobilelab>

### iOS — full cycle on an Intel runner (no fork, x86_64)

Run [`46974556798`](https://github.com/Leonisaurov/mobilelab/actions/runs/46974556798)
(`ios-session.yml`, `mode=interactive`, `runner=macos-15-intel`, `demo_app=true`,
`device=iPhone`) finished **success**:

```
session_id=e2a932d97fab
  device: booting (1s) … device: ready (463s)      # boot 237.03 s, then install + launch
== holding session for up to 1155s (mode=interactive) ==
app_launch: {"launched": "com.mobilelab.demo", "pid": 10977, "output": "com.mobilelab.demo: 10977"}
serve_sim_routes: avcc, ax_act, ax_snapshot, buffer, screenshot
```

This proves four things at once: serve-sim's published binaries run on x86_64
without recompiling (no fork needed), the demo app builds with `swiftc` on that
image, `install_app` works there, and `launch_app` returns a real pid — so the iOS
install/launch path is verified on both architectures. It also exercises the
device-ready polling: the old `start --wait 420` would have declared failure at
420 s while the device was still installing.

Not exercised by this run: the model fallback (Intel has iPhone 17 too, so the
exact model was found) and the `launchctl` retry (simctl returned normally). Both
are covered by unit tests.

## Verified end to end

### iOS — device, screen, tree, input, recording, auth

Run [`46819034662`](https://github.com/Leonisaurov/mobilelab/actions/runs/46819034662)
(`ios-session.yml`, `mode=ci`, `e2e=true`), `macos-26`, iPhone 17, iOS 26.5:

* simulator booted (`booted … in 113.54s`), serve-sim attached to the framebuffer
  (`1206x2622, direct IOSurface`);
* screenshot is a real PNG of the device (1206×2622, 2.87 MB);
* accessibility tree returned 24 real texts from the springboard;
* a tap was verified by comparing pixels before/after, not by the command's exit
  code;
* MP4 recording produced by the device's own encoder;
* a request with a wrong token returned `401 {"error":"unauthorized"}`.

### Android — emulator, APK, launch, tree, navigation

Run [`46819705136`](https://github.com/Leonisaurov/mobilelab/actions/runs/46819705136)
(`android-session.yml`, `ubuntu-24.04`, KVM):

* emulator booted, `adb` saw the device;
* the demo APK was installed (`adb install -r -t`) and launched;
* its text appeared in the UI tree and the app navigated to a second screen;
* no crashes in logcat;
* 10 of 12 checks passed — the two failures were `screenrecord`, which was fixed
  afterwards (`Popen` + `pkill -INT screenrecord` + `adb pull`) and **has not been
  re-run since**.

### iOS — app install

Run [`46959969501`](https://github.com/Leonisaurov/mobilelab/actions/runs/46959969501)
built the bundled demo with `swiftc` on the runner and installed it:

```
[20:17:48] installed /Users/runner/.../build/ios/MobileLabDemo.app (com.mobilelab.demo) in 62.6s
```

The same run then failed at `xcrun simctl launch … com.mobilelab.demo`, which did
not return within 120 s and (at the time) took the session down with it. Two
changes followed and are **not yet verified on a runner**: a retry with a longer
budget plus a `launchctl` check, and recording a launch failure in
`session.info.app_launch` instead of failing an otherwise usable session.

### Streaming

Measured on live sessions; method and the failed experiment are in
[`PERFORMANCE.md`](PERFORMANCE.md).

| | H.264 (`/stream.avcc`) | MJPEG |
| --- | --- | --- |
| Screen in motion | 222 KB/s | 615 KB/s |
| Frames | 3.7 fps | ~3.7 fps |
| First byte | 0.6 s | ~0.5 s |
| Idle screen | ~39 KB/s | ~45 KB/s |

The browser decoded H.264 onto a canvas (`avc1.640033`, 1206×2622, real pixels,
no artefacts) with MJPEG as the automatic fallback.

### Control plane

* 19 unit tests (`python3 -m unittest discover -s tests/unit`) cover auth, routing,
  session lifecycle, TTL/idle reaping, per-session token scoping and the explicit
  `501` for an unsupported stream.
* [`ci` run 46962420371](https://github.com/Leonisaurov/mobilelab/actions/runs/46962420371)
  green (lint + unit tests + CLI smoke on Ubuntu).
* The CLI was used against live sessions for `connect`, `start`, `sessions`,
  `status`, `screenshot`, `tap`, `swipe`, `type`, `inspect`, `logs`, `stop`.
* `mobilelab up` / `down` were verified with `--dry-run` (they print the exact
  `gh workflow run` command); a full `up` cycle **has not been observed yet**.

## Not verified

| Claim | Why not |
| --- | --- |
| `mobilelab up` from queue to ready device | never observed end to end (steps verified individually) |
| Android `screenrecord` after the `Popen` fix | no Android run since |
| MCP server driven by a real agent | the server starts and speaks the protocol; no end-to-end agent run is recorded |
| iOS typing of non-ASCII | pinned beta supports it via pasteboard; only ASCII was exercised |
| `launchctl` fallback inside `launch_app` | the Intel run's launch returned normally, so the retry path did not fire |

## Infrastructure observations worth keeping

* **macOS jobs cancelled while queued — capacity, not quota.** Four runs on
  2026-12-02 ended as `cancelled` with zero steps executed after ~15 minutes in
  the queue, while a Linux job launched in the same minute succeeded. GitHub's own
  job annotation names the cause: *"The job was not acquired by Runner of type
  hosted even after multiple attempts … macOS arm64 runners may experience longer
  queue times."* The billing API rules out a quota explanation: 187 macOS minutes
  in this repository, gross $11.59, **net $0.00** (public repositories do not spend
  minutes). Retry later; nothing in the workflow is wrong.
* **Cancelling a run leaves the relay port bound.** `gh run cancel` can kill the
  runner before the SSH reverse forward is cleaned up, so `127.0.0.1:18080` on the
  relay stays listening and the next run publishes to a port nginx is not
  pointing at. Kill the stale `sshd` on the relay before relaunching.
* **One failed status poll used to end a session.** The interactive hold loop
  treated a single hiccup as a dead device; it now needs three consecutive misses.
