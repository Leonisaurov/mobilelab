"""The MobileLab control plane.

One process, one bearer token, one authenticated HTTP surface, N sessions. It
runs on the CI runner next to the devices; every client (CLI, MCP server, web
UI, other agents) speaks the same small JSON API. Nothing else on the runner is
reachable from outside: serve-sim and adb stay on loopback.

Design notes worth keeping in mind when extending this file:

* A session owns exactly one backend instance and one lock. Ops on the same
  session are serialized, because adb/HID ordering matters.
* ``prepare()`` runs in its own thread so ``POST /v1/sessions`` can answer
  immediately; clients poll ``GET /v1/sessions/{id}`` or pass ``?wait=``.
* Every op returns real data or raises a typed error. There is no path where a
  failed device action is reported as success.
"""

from __future__ import annotations

import json
import hashlib
import mimetypes
import os
import re
import secrets
import threading
import time
import traceback
import urllib.parse
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

from . import __version__
from .android import AndroidBackend
from .base import ALL_OPS, DAEMON_OPS, Backend, SessionConfig
from .errors import (BadRequest, Conflict, Forbidden, MobileLabError, NotFound,
                     Unauthorized, UnsupportedOperation)
from .ios import IOSBackend
from .util import new_token, Log, parse_duration, tail_file, write_json_file

BACKENDS = {"ios": IOSBackend, "android": AndroidBackend}

OPS_REQUIREMENTS: Dict[str, Tuple[str, ...]] = {
    "tap": (),          # x,y or ref
    "swipe": ("x1", "y1", "x2", "y2"),
    "type_text": ("text",),
    "press_key": (),
    "rotate": (),
    "install_app": ("path",),
    "uninstall_app": ("bundle_id",),
    "launch_app": ("bundle_id",),
    "terminate_app": ("bundle_id",),
    "open_url": ("url",),
    "get_logs": (),
    "screenshot": (),
    "get_ui_tree": (),
    "wait_for_element": (),
    "wait_for_idle": (),
    "start_recording": (),
    "stop_recording": (),
    "restart_device": (),
    "reset_device": (),
    "start_device": (),
    "stop_device": (),
    "get_device_info": (),
    "list_apps": (),
}

AUTH_FAILURE_LIMIT = 10
AUTH_FAILURE_WINDOW = 60.0


@dataclass
class Session:
    platform: str
    cfg: SessionConfig
    artifact_dir: str
    token_prefix: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = "creating"
    error: Optional[Dict[str, Any]] = None
    created_at: float = field(default_factory=time.time)
    ready_at: Optional[float] = None
    last_activity: float = field(default_factory=time.time)
    metrics: Dict[str, Any] = field(default_factory=lambda: {
        "ops": 0, "frames_served": 0, "stream_clients": 0, "errors": 0,
        "op_seconds": {}})
    lock: threading.Lock = field(default_factory=threading.Lock)
    backend: Optional[Backend] = None
    thread: Optional[threading.Thread] = None
    log: Optional[Log] = None

    @property
    def expires_at(self) -> float:
        return self.created_at + self.cfg.ttl

    @property
    def remaining(self) -> float:
        return max(0.0, self.expires_at - time.time())

    def public(self) -> Dict[str, Any]:
        backend = self.backend
        info = backend.info if backend else {}
        return {
            "id": self.id,
            "platform": self.platform,
            "status": self.status,
            "device": self.cfg.device,
            "runtime": self.cfg.runtime,
            "api_level": self.cfg.api_level,
            "created_at": round(self.created_at, 3),
            "ready_at": round(self.ready_at, 3) if self.ready_at else None,
            "expires_at": round(self.expires_at, 3),
            "remaining_seconds": round(self.remaining, 1),
            "idle_timeout": self.cfg.idle_timeout,
            "info": info,
            "error": self.error,
            "metrics": self.metrics,
            "artifacts": self.artifact_names(),
            "capabilities": backend.capabilities() if backend else {},
        }

    def artifact_names(self) -> List[str]:
        try:
            return sorted(f for f in os.listdir(self.artifact_dir)
                          if os.path.isfile(os.path.join(self.artifact_dir, f)))
        except OSError:
            return []

    def log_path(self) -> str:
        return os.path.join(self.artifact_dir, "session.log")

    def artifact_path(self, name: str) -> str:
        return os.path.join(self.artifact_dir, name)


class SessionManager:
    def __init__(self, root: str, log: Log):
        self.root = root
        self.log = log
        self.sessions: Dict[str, Session] = {}
        self.lock = threading.RLock()
        os.makedirs(root, exist_ok=True)

    def create(self, payload: Dict[str, Any]) -> Session:
        platform = (payload.get("platform") or "").lower()
        if platform not in BACKENDS:
            raise BadRequest(f"platform must be one of {sorted(BACKENDS)}")
        if payload.get("ttl") is not None and isinstance(payload.get("ttl"), str) and not re.match(r"^[\d.]+[smh]?$", payload["ttl"]):
            raise BadRequest("invalid ttl")
        cfg = SessionConfig(
            platform=platform,
            device=payload.get("device"),
            runtime=payload.get("runtime"),
            api_level=payload.get("api_level"),
            arch=payload.get("arch"),
            ttl=parse_duration(payload.get("ttl_seconds", payload.get("ttl")), 3600.0),
            idle_timeout=parse_duration(payload.get("idle_timeout"), 0.0),
            max_fps=float(payload.get("max_fps", 12)),
            codec=str(payload.get("codec", "h264")),
            headless=bool(payload.get("headless", True)),
            streaming=bool(payload.get("streaming", True)),
            recording=bool(payload.get("recording", False)),
            app=payload.get("app"),
            bundle_id=payload.get("bundle_id"),
            memory_mb=payload.get("memory_mb"),
            extra={k: v for k, v in payload.items()
                   if k not in {"platform", "ttl", "ttl_seconds", "idle_timeout"}},
        )
        if cfg.ttl < 30:
            raise BadRequest("ttl must be at least 30 seconds")
        sid = uuid.uuid4().hex[:12]
        artifact_dir = os.path.join(self.root, f"{platform}-{sid}")
        os.makedirs(artifact_dir, exist_ok=True)
        session = Session(platform=platform, cfg=cfg, artifact_dir=artifact_dir,
                          token_prefix=sid, id=sid)
        session.log = Log(session.log_path(), echo=True)
        backend_cls = BACKENDS[platform]
        session.backend = backend_cls(cfg, session.log, artifact_dir)
        with self.lock:
            self.sessions[session.id] = session
        session.thread = threading.Thread(target=self._prepare, args=(session,),
                                          name=f"session-{session.id}", daemon=True)
        session.thread.start()
        return session

    def _prepare(self, session: Session) -> None:
        try:
            session.status = "booting"
            assert session.backend is not None and session.log is not None
            session.log(f"preparing {session.platform} session {session.id}")
            session.backend.prepare()
            session.status = "ready"
            session.ready_at = time.time()
            session.last_activity = time.time()
            session.log(f"session {session.id} ready")
        except MobileLabError as exc:
            session.status = "failed"
            session.error = exc.to_dict()
            if session.log:
                session.log(f"session {session.id} failed: {exc.message}")
        except Exception as exc:  # noqa: BLE001 - unexpected backend crash
            session.status = "failed"
            session.error = {"error": "internal_error", "message": str(exc),
                             "traceback": traceback.format_exc()[-4000:]}
            if session.log:
                session.log(f"session {session.id} crashed: {exc}\n{traceback.format_exc()}")

    def get(self, sid: str) -> Session:
        with self.lock:
            session = self.sessions.get(sid)
        if not session:
            raise NotFound(f"session {sid} not found")
        return session

    def stop(self, sid: str) -> Dict[str, Any]:
        session = self.get(sid)
        self._stop_session(session, "requested")
        return session.public()


    def _stop_session(self, session: Session, reason: str) -> None:
        with session.lock:
            was_failed = session.status == "failed"
            if session.status in ("stopped", "stopping"):
                return
            if was_failed:
                # still tear down, but keep the failure visible
                session.status = "stopping"
            else:
                session.status = "stopping"
            if session.backend:
                try:
                    session.backend.close()
                except Exception as exc:  # noqa: BLE001 - teardown must not raise
                    if session.log:
                        session.log(f"teardown error: {exc}")
            session.status = "failed" if was_failed else "stopped"
            # the session's bearer token dies with it
            if session.log:
                session.log(f"session stopped ({reason})")
        self._write_session_summary(session, reason)

    def _write_session_summary(self, session: Session, reason: str) -> None:
        try:
            if session.log:
                session.log(f"summary written for {session.id} ({reason})")
            payload = session.public()
            payload["stop_reason"] = reason
            write_json_file(os.path.join(session.artifact_dir, "session.json"), payload)
        except OSError:
            pass

    def reap(self) -> None:
        now = time.time()
        with self.lock:
            sessions = list(self.sessions.values())
        for session in sessions:
            if session.status in ("stopped", "failed"):
                continue
            expired = now > session.expires_at
            idle = (session.cfg.idle_timeout > 0
                    and session.status == "ready"
                    and now - session.last_activity > session.cfg.idle_timeout)
            if expired or idle:
                reason = "ttl" if expired else "idle"
                if session.log:
                    session.log(f"{reason} limit reached; stopping session")
                try:
                    self._stop_session(session, reason)
                except Exception as exc:  # noqa: BLE001
                    if session.log:
                        session.log(f"reaper could not stop session: {exc}")

    def shutdown(self) -> None:
        with self.lock:
            sessions = list(self.sessions.values())
        for session in sessions:
            try:
                self._stop_session(session, "daemon_shutdown")
            except Exception:  # noqa: BLE001
                pass


class Handler(BaseHTTPRequestHandler):
    server_version = f"mobilelab/{__version__}"
    protocol_version = "HTTP/1.1"

    # injected by Daemon
    daemon: "Daemon"

    # ── plumbing ────────────────────────────────────────────────────────────
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002,A003
        if self.daemon.verbose:
            print(f"[http] {self.address_string()} {format % args}", flush=True)

    def _send(self, status: int, body: bytes, content_type: str = "application/json",
              extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: Any) -> None:
        self._send(status, json.dumps(payload).encode(), "application/json")

    def _error(self, exc: MobileLabError) -> None:
        body = exc.to_dict()
        extra = {}
        if isinstance(exc, Unauthorized):
            extra["WWW-Authenticate"] = 'Bearer realm="mobilelab"'
        self._send(exc.status, json.dumps(body).encode(), "application/json", extra)

    def _read_body(self, limit: int = 1 << 20) -> Any:
        length = int(self.headers.get("Content-Length") or 0)
        if length > limit:
            raise BadRequest(f"request body over {limit} bytes")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype == "application/json":
            try:
                return json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise BadRequest(f"body is not valid JSON: {exc}")
        return {"__raw__": raw}

    # ── auth ────────────────────────────────────────────────────────────────
    def _cookie_token(self) -> Optional[str]:
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            name, _, value = part.strip().partition("=")
            if name == "ml_token":
                return urllib.parse.unquote(value)
        return None

    def _check_auth(self, *, allow_query: bool = False) -> Tuple[str, Optional[str]]:
        """Authenticate and return ("admin", None) or ("session", session_id)."""
        d = self.daemon
        presented = None
        header = self.headers.get("Authorization") or ""
        if header.lower().startswith("bearer "):
            presented = header[7:].strip()
        elif self._cookie_token():
            presented = self._cookie_token()
        elif allow_query:
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            presented = (query.get("token") or [None])[0]
        role = d.role_for(presented)
        if role is None:
            d.record_auth(False)
            raise Unauthorized("missing or invalid token")
        d.record_auth(True)
        self.role = role[0]
        self.session_scope = role[1]
        return role

    # ── routing ─────────────────────────────────────────────────────────────
    def do_GET(self) -> None:  # noqa: N802
        try:
            self._route("GET")
        except MobileLabError as exc:
            self._error(exc)
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"error": "internal_error", "message": str(exc),
                             "traceback": traceback.format_exc()[-3000:]})

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        try:
            self._route("POST")
        except MobileLabError as exc:
            self._error(exc)
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"error": "internal_error", "message": str(exc),
                             "traceback": traceback.format_exc()[-3000:]})

    def do_DELETE(self) -> None:  # noqa: N802
        try:
            self._route("DELETE")
        except MobileLabError as exc:
            self._error(exc)
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"error": "internal_error", "message": str(exc)})

    def _route(self, method: str) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        d = self.daemon

        if path == "/v1/health":
            self._json(200, {"ok": True, "service": "mobilelab", "version": __version__,
                             "sessions": len(d.manager.sessions),
                             "tunnel": d.tunnel.public_url if d.tunnel else None})
            return

        if path == "/" or path == "/index.html":
            if not self._has_token():
                self._send(200, d.web.bootstrap_page(), "text/html; charset=utf-8")
                return
            self._send(200, d.web.asset("index.html"), "text/html; charset=utf-8")
            return
        if path.startswith("/static/"):
            name = path[len("/static/"):]
            asset = d.web.asset(name)
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            self._send(200, asset, ctype + ("; charset=utf-8" if ctype.startswith("text/") or "javascript" in ctype else ""))
            return

        if path == "/v1/auth" and method == "POST":
            body = self._read_body()
            token = body.get("token") if isinstance(body, dict) else None
            if not token or not secrets.compare_digest(str(token), d.token):
                d.record_auth(False)
                raise Unauthorized("invalid token")
            d.record_auth(True)
            cookie = f"ml_token={urllib.parse.quote(d.token)}; Path=/; HttpOnly; SameSite=Strict" + \
                     ("; Secure" if d.public_origin and d.public_origin.startswith("https") else "")
            self._send(200, b'{"ok":true}', "application/json", {"Set-Cookie": cookie})
            return

        # everything below requires auth
        self._check_auth(allow_query=method == "GET")

        if path == "/v1/capabilities":
            self._json(200, {"operations": list(ALL_OPS), "daemon_operations": list(DAEMON_OPS),
                             "backends": {name: cls.__name__ for name, cls in BACKENDS.items()},
                             "version": __version__})
            return

        if path == "/v1/runtimes":
            platform = (query.get("platform") or ["ios"])[0]
            self._json(200, {"runtimes": d.runtimes(platform)})
            return

        if path == "/v1/devices":
            platform = (query.get("platform") or ["ios"])[0]
            self._json(200, {"devices": d.devices(platform)})
            return

        if path == "/v1/sessions":
            if method == "POST":
                self._require_admin()
                body = self._read_body()
                if not isinstance(body, dict):
                    raise BadRequest("body must be a JSON object")
                session = d.manager.create(body)
                session_token = d.mint_session_token(session.id)
                wait = float((query.get("wait") or [0])[0] or 0)
                if wait > 0:
                    deadline = time.time() + min(wait, 900)
                    while time.time() < deadline and session.status in ("creating", "booting"):
                        time.sleep(0.5)
                self._json(202 if session.status in ("creating", "booting") else 201,
                           {"session": session.public(), "session_token": session_token})
                return
            if self.role == "session":
                own = d.manager.get(self.session_scope or "")
                self._json(200, {"sessions": [own.public()]})
                return
            self._json(200, {"sessions": [s.public() for s in d.manager.sessions.values()]})
            return

        if path == "/v1/connection":
            self._json(200, d.connection_info())
            return

        match = re.match(r"^/v1/sessions/([0-9a-f]{6,32})(/.*)?$", path)
        if not match:
            raise NotFound(f"no route for {path}")
        sid, rest = match.group(1), match.group(2) or ""
        self._require_scope(sid)
        session = d.manager.get(sid)

        if rest == "" and method == "GET":
            self._json(200, {"session": session.public()})
            return
        if rest == "" and method == "DELETE":
            self._json(200, {"session": d.stop_session(sid)})
            return
        if rest == "/ops":
            if method == "GET":
                if not session.backend:
                    raise Conflict("session backend not initialised")
                self._json(200, {"operations": session.backend.capabilities()})
                return
            body = self._read_body()
            self._json(200, d.run_op(session, body))
            return
        if rest == "/stream.probe" and method == "GET":
            self._json(200, d.probe_stream(session, float((query.get("seconds") or ["4"])[0])))
            return
        if rest == "/stream.mjpeg" and method == "GET":
            d.relay_stream(session, self, fps=float((query.get("fps") or [session.cfg.max_fps])[0]))
            return
        if rest == "/stream.buffer" and method == "GET":
            fps = float((query.get("fps") or [8])[0])
            size = int((query.get("size") or [960])[0])
            quality = float((query.get("quality") or [0.6])[0])
            stream = getattr(session.backend, "stream_small_frames", None)
            if stream is None:
                raise UnsupportedOperation("get_stream", session.platform,
                                           "this backend has no rolling-buffer stream")
            d.relay_stream(session, self, fps=fps, note=f"buffer {size}px",
                           source=lambda: stream(fps=fps, size=size, quality=quality))
            return

        if rest == "/stream.avcc" and method == "GET":
            d.relay_avcc(session, self)
            return
        if rest == "/thumb.jpg" and method == "GET":
            payload = d.thumbnail(session)
            self._send(200, payload, "image/png")
            return
        if rest == "/artifacts":
            if method == "GET":
                self._json(200, {"artifacts": session.artifact_names()})
                return
            raise BadRequest("use POST /v1/sessions/{id}/artifacts/{name} to upload")
        if rest.startswith("/artifacts/"):
            name = os.path.basename(urllib.parse.unquote(rest[len("/artifacts/"):]))
            if method == "POST":
                self._store_upload(session, name)
                return
            full = session.artifact_path(name)
            if not os.path.isfile(full):
                raise NotFound(f"artifact {name} not found")
            with open(full, "rb") as fh:
                payload = fh.read()
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            self._send(200, payload, ctype)
            return
        if rest == "/logs":
            limit = int((query.get("limit") or ["200"])[0])
            lines = tail_file(session.log_path(), 200000).splitlines()[-limit:]
            self._json(200, {"lines": lines})
            return
        if rest == "/log" and method == "GET":
            self._send(200, tail_file(session.log_path(), 200000).encode(), "text/plain; charset=utf-8")
            return

        raise NotFound(f"no route for {path}{rest}")

    def _require_scope(self, session_id: str) -> None:
        """A session token may only touch its own session."""
        if self.role == "session" and self.session_scope != session_id:
            raise Forbidden("this token belongs to another session")

    def _require_admin(self) -> None:
        if self.role != "admin":
            raise Forbidden("this operation needs the control token")

    def _has_token(self) -> bool:
        for value in (self.headers.get("Authorization"), self._cookie_token()):
            if not value:
                continue
            token = value[7:].strip() if value.lower().startswith("bearer ") else value
            if secrets.compare_digest(token, self.daemon.token):
                return True
        return False

    def _store_upload(self, session: Session, name: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", name):
            raise BadRequest("artifact name must match [A-Za-z0-9._-]{1,120}")
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            raise BadRequest("empty upload")
        if length > self.daemon.max_upload:
            raise BadRequest(f"upload over {self.daemon.max_upload} bytes")
        target = session.artifact_path(name)
        remaining = length
        with open(target, "wb") as fh:
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                fh.write(chunk)
                remaining -= len(chunk)
        if remaining > 0:
            raise BadRequest("upload ended early")
        session.last_activity = time.time()
        self._json(201, {"artifact": name, "bytes": length, "path": target})


class Daemon:
    def __init__(self, *, bind: str = "127.0.0.1", port: int = 8787, root: str = "./runs",
                 token: Optional[str] = None, verbose: bool = False,
                 public_origin: Optional[str] = None, max_upload: int = 512 * 1024 * 1024):
        self.bind = bind
        self.port = port
        #: Control token: may create/stop sessions. Treat as an admin credential.
        self.token = token or new_token()
        #: Per-session bearer tokens: full device control for exactly one session,
        #: minted when the session is created and revoked when it is torn down.
        self.session_tokens: Dict[str, str] = {}
        self._tokens_lock = threading.Lock()
        self.verbose = verbose
        self.public_origin = public_origin
        self.max_upload = max_upload
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)
        self.log = Log(os.path.join(self.root, "daemon.log"), echo=True)
        self.manager = SessionManager(self.root, self.log)
        self.web = WebAssets()
        self.tunnel: Optional[Any] = None
        self._auth_lock = threading.Lock()
        self._auth_failures: List[float] = []
        self._auth_ok = 0
        self._auth_failed = 0
        self._auth_warned_at = 0.0
        self._stop = threading.Event()
        self.httpd: Optional[ThreadingHTTPServer] = None

    # ── auth bookkeeping ────────────────────────────────────────────────────
    # ── token registry ──────────────────────────────────────────────────────
    def mint_session_token(self, session_id: str) -> str:
        token = new_token()
        with self._tokens_lock:
            self.session_tokens[session_id] = token
        return token

    def revoke_session_token(self, session_id: str) -> None:
        with self._tokens_lock:
            self.session_tokens.pop(session_id, None)

    def role_for(self, presented: Optional[str]) -> Optional[Tuple[str, Optional[str]]]:
        """Return ("admin", None) or ("session", session_id) for a token."""
        if not presented:
            return None
        if secrets.compare_digest(presented, self.token):
            return ("admin", None)
        with self._tokens_lock:
            for sid, token in self.session_tokens.items():
                if secrets.compare_digest(presented, token):
                    return ("session", sid)
        return None

    def record_auth(self, ok: bool) -> None:
        with self._auth_lock:
            if ok:
                self._auth_ok += 1
                return
            now = time.time()
            self._auth_failures = [t for t in self._auth_failures if now - t < AUTH_FAILURE_WINDOW]
            self._auth_failures.append(now)
            self._auth_failed += 1
            # One line per window, not one per request: a public hostname gets
            # scanned constantly and the log must stay readable.
            if len(self._auth_failures) > AUTH_FAILURE_LIMIT and now - self._auth_warned_at > AUTH_FAILURE_WINDOW:
                self._auth_warned_at = now
                self.log(f"WARNING: {len(self._auth_failures)} rejected auth attempts in "
                         f"{AUTH_FAILURE_WINDOW:.0f}s (normal for a public endpoint; "
                         f"total {self._auth_failed})")

    def auth_stats(self) -> Dict[str, Any]:
        with self._auth_lock:
            return {"ok": self._auth_ok, "failed": self._auth_failed}

    # ── devices ─────────────────────────────────────────────────────────────
    def _probe_backend(self, platform: str):
        cls = BACKENDS[platform]
        cfg = SessionConfig(platform=platform)
        tmp = os.path.join(self.root, "_probe")
        os.makedirs(tmp, exist_ok=True)
        return cls(cfg, Log(echo=False), tmp)

    def runtimes(self, platform: str) -> List[Dict[str, Any]]:
        if platform not in BACKENDS:
            raise BadRequest(f"unknown platform {platform!r}")
        backend = self._probe_backend(platform)
        if platform == "ios":
            return backend.runtimes()
        return backend.system_images()

    def devices(self, platform: str) -> List[Dict[str, Any]]:
        if platform not in BACKENDS:
            raise BadRequest(f"unknown platform {platform!r}")
        backend = self._probe_backend(platform)
        return backend.devices()

    # ── ops ─────────────────────────────────────────────────────────────────
    def run_op(self, session: Session, body: Any) -> Dict[str, Any]:
        if not isinstance(body, dict):
            raise BadRequest("body must be a JSON object")
        op = body.get("op")
        args = body.get("args") or {}
        if not isinstance(op, str) or not isinstance(args, dict):
            raise BadRequest("need {'op': str, 'args': {...}}")
        if session.status == "failed":
            raise Conflict("session failed during boot", detail=session.error or {})
        if session.status != "ready":
            raise Conflict(f"session is {session.status}", detail={"status": session.status})
        backend = session.backend
        assert backend is not None
        if op in DAEMON_OPS:
            if op == "get_session_status":
                return {"session": session.public()}
            raise BadRequest(f"{op} is a daemon-level operation; use the session endpoints")
        if op not in ALL_OPS:
            raise BadRequest(f"unknown operation {op!r}")
        if op not in backend.SUPPORTED:
            raise UnsupportedOperation(op, session.platform,
                                       f"backend does not implement {op} on this platform")
        required = OPS_REQUIREMENTS.get(op)
        if required is None:
            raise BadRequest(f"operation {op!r} is not dispatchable")
        if op == "tap" and not args.get("ref") and ("x" not in args or "y" not in args):
            raise BadRequest("tap needs x and y, or a ref")
        for field_name in required:
            if field_name not in args:
                raise BadRequest(f"{op} requires '{field_name}'")
        if not hasattr(backend, op):
            raise UnsupportedOperation(op, session.platform, "backend has no handler")
        session.last_activity = time.time()
        started = time.time()
        with session.lock:
            try:
                result = getattr(backend, op)(args)
            except MobileLabError:
                session.metrics["errors"] += 1
                raise
            except Exception as exc:  # noqa: BLE001
                session.metrics["errors"] += 1
                raise MobileLabError(f"{op} crashed: {exc}", code="op_failed", status=500,
                                     detail={"traceback": traceback.format_exc()[-3000:]}) from exc
        elapsed = round(time.time() - started, 3)
        session.metrics["ops"] += 1
        bucket = session.metrics["op_seconds"]
        bucket[op] = bucket.get(op, 0) + elapsed
        return {"op": op, "result": result, "seconds": elapsed}

    # ── streaming ───────────────────────────────────────────────────────────
    def relay_stream(self, session: Session, handler: Handler, fps: float,
                     source=None, note: str = "mjpeg") -> None:
        """Relay device frames to one browser.

        Three properties make this feel fast rather than merely work:

        * every frame is flushed, so a frame leaves the process the moment it is
          written instead of sitting in the socket buffer;
        * identical consecutive frames are dropped, so a static screen costs
          ~nothing while an animated one runs at full rate — the client can ask
          for a high ceiling without paying for it when nothing moves;
        * a broken upstream read (serve-sim closing the socket) reattaches
          instead of ending the stream.
        """
        if session.status != "ready":
            raise Conflict(f"session is {session.status}")
        backend = session.backend
        assert backend is not None
        handler.send_response(200)
        handler.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        handler.send_header("Cache-Control", "no-store, no-transform")
        handler.send_header("Connection", "close")
        handler.send_header("X-Accel-Buffering", "no")  # nginx: hand frames straight through
        handler.end_headers()
        session.metrics["stream_clients"] += 1
        self.log(f"stream client attached ({note}, fps<={fps})")
        interval = 1.0 / max(0.5, min(fps, 30.0))
        refresh_after = 10.0    # resend an unchanged frame this often so proxies stay alive
        last_sent = 0.0
        last_pull = 0.0
        last_digest = ""
        attempts = 0
        try:
            while attempts < 5:
                try:
                    frames = source() if source is not None else backend.stream_frames()
                    for frame in frames:
                        now = time.time()
                        # Do NOT throttle by sleeping here: serve-sim serves the
                        # framebuffer and the HID channel from one loop, so a
                        # stalled reader blocks input (a swipe went from 9.8s to
                        # 18s). Drain at full speed and drop what we cannot use.
                        last_pull = now
                        payload = frame.payload
                        digest = hashlib.blake2b(payload, digest_size=16).hexdigest()
                        if digest == last_digest and (now - last_sent) < refresh_after:
                            session.metrics["frames_skipped"] = session.metrics.get("frames_skipped", 0) + 1
                            continue
                        header = (f"--frame\r\nContent-Type: {frame.content_type}\r\n"
                                  f"Content-Length: {len(payload)}\r\n\r\n").encode()
                        handler.wfile.write(header)
                        handler.wfile.write(payload)
                        handler.wfile.write(b"\r\n")
                        handler.wfile.flush()
                        last_sent = now
                        last_digest = digest
                        session.metrics["frames_served"] += 1
                        session.metrics["bytes_served"] = session.metrics.get("bytes_served", 0) + len(payload)
                        session.last_activity = max(session.last_activity, now)
                    break  # upstream closed cleanly: nothing left to relay
                except (BrokenPipeError, ConnectionResetError):
                    break  # the browser went away, which is normal
                except Exception as exc:  # noqa: BLE001
                    attempts += 1
                    session.metrics["stream_errors"] = session.metrics.get("stream_errors", 0) + 1
                    self.log(f"stream relay interrupted ({type(exc).__name__}: {exc}); "
                             f"reattaching {attempts}/5")
                    if not self._client_alive(handler):
                        break
                    time.sleep(min(1.0, 0.15 * attempts))
        finally:
            session.metrics["stream_clients"] = max(0, session.metrics["stream_clients"] - 1)
            handler.close_connection = True

    @staticmethod
    def _client_alive(handler: Handler) -> bool:
        """Cheap liveness check: a closed socket must not keep a relay looping."""
        try:
            return not handler.wfile.closed
        except Exception:  # noqa: BLE001
            return False

    def relay_avcc(self, session: Session, handler: Handler) -> None:
        """Pass serve-sim's H.264 chunks through untouched.

        No re-framing and no hashing here: the browser's VideoDecoder needs the
        exact bytes, and the encoder already shrinks a 334 KB JPEG frame to a few
        kilobytes. If the platform has no AVCC endpoint this raises
        UnsupportedOperation, which the client turns into a MJPEG fallback.
        """
        if session.status != "ready":
            raise Conflict(f"session is {session.status}")
        backend = session.backend
        assert backend is not None
        stream = getattr(backend, "stream_avcc", None)
        if stream is None:
            raise UnsupportedOperation("get_stream", session.platform,
                                       "this backend has no AVCC stream")
        chunks = stream()  # must raise here, before a 200 is committed
        handler.send_response(200)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Cache-Control", "no-store, no-transform")
        handler.send_header("Connection", "close")
        handler.send_header("X-Accel-Buffering", "no")
        handler.end_headers()
        session.metrics["stream_clients"] += 1
        # Do not log `note`/`fps` here: this path takes neither, and referencing them
        # raised NameError after the headers were queued, so every H.264 client got a
        # closed socket instead of a stream (measured: http_status 0, 0 bytes).
        self.log("avcc client attached")
        session.metrics["avcc_clients"] = session.metrics.get("avcc_clients", 0) + 1
        try:
            for chunk in chunks:      # iterate the generator we created, not a new one
                handler.wfile.write(chunk)
                handler.wfile.flush()
                session.metrics["bytes_served"] = session.metrics.get("bytes_served", 0) + len(chunk)
                session.last_activity = time.time()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            session.metrics["stream_errors"] = session.metrics.get("stream_errors", 0) + 1
            self.log(f"avcc relay error: {type(exc).__name__}: {exc}")
        finally:
            session.metrics["stream_clients"] = max(0, session.metrics["stream_clients"] - 1)
            handler.close_connection = True

    def _revoke(self, session_id: str) -> None:
        with self._tokens_lock:
            self.session_tokens.pop(session_id, None)

    def stop_session(self, sid: str) -> Dict[str, Any]:
        """Stop a session and drop its bearer token in the same step."""
        public = self.manager.stop(sid)
        self._revoke(sid)
        return public

    def _prune_tokens(self) -> None:
        """Invariant: a token exists only while its session is alive."""
        alive = {s.id for s in self.manager.sessions.values()
                 if s.status in ("creating", "booting", "ready", "stopping")}
        with self._tokens_lock:
            for sid in list(self.session_tokens):
                if sid not in alive:
                    self.session_tokens.pop(sid, None)

    def probe_stream(self, session: Session, seconds: float = 4.0) -> Dict[str, Any]:
        """Bounded read of the device stream — tells a real relay from a silent one."""
        backend = session.backend
        if not backend or session.status != "ready":
            raise Conflict(f"session is {session.status}")
        started = time.time()
        deadline = started + max(0.5, min(seconds, 20.0))
        frames = 0
        total = 0
        first_frame_at: Optional[float] = None
        content_type = None
        sample = b""
        try:
            for frame in backend.stream_frames():
                frames += 1
                total += len(frame.payload)
                content_type = frame.content_type
                if len(sample) < 120:
                    sample += frame.payload[:120]
                if first_frame_at is None:
                    first_frame_at = time.time()
                if time.time() >= deadline:
                    break
        except MobileLabError as exc:
            return {"frames": frames, "bytes": total, "error": exc.message,
                    "seconds": round(time.time() - started, 2)}
        return {
            "frames": frames,
            "bytes": total,
            "content_type": content_type,
            "first_frame_seconds": round(first_frame_at - started, 2) if first_frame_at else None,
            "seconds": round(time.time() - started, 2),
            "avg_fps": round(frames / max(0.001, time.time() - started), 2),
            "sample_hex": sample[:80].hex(),
        }

    def thumbnail(self, session: Session) -> bytes:
        backend = session.backend
        if not backend or session.status != "ready":
            raise Conflict(f"session is {session.status}")
        result = getattr(backend, "screenshot")({"name": "thumb.png"})
        with open(result["path"], "rb") as fh:
            payload = fh.read()
        if not payload.startswith(b"\x89PNG"):
            raise Conflict("thumbnail capture did not return a PNG")
        return payload

    # ── connection info ─────────────────────────────────────────────────────
    def connection_info(self) -> Dict[str, Any]:
        return {
            "base_url": self.public_origin or f"http://{self.bind}:{self.port}",
            "token": self.token,
            "expires_at": max((s.expires_at for s in self.manager.sessions.values()), default=0),
            "sessions": [{"id": s.id, "platform": s.platform, "status": s.status}
                         for s in self.manager.sessions.values()],
            "auth": self.auth_stats(),
        }

    # ── server loop ─────────────────────────────────────────────────────────
    def serve(self) -> None:
        daemon = self

        class Bound(Handler):
            pass

        Bound.daemon = daemon  # type: ignore[attr-defined]
        self.httpd = ThreadingHTTPServer((self.bind, self.port), Bound)
        self.httpd.daemon_threads = True
        self.log(f"MobileLab daemon listening on http://{self.bind}:{self.port}")

        def reaper() -> None:
            while not self._stop.is_set():
                try:
                    self.manager.reap()
                    self._prune_tokens()
                except Exception as exc:  # noqa: BLE001
                    self.log(f"reaper error: {exc}")
                self._stop.wait(5.0)
        threading.Thread(target=reaper, name="reaper", daemon=True).start()
        try:
            self.httpd.serve_forever(poll_interval=0.5)
        finally:
            self.manager.shutdown()

    def stop(self) -> None:
        self._stop.set()
        if self.httpd:
            self.httpd.shutdown()


class WebAssets:
    """Serves the bundled UI; falls back to a plain 404 if assets are missing."""

    def __init__(self) -> None:
        self.root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

    def asset(self, name: str) -> bytes:
        safe = os.path.basename(name)
        path = os.path.join(self.root, safe)
        if not os.path.isfile(path):
            raise NotFound(f"asset {safe} not found")
        with open(path, "rb") as fh:
            return fh.read()

    def bootstrap_page(self) -> bytes:
        """Token gate.

        Two lessons are baked in here:
        * the submit handler must exist before the fragment bootstrap runs, or the
          browser does a native submit and loses the fragment;
        * a `type=password` field invites password-manager autofill, which
          overwrites the token from the fragment with a saved password — so the
          field is plain text and the fragment path never goes through the form.
        """
        gate = (
            "async function send(tok){"
            "e.textContent='';"
            "try{const r=await fetch('/v1/auth',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({token:tok})});"
            "if(r.ok){location.reload();return}"
            "e.textContent='token rejected ('+tok.length+' chars sent)'}"
            "catch(err){e.textContent='cannot reach the server'}}"
        )
        return (b"<!doctype html><meta charset=utf-8><title>MobileLab</title>"
                b"<meta name=viewport content='width=device-width,initial-scale=1'>"
                b"<body style='font:14px system-ui;background:#0b0f14;color:#dbe4ee;"
                b"display:grid;place-items:center;height:100vh;margin:0'>"
                b"<form id=f style='display:grid;gap:10px;min-width:320px' autocomplete=off>"
                b"<h3 style='margin:0'>MobileLab</h3>"
                b"<input id=t type=text autocomplete=off autocapitalize=off "
                b"spellcheck=false placeholder='session token' "
                b"style='padding:8px;border-radius:6px;border:1px solid #2a3644;"
                b"background:#111a23;color:inherit;font-family:ui-monospace,monospace'>"
                b"<button style='padding:8px;border-radius:6px;border:0;"
                b"background:#3b82f6;color:white'>Connect</button>"
                b"<small id=e style='color:#f87171;min-height:1.2em'></small>"
                b"<small style='color:#8497ab'>Get the token from the run artifact "
                b"(runs/client.json) or `mobilelab login`.</small></form>"
                b"<script>"
                b"const f=document.getElementById('f'),i=document.getElementById('t'),"
                b"e=document.getElementById('e');"
                + gate.encode() +
                b"f.addEventListener('submit',(ev)=>{ev.preventDefault();send(i.value.trim())});"
                b"const h=location.hash;"
                b"if(h.startsWith('#token=')){e.textContent='connecting...';"
                b"const tok=decodeURIComponent(h.slice(7)).trim();"
                b"history.replaceState(null,'',location.pathname);send(tok)}"
                b"</script>")
