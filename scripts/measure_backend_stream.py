#!/usr/bin/env python3
"""Measure the stream through MobileLab's own backend, not serve-sim standalone.

The probe that started serve-sim directly kept crashing it ("Incorrect actor
executor assumption" in FrameCapture) while real sessions stream for twenty
minutes on the same image, so measure what we actually ship: IOSBackend.prepare()
boots the device and starts serve-sim exactly as the daemon does, and the numbers
come from the helper URL it ends up with.

    measure_backend_stream.py <artifacts-dir> [seconds]

Prints one JSON object. Leaves the device booted and serve-sim running (the
caller tears down).
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "packages", "mobilelab"))

from mobilelab.base import SessionConfig  # noqa: E402
from mobilelab.ios import IOSBackend  # noqa: E402
from mobilelab.util import Log  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from measure_stream_window import measure_avcc, measure_buffer, measure_mjpeg  # noqa: E402


def _measure_backend_avcc(backend, seconds: float) -> dict:
    """Count frames through backend.stream_avcc(), not against serve-sim directly.

    Same envelope as the wire: 4-byte big-endian length (tag + payload), then a tag.
    """
    import time
    started = time.time()
    buffer = bytearray()
    frames = 0
    tags: dict = {}
    chunk_bytes = 0
    gen = backend.stream_avcc()
    try:
        while time.time() - started < seconds:
            data = next(gen, b"")
            if not data:
                break
            chunk_bytes += len(data)
            buffer.extend(data)
            while len(buffer) >= 4:
                length = int.from_bytes(buffer[:4], "big")
                if length <= 0 or len(buffer) < 4 + length:
                    break
                tag = buffer[4]
                del buffer[:4 + length]
                tags[str(tag)] = tags.get(str(tag), 0) + 1
                if tag in (2, 3):
                    frames += 1
    finally:
        close = getattr(gen, "close", None)
        if close:
            close()
    elapsed = max(time.time() - started, 0.001)
    return {"mode": "backend_avcc", "frames": frames, "seconds": round(elapsed, 2),
            "fps": round(frames / elapsed, 2), "bytes": chunk_bytes,
            "kb_per_s": round(chunk_bytes / 1024 / elapsed, 1), "tags": tags}


def main() -> int:
    artifacts = sys.argv[1] if len(sys.argv) > 1 else "probe-out/backend"
    seconds = float(sys.argv[2]) if len(sys.argv) > 2 else 6.0
    os.makedirs(artifacts, exist_ok=True)

    # The probe passes simctl's identifier form ("26-2"); SessionConfig wants "26.2".
    runtime = (os.environ.get("RUNTIME_HINT") or "").replace("-", ".") or None
    cfg = SessionConfig(
        platform="ios",
        device=os.environ.get("DEVICE_NAME") or None,
        runtime=runtime,
        ttl=1800,
        codec=os.environ.get("SERVE_SIM_CODEC", "mjpeg"),
        max_fps=12,
    )
    backend = IOSBackend(cfg, Log(os.path.join(artifacts, "backend.log")), artifacts)
    report: dict = {"steps": []}
    try:
        backend.prepare()
        # backend.http is the helper's origin; backend.base is its path prefix
        # ("/helper/<udid>"). Using only the origin answered 404 for every stream.
        base = backend.http.base_url.rstrip("/") + backend.base
        report["device"] = backend.device_id
        report["port"] = backend.port
        report["routes"] = sorted(k for k, v in backend._routes.items() if v)
        report["codec"] = cfg.codec
        print(json.dumps({"prepared": report}), file=sys.stderr, flush=True)

        for key, url, fn in (("mjpeg", f"{base}/stream.mjpeg", measure_mjpeg),
                             ("avcc", f"{base}/stream.avcc", measure_avcc)):
            try:
                report[key] = fn(url, seconds)
            except Exception as exc:  # noqa: BLE001
                report[key] = {"mode": key, "error": f"{type(exc).__name__}: {exc}"}

        # The integration path: our own stream_avcc(), which prefers the capture
        # helper when the backend started one.
        if getattr(backend, "helper_port", None):
            report["via_backend_avcc"] = _measure_backend_avcc(backend, seconds)
        else:
            report["via_backend_avcc"] = {"helper": "not started"}

        for size in (640, 960):
            entry: dict = {}
            try:
                status, body, _ = backend.http.request(
                    "POST", f"{base}/buffer/start?fps=10&size={size}&quality=0.6")
                entry = {"start_http": status,
                         "start_body": body[:200].decode("latin-1", "replace")}
                if status == 200:
                    entry.update(measure_buffer(f"{base}/buffer/frame", seconds))
                    backend.http.request("POST", f"{base}/buffer/stop")
            except Exception as exc:  # noqa: BLE001
                entry["error"] = f"{type(exc).__name__}: {exc}"
            report[f"buffer_{size}"] = entry
    except Exception as exc:  # noqa: BLE001
        report["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            backend.stop()
        except Exception:  # noqa: BLE001
            pass
        report["log_tail"] = _tail(os.path.join(artifacts, "backend.log"), 12)
        print(json.dumps(report))
    return 0


def _tail(path: str, lines: int) -> list:
    try:
        with open(path, "r", errors="replace") as handle:
            return handle.read().splitlines()[-lines:]
    except OSError:
        return []


if __name__ == "__main__":
    raise SystemExit(main())
