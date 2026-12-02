"""A minimal RFC 6455 WebSocket client (stdlib only).

Only what serve-sim's HID channel needs: an origin-less HTTP/1.1 upgrade on
loopback, masked client frames, and unfragmented receive with ping/pong. This
exists so that tap/swipe/scroll/keys cost one socket instead of a Node
subprocess per action; `serve-sim` itself documents the framing
(``[tag][JSON]`` binary frames) in ``src/device-session.ts``.
"""

from __future__ import annotations

import base64
import os
import socket
import struct
import threading
import time
from typing import List, Optional, Tuple

from .errors import BackendError

_OP_CONT, _OP_TEXT, _OP_BIN, _OP_CLOSE, _OP_PING, _OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


class WebSocket:
    def __init__(self, host: str, port: int, path: str, *, timeout: float = 30.0,
                 headers: Optional[dict] = None):
        self._lock = threading.Lock()
        self._buf = b""
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host}:{port}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        for name, value in (headers or {}).items():
            lines.append(f"{name}: {value}")
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        head = self._read_until(b"\r\n\r\n")
        status_line = head.split(b"\r\n", 1)[0].decode("latin-1")
        if "101" not in status_line:
            self.sock.close()
            raise BackendError(f"websocket upgrade rejected: {status_line}",
                               detail={"path": path})

    # ── transport ───────────────────────────────────────────────────────────
    def _read_until(self, marker: bytes) -> bytes:
        while marker not in self._buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise BackendError("websocket closed during handshake")
            self._buf += chunk
        head, _, self._buf = self._buf.partition(marker)
        return head

    def _recv_exact(self, count: int) -> bytes:
        while len(self._buf) < count:
            chunk = self.sock.recv(max(65536, count - len(self._buf)))
            if not chunk:
                raise BackendError("websocket closed")
            self._buf += chunk
        out, self._buf = self._buf[:count], self._buf[count:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", length)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self._lock:
            self.sock.sendall(bytes(header) + mask + masked)

    def send_binary(self, payload: bytes) -> None:
        self._send_frame(_OP_BIN, payload)

    def send_text(self, text: str) -> None:
        self._send_frame(_OP_TEXT, text.encode())

    def recv(self, timeout: float = 5.0) -> Tuple[int, bytes]:
        """Return (opcode, payload) for the next data frame; answers pings."""
        deadline = time.time() + timeout
        self.sock.settimeout(max(0.1, timeout))
        while time.time() < deadline:
            first = self._recv_exact(2)
            fin = bool(first[0] & 0x80)
            opcode = first[0] & 0x0F
            masked = bool(first[1] & 0x80)
            length = first[1] & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == _OP_PING:
                self._send_frame(_OP_PONG, payload)
                continue
            if opcode == _OP_PONG:
                continue
            if opcode == _OP_CLOSE:
                raise BackendError("websocket closed by peer")
            if not fin:
                # serve-sim never fragments on this channel; refuse rather than
                # silently corrupt an input message.
                raise BackendError("fragmented websocket frames are not supported")
            return opcode, payload
        raise BackendError("websocket receive timed out")

    def close(self) -> None:
        try:
            self._send_frame(_OP_CLOSE, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def drain(ws: WebSocket, seconds: float) -> List[bytes]:
    """Collect frames for a short window (used to observe acks/acks-before-close)."""
    out: List[bytes] = []
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            _op, payload = ws.recv(timeout=max(0.05, deadline - time.time()))
        except BackendError:
            break
        out.append(payload)
    return out
