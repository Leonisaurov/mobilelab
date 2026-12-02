# Performance

Everything here was measured on a real session (iOS 26.5, iPhone 17 simulator on
a hosted `macos-26` runner, published through the SSH relay +
`https://mobilelab.dolci-vita.link`). Numbers come from the scripts described at
the bottom, not from estimates. Where a number is still missing it says so.

## The shape of the problem

A frame of the simulator is **1206×2622 JPEG, ~334 KB**. The device layer
(serve-sim) produces such frames at **3.4–3.7 fps** on the hosted runner, no
matter what the client asks for:

```
POST /v1/sessions/{id}/stream.probe?seconds=5   # measured with no network in between
  frames=18  seconds=5.31  fps=3.39  avg_kb=334
  frames=19  seconds=5.17  fps=3.67  avg_kb=334
```

So the ceiling on smoothness is set by the device layer, not by the daemon or
the tunnel. At full rate that is ~1.2 MB/s; the relay used to send all of it,
always.

## What changed and what it bought

| Measurement | Before | After | How |
| --- | --- | --- | --- |
| Idle screen bandwidth | ~1.2 MB/s (every captured frame relayed) | **33 KB/s** (one refresh every 10 s) | identical frames are hashed and dropped |
| Frames actually relayed while idle (6 s window) | ~21 | **1** | same |
| First byte of a frame out of the daemon | buffered in the socket | **written and flushed per frame** | `wfile.flush()` after each frame |
| Tap round trip (client → device, server time included) | 0.78 s (cold) | **0.37–0.49 s** | warm HID channel, no stream contention |
| Swipe of 240 ms | 9.8 s while a viewer streamed | **3.8 s** | relay no longer starves the HID loop |
| Tap → frame that shows the result | — | **1.48 s** | dominated by the 3.5 fps capture rate |

The swipe number is the interesting one. The first version of this work tried to
avoid the wasted encode by *pacing* the reads (sleep before pulling the next
frame), expecting TCP back-pressure to slow serve-sim down. It made things
worse — a swipe went from 9.8 s to 18.2 s — because serve-sim serves the
framebuffer and the HID channel **from the same loop**: a stalled reader blocks
touch input. Draining at full speed and dropping frames is the correct shape.

## What is still slow, and why

* **3.5 fps capture.** serve-sim encodes a full-resolution JPEG per frame. This
  is the dominant cost and no client-side change fixes it.
* **334 KB per frame.** Requesting fewer fps saves bandwidth when the screen is
  still (already handled by the frame skip) but each *change* still ships 334 KB.

The lever for both: serve-sim exposes **`/stream.avcc`** — length-prefixed H.264
NAL chunks with an avcC description, seeded with a JPEG so the first paint is
instant, decoded by the browser's WebCodecs `VideoDecoder`. Its own source
(`Sources/SimNative/StreamFormat.swift`) documents it as *"~5-10x less bandwidth"*
than MJPEG. That is the next step, not something measured here yet.

## How these numbers were produced

* `probe_stream` — `POST /v1/sessions/{id}/stream.probe?seconds=5`, reads the
  backend stream directly, so it isolates the device layer from the network.
* `/tmp/measure_stream.py` — reads the MJPEG relay for N seconds and reports
  `frames`, `bytes`, `idle_kbps`, `idle_unique`.
* `/tmp/measure_latency2.py` — finds a target in the accessibility tree (for
  example `Settings`), taps it, and measures the time until a frame whose hash
  differs from the pre-tap baseline arrives.

Method notes worth keeping:

* The accessibility tree reports frames in **points** (402×874 for iPhone 17);
  taps are **device pixels** (1206×2622), so scale by 3.
* Parse the multipart relay by `Content-Length`. Scanning the raw byte stream
  for `\xff\xd8\xff` invents thousands of frames that never existed (it counted
  5153 "frames" in 20 s once).

## H.264 (`/stream.avcc`), measured

serve-sim also serves H.264 in length-prefixed chunks (avcC description, keyframe,
delta, plus a seed JPEG for the first paint). The daemon forwards those bytes
untouched and the browser decodes them with WebCodecs onto a `<canvas>`, falling
back to MJPEG on any error. Measured on a live session (iPhone 17, iOS 26.5),
same window, screen driven with a swipe every ~300 ms:

| | H.264 | MJPEG |
| --- | --- | --- |
| Bandwidth, screen in motion | **222 KB/s** | 615 KB/s |
| Frames delivered | **3.7 fps** | ~3.7 fps |
| Time to first byte | 0.6 s | ~0.5 s |
| Bandwidth, screen idle | ~39 KB/s | ~45 KB/s |

So: H.264 costs **2.8× less bandwidth** while the screen moves, and the browser
decodes it without artefacts (`avc1.640033`, canvas at 1206×2622).

**It does not make the stream smoother.** Both formats deliver ~3.7 fps, because
the limit is the simulator's capture pipeline, not the encoder or the relay. The
MJPEG figure of ~3.5 fps measured earlier and the H.264 figure here agree, which
is what makes this conclusion trustworthy: the format changed, the rate did not.

If higher frame rates are ever needed, the lever has to be the capture side
(lower resolution, or a different capture path inside serve-sim) — not the wire
format. That is untested and therefore not claimed.

## Rejected ideas

| Idea | Why not |
| --- | --- |
| Pace the upstream reads (back-pressure) | blocks the same loop that serves HID; input got 2× slower |
| Re-encode frames smaller in the daemon | no image codec in the stdlib, and adding a Python dependency is off the table |
| Ask serve-sim for a smaller MJPEG | `/stream.mjpeg` takes no size/quality parameters; the format is stateless JPEG per frame |
| Raise the client fps ceiling above ~4 | the device does not produce more frames; it only wastes CPU |
