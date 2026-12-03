"""Small process / HTTP / JSON helpers. Stdlib only."""

from __future__ import annotations

import secrets

import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .errors import BackendError, MobileLabError


class Log:
    """Thread-safe append-only log that also echoes to stderr."""

    def __init__(self, path: Optional[str] = None, echo: bool = True):
        self.path = path
        self.echo = echo
        self._lock = threading.Lock()
        if path:
            os.makedirs(os.path.dirname(path), exist_ok=True)

    def __call__(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        with self._lock:
            if self.echo:
                print(line, flush=True)
            if self.path:
                try:
                    with open(self.path, "a", encoding="utf-8") as fh:
                        fh.write(line + "\n")
                except OSError:
                    pass


def run(cmd: Sequence[str], *, timeout: float = 120.0, check: bool = False,
        input_bytes: Optional[bytes] = None, env: Optional[Dict[str, str]] = None,
        cwd: Optional[str] = None) -> subprocess.CompletedProcess:
    """Run a command, capturing text output. Raises BackendError when check=True fails."""
    started = time.time()
    try:
        proc = subprocess.run(
            list(cmd), capture_output=True, timeout=timeout, input=input_bytes,
            env={**os.environ, **(env or {})}, cwd=cwd,
        )
    except FileNotFoundError as exc:
        raise BackendError(f"command not found: {cmd[0]}", detail={"cmd": list(cmd)}) from exc
    except subprocess.TimeoutExpired as exc:
        raise MobileLabError(
            f"command timed out after {timeout}s: {' '.join(cmd)}",
            code="timeout", status=504, detail={"cmd": list(cmd)},
        ) from exc
    proc.elapsed = round(time.time() - started, 3)  # type: ignore[attr-defined]
    if check and proc.returncode != 0:
        err = (proc.stderr or proc.stdout or b"")
        if isinstance(err, bytes):
            err = err.decode("utf-8", "replace")
        raise BackendError(
            f"command failed ({proc.returncode}): {' '.join(cmd)}: {err.strip()[:800]}",
            detail={"cmd": list(cmd), "returncode": proc.returncode,
                    "stderr": err.strip()[:4000]},
        )
    return proc


def run_text(cmd: Sequence[str], **kwargs) -> str:
    proc = run(cmd, check=True, **kwargs)
    out = proc.stdout
    return out.decode("utf-8", "replace") if isinstance(out, bytes) else (out or "")


def free_port(start: int = 3200, end: int = 3999) -> int:
    for port in range(start, end):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise MobileLabError("no free TCP port in range", code="no_free_port", status=503)


def which(name: str) -> Optional[str]:
    return shutil.which(name)


def wait_for(predicate, *, timeout: float, interval: float = 0.5,
             what: str = "condition") -> Any:
    deadline = time.time() + timeout
    last_err: Optional[BaseException] = None
    while time.time() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except BaseException as exc:  # noqa: BLE001 - predicate failures are retried
            last_err = exc
        time.sleep(interval)
    detail = f" (last error: {last_err})" if last_err else ""
    raise MobileLabError(f"timed out after {timeout}s waiting for {what}{detail}",
                         code="timeout", status=504)


class HttpClient:
    """Minimal JSON HTTP client used to talk to serve-sim locally and to the
    MobileLab daemon from the CLI/MCP."""

    def __init__(self, base_url: str, token: Optional[str] = None, timeout: float = 60.0):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": "mobilelab"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        headers.update(extra or {})
        return headers

    def request(self, method: str, path: str, *, body: Any = None,
                timeout: Optional[float] = None,
                extra_headers: Optional[Dict[str, str]] = None) -> Tuple[int, bytes, Dict[str, str]]:
        url = self.base_url + path
        data = None
        headers = self._headers(extra_headers)
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            return exc.code, payload, dict(exc.headers or {})
        except urllib.error.URLError as exc:
            raise MobileLabError(f"cannot reach {url}: {exc.reason}",
                                 code="connection_failed", status=502) from exc
        except (TimeoutError, OSError) as exc:
            # socket timeouts are not URLError: without this they escape as raw
            # exceptions and can kill a session mid-preparation.
            raise MobileLabError(f"request to {url} failed: {exc}",
                                 code="timeout", status=504) from exc

    def json(self, method: str, path: str, **kwargs) -> Any:
        status, payload, _ = self.request(method, path, **kwargs)
        try:
            parsed = json.loads(payload.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            parsed = {"error": "invalid_response", "message": payload[:400].decode("utf-8", "replace")}
        if status >= 400:
            raise MobileLabError(
                parsed.get("message", f"HTTP {status}"),
                code=parsed.get("error", "http_error"), status=status,
                detail=parsed.get("detail"),
            )
        return parsed

    def get_bytes(self, path: str, *, timeout: Optional[float] = None) -> bytes:
        status, payload, _ = self.request("GET", path, timeout=timeout)
        if status >= 400:
            raise MobileLabError(f"HTTP {status} for {path}", code="http_error", status=status)
        return payload


def read_json_file(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def write_json_file(path: str, payload: Any) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
    os.replace(tmp, path)


def tail_file(path: str, limit: int = 20000) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - limit))
            return fh.read().decode("utf-8", "replace")
    except (OSError, ValueError):
        return ""


def parse_duration(value: Any, default: float) -> float:
    """'30m', '90s', '2h', 45 → seconds."""
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().lower()
    units = {"s": 1, "m": 60, "h": 3600}
    if text and text[-1] in units:
        try:
            return float(text[:-1]) * units[text[-1]]
        except ValueError as exc:
            raise MobileLabError(f"invalid duration: {value!r}", code="bad_request",
                                 status=400) from exc
    try:
        return float(text)
    except ValueError as exc:
        raise MobileLabError(f"invalid duration: {value!r}", code="bad_request",
                             status=400) from exc


def split_csv(value: Optional[str]) -> List[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]

def new_token(length: int = 32) -> str:
    """A bearer token that is safe to pass as a command-line argument.

    `token_urlsafe` draws from an alphabet that includes "-", so roughly one in
    sixty-four tokens starts with a dash — and `--token -iBb...` makes argparse
    answer "expected one argument" while the session simply never starts.
    """
    return "ml_" + secrets.token_hex(length // 2)
