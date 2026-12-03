# Streaming: where the ceiling is, and what could move it

Measured numbers live in `docs/PERFORMANCE.md`. This file records the options
considered for a faster stream, what is verified, what is assumed, and which
experiment would settle each one. Nothing here is implemented unless it says so.

## The ceiling, in one paragraph

A frame is a 1206×2622 JPEG of ~334 KB. serve-sim produces 3.4–3.7 fps whether
the client asks for MJPEG or H.264, so the limit is the **capture/encode** step,
not the wire format, the daemon or the tunnel. ~270 ms per frame is what
software-encoding 3.1 megapixels costs. Changing codec moved bandwidth (2.8×
less with H.264) and not smoothness.

## Options

| # | Idea | Expected win | Cost | Status |
| --- | --- | --- | --- | --- |
| 1 | **serve-sim rolling buffer**: small frames at 1–10 fps (`size` 640, `quality` 0.6) exposed at `/buffer/start` + `/buffer/frame` | 3–10 fps at ~640 px, ~25–35 KB/frame, latency one tick | hours; native, no new deps | measuring (`scripts/probe-stream.sh stream`) |
| 2 | **H.264 bitrate cap** (`--max-bitrate`, `SERVE_SIM_MAX_BITRATE`) | no fps change; keeps a tunnel sane (default 6–30 Mbps) | minutes | implemented (H.264 path), cap not tuned |
| 3 | **Own helper: ScreenCaptureKit + VideoToolbox** → WebSocket → WebCodecs | 30–60 fps if the VM has usable encode | 1–2 days; Swift compiled at session start | prerequisites being measured (`caps`) |
| 4 | `simctl io recordVideo` chopped into segments | 60 fps capture, 2–5 s latency | a day, plus remuxing in the client | rejected for interactive use |
| 5 | Smaller device (iPhone SE 750×1334) | ~4× fewer pixels → maybe 8–12 fps with the same JPEG | none, just a flag | not measured |
| 6 | Android: `adb exec-out screenrecord --output-format=h264 -` | 60 fps H.264 on stdout, decoded by WebCodecs | a day; no new deps | not measured |

## Why option 1 is attractive

serve-sim's rolling buffer encodes *small* frames on a cadence you choose and
hands back the latest one already encoded. If a 640 px frame costs ~25–35 KB and
is produced 8–10 times a second, the stream becomes smooth at roughly the
bandwidth we already spend on 3.7 frames of 334 KB. The endpoints exist in
`0.1.50-beta.189` **if** the native build advertises thumbnails; older builds
answer `501 buffer_unsupported`. That is the first thing the probe checks.

## Measured on arm64 (macos-26), screen rotating, same window

Run `47040515895`, standalone helper, 1206x2622, screen rotating every 200 ms:

| Stream | frames | fps | KB/frame | KB/s |
| --- | --- | --- | --- | --- |
| `/stream.mjpeg` (software JPEG) | 13 | **1.99** | 332.3 | 661.7 |
| `/stream.avcc` (hardware H.264) | 12 | **1.92** | **54.4** | **104.2** |
| `/buffer/frame` 640 px | 26 | **4.26** | 29.7 | 126.6 |
| `/buffer/frame` 960 px | 33 | **5.50** | 53.5 | 294.4 |

What this says:

* **The encoder is not the bottleneck.** Hardware H.264 (`hw=1`, paravirtualised
  Apple Video Encoder) delivers the same 1.9 fps as software JPEG, while spending
  **6× fewer bytes per frame**. The limit is serve-sim's per-frame path
  (framebuffer readback + scale + publish), upstream of both encoders.
* **The rolling buffer is the fastest thing this build offers**: 5.5 fps at 960 px
  and 2.75× the MJPEG frame rate, at 53 KB per frame. 640 px measured slower than
  960 px (4.26 vs 5.5), which is almost certainly my polling overhead rather than
  the encoder — the buffer is filled at its own cadence and we ask for the latest.
* MJPEG at 332 KB/frame is the worst of both worlds: fewest frames and most bytes.

Consequences for the options in the table above:

1. **Rolling buffer** — real, cheap, ~2.7× the frame rate with 6–11× fewer bytes.
   Ceiling ~5-6 fps as measured.
2. **H.264 as the default codec** — costs nothing, cuts bandwidth 6×, does not
   improve smoothness. `serve-sim`'s own CLI already defaults to `h264`; our
   `SessionConfig.codec` defaults to `mjpeg`, so we are asking for the worst option.
3. **Own ScreenCaptureKit helper** — the only route to real smoothness, because it
   bypasses serve-sim's frame path entirely. arm64 has both pieces (SCK works, the
   encoder is hardware); Intel has SCK but only software encode.

## Option 3, first step: a ScreenCaptureKit spike (not yet verified)

Writing a streaming helper blind would be guessing, so the first commit is the
smallest thing that can prove or kill the idea: `tools/sck-capture/spike.swift`
captures the Simulator window for four seconds, encodes H.264 with
`AVAssetWriter` (VideoToolbox underneath, hardware where the VM has it) and prints
frames/second, bitrate and file size. `tools/sck-capture/build.sh` compiles it;
`scripts/probe-stream.sh sck` builds and runs it on a runner.

Decision rule, written before the run: **25 fps or more means the helper is worth
building; below 15 fps and the capture path is not the problem we think it is.**

What the helper would look like if the spike passes (contract already fixed by the
client): loopback HTTP with `GET /stream.avcc` emitting serve-sim's envelope —
`[len:u32 BE][tag:u8][payload]`, first chunk the avcC description, parameter sets
repeated before every keyframe — so `daemon.relay_avcc` and the browser's
WebCodecs path work unchanged. The daemon would prefer it when present and fall
back to serve-sim otherwise.

Measured (run `47046406413`, `macos-26`, iPhone 17 window at 299x681 points):

```
SCK_WINDOW 299x681 -> 598x1362        (captured at 2x the window)
SCK_RESULT frames=102 span=4.35s fps=23.4 bytes=113723 mbps=0.2
```

**23.4 fps against serve-sim's 1.9-3.5 fps** — 7-12x the frame rate, with H.264
hardware encoding and 0.2 Mbps on a mostly-static screen. Two caveats, both real:

* **Resolution is window pixels, not device pixels.** 598x1362 against the device's
  1206x2622: about 50% scale, because the simulator window was displayed fitted to a
  1080p virtual display. Sharpness needs the window at 1:1, which does not fit on
  that display; whether ScreenCaptureKit renders the off-screen part of an oversized
  window is untested.
* The measurement was on a static screen, so 23.4 fps is the cadence it chose, not a
  ceiling under motion. Motion may be higher; that is unmeasured.

The first attempt at this spike also documented a prerequisite: a command-line tool
dies with `Assertion failed: (did_initialize) ... CGS_REQUIRE_INIT` until it
registers an accessory `NSApplication` to get a window-server connection.

Second run (same image, run `47050427497`), measuring the two things the first one
left open:

```
rotation running     95 frames / 5.30 s -> 17.9 fps   268 KB   0.4 Mbps
screen still        229 frames / 4.10 s -> 55.9 fps   572 KB   1.1 Mbps
SCK_WINDOW 299x681 -> 598x1362   (unchanged after Cmd+1)
```

* **Capture is not the limit**: 56 fps still, 18 fps while rotating — and a rotation
  re-renders the entire screen every frame, so that is the worst case, not the
  typical one.
* **1:1 is not reachable this way**: `Cmd+1` (Physical Size) sent through System
  Events left the window at 299x681, so UI scripting is blocked or ineffective. The
  helper would ship at ~50% scale unless the window size can be set another way
  (untested: a Simulator preference, or launching it with a fixed scale).

## The helper works: 27.9 fps still, 14.2 fps under rotation

Run `47084828928`, same measurement counter used for serve-sim, same envelope:

| Stream | frames | fps | KB/frame | KB/s |
| --- | --- | --- | --- | --- |
| helper `/stream.avcc`, screen still | 112 / 4.01 s | **27.9** | 0.9 | 26.5 |
| helper `/stream.avcc`, device rotating | 83 / 5.85 s | **14.2** | 0.7 | 10.1 |
| serve-sim `/stream.avcc`, same run | 16 / 6.23 s | 2.6 | 41.6 | 107.0 |

11x the frame rate at a quarter of the bandwidth, decoded by the client we already
have (`tags: {0:1, 1:111}` — one avcC description, then NAL units).

**The recipe matters**, because five failures in a row came from getting it wrong:

1. `@main` with an **async** `main()`; never `dispatchMain()`, which owns the main
   actor and starves `startCapture()`.
2. `NSApplication.shared` with `.accessory` — a CLI tool has no window-server
   connection and ScreenCaptureKit asserts (`CGS_REQUIRE_INIT`).
3. **Do not relaunch Simulator** before capturing, and do not touch its window size.
   A window at Physical Size (1368x2792) does not fit the 1024x768 virtual display and
   ScreenCaptureKit then delivers zero frames, even after a relaunch.
4. Poll for the window (`SCShareableContent` can miss it while the app registers).
5. `startCapture(completionHandler:)` rather than `await` (the async form hung with no
   error), **retain the `SCStream`** (ARC killed it silently in a function that
   returns), and create the encoder lazily on the first frame.

## Second finding: the pinned serve-sim no longer captures on the Intel image

Every measurement attempt after 02:30 (07 runs) died the same way — including
`IOSBackend.prepare()`, i.e. the product's own path:

```
[capture] Framebuffer: 1206x2622 (direct IOSurface, zero-copy)
[capture] Frame callbacks registered (event-driven) + 5fps idle floor
SimNative/FrameCapture.swift:264: Fatal error: Incorrect actor executor assumption;
Expected same executor as SimNative.FrameCapture.
```

Ruled out as causes: the Simulator GUI (opening it changed nothing), the codec
(`mjpeg` and `h264` both crash), the device and runtime (iPhone 17 Pro/iOS 26.1 and
iPhone 17/iOS 26.2 both crash), and a wedged simulator (an `erase` beforehand
changed nothing). `0.1.50-beta.189` is still the newest published version.

Note the timeline: a real session streamed for twenty minutes at 23:5x on the same
image (run `47013434401`), and the crashes start at 02:30. The likely explanation is
a runner image update overnight; that is a hypothesis, not something verified here.
Either way, today's state is: **the iOS capture path does not work on
`macos-15-intel`**, and that matters more than the frame rate.

## First probe results (macos-15-intel, run 47020409663)

| Check | Result | Consequence |
| --- | --- | --- |
| ScreenCaptureKit | `sck_displays=1 sck_windows=9`, `screencapture` produced a 533 KB PNG | **TCC is not a blocker**: a headless runner can capture the screen |
| VideoToolbox encoders | `Apple H.264 (SW)`; `vt_hw_decode_h264=false` | On Intel VMs there is **no hardware encode**; H.264 costs CPU like JPEG |
| GPU | `Apple Paravirtualized Graphics Device; 64 MB; Metal 2` | Explains the above |
| serve-sim capture | `Frame callbacks registered (event-driven) + 5fps idle floor` | The 3.7 fps under motion is encode time, not a fixed timer |

So on Intel the "hard" option would still encode in software. It is not dead — H.264
spends far fewer bits per frame, and capturing the window with SCK avoids the
simulator's own readback — but the win would be **bandwidth, not frame rate**,
unless the encoder keeps up at 640–960 px. The arm64 runners (Apple Silicon VMs)
are the ones to measure next: they may expose hardware encode.

## What option 3 needs, and why it may die early

`ScreenCaptureKit` requires the Screen Recording permission (TCC). On a hosted
runner nobody can click "Allow" — measured: it works anyway (`sck_windows=9`), so
this particular fear was unfounded. `VideoToolbox` needs an encoder: on a VM without a
GPU it may fall back to software, which would keep the ceiling where it is but
still allow inter-frame compression (much better than JPEG per frame). Both
answers come from `scripts/probe-stream.sh caps`, which compiles two tiny Swift
programs on the runner and prints the result.

## Method notes

* Count frames by parsing `Content-Length` in the MJPEG multipart stream. Scanning
  for `\xff\xd8\xff` invents frames that never existed.
* Animate deterministically with `rotate portrait` / `rotate portrait_upside_down`:
  every rotation rewrites the framebuffer, so a still screen cannot make a
  change-gated encoder look slow.
* Report bytes **and** frames. A format that halves bytes and keeps fps has not
  solved the problem this file is about.
