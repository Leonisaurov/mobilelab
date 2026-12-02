# MobileLab

Remote iOS Simulator and Android Emulator on GitHub-hosted runners, driven by a
CLI, an HTTP API, a browser panel or an MCP server — enough to build, inspect and
*interact with* a real device from a Linux laptop or an agent, without owning a
Mac.

The device is real: `xcrun simctl` boots an iPhone simulator on macOS, the Android
emulator boots on Ubuntu with KVM, and what you see in the browser is the device's
own framebuffer, not a mock.

```
your machine ──HTTPS+tokens──► relay (nginx + TLS) ──ssh reverse──► runner: daemon ──loopback──► device
```

## What works, and how we know

Every claim below has a run, an artifact or a measurement behind it; see
[`docs/EVIDENCE.md`](docs/EVIDENCE.md) and [`docs/PERFORMANCE.md`](docs/PERFORMANCE.md).

| Area | State |
| --- | --- |
| iOS simulator lifecycle (create, boot, restart, erase, stop) | verified on `macos-26`, iPhone 17, iOS 26.5 |
| iOS screenshots, accessibility tree, tap/swipe/type/keys, recording | verified end to end |
| iOS app install | verified: simulator `.app` installed in 62.6 s on a cold runner |
| iOS app launch | `simctl launch` can block on a cold simulator; retry + `launchctl` check added, **not yet re-verified** |
| iOS streaming | MJPEG and H.264 (`/stream.avcc`, WebCodecs canvas) both verified; ~3.7 fps either way |
| Android emulator lifecycle, APK install, launch, UI tree, logs | verified on `ubuntu-24.04` with KVM |
| Android streaming | `screencap` at 1–4 fps; `screenrecord` for video |
| Auth, per-session tokens, TTL/idle reaping, capability map | unit-tested (19 tests) and used by every run |
| Web panel | verified against a live device in a real browser (fit/zoom/tap/keyboard) |
| CLI, MCP server | CLI exercised against live sessions; MCP not yet driven end to end |

## Quick start

Prerequisites: `gh` authenticated, `python3` (stdlib only), and a MobileLab daemon
reachable over HTTPS.

```bash
git clone https://github.com/Leonisaurov/mobilelab && cd mobilelab
export PATH="$PWD/bin:$PATH"

# 1. Point the CLI at the daemon and keep its token (0600 profile)
mobilelab connect https://mobilelab.dolci-vita.link --token *** 

# 2. Start the runner job (queues the workflow and waits for the device)
mobilelab up ios --ttl 25m
mobilelab up android --ttl 25m          # Linux runner, cheaper minutes

# 3. Drive it
mobilelab sessions
mobilelab screenshot -o home.png
mobilelab inspect --json | head -40      # accessibility tree, @eN refs
mobilelab tap 200 400
mobilelab type "hello"
mobilelab launch com.mobilelab.demo
mobilelab record --seconds 10 -o clip.mp4
mobilelab stop
mobilelab down                           # also cancels the job
```

Every command takes `--json` (stable shape, for agents) and returns meaningful
exit codes: `3` auth, `4` not found, `5` unsupported on this platform, `6` bad
state, `7` timeout, `8` device error.

If you would rather drive it from a browser, open the URL handed to you by the
run and paste the token: the panel shows the live device, forwards clicks as taps,
drags as swipes, keystrokes as typing, and has screenshot/record/logs/UI-tree
tabs plus a capability list for the current session.

## Using it from an agent

Three entry points, pick the one the agent already speaks:

**CLI** — anything with a shell. `mobilelab` returns JSON with `--json` and stable
exit codes, so an agent can loop `inspect → tap → inspect` without parsing prose.
Install it once by symlinking the launcher (it follows the link back to the
checkout, so there is no virtualenv and nothing to keep in sync):

```bash
ln -s "$PWD/bin/mobilelab" ~/.local/bin/mobilelab
```

**MCP** — an agent host that speaks Model Context Protocol over stdio. The server
is a stateless bridge to the HTTP API, so it runs wherever the agent runs:

```yaml
mcp_servers:
  mobilelab:
    command: python3
    args: ["-m", "mobilelab.mcp"]
    env:
      PYTHONPATH: "/path/to/mobilelab/packages/mobilelab"
      MOBILELAB_URL: "https://mobilelab.dolci-vita.link"
      MOBILELAB_TOKEN: "<control token>"
      MOBILELAB_REPO: "owner/mobilelab"     # lets the tool dispatch a runner
    timeout: 1200                          # a dispatch boots a runner inside one call
```

It advertises 19 tools (`mobilelab_start_session`, `mobilelab_screenshot`,
`mobilelab_ui_tree`, `mobilelab_tap`, `mobilelab_type_text`, …, `mobilelab_record`).
Screenshots come back as MCP image content, not file paths, so a vision model can
actually look at the device. Without `--server/--token` it falls back to
`MOBILELAB_URL`/`MOBILELAB_TOKEN`, then to the CLI profile at
`~/.config/mobilelab/profile.json` — so an agent that has run `mobilelab connect`
needs no extra configuration.

`mobilelab_start_session` does not return "booting" and leave you polling: it
waits until the device is ready, reuses a session that already exists, and — with
`dispatch: true` — starts a GitHub Actions runner first when no daemon is
listening. If your own timeout kills it, call it again and it attaches to the
session that is still booting.

The CLI follows the same rule: `mobilelab up ios` blocks until the device answers,
and running it again resumes the boot instead of starting a second device.

Verified on Hermes: `hermes mcp test mobilelab` connects in ~1.4 s and lists the
19 tools; a `mobilelab_list_sessions` call returned the live device.

**Browser** — the panel served by the daemon itself; see the quick start above.

## Using it from another repository

The session workflows are `workflow_call`-able and take the device, runtime, TTL,
tunnel mode, an optional app artifact, and a demo-app switch:

```yaml
jobs:
  ui-check:
    uses: Leonisaurov/mobilelab/.github/workflows/ios-session.yml@main
    with:
      mode: ci
      e2e: true
      app_artifact: app-bundle      # a simulator .app (zipped or bare)
      app_bundle_id: com.acme.app
    secrets: inherit
```

`mode: ci` installs, verifies and cleans up; `mode: interactive` keeps the device
for a TTL with a tunnel; `mode: agentic` is `interactive` without the browser
assumption — an agent is expected to poll and act through the API.

## Repository layout

```
packages/mobilelab/mobilelab/    the only package: backends, daemon, CLI, MCP, web assets
  base.py        capability map + frame type + MJPEG parsing
  ios.py         serve-sim + simctl backend
  android.py     emulator + adb backend
  daemon.py      auth, sessions, ops, streaming, artifacts, web UI
  cli.py         `mobilelab` command line
  mcp.py         MCP server (stdio)
  e2e.py         the verification sequence used by CI
  tunnel.py      cloudflared quick tunnel or SSH relay
  web/           the browser panel (vanilla HTML/CSS/JS, no build step)
.github/workflows/               ios-session, android-session, ci, e2e-remote
examples/                        demo apps with verifiable UI (Android + iOS)
scripts/                         session runner, app builders, probes
tests/unit/                      19 tests, no device needed
docs/                            architecture, compatibility, resources, limits, evidence, perf
```

## Security model

One internet-facing surface: the daemon, behind a bearer token, in front of a
tunnel that only accepts what the daemon serves. The device layer (serve-sim, adb,
emulator console) never leaves loopback, ADB is never forwarded, and `--allow-exec`
is never enabled.

Two token levels:

* **control token** — create/list/stop sessions; comes from the run (repository
  secret or generated per run) and lives in the profile file (`0600`).
* **session token** — full control of exactly one session, returned when the
  session is created, revoked when it is stopped.

That split is what lets a CLI keep a narrow credential for daily use while the
control token stays in the secret store. Details and the threat model:
[`SECURITY.md`](SECURITY.md).

## Costs

Sessions are bounded by a TTL (default 25 min) and an idle reaper, and the
workflow cancels the job when the session ends. macOS minutes cost 10× Linux
minutes on GitHub's free plan, so prototype on Android and use iOS when the
platform matters. If macOS jobs start getting cancelled while queued, the macOS
minute quota is the first thing to check.

## Documentation

| File | What is in it |
| --- | --- |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | process model, session lifecycle, why the pieces are shaped this way |
| [`docs/EVIDENCE.md`](docs/EVIDENCE.md) | run links, artifacts and the exact numbers observed |
| [`docs/PERFORMANCE.md`](docs/PERFORMANCE.md) | measured boot, streaming and latency figures, including ideas that failed |
| [`docs/COMPATIBILITY.md`](docs/COMPATIBILITY.md) | runner images, Xcode/runtime matrix, serve-sim route table |
| [`docs/LIMITATIONS.md`](docs/LIMITATIONS.md) | what does not work and what it would take |
| [`docs/RESOURCES.md`](docs/RESOURCES.md) | which upstream projects were adopted, and which were rejected and why |
| [`docs/RELAY.md`](docs/RELAY.md) | the relay host: nginx, TLS, the restricted `mlrelay` user |
| [`AGENTS.md`](AGENTS.md) | instructions for an agent changing this repository |

## License

MIT — see [`LICENSE`](LICENSE).
