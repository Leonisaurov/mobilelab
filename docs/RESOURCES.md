# Technical research and resource decisions

Everything below was checked against the live repositories/runners during
development (December 2026). "Verified" means observed in a real GitHub Actions
run or against the published package, not read from a README.

## Adopted

### serve-sim (Evan Bacon) — iOS streaming, HID input, accessibility

| Fact | Value | How verified |
| --- | --- | --- |
| License | Apache-2.0 | GitHub API |
| Latest stable on npm | `0.1.49` | `npm view serve-sim dist-tags` |
| Latest beta | `0.1.50-beta.189` | same |
| Runtime requirement | Node ≥ 20, arm64 macOS only | README + package.json `engines` |
| Upstream CI target | `macos-26` | `.github/workflows/sim-test.yml` |
| Capture on a hosted runner | works: `[capture] Framebuffer: 1206x2622 (direct IOSurface, zero-copy)` | probe run artifact `serve-sim.log` |
| MJPEG stream | real frames (7.1 MB / 6 s) | probe artifact `stream.mjpeg.bin` |
| Native recording | valid MP4, 60 fps, ~37.9 Mbps | probe artifact `rec.mp4` |

**Route compatibility finding (the important one).** `0.1.49` exposes
`/helper/<udid>/{health,config,stream.mjpeg,stream.avcc,ax,foreground,ws,recording/*}`.
The agent-facing routes documented in `main`
(`/ax/snapshot`, `/ax/act`, `/ax/settle`, `/pasteboard`, `/openurl`,
`/screenshot`, `/buffer`) are **only in the 0.1.50 betas** — a first probe on
`0.1.49` returned `404 No serve-sim device` for `/screenshot` and
`error: unknown option '--refs'` for `serve-sim ax --refs`.

Consequences, implemented in `packages/mobilelab/mobilelab/ios.py`:

* the daemon probes the optional routes once at boot (`_probe_routes`) and
  records them in `session.info.serve_sim_routes`;
* screenshots fall back to `xcrun simctl io <udid> screenshot`;
* accessibility falls back to `/ax` (raw dump) instead of `/ax/snapshot`;
* `type_text` falls back to `serve-sim type` (US keyboard) and refuses
  non-ASCII rather than silently dropping characters;
* element-ref taps require `/ax/act` and are reported as unsupported otherwise.

Pinned default: `0.1.50-beta.189` (all routes present, published, and the
version upstream's own e2e suite exercises). `SERVE_SIM_VERSION`/`MOBILELAB_SERVE_SIM`
override it.

### CoreSimulator + `xcrun simctl` — iOS lifecycle and app management

Used for device enumeration, creation, boot, shutdown, erase, app install /
launch / terminate / list, `openurl`, screenshots and unified-log reads. No
`boot-simctl` or `idb` was introduced: simctl covers the lifecycle needs, and
`boot-simctl` would add a dependency for "pick a booted device", which is ~30
lines of JSON filtering here.

Measured on `macos-26` (2026-12-02): first `simctl list` on a cold VM takes
2–4 minutes (CoreSimulator daemon start-up); subsequent calls are fast. Boot to
`screenshot` was ~3–4 minutes total. This dominates session start-up and is why
the workflows overlap serve-sim install with the first `simctl` call.

### Android SDK + Android Emulator + ADB — Android lifecycle

`system-images;android-35;google_apis;x86_64` with KVM on `ubuntu-24.04`.
AVD creation via `avdmanager`, launch via `emulator` with
`-gpu swiftshader_indirect -no-window -no-snapshot-save`.

Adopted from ReactiveCircus/android-emulator-runner: the udev rule that makes
`/dev/kvm` usable by the runner user (`KERNEL=="kvm", GROUP="kvm", MODE="0666"`)
and the KVM-required constraint.

**Not adopted:** the action itself. MobileLab owns the emulator lifecycle
because sessions need `restart`, `reset` (`-wipe-data`) and TTL teardown, and
because the action kills the emulator when its `script` returns — which is
exactly the wrong shape for an interactive session. The action remains a good
choice for plain instrumented-test CI; see `docs/COMPATIBILITY.md`.

**Environment gap found:** hosted Ubuntu images lack `libpulse0`; the emulator
binary fails with `libpulse.so.0: cannot open shared object file` (exit 127).
The workflow installs the emulator's runtime libraries explicitly.

### cloudflared quick tunnels — public connectivity

Chosen over the alternatives because it needs no account, no domain and no
secret, and it is the same mechanism serve-sim documents for remote iOS work.
Asset naming differs per OS (`cloudflared-linux-amd64` is a bare binary,
`cloudflared-darwin-arm64.tgz` is a tarball) — verified against the release API
and fixed in `tunnel.py` after a real 404 on macOS.

### SSH relay + cloudflared on the relay — chosen for repeat runs

Cloudflare rate-limits quick-tunnel provisioning per IP (`429 [10000]
Tunnelstore request failed`), and GitHub-hosted runners exhaust it after a handful
of sessions. `tunnel=ssh` therefore does:

    runner 127.0.0.1:8787 --ssh -R--> relay 127.0.0.1:<random> --cloudflared--> https://<name>.trycloudflare.com

Why this shape and not the alternatives:

* **No inbound ports**: the runner dials out; nothing is opened on the relay.
  (On the Oracle box we used, only 22/80/1023/443 are reachable anyway — 8443 is
  blocked by the cloud firewall, and 443 is taken by an existing service.)
* **No DNS change**: it works with a hostname Cloudflare hands out.
* **Least privilege**: a dedicated `mlrelay` user whose `authorized_keys` entry is
  `restrict,port-forwarding,permitlisten="127.0.0.1:*"` — it can open loopback
  forwards and nothing else is implied by policy.
* **No orphans**: the remote `cloudflared` runs in the foreground of its SSH
  channel, so closing the channel stops the tunnel; the runner never needs sudo
  on the relay.
* **No port collisions**: a random loopback port per attempt (a stale forward
  from a killed run holds its port and would otherwise look like a bind failure).

To get a *fixed* name (e.g. `mobilelab.your.domain`), point the relay's own
reverse proxy or named tunnel at that loopback port and pass
`--relay-public-origin https://mobilelab.your.domain`; the daemon then skips the
remote cloudflared entirely.

### MCP — official SDK behaviour, hand-rolled server

The spec's stdio transport (newline-delimited JSON-RPC 2.0) is implemented
directly, because the interesting problem is not the framing: it is that MCP
servers usually drive a *local* device. MobileLab's MCP server is a thin client
of the remote HTTP API, so it runs on the agent's machine and the devices stay on
the runner. `initialize`, `tools/list`, `tools/call`, `ping` are implemented;
screenshots are returned as MCP image content blocks.

## Evaluated and rejected

| Project | Why not used |
| --- | --- |
| `koji-1009/boot-simctl` | simctl JSON selection is a dozen lines; one less dependency. |
| `facebook/idb` | Not needed: serve-sim's HID + accessibility routes cover input, observation and recording without a companion daemon and a Python client stack. |
| `joshdholtz/simmer` | Small wrapper over simctl/ADB that does not add streaming or remote access; the abstraction is ours either way. |
| `joshuayoes/ios-simulator-mcp` | Stdio-only, local-machine design; useful ideas for tool shapes, but cannot reach a runner without the exact remote transport we built anyway. |
| `observer-spec/MobileDevice` | No maintained release matched our needs; simctl covers it. |
| `giolaq/porthole`, `jiunshinn/serve-emu`, `cirkasssian/Droid-Lab-MCP`, `MetaMask/device-mcp` | Alternative wrappers over the same primitives; adopting one would add an abstraction layer without adding capability. |
| `Genymobile/scrcpy` (as the Android stream) | scrcpy v3 needs a display or a V4L2 sink and pushes a server jar; screencap-over-ADB at a low frame cap plus on-device `screenrecord` gives real pixels and real 30–60 fps MP4 with zero extra moving parts. Documented as the main Android streaming limitation (`docs/LIMITATIONS.md`). |
| `NetrisTV/ws-scrcpy` | Would add a second unauthenticated web surface and a JS decoder stack to a public tunnel; not worth it for verification-grade streaming. |
| Tailscale (`tailscale/github-action`) | Requires an account + auth key + an agent on the client; a quick tunnel needs nothing. |
| Maestro / Appium | Both are good at what they do, but each brings a large runtime and its own device layer. MobileLab's assertions are driven through the API (`e2e.py`), which is what agents use too. Left as an integration example. |

## Reference documentation used

- GitHub-hosted runners, macOS image contents (Xcode versions, simulator runtimes):
  `actions/runner-images` `images/macos/macos-26-arm64-Readme.md`.
- Android Emulator acceleration and `-gpu` modes: `developer.android.com/studio/run/emulator-acceleration`.
- ADB: `developer.android.com/tools/adb`.
- MCP specification (transports, JSON-RPC lifecycle).
- serve-sim `README.md`, `docs/remote.md`, `src/device-session.ts`,
  `src/middleware.ts`, `src/ax-agent-http.ts` — the route table and HID tag
  values in this repository were read from that source, not guessed.
