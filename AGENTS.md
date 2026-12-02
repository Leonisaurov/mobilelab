# AGENTS.md — working on MobileLab

This file is for an AI agent (or a human) who has to change, debug or extend this
repository. It records the things that cost time to discover. Read it before
touching the backends.

## What this repository is

MobileLab turns a GitHub Actions runner into a remotely controllable iOS
simulator / Android emulator, and gives humans, CLIs and agents one API to drive
it. Three processes matter:

1. **daemon** (`mobilelab.cli daemon`) — the only internet-facing surface,
   bearer-authenticated, port 8787.
2. **serve-sim** (iOS) or **emulator + adb** (Android) — the device layer on
   loopback. Never exposed.
3. **client** — `mobilelab` CLI, `mobilelab.e2e`, the MCP server, or the web UI.

## Ground rules

- **Verify, don't assume.** Every external fact in `docs/COMPATIBILITY.md` was
  checked against a live run; several README claims turned out to be wrong for
  the released version (see below). If you add a dependency, pin it, run it in
  CI, and record what you observed.
- **No fake success.** If a platform cannot do something, remove it from the
  backend's `SUPPORTED` map. The daemon turns that into HTTP 501 with a reason.
  Do not return an empty list or `{"ok": true}` to make a test pass.
- **Attack the smallest surface.** New device functionality goes on loopback.
  Nothing new becomes public without going through the daemon's auth gate.
- **Evidence over assertions.** A change to a backend is not done until a
  workflow run produced a screenshot / MP4 / e2e-report you can point at.

## The traps

| Trap | What actually happens |
| --- | --- |
| serve-sim route drift | `0.1.49` (npm "latest") has **no** `/ax/snapshot`, `/ax/act`, `/ax/settle`, `/pasteboard`, `/openurl`, `/screenshot`, `/buffer`. Those exist only in `0.1.50-beta.*`. The backend probes at boot (`IOSBackend._probe_routes`) and has fallbacks: simctl screenshots, `/ax` dump, `serve-sim type`. |
| Cloudflare quick tunnels are rate-limited | Creating several within a few minutes returns `429 [10000] Tunnelstore request failed`. The daemon retries once, then (in `ci` mode) continues on loopback and says so. For repeated runs use a named tunnel with `--public-origin`. |
| Long requests die behind a tunnel | Cloudflare cuts a request at ~100 s. `POST /v1/sessions` returns immediately and clients poll; `mobilelab start` polls. Do not reintroduce a blocking wait. |
| `simctl` is slow on a cold VM | The first `xcrun simctl list` takes 2–4 minutes (CoreSimulator start-up). Overlap it with other setup work; never call it repeatedly in a polling loop. |
| The Ubuntu image lacks emulator libs | `emulator` fails with `libpulse.so.0: cannot open shared object file`. Install `libpulse0 libnss3 libx11-6 libxcomposite1 libxcursor1 libxi6 libxtst6 libxrandr2 libgl1 libglu1-mesa libxdamage1 libgbm1`. |
| AX says "Accessibility unavailable" | The accessibility bridge needs the Simulator **GUI**: our backend runs `open -ga Simulator` after `bootstatus` (serve-sim's own CI does the same) and retries `/ax*` on 503. Frames and HID work without it; the tree does not. |
| `Unknown AVD name` / `emulator -list-avds` empty | `avdmanager` and `emulator` disagree about the AVD home. `AndroidBackend._tool_env()` gives both `ANDROID_AVD_HOME` + `ANDROID_USER_HOME`, and `_verify_avd_exists()` fails loudly instead of launching nothing. |
| `screenrecord` looks hung | It is a foreground process on-device for the whole take: start it with `Popen`, stop with `pkill -INT screenrecord`, then `adb pull`. |
| Quick-tunnel `429` is permanent for runner IPs | `tunnel=ssh`: reverse forward to a relay (`mlrelay@…`, restricted key) and let the relay's own `cloudflared` provide the URL. Random relay port per attempt; the remote cloudflared lives inside its SSH channel so nothing is orphaned. |
| `/dev/kvm` permissions | The device exists but is `root:kvm 660` and the runner user is not in `kvm`. Apply the udev rule (in `android-session.yml`) or the emulator silently degrades. |
| `javac` with `-bootclasspath` | Rejected for `-source 11+`. Use `-source 1.8 -target 1.8 -bootclasspath android.jar`; d8 desugars for API 24+. |
| Global CLI flags | `argparse` needs `--json/--token/--server` on both sides of the subcommand (agents write `mobilelab tap 10 20 --json`). The subparsers use `parents=[common]` with `default=SUPPRESS` so top-level values are not clobbered. |
| MCP screenshots | Return them as `{"type": "image", "data": <base64>, "mimeType": "image/png"}` content, not a file path — models cannot open paths on the runner. |
| Streaming starves HID input | serve-sim serves the framebuffer and the HID channel from one loop. Pacing the stream reads (sleeping before pulling a frame) to save encode work blocks touch: a 240 ms swipe went 9.8 s → 18.2 s. Drain the upstream and drop frames instead. `/stream.avcc` (H.264) cuts bandwidth 2.8× but not the ~3.7 fps ceiling, which is the capture side. |
| One failed status poll ended a session | The interactive hold loop treated a single `mobilelab status` hiccup as a dead device and ran cleanup, deleting the session. It needs three consecutive misses, and `run-session.sh` now polls for `ready` itself (900 s) instead of trusting `start --wait`, which declared failure at 420 s while a device was still installing. |
| A cancelled run keeps the relay port | `gh run cancel` can kill the runner before the SSH reverse forward is cleaned up, so `127.0.0.1:18080` stays bound and the next run publishes to a port nginx is not pointing at. Kill the stale `sshd` on the relay and `ss` the port before relaunching. |
| macOS runs cancelled before starting | It is arm64 capacity, not quota (public repos spend no minutes; billing shows net $0). The job annotation says "not acquired by Runner of type hosted". `-f runner=macos-15-intel` works — serve-sim's binaries are universal — with iOS 26.2 present and a slower boot (~237 s). |
| `INSTALL_FAILED_UPDATE_INCOMPATIBLE` | The AVD is cached between runs, so it keeps apps from yesterday while the demo keystore is regenerated: same package, different signature. `install_app` uninstalls the stale copy and retries; the keystore is cached too. |
| Restarting Hermes does not refresh the MCP server | The `mobilelab` MCP server is a child of the **gateway** process (`hermes gateway run`), which survives CLI restarts. After changing `mcp.py`, the old child keeps serving the old tools and `tool_describe` still lists the old schema. Kill the child (`pgrep -af 'mobilelab.mcp'`) and it respawns from disk with the current code; the *advertised schema* only refreshes when the gateway restarts (`hermes gateway restart --yes`), which interrupts live sessions. Arguments not in the cached schema still reach the handler. |
| Model picked by name sort | `sorted(..., key=name)[-1]` chose "iPhone Xʀ" over "iPhone 17" and `simctl create` answered "403 Incompatible device". Rank by model number, respect the runtime's `supportedDeviceTypes`, and remember simctl emits those as objects, not strings. |

## How to run things

Local (no devices): `python3 -m unittest discover -s tests/unit` and
`./bin/mobilelab --help`.

Real iOS session:

```bash
gh workflow run ios-session.yml -f mode=ci -f e2e=true -f tunnel=false
gh run watch  # artifacts: runs/ (screenshots, MP4, e2e-report.json, logs)
```

Real Android session:

```bash
gh workflow run android-session.yml -f mode=ci -f e2e=true
```

Remote proof (two runners):

```bash
gh workflow run e2e-remote.yml -f platform=ios
```

Interactive session you can drive from your own machine:

```bash
gh workflow run ios-session.yml -f mode=interactive -f ttl=20m -f tunnel=true
# then, from the run's artifact "ios-session-*" → runs/client.json:
export MOBILELAB_URL=... MOBILELAB_TOKEN=...
./bin/mobilelab status
```

## Extending a backend

1. Add the op name to `base.ALL_OPS` if it is new vocabulary.
2. Implement it in the backend and add it to that backend's `SUPPORTED` map with
   a `note` if its behaviour differs from the general contract.
3. Add the required parameters to `daemon.OPS_REQUIREMENTS`.
4. Add a check to `mobilelab/e2e.py` if the op is part of the verified surface.
5. Run the session workflow; paste the artifact name and run URL into
   `docs/EVIDENCE.md`.

Coordinates are **device pixels** for public ops. Convert inside the backend
(iOS divides by the framebuffer size from `/helper/<udid>/config`).

## What not to do

- Do not add a Python dependency. The client must run anywhere with a stock
  interpreter; the daemon runs on the runner exactly as checked out.
- Do not add `--allow-exec` to serve-sim. It enables a host shell behind the
  preview page.
- Do not forward ADB ports or expose the emulator console.
- Do not start a second Android emulator in the same job (the port is fixed).
- Do not trust `job.conclusion == success`: the e2e report and the artifacts are
  the evidence.

## Where the truth lives

- `docs/EVIDENCE.md` — what was actually observed, with run URLs and artifact names.
- `docs/COMPATIBILITY.md` — version matrix and the serve-sim route table.
- `docs/LIMITATIONS.md` — what does not work and why.
- `docs/PERFORMANCE.md` — measured timings and what changed them.
- `docs/RESOURCES.md` — what was adopted/rejected from the ecosystem, and why.
