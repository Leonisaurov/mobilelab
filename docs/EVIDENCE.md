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

### `mobilelab up` / `down` — the whole flow from a shell

Run [`46982558780`](https://github.com/Leonisaurov/mobilelab/actions/runs/46982558780),
dispatched by `mobilelab up android --ttl 10m --wait 900` from this Linux machine
with nothing running beforehand:

```
mobilelab connect https://mobilelab.dolci-vita.link --token ***
  saved … (profile: ~/.config/mobilelab/profile.json, 0600)
  note: … is not answering yet (502 Bad Gateway); `mobilelab up ios|android` starts one

mobilelab up android --ttl 10m --wait 900 --json        → rc=0
  session 6b0bdbd5316e · android · ready
  info: pixel_7, API 35, x86_64, avd mobilelab_35_pixel_7, boot 22.67 s
  kvm : {accessible: true, present: true, mode: "0o666"}
  screen 1080x2400 · system-images;android-35;google_apis;x86_64

mobilelab status            (no URL, no token, no session id)
  session 6b0bdbd5316e · android · ready · pixel_7 · remaining 552s

mobilelab down android --json
  {"cancelled_run": 46982558780, "stopped": ["6b0bdbd5316e"]}
  → health 502 afterwards, run marked cancelled
```

Two things that had to be fixed before this worked, both invisible in the manual
flow: `connect` refused to save anything unless a daemon was already answering
(but that is exactly when you need it configured), and `up` polled the session
list with a session-scoped token, which the daemon refuses for the list. Run
matching also compares `createdAt` with `calendar.timegm` — `time.mktime` applies
the local offset and made every run look hours old.

Only `up android` was exercised; `up ios` differs in the workflow name and in
needing the macOS pool.

### iOS — `up` blocks until the device is ready, then Unicode is refused honestly

Run [`46987183775`](https://github.com/Leonisaurov/mobilelab/actions/runs/46987183775),
`mobilelab up ios --ttl 20m --input runner=macos-15-intel --input demo_app=true`:

```
dispatched run 46987183775; waiting for the device
  be88ff99cea2: booting
  be88ff99cea2: ready            ← the command returned here, not at "booting"
session be88ff99cea2 · ios · ready · iPhone · iOS 26.2 · 558 s left
model iPhone 17 · boot 313.2 s · app_launch {"launched": "com.mobilelab.demo", "pid": 12286}
routes: avcc, ax_act, ax_snapshot, buffer, screenshot
```

Non-ASCII typing on that device:

```
POST type_text {"text": "ñandú 日本語"}
→ 501 unsupported_operation
  "this serve-sim build has no /pasteboard route, so it can only type through a
   US keyboard; non-ASCII text is refused rather than mangled"
```

That is the intended behaviour, verified against a live device rather than assumed:
the route list has no `pasteboard`, so Unicode cannot be typed, and the caller is
told why instead of getting a silent no-op. `mobilelab down ios` then stopped the
session (`health` 502 afterwards).

### MCP — an agent starts the runner, looks at the device, and stops it

A stdio client (initialize → tools/call …) against `mobilelab.mcp`, no human in
between. Session `a869994f3052`, Android 35 on the Ubuntu runner with KVM
(`/dev/kvm` present and accessible, boot 22.98 s, `emulator-5554`, 1080x2400):

| tool | seconds | what came back |
| --- | --- | --- |
| `mobilelab_start_session` (dispatch) | 136 s first time, 0.3 s attaching | the runner was queued, the device booted, and the tool returned it `ready` |
| `mobilelab_screenshot` | 1.1 s | 45,890-byte PNG as an MCP **image** content block (61,188 base64 chars, `iVBORw0KGgo`) |
| `mobilelab_ui_tree` | 2.4 s | real hierarchy: `com.mobilelab.demo`, `FrameLayout` 1080x2400 |
| `mobilelab_stop_session` | 2.0 s | `status: stopped` |

The first dispatch exposed a bug worth recording: `up --json` pretty-prints, and
a line-by-line parser took the bare `1001` inside `kvm.groups` as the payload
(`'int' object has no attribute 'get'`) while the device was actually fine. The
parser now reads the document; four tests pin the pretty-print case.

### Another repository drives a device — reusable workflow, cross-repo

Run [`47016497349`](https://github.com/Leonisaurov/mobilelab-reuse-test/actions/runs/47016497349)
in **`Leonisaurov/mobilelab-reuse-test`**, whose entire workflow is:

```yaml
jobs:
  session:
    uses: Leonisaurov/mobilelab/.github/workflows/ios-session.yml@main
    with: {mode: ci, e2e: true, demo_app: true, runner: macos-15-intel,
           source_repository: Leonisaurov/mobilelab, source_ref: main}
  verify:
    needs: session
    steps: [ assert needs.session.outputs.e2e_ok == "true" ]
```

```
session / session: success        verify: success
session_id=8c89b34c6539           e2e_ok=true
```

Nothing from MobileLab is vendored in that repository: the only reference is the
`uses:` line, and the outputs (`session_id`, `session_url`, `e2e_ok`) cross the
repository boundary. This is what caught `actions/checkout` cloning the *caller's*
repository inside a reusable workflow.

### Two runners: a client drives a device it does not own

Run [`47016491616`](https://github.com/Leonisaurov/mobilelab/actions/runs/47016491616),
`e2e-remote.yml`, session job on `macos-15-intel`, client job on `ubuntu-24.04`
(no Xcode, no simulator, nothing installed but python and curl):

```
client: success   session: success
remote API: https://mobilelab.dolci-vita.link
unauthenticated status: 401      wrong-token status: 401
{"ok": true, "checks": 14, "duration_seconds": 235.58}
```

The client booted drives nothing locally: it created the session, waited for
readiness, captured a screenshot (3.1 s), walked the accessibility tree, tapped by
pixel and by ref, typed, recorded, and stopped the session — all through the
authenticated public surface, from a machine that has no Apple tooling.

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

### Android — emulator, APK, launch, tree, navigation, recording

Run [`46980962044`](https://github.com/Leonisaurov/mobilelab/actions/runs/46980962044)
(`android-session.yml`, `mode=ci`, `e2e=true`, `ubuntu-24.04`, KVM) finished
**success with 14 of 14 checks**:

```
device pixel_7 | API 35 | arch x86_64 | avd mobilelab_35_pixel_7
screen 1080x2400 | APK installed and launched (com.mobilelab.demo, 12 texts in the tree)
tap changed pixels | typed "mobilelab e2e" visible in the tree | navigated to "Second screen"
logcat: 160 lines, no crash | wrong token rejected with 401
recording: e2e.mp4, 123,697 bytes
```

The MP4 is a real, finalised file, not a truncated one — `ftyp mp42`, ISO Media
MP4 v2, `mvhd` present at byte 36 (the atom only exists once the recorder has
closed the file, which is what `pkill -INT` is for), and `screenrecord.log` is
empty because the device had nothing to complain about.

The earlier run [`46819705136`](https://github.com/Leonisaurov/mobilelab/actions/runs/46819705136)
is where KVM was first confirmed (`/dev/kvm` `crw-rw-rw-` after the udev rule,
emulator booted, APK installed, tree and navigation verified) and where recording
failed with `command timed out after 15s: adb shell screenrecord …` — the old
implementation waited on a foreground command that runs for the whole take.

One trap worth remembering: the AVD is cached across runs, so it still held the
previous build of the demo app, while the demo keystore was regenerated each run.
`adb install -r` refused with `INSTALL_FAILED_UPDATE_INCOMPATIBLE`. `install_app`
now replaces the stale package and retries, and the keystore is cached too so the
signature stays stable.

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
