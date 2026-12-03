"""Unified device abstraction.

A backend owns one device for the life of one session. The operation names are
MobileLab's own vocabulary (see ``ops.py``); each backend implements what its
platform can really do and declares the rest as unsupported, so a client always
learns the truth from ``capabilities`` instead of discovering it from a 500.
"""

from __future__ import annotations

import io
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from .errors import NotFound, UnsupportedOperation
from .util import Log


@dataclass
class SessionConfig:
    platform: str
    device: Optional[str] = None            # e.g. "iPhone 17", "pixel_7", profile name
    runtime: Optional[str] = None           # e.g. "iOS 26.2" / "26.2" / "android-35"
    api_level: Optional[int] = None         # android
    arch: Optional[str] = None              # android: x86_64
    ttl: float = 3600.0
    idle_timeout: float = 0.0               # 0 = disabled
    max_fps: float = 12.0                   # live MJPEG relay cap
    codec: str = "h264"                     # iOS capture codec: hardware H.264 costs ~6x fewer bytes than JPEG
    headless: bool = True
    streaming: bool = True
    recording: bool = False
    app: Optional[str] = None               # .app/.apk path or bundle id
    bundle_id: Optional[str] = None
    memory_mb: Optional[int] = None         # android
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Frame:
    payload: bytes
    at: float
    content_type: str = "image/jpeg"
    width: Optional[int] = None
    height: Optional[int] = None

    @property
    def jpeg(self) -> bytes:
        """Backwards-compatible alias for JPEG-producing backends."""
        return self.payload


class Backend:
    """Base class: lifecycle + capability declaration + shared helpers."""

    platform = "unknown"
    #: op name -> note shown to clients (None = fully supported)
    SUPPORTED: Dict[str, Optional[str]] = {}

    def __init__(self, cfg: SessionConfig, log: Log, artifact_dir: str):
        self.cfg = cfg
        self.log = log
        self.artifact_dir = artifact_dir
        self.device_id: Optional[str] = None
        self.info: Dict[str, Any] = {}
        self._closed = threading.Event()

    # ── capability reporting ────────────────────────────────────────────────
    def capabilities(self) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for op in ALL_OPS:
            if op in self.SUPPORTED:
                note = self.SUPPORTED[op]
                out[op] = {"supported": True} if note is None else {
                    "supported": True, "note": note}
            else:
                out[op] = {"supported": False,
                           "reason": f"not available on {self.platform}"}
        return out

    def require(self, op: str) -> None:
        if op not in self.SUPPORTED:
            raise UnsupportedOperation(op, self.platform,
                                       f"not available on {self.platform}")

    # ── lifecycle ───────────────────────────────────────────────────────────
    def prepare(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def teardown(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def status(self) -> Dict[str, Any]:
        return {
            "platform": self.platform,
            "device_id": self.device_id,
            "device": self.cfg.device,
            "runtime": self.cfg.runtime,
            "info": self.info,
            "closed": self._closed.is_set(),
        }

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        try:
            self.teardown()
        finally:
            self._closed.set()

    @property
    def stopped(self) -> bool:
        return self._closed.is_set()

    # ── streams ─────────────────────────────────────────────────────────────
    def stream_frames(self) -> Iterator[Frame]:  # pragma: no cover - interface
        raise NotImplementedError

    def stream_avcc(self) -> Iterator[bytes]:  # pragma: no cover - interface
        """Optional H.264 passthrough; platforms without it say so explicitly."""
        raise UnsupportedOperation("get_stream", self.platform,
                                   "this platform has no AVCC (H.264) stream endpoint")

    # ── helpers shared by backends ──────────────────────────────────────────
    def artifact_path(self, name: str) -> str:
        os.makedirs(self.artifact_dir, exist_ok=True)
        return os.path.join(self.artifact_dir, name)

    def _record_artifact(self, name: str, payload: bytes) -> Dict[str, Any]:
        path = self.artifact_path(name)
        with open(path, "wb") as fh:
            fh.write(payload)
        return {"name": name, "path": path, "bytes": len(payload)}


def parse_mjpeg_stream(chunks: Iterator[bytes]) -> Iterator[bytes]:
    """Yield JPEG payloads out of a multipart/x-mixed-replace body."""
    buffer = b""
    for chunk in chunks:
        buffer += chunk
        while True:
            start = buffer.find(b"\xff\xd8\xff")
            if start < 0:
                if len(buffer) > 4_000_000:      # guard against junk streams
                    buffer = buffer[-1_000_000:]
                break
            end = buffer.find(b"\xff\xd9", start + 3)
            if end < 0:
                if start:
                    buffer = buffer[start:]
                break
            yield buffer[start:end + 2]
            buffer = buffer[end + 2:]
            if len(buffer) > 4_000_000:
                buffer = b""


#: The full operation vocabulary. Backends declare the subset they implement.
ALL_OPS: Tuple[str, ...] = (
    "list_devices", "list_runtimes", "create_session", "get_session_status",
    "start_device", "stop_device", "restart_device", "reset_device",
    "get_device_info", "screenshot", "get_ui_tree", "tap", "swipe", "scroll",
    "type_text", "press_key", "rotate", "install_app", "uninstall_app",
    "launch_app", "terminate_app", "list_apps", "open_url", "get_logs",
    "start_recording", "stop_recording", "wait_for_element", "wait_for_idle",
    "get_stream",
)

#: Operations answered by the daemon itself rather than by a device backend.
DAEMON_OPS: Tuple[str, ...] = (
    "list_devices", "list_runtimes", "create_session", "get_session_status",
    "get_stream",
)


def coords_to_ratio(x: float, y: float, width: int, height: int) -> Tuple[float, float]:
    if width <= 0 or height <= 0:
        raise ValueError("device screen size unknown")
    rx, ry = x / width, y / height
    if not (0.0 <= rx <= 1.0 and 0.0 <= ry <= 1.0):
        raise ValueError(f"point ({x}, {y}) is outside the {width}x{height} screen")
    return rx, ry
