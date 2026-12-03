#!/usr/bin/env python3
"""Count frames and bytes over a fixed window, for three serve-sim stream shapes.

    measure_stream_window.py mjpeg  <url> <seconds>
    measure_stream_window.py avcc   <url> <seconds>
    measure_stream_window.py buffer <url> <seconds>

Prints one JSON object. Frames are parsed from the framing, never by searching for
JPEG magic bytes: `\\xff\\xd8\\xff` appears inside compressed data and invents
frames that never existed.

- mjpeg:  multipart with `Content-Length: N` per part.
- avcc:   4-byte big-endian length (tag + payload), then 1-byte tag, per chunk.
- buffer: GET the latest small frame in a loop; frames are counted as responses
          whose bytes differ from the previous one.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import sys
import time
import urllib.parse


def _connect(url: str):
    parsed = urllib.parse.urlparse(url)
    cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = cls(parsed.hostname, parsed.port, timeout=30)
    path = parsed.path + (("?" + parsed.query) if parsed.query else "")
    conn.request("GET", path, headers={"Accept": "*/*"})
    return conn, conn.getresponse()


def measure_mjpeg(url: str, seconds: float) -> dict:
    conn, resp = _connect(url)
    if resp.status != 200:
        return {"mode": "mjpeg", "error": f"http {resp.status}", "frames": 0, "seconds": 0}
    buf = b""
    frames = 0
    payload = 0
    started = time.time()
    deadline = started + seconds
    while time.time() < deadline:
        chunk = resp.read1(65536)
        if not chunk:
            break
        buf += chunk
        while True:
            head_end = buf.find(b"\r\n\r\n")
            if head_end < 0:
                break
            header = buf[:head_end].decode("latin-1", "replace")
            length = None
            for line in header.split("\r\n"):
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":", 1)[1].strip())
            if length is None:
                buf = buf[head_end + 4:]
                continue
            if len(buf) < head_end + 4 + length:
                break
            buf = buf[head_end + 4 + length:]
            frames += 1
            payload += length
    elapsed = max(time.time() - started, 0.001)
    conn.close()
    return _summary("mjpeg", frames, payload, elapsed)


def measure_avcc(url: str, seconds: float) -> dict:
    conn, resp = _connect(url)
    if resp.status != 200:
        return {"mode": "avcc", "error": f"http {resp.status}", "frames": 0, "seconds": 0}
    buf = b""
    frames = 0
    payload = 0
    tags: dict[str, int] = {}
    started = time.time()
    deadline = started + seconds
    while time.time() < deadline:
        chunk = resp.read1(65536)
        if not chunk:
            break
        buf += chunk
        while len(buf) >= 5:
            length = int.from_bytes(buf[:4], "big")
            if length <= 0 or len(buf) < 4 + length:
                break
            tag = buf[4]
            tags[str(tag)] = tags.get(str(tag), 0) + 1
            buf = buf[4 + length:]
            frames += 1
            payload += length - 1
    elapsed = max(time.time() - started, 0.001)
    conn.close()
    out = _summary("avcc", frames, payload, elapsed)
    out["tags"] = tags
    return out


def measure_buffer(url: str, seconds: float) -> dict:
    started = time.time()
    deadline = started + seconds
    frames = 0
    payload = 0
    distinct = 0
    last = None
    attempts = 0
    while time.time() < deadline:
        attempts += 1
        try:
            conn, resp = _connect(url)
            body = resp.read()
            status = resp.status
            conn.close()
        except Exception as exc:  # noqa: BLE001
            time.sleep(0.05)
            last = f"error: {exc}"
            continue
        if status == 200 and body:
            frames += 1
            payload += len(body)
            digest = hashlib.sha1(body).hexdigest()
            if digest != last:
                distinct += 1
                last = digest
        time.sleep(0.05)          # ~20 polls/s: faster than any buffer cadence
    elapsed = max(time.time() - started, 0.001)
    out = _summary("buffer", frames, payload, elapsed)
    out["distinct_frames"] = distinct
    out["distinct_fps"] = round(distinct / elapsed, 2)
    out["polls"] = attempts
    return out


def _summary(mode: str, frames: int, payload: int, elapsed: float) -> dict:
    return {
        "mode": mode,
        "frames": frames,
        "seconds": round(elapsed, 2),
        "fps": round(frames / elapsed, 2),
        "bytes": payload,
        "kb_per_frame": round(payload / frames / 1024, 1) if frames else 0,
        "kb_per_s": round(payload / elapsed / 1024, 1),
    }


def main() -> int:
    if len(sys.argv) < 4:
        print(__doc__, file=sys.stderr)
        return 2
    mode, url, seconds = sys.argv[1], sys.argv[2], float(sys.argv[3])
    fn = {"mjpeg": measure_mjpeg, "avcc": measure_avcc, "buffer": measure_buffer}.get(mode)
    if fn is None:
        print(f"unknown mode {mode}", file=sys.stderr)
        return 2
    print(json.dumps(fn(url, seconds)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
