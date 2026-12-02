"""Model Context Protocol server (stdio) for MobileLab.

Design choice: this is a thin, stateless bridge to the MobileLab HTTP API.
MCP servers that drive a simulator locally cannot help an agent whose devices
live on a CI runner, so the transport that matters is the authenticated HTTPS
one — which lives in ``daemon.py``. The stdio server here can therefore run on
the agent's own machine (Linux, macOS, Windows) and simply talk to the runner.

Wire protocol: JSON-RPC 2.0 over stdio, one message per line, as specified by
the MCP stdio transport. Tools return text plus, for screenshots, a real image
content block so vision-capable models can see the device.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import urllib.parse
from typing import Any, Callable, Dict, List, Optional

from . import __version__
from .errors import MobileLabError
from .util import HttpClient

PROTOCOL_VERSION = "2025-06-18"


def _json_object_from_output(text: str) -> Optional[Dict[str, Any]]:
    """The first complete JSON object in a CLI's stdout.

    `mobilelab --json` pretty-prints, so parsing line by line is wrong: a bare
    number inside an array (kvm.groups: [..., 1001]) parses happily and shadowed
    the real payload. Parse the document; if the CLI printed progress first, try
    each '{' until one closes into an object.
    """
    text = (text or "").strip()
    if not text:
        return None
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            return value
    except ValueError:
        pass
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value = json.loads(text[index:])
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


class Server:
    def __init__(self, http: HttpClient, profile_token_for=None):
        self.http = http
        #: optional resolver (session_id) -> session-scoped token, so the agent's
        #: calls use the narrow token and the agent never sees either one.
        self._token_for = profile_token_for
        self.tools: Dict[str, Dict[str, Any]] = {}
        self._register()

    # ── helpers ─────────────────────────────────────────────────────────────
    def _session(self, sid: Optional[str]) -> str:
        if sid:
            return sid
        env = os.environ.get("MOBILELAB_SESSION")
        if env:
            return env
        sessions = self.http.json("GET", "/v1/sessions").get("sessions") or []
        ready = [s for s in sessions if s.get("status") == "ready"]
        if len(ready) == 1:
            return ready[0]["id"]
        raise MobileLabError(
            "pass session_id (several or no ready sessions). Open: "
            + ", ".join(f"{s['id']}({s['status']})" for s in sessions),
            code="bad_request", status=400)

    def _client(self, sid: Optional[str]) -> HttpClient:
        if not self._token_for or not sid:
            return self.http
        token = self._token_for(sid)
        return HttpClient(self.http.base_url, token, timeout=self.http.timeout) if token else self.http

    def _op(self, sid: Optional[str], op: str, **args: Any) -> Dict[str, Any]:
        session = self._session(sid)
        payload = self._client(session).json("POST", f"/v1/sessions/{session}/ops",
                                 body={"op": op, "args": args}, timeout=300)
        return payload

    def add(self, name: str, description: str, schema: Dict[str, Any],
            handler: Callable[[Dict[str, Any]], Any]) -> None:
        self.tools[name] = {"description": description, "schema": schema, "handler": handler}

    # ── tool table ──────────────────────────────────────────────────────────
    def _register(self) -> None:
        sid = {"type": "string", "description": "session id (defaults to the only ready session)"}

        self.add(
            "mobilelab_start_session",
            "Boot a simulator/emulator and return a session id. iOS runs on a macOS "
            "runner, Android on Ubuntu with KVM.",
            {"type": "object", "properties": {
                "platform": {"type": "string", "enum": ["ios", "android"]},
                "device": {"type": "string", "description": 'e.g. "iPhone 17" or "pixel_7"'},
                "runtime": {"type": "string", "description": 'e.g. "iOS 26.2" or "35"'},
                "ttl": {"type": "string", "description": "lifetime, e.g. 30m"},
                "app_path": {"type": "string", "description": "path on the runner to a .app/.apk"},
                "bundle_id": {"type": "string"},
                "timeout_seconds": {"type": "number",
                                    "description": "how long to wait for the device (default 900)"},
                "dispatch": {"type": "boolean",
                             "description": "start a GitHub Actions runner if no daemon is "
                                            "listening (adds ~5-10 min to the first call)"},
                "repo": {"type": "string", "description": "owner/name (default MOBILELAB_REPO)"},
            }, "required": ["platform"]},
            lambda a: self._start(a))

        self.add("mobilelab_list_sessions", "List sessions on the runner.",
                 {"type": "object", "properties": {}},
                 lambda a: self.http.json("GET", "/v1/sessions"))

        self.add("mobilelab_session_status", "Detailed status of one session.",
                 {"type": "object", "properties": {"session_id": sid}},
                 lambda a: self.http.json("GET", f"/v1/sessions/{self._session(a.get('session_id'))}"))

        self.add("mobilelab_capabilities",
                 "Which operations this device really supports (and why the rest are not).",
                 {"type": "object", "properties": {"session_id": sid}},
                 lambda a: self.http.json("GET", f"/v1/sessions/{self._session(a.get('session_id'))}/ops"))

        self.add("mobilelab_screenshot", "Capture the device screen (returns an image).",
                 {"type": "object", "properties": {"session_id": sid}},
                 lambda a: self._screenshot(a))

        self.add("mobilelab_ui_tree",
                 "Accessibility/UI hierarchy as JSON. Prefer this over coordinates when "
                 "looking for elements to tap.",
                 {"type": "object", "properties": {"session_id": sid,
                                                   "all": {"type": "boolean", "default": True}}},
                 lambda a: self._op(a.get("session_id"), "get_ui_tree", all=a.get("all", True)))

        self.add("mobilelab_tap",
                 "Tap pixel coordinates of a screenshot, or an accessibility ref (@e3) on iOS.",
                 {"type": "object", "properties": {
                     "session_id": sid,
                     "x": {"type": "number"}, "y": {"type": "number"},
                     "ref": {"type": "string"}}},
                 lambda a: self._op(a.get("session_id"), "tap",
                                    **{k: a[k] for k in ("x", "y", "ref") if k in a}))

        self.add("mobilelab_type_text", "Type text into the focused field.",
                 {"type": "object", "properties": {"session_id": sid,
                                                   "text": {"type": "string"}},
                  "required": ["text"]},
                 lambda a: self._op(a.get("session_id"), "type_text", text=a["text"]))

        self.add("mobilelab_swipe", "Swipe between two pixel points.",
                 {"type": "object", "properties": {
                     "session_id": sid,
                     "x1": {"type": "number"}, "y1": {"type": "number"},
                     "x2": {"type": "number"}, "y2": {"type": "number"},
                     "duration_ms": {"type": "integer", "default": 400}},
                  "required": ["x1", "y1", "x2", "y2"]},
                 lambda a: self._op(a.get("session_id"), "swipe",
                                    **{k: a[k] for k in ("x1", "y1", "x2", "y2", "duration_ms") if k in a}))

        self.add("mobilelab_press_key", "Press a hardware/named key (home, lock, volume_up, back, enter).",
                 {"type": "object", "properties": {"session_id": sid, "key": {"type": "string"}},
                  "required": ["key"]},
                 lambda a: self._op(a.get("session_id"), "press_key", key=a["key"]))

        self.add("mobilelab_rotate", "Rotate the device.",
                 {"type": "object", "properties": {
                     "session_id": sid,
                     "orientation": {"type": "string",
                                     "enum": ["portrait", "landscape_left", "portrait_upside_down",
                                              "landscape_right"]}},
                  "required": ["orientation"]},
                 lambda a: self._op(a.get("session_id"), "rotate", orientation=a["orientation"]))

        self.add("mobilelab_install_app", "Install a simulator .app or Android .apk from a path on the runner.",
                 {"type": "object", "properties": {"session_id": sid,
                                                   "path": {"type": "string"}},
                  "required": ["path"]},
                 lambda a: self._op(a.get("session_id"), "install_app", path=a["path"]))

        self.add("mobilelab_launch_app", "Launch an app by bundle id.",
                 {"type": "object", "properties": {"session_id": sid,
                                                   "bundle_id": {"type": "string"}},
                  "required": ["bundle_id"]},
                 lambda a: self._op(a.get("session_id"), "launch_app", bundle_id=a["bundle_id"]))

        self.add("mobilelab_open_url", "Open a URL or deep link on the device.",
                 {"type": "object", "properties": {"session_id": sid, "url": {"type": "string"}},
                  "required": ["url"]},
                 lambda a: self._op(a.get("session_id"), "open_url", url=a["url"]))

        self.add("mobilelab_logs", "Fetch recent device logs (crashes/ANR included).",
                 {"type": "object", "properties": {
                     "session_id": sid, "seconds": {"type": "integer", "default": 30},
                     "limit": {"type": "integer", "default": 120}}},
                 lambda a: self._op(a.get("session_id"), "get_logs",
                                    seconds=a.get("seconds", 30), limit=a.get("limit", 120)))

        self.add("mobilelab_wait_for_element", "Wait until an element with this text appears.",
                 {"type": "object", "properties": {
                     "session_id": sid, "text": {"type": "string"},
                     "timeout": {"type": "number", "default": 20}},
                  "required": ["text"]},
                 lambda a: self._op(a.get("session_id"), "wait_for_element",
                                    text=a["text"], timeout=a.get("timeout", 20)))

        self.add("mobilelab_wait_for_idle", "Wait until the UI stops changing.",
                 {"type": "object", "properties": {"session_id": sid,
                                                   "timeout": {"type": "number", "default": 20}}},
                 lambda a: self._op(a.get("session_id"), "wait_for_idle",
                                    timeout=a.get("timeout", 20)))

        self.add("mobilelab_record", "Start or stop an MP4 recording.",
                 {"type": "object", "properties": {
                     "session_id": sid, "action": {"type": "string", "enum": ["start", "stop"]},
                     "name": {"type": "string"}},
                  "required": ["action"]},
                 lambda a: self._op(a.get("session_id"),
                                    "start_recording" if a["action"] == "start" else "stop_recording",
                                    **({"name": a["name"]} if a.get("name") else {})))

        self.add("mobilelab_stop_session", "Stop the session and release the device.",
                 {"type": "object", "properties": {"session_id": sid}},
                 lambda a: self._client(self._session(a.get("session_id"))).json(
                     "DELETE", f"/v1/sessions/{self._session(a.get('session_id'))}"))

    # ── handlers ────────────────────────────────────────────────────────────
    def _start(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Boot a device and wait for it, attaching to one that already exists.

        An agent should not have to poll: this returns a ready session or raises
        with the reason. If the agent's own timeout kills the process, calling it
        again attaches to the session that is still booting.
        """
        import time as _time

        platform = args["platform"]
        # `or 900` would swallow an explicit 0; only default when absent.
        budget = 900.0 if args.get("timeout_seconds") is None else float(args["timeout_seconds"])

        existing = self._live_session(platform)
        if existing is not None:
            session = existing
        elif args.get("dispatch"):
            # No daemon is listening (nothing has started a runner). Fall back to
            # the CLI, which knows how to dispatch the workflow and already blocks
            # until the device is ready.
            session = self._dispatch(platform, args, int(budget) + 600)
        else:
            body: Dict[str, Any] = {"platform": platform}
            for key in ("device", "runtime", "ttl"):
                if args.get(key):
                    body[key] = args[key]
            if args.get("bundle_id"):
                body["bundle_id"] = args["bundle_id"]
            if args.get("app_path"):
                body["app"] = args["app_path"]
            payload = self.http.json("POST", "/v1/sessions", body=body, timeout=60)
            session = payload["session"]

        deadline = _time.time() + budget
        while session["status"] in ("creating", "booting") and _time.time() < deadline:
            _time.sleep(2)
            session = self.http.json("GET", f"/v1/sessions/{session['id']}")["session"]
        if session["status"] == "failed":
            err = session.get("error") or {}
            raise MobileLabError(
                f"session {session['id']} failed: {err.get('message') or err.get('error')}",
                code=err.get("error", "device_error"), status=err.get("status", 502))
        if session["status"] != "ready":
            raise MobileLabError(
                f"device not ready after {int(budget)}s ({session['status']}); "
                f"call again to keep waiting on session {session['id']}",
                code="timeout", status=504)
        return {"session": session}

    def _dispatch(self, platform: str, args: Dict[str, Any], timeout: int) -> Dict[str, Any]:
        """Start a runner by running `mobilelab.cli up` and return its session."""
        import subprocess

        cmd = [sys.executable, "-m", "mobilelab.cli", "up", platform,
               "--wait", str(max(timeout - 600, 300)), "--json"]
        repo = args.get("repo") or os.environ.get("MOBILELAB_REPO")
        if repo:
            cmd += ["--repo", repo]
        if args.get("ttl"):
            cmd += ["--ttl", args["ttl"]]
        for key in ("device", "runtime"):
            if args.get(key):
                cmd += ["--input", f"{key}={args[key]}"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        payload = _json_object_from_output(proc.stdout or "")
        if payload is None:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()[-6:]
            raise MobileLabError(
                f"dispatch failed (rc={proc.returncode}): " + " | ".join(detail),
                code="dispatch_failed", status=502)
        if not payload.get("session"):
            raise MobileLabError(
                f"dispatch finished without a session: {payload}", code="dispatch_failed", status=502)
        return payload["session"]

    def _live_session(self, platform: str) -> Optional[Dict[str, Any]]:
        try:
            payload = self.http.json("GET", "/v1/sessions", timeout=60)
        except MobileLabError:
            return None
        for status in ("ready", "booting", "creating"):
            for session in payload.get("sessions") or []:
                if session.get("platform") == platform and session.get("status") == status:
                    return session
        return None

    def _screenshot(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        sid = self._session(args.get("session_id"))
        api = self._client(sid)
        api.json("POST", f"/v1/sessions/{sid}/ops",
                 body={"op": "screenshot", "args": {"name": "mcp-shot.png"}})
        blob = api.get_bytes(f"/v1/sessions/{sid}/artifacts/mcp-shot.png")
        return [
            {"type": "image", "data": base64.b64encode(blob).decode(), "mimeType": "image/png"},
            {"type": "text", "text": json.dumps({"bytes": len(blob), "session": sid})},
        ]

    # ── JSON-RPC ────────────────────────────────────────────────────────────
    def handle(self, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        method = message.get("method")
        msg_id = message.get("id")
        params = message.get("params") or {}
        if method == "initialize":
            requested = params.get("protocolVersion") or PROTOCOL_VERSION
            return self._result(msg_id, {
                "protocolVersion": requested if requested else PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "mobilelab", "version": __version__},
                "instructions": (
                    "MobileLab drives real iOS simulators and Android emulators on CI "
                    "runners. Start a session, then prefer mobilelab_ui_tree + "
                    "mobilelab_tap by coordinates over blind taps, and verify every "
                    "action with a screenshot or the UI tree."),
            })
        if method in ("notifications/initialized", "initialized"):
            return None
        if method == "ping":
            return self._result(msg_id, {})
        if method == "tools/list":
            return self._result(msg_id, {"tools": [
                {"name": name, "description": tool["description"],
                 "inputSchema": tool["schema"]}
                for name, tool in self.tools.items()]})
        if method == "tools/call":
            name = params.get("name")
            tool = self.tools.get(name)
            if not tool:
                return self._error(msg_id, -32602, f"unknown tool {name!r}")
            try:
                output = tool["handler"](params.get("arguments") or {})
                if isinstance(output, list):
                    return self._result(msg_id, {"content": output, "isError": False})
                return self._result(msg_id, {"content": [
                    {"type": "text", "text": json.dumps(output, indent=2)[:100000]}],
                    "isError": False})
            except MobileLabError as exc:
                return self._result(msg_id, {
                    "content": [{"type": "text", "text": json.dumps(exc.to_dict())}],
                    "isError": True})
            except Exception as exc:  # noqa: BLE001
                return self._result(msg_id, {
                    "content": [{"type": "text", "text": f"internal error: {exc}"}],
                    "isError": True})
        if method in ("resources/list", "prompts/list"):
            key = "resources" if method.startswith("resources") else "prompts"
            return self._result(msg_id, {key: []})
        return self._error(msg_id, -32601, f"method not found: {method}")

    @staticmethod
    def _result(msg_id: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "result": payload}

    @staticmethod
    def _error(msg_id: Any, code: int, message: str) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}

    def serve_stdio(self) -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                print(json.dumps(self._error(None, -32700, "parse error")), flush=True)
                continue
            if isinstance(message, list):
                responses = [self.handle(m) for m in message]
                responses = [r for r in responses if r]
                if responses:
                    print(json.dumps(responses), flush=True)
                continue
            response = self.handle(message)
            if response is not None:
                print(json.dumps(response), flush=True)


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="mobilelab-mcp",
                                     description="MobileLab MCP server (stdio)")
    parser.add_argument("--server", default=os.environ.get("MOBILELAB_URL"))
    parser.add_argument("--token", default=os.environ.get("MOBILELAB_TOKEN"))
    args = parser.parse_args(argv)
    server_url, admin_token = args.server, args.token
    token_for = None
    if not server_url or not admin_token:
        # Fall back to the CLI profile so an agent host needs no environment setup.
        try:
            from .cli import PROFILE_PATH, load_profile, session_token_for
            profile = load_profile()
            server_url = server_url or profile.get("url")
            admin_token = admin_token or profile.get("token")
            token_for = lambda sid: session_token_for(profile, server_url, sid)  # noqa: E731
        except Exception:  # noqa: BLE001 - profile is optional
            pass
    if not server_url or not admin_token:
        print("mobilelab-mcp needs --server/--token, MOBILELAB_URL/MOBILELAB_TOKEN, "
              f"or a profile written by `mobilelab login` ({PROFILE_PATH if 'PROFILE_PATH' in dir() else '~/.config/mobilelab/profile.json'})",
              file=sys.stderr)
        return 2
    Server(HttpClient(server_url, admin_token, timeout=120), token_for).serve_stdio()
    return 0


if __name__ == "__main__":
    sys.exit(main())
