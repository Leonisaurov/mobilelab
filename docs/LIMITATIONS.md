# Known limitations

Each entry says what does not work, why, and what it would take to fix it.
Nothing here is a placeholder for something that secretly works.

## Streaming

- **Android live stream is ~1–4 fps.** Frames come from `adb exec-out screencap -p`
  (a full-screen PNG capture, ~150–400 ms each). It is real device pixels and it
  is enough for an agent to check layout, but it is not interactive video.
  Recording is unaffected: `adb shell screenrecord` uses the device's own H.264
  encoder and produces 30–60 fps MP4.
  *Fix path:* push scrcpy-server and relay its H.264 elementary stream, or run
  ws-scrcpy behind the same auth gate. Both add a binary/jar and a decoder stack;
  neither was adopted because verification-grade streaming does not need it.
- **iOS live stream is MJPEG at the relay's fps cap (default 8).** serve-sim
  itself pushes 60 fps and can stream H.264 (`--codec auto`) to its own viewer;
  the unified relay uses MJPEG because Android produces PNG and one code path was
  worth more than peak fidelity. H.264 is available by opening the native viewer
  (`serve-sim --tunnel` inside the session).
- **No audio.** Neither platform's capture path carries audio; screen recording
  is video-only on both.

## iOS

- **Simulator only.** Physical devices need usbmuxd/devicectl, pairing, and a
  signing identity; a hosted runner has none of it.
- **Device `.ipa` cannot be installed.** `simctl install` takes simulator
  `.app` bundles. The backend rejects `.ipa` with an explanatory error instead of
  pretending. Build for the simulator (`xcodebuild -sdk iphonesimulator`).
- **Xcode 27 + Device Hub keyboard.** Upstream serve-sim notes that Xcode 27's
  Device Hub path can need a visible, frontmost simulator window and an
  Accessibility grant for the host app. MobileLab pins `macos-26` and serve-sim
  0.1.50-beta.189 where the legacy HID path is used; if you move to an image
  whose default Xcode is 27, expect to set
  `SERVE_SIM_DISABLE_DEVICE_HUB_KEYBOARD=1` and test typing.
- **Non-ASCII typing depends on the serve-sim build.** With the pinned beta,
  Unicode goes through the guest pasteboard + Cmd+V. On 0.1.49 only the US
  keyboard path exists, and non-ASCII is refused rather than mangled.
- **Element refs (`@eN`) require `/ax/act`** (0.1.50+). On 0.1.49, taps are
  pixel-only.

## Android

- **One emulator per job.** The device is bound to `emulator-5554`. A second
  concurrent session in the same job would collide; concurrent Android sessions
  need separate jobs (which is the supported pattern).
- **Non-ASCII text input.** `input text` is ASCII-only. A guest IME
  (ADBKeyboard) would be required and was not added — it is unverified here.
- **`stop_device` is terminal.** `adb emu kill` ends the emulator that the
  backend launched; the session cannot be resumed, only recreated. This is
  deliberate: a "resolve_device" that silently boots a new emulator would lie
  about state.
- **KVM is mandatory.** Without a working `/dev/kvm`, the backend refuses with
  `environment_blocked` rather than falling back to software emulation (which
  would take 10+ minutes to boot and would be useless interactively).

## Accessibility

- **iOS needs Simulator.app for the UI tree.** Frame capture and HID input work on
  a purely headless boot, but serve-sim's accessibility bridge answers
  `503 ax_unavailable` until the Simulator GUI process exists. The backend runs
  `open -ga Simulator` after `bootstatus` (what serve-sim's own CI does) and
  retries the tree a few times. Set `MOBILELAB_SIMULATOR_GUI=0` only if you do
  not need the tree.
- **Android's tree comes from `uiautomator dump`**, which is a full-window dump
  (no per-node refs). Element lookup is by text/content-desc/resource-id and the
  centre of its bounds.

## Infrastructure

- **Cloudflare quick tunnels are rate-limited — per IP, including the relay's.**
  Provisioning a *new* quick tunnel several times within an hour returns
  `429 [10000] Tunnelstore request failed` from the runner's IP and, once that
  budget is spent, from the relay's too. A relay moves the problem; it does not
  remove it. For a durable endpoint either (a) open one inbound port on the relay
  and terminate TLS there (nginx + Let's Encrypt), or (b) use a *named* Cloudflare
  tunnel with its own token. Both are supported: `--public-origin` /
  `--relay-public-origin` point the daemon at whatever front door you already run.
- **Cloudflare quick tunnels are rate-limited.** Several runs in a few minutes
  yield `429 [10000] Tunnelstore request failed`. In `ci` mode the session
  continues on loopback and says so; interactive/agentic modes fail loudly.
  For repeated use, run a named tunnel (or Tailscale) and pass
  `--public-origin https://…` to the daemon.
- **GitHub Actions limits.** A job can hold a runner for at most 6 h (hosted
  runners), and public repositories get free standard-runner minutes while
  private ones spend macOS multipliers (10×). Every session workflow enforces
  its own TTL well below that, but you are responsible for your quota.
- **`simctl` cold start.** The first CoreSimulator call on a fresh runner takes
  2–4 minutes. Session start is therefore ~3–5 minutes for iOS; the cacheable
  parts (serve-sim, npm) are cached, CoreSimulator's own start-up is not.
- **No cross-run session persistence.** Sessions die with the job (by design:
  the runner is destroyed). Anything you need must be in an artifact.

## Security-scoped decisions

- **The token is the only gate on a quick tunnel.** Anyone with the URL and token
  can drive the device. Treat the connection bundle as a password, and prefer
  the artifact hand-off used by `e2e-remote.yml` over printing it in logs.
- **No `--allow-exec`.** Host shell execution stays disabled; there is no
  MobileLab endpoint that runs arbitrary commands.
- **Public-repo artifacts are public.** `runs/connection.json` contains a live
  token. For real devices on a public repository, do not publish that artifact.
