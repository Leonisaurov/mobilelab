# Architecture

```
        your machine (Linux / macOS / Windows)          GitHub Actions runner
  ┌────────────────────────────────────────┐      ┌─────────────────────────────────────┐
  │ mobilelab CLI        mobilelab-mcp      │      │  mobilelab daemon  (stdlib Python)  │
  │      │                    │             │      │   ├─ auth (bearer / cookie)         │
  │      └────────┬───────────┘             │      │   ├─ session manager + reaper       │
  │               │ HTTPS + bearer token    │      │   ├─ op dispatcher                  │
  │               ▼                         │      │   └─ artifact store                 │
  │        web UI (same origin)             │      │        │                            │
  └───────────────┬─────────────────────────┘      │        ├── iOS backend ─────────────┤
                  │                                │        │     simctl + serve-sim      │
        cloudflared quick tunnel ─────────────────┼────────┘     (loopback HTTP + WS)      │
        (no account, per-run hostname)            │              │                          │
                                                  │        └── Android backend ──────────┤
                                                  │              emulator + adb (loopback)│
                                                  └─────────────────────────────────────┘
```

## Why this shape

The device has to run on the runner; the client must not. So the only thing that
crosses the network is **one authenticated HTTP API**. Everything else —
serve-sim's preview, ADB, the emulator console — stays on loopback, which
removes an entire class of exposure (an ADB port or a preview server with no
auth is a root shell on the runner).

The control plane is plain Python 3 with no third-party packages, because it
must run on a stock macOS runner image and be installable on any Linux client
with zero setup.

## Components

| Path | Role |
| --- | --- |
| `packages/mobilelab/mobilelab/daemon.py` | HTTP control plane: routing, auth, sessions, streaming relay, artifacts |
| `packages/mobilelab/mobilelab/ios.py` | iOS backend: simctl lifecycle + serve-sim HTTP/WS |
| `packages/mobilelab/mobilelab/android.py` | Android backend: AVD lifecycle + emulator + adb |
| `packages/mobilelab/mobilelab/base.py` | `Backend` interface, `SessionConfig`, `Frame`, MJPEG parser |
| `packages/mobilelab/mobilelab/wsclient.py` | minimal RFC 6455 client for serve-sim's HID channel |
| `packages/mobilelab/mobilelab/tunnel.py` | cloudflared quick-tunnel lifecycle and asset resolution |
| `packages/mobilelab/mobilelab/cli.py` | `mobilelab` client (human + `--json`) |
| `packages/mobilelab/mobilelab/mcp.py` | MCP server (stdio) bridging to the HTTP API |
| `packages/mobilelab/mobilelab/e2e.py` | independent end-to-end verification client |
| `packages/mobilelab/mobilelab/web/` | unified web UI (vanilla JS, no build) |
| `scripts/run-session.sh` | runner-side orchestrator used by every workflow |
| `scripts/build-ios-app.sh`, `scripts/build-android-apk.sh` | demo apps built with the platform toolchain only |

## Operation model

`base.ALL_OPS` is the vocabulary. Each backend declares `SUPPORTED` — the subset
it can really do, with a note for the ones that behave differently. The daemon
refuses any operation outside that set with HTTP 501 `unsupported_operation`
before touching the device, so a client never gets a fake success. Runtime
discovery goes one step further: the iOS backend probes which optional serve-sim
routes exist (`/ax/snapshot`, `/ax/act`, `/pasteboard`, `/screenshot`) and
downgrades its own capabilities accordingly — see `docs/COMPATIBILITY.md`.

Sessions are the unit of isolation:

```
POST /v1/sessions        → 202 {session: {id, status: "creating"}}
GET  /v1/sessions/{id}   → status: creating | booting | ready | failed | stopping | stopped
POST /v1/sessions/{id}/ops  {"op": "tap", "args": {"x": 120, "y": 340}}
GET  /v1/sessions/{id}/stream.mjpeg?fps=8
GET  /v1/sessions/{id}/artifacts/{name}
DELETE /v1/sessions/{id}
```

`POST /v1/sessions` returns immediately; `prepare()` runs on its own thread.
That is deliberate: a cold iOS simulator takes minutes, and any proxy in front
of the API will cut a request that blocks that long (Cloudflare's limit is 100 s;
one early design held the request open and produced a real `524`). Clients poll.

Every session serialises its own operations behind a lock — ADB and HID are
order-sensitive — and records per-op timing in `session.metrics.op_seconds`,
which is where the performance numbers in `docs/PERFORMANCE.md` come from.

## iOS backend

```
prepare():
  runtime  = simctl list -j runtimes        (newest available, or --runtime)
  devtype  = simctl list -j devicetypes     (exact name, or family prefix)
  udid     = existing matching device, else simctl create
  simctl boot + bootstatus -b
  serve-sim -p <port> --codec mjpeg <udid>   (loopback, no auth token needed)
  probe optional routes → capabilities
  install / launch app if requested
```

Input constants come from serve-sim's own protocol (`src/device-session.ts`):
binary frames `[tag][JSON]` over `/helper/<udid>/ws`, with `0x03` touch
(`{type: begin|move|end, x, y}` normalised 0–1), `0x04` button, `0x06` key
(`{type, usage}` — used for Cmd+V), `0x07` orientation, `0x0b` scroll.
Public coordinates are **device pixels** (what a screenshot shows); the backend
divides by the framebuffer size from `/helper/<udid>/config`.

## Android backend

```
prepare():
  check /dev/kvm present and writable         (else EnvironmentBlocked with the fix)
  sdkmanager --install <system image>
  avdmanager create avd (once per API/profile)
  emulator -avd ... -no-window -gpu swiftshader_indirect -no-snapshot-save
  wait sys.boot_completed=1 and `wm size` answering
  disable animations, install / launch app if requested
```

ADB is invoked directly (`adb -s emulator-5554 ...`): tap/swipe/type/keyevent,
`uiautomator dump` for the tree, `screencap -p` for frames, `logcat -d` for logs
(with FATAL EXCEPTION / ANR extraction), `screenrecord` for video.

Streaming is a screencap loop capped by `--fps`; that is the honest trade-off of
staying dependency-free. Recording uses the device's own H.264 encoder, so the
MP4 is 30–60 fps regardless of the live relay. See `docs/LIMITATIONS.md`.

## Streaming relay

`GET /v1/sessions/{id}/stream.mjpeg` writes `multipart/x-mixed-replace` frames
with a per-frame `Content-Type`, because iOS yields JPEG and Android yields PNG.
The relay drops frames to honour `fps`, which is what makes the same widget work
over a tunnel for both platforms: ~8 fps of JPEG from a 1206×2622 iPhone is a few
Mbps, while 60 fps would not survive a quick tunnel.

## Auth

One bearer token per daemon process. Accepted as `Authorization: Bearer …` or as
an `HttpOnly`, `SameSite=Strict` cookie. The web UI receives the token in the URL
**fragment**, POSTs it to `/v1/auth`, and the fragment is stripped from the
address bar — the same pattern serve-sim uses, and for the same reason: fragments
never reach server logs. `/v1/health` is the only unauthenticated route.

## Evidence

Every run writes, under `runs/`:

- `<platform>-<session>/session.json` — final session state, metrics, artifact list
- `<platform>-<session>/session.log` — lifecycle decisions with timestamps
- `serve-sim.log` / `emulator.log` — the device layer's own logs
- `screenshot-*.png`, `recording-*.mp4`, `crash-*.txt`
- `e2e-report.json` — per-check pass/fail with the data that justified it
- `daemon.log`, `start.json`, `stop.json`, `sessions-final.json`

The workflows upload `runs/` as artifacts and write a table into the job summary.

## Failure semantics

| Situation | Behaviour |
| --- | --- |
| op not supported by platform | `501 unsupported_operation` naming the op and reason |
| required parameter missing | `400 bad_request` before any device call |
| device died mid-op | `502 device_error` with stderr/exit code |
| no KVM / no runtime | `503 environment_blocked` with the exact remedy |
| session not ready | `409 conflict` including current status |
| wrong token | `401 unauthorized`, counted, logged once the rate looks abusive |
