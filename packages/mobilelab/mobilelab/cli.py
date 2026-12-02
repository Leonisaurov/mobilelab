"""``mobilelab`` — the client CLI.

Works from any machine that can reach the daemon: Linux against a macOS
runner is the primary case. Every command has a ``--json`` form for agents and
a human form for people, and every failure maps to a documented exit code.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError

from . import __version__
from .errors import MobileLabError, NotFound
from .util import HttpClient, write_json_file

EXIT_OK = 0
EXIT_GENERIC = 1
EXIT_USAGE = 2
EXIT_AUTH = 3
EXIT_NOT_FOUND = 4
EXIT_UNSUPPORTED = 5
EXIT_STATE = 6
EXIT_TIMEOUT = 7
EXIT_DEVICE = 8

EXIT_MAP = {
    "unauthorized": EXIT_AUTH,
    "not_found": EXIT_NOT_FOUND,
    "unsupported_operation": EXIT_UNSUPPORTED,
    "conflict": EXIT_STATE,
    "timeout": EXIT_TIMEOUT,
    "device_error": EXIT_DEVICE,
    "backend_error": EXIT_DEVICE,
    "environment_blocked": EXIT_DEVICE,
    "bad_request": EXIT_USAGE,
    "connection_failed": EXIT_DEVICE,
    "tunnel_failed": EXIT_DEVICE,
}

PROFILE_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME",
                                          os.path.expanduser("~/.config")), "mobilelab")
PROFILE_PATH = os.path.join(PROFILE_DIR, "profile.json")


# ── connection profile ─────────────────────────────────────────────────────
def load_profile() -> Dict[str, Any]:
    try:
        with open(PROFILE_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def session_token_for(profile: Dict[str, Any], url: str, sid: Optional[str]) -> Optional[str]:
    """The session-scoped token for this URL/session, if it is still usable."""
    if not sid:
        return None
    entry = (profile.get("sessions") or {}).get(sid)
    if not entry or entry.get("url") != url:
        return None
    expires = entry.get("expires_at") or 0
    if expires and time.time() > expires:
        return None
    return entry.get("token")


def remember_session(profile: Dict[str, Any], url: str, session: Dict[str, Any],
                     token: Optional[str]) -> None:
    """Record a session locally.

    The token is optional: a session created by `mobilelab up` comes from the
    workflow, which never hands its per-session token back here. Keeping the id
    (without a token) still makes it the default target for later commands, which
    then fall back to the control token.
    """
    sessions = profile.setdefault("sessions", {})
    entry = {"url": url, "expires_at": session.get("expires_at"),
             "platform": session.get("platform")}
    if token:
        entry["token"] = token
    sessions[session["id"]] = entry
    profile["session"] = session["id"]


def forget_sessions(profile: Dict[str, Any], dead: set) -> bool:
    sessions = profile.get("sessions") or {}
    changed = False
    for sid in list(sessions):
        if sid in dead:
            sessions.pop(sid, None)
            changed = True
    return changed


def save_profile(profile: Dict[str, Any]) -> None:
    os.makedirs(PROFILE_DIR, mode=0o700, exist_ok=True)
    write_json_file(PROFILE_PATH, profile)
    try:
        os.chmod(PROFILE_PATH, 0o600)
    except OSError:
        pass


def resolve_connection(args) -> tuple:
    profile = load_profile()
    url = args.server or os.environ.get("MOBILELAB_URL") or profile.get("url")
    token = args.token or os.environ.get("MOBILELAB_TOKEN") or profile.get("token")
    session = args.session or os.environ.get("MOBILELAB_SESSION") or profile.get("session")
    if not url:
        raise MobileLabError(
            "no server configured; run `mobilelab connect <url> --token <token>` "
            "or pass --server/--token or set MOBILELAB_URL/MOBILELAB_TOKEN",
            code="usage", status=2)
    if not token:
        raise MobileLabError("no token configured for %s" % url, code="usage", status=2)
    return url, token, session


def client(args, session_id: Optional[str] = None) -> HttpClient:
    url, token, profile_session = resolve_connection(args)
    profile = load_profile()
    session_token = session_token_for(profile, url, session_id or profile_session)
    # Prefer the narrow per-session token; fall back to the control token.
    return HttpClient(url, session_token or token,
                      timeout=getattr(args, "timeout", 120) or 120)


# ── output helpers ─────────────────────────────────────────────────────────
class Out:
    def __init__(self, as_json: bool):
        self.as_json = as_json

    def emit(self, payload: Any) -> None:
        if self.as_json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            self._human(payload)

    def _human(self, payload: Any) -> None:
        if isinstance(payload, dict):
            if "sessions" in payload and isinstance(payload["sessions"], list):
                self._sessions(payload["sessions"])
                return
            if "session" in payload and isinstance(payload["session"], dict):
                self._session(payload["session"])
                return
            for key, value in payload.items():
                if isinstance(value, (dict, list)):
                    print(f"{key}: {json.dumps(value, indent=2)}")
                else:
                    print(f"{key}: {value}")
            return
        if isinstance(payload, list):
            for item in payload:
                print(item)
            return
        print(payload)

    @staticmethod
    def _sessions(sessions: List[Dict[str, Any]]) -> None:
        if not sessions:
            print("no sessions")
            return
        print(f"{'ID':<14}{'PLATFORM':<10}{'STATUS':<10}{'DEVICE':<22}{'REMAINING':>10}")
        for s in sessions:
            print(f"{s['id']:<14}{s['platform']:<10}{s['status']:<10}"
                  f"{(s.get('device') or '-'):<22}{int(s.get('remaining_seconds') or 0):>9}s")

    @staticmethod
    def _session(s: Dict[str, Any]) -> None:
        print(f"session      {s['id']}")
        print(f"platform     {s['platform']}")
        print(f"status       {s['status']}")
        print(f"device       {s.get('device') or (s.get('info') or {}).get('model') or '-'}")
        print(f"runtime      {s.get('runtime') or (s.get('info') or {}).get('runtime') or '-'}")
        print(f"remaining    {int(s.get('remaining_seconds') or 0)}s")
        if s.get("error"):
            print(f"error        {s['error'].get('error')}: {s['error'].get('message')}")
        artifacts = s.get("artifacts") or []
        if artifacts:
            print(f"artifacts    {', '.join(artifacts[-6:])}")


def pick_session(args) -> str:
    """The session to act on, dropping a remembered one that no longer exists.

    The profile keeps the last session you used; after it dies (TTL, `down`,
    another machine) every command would fail with "not found" until you passed
    --session by hand. A remembered id that the server does not know is stale by
    definition, so forget it and fall back to the live one.
    """
    _url, _token, session = resolve_connection(args)
    if session and not getattr(args, "session", None):
        try:
            client(args, session_id=session).json("GET", f"/v1/sessions/{session}")
            return session
        except MobileLabError as exc:
            # HttpClient raises a generic MobileLabError with status 404, not the
            # NotFound subclass, so match on the status.
            if exc.status != 404:
                raise
            profile = load_profile()
            if profile.get("session") == session:
                profile.pop("session", None)
                save_profile(profile)
    elif session:
        return session

    payload = client(args).json("GET", "/v1/sessions")
    sessions = payload.get("sessions") or []
    live = [s for s in sessions if s.get("status") in ("ready", "booting", "creating")]
    # One live session (ready or still booting) is unambiguous; a booting one is
    # still the right target — the op will say it is not ready yet.
    if len(live) == 1:
        profile = load_profile()
        profile["session"] = live[0]["id"]
        save_profile(profile)
        return live[0]["id"]
    if not live:
        raise NotFound(
            "no live sessions; start one with `mobilelab up ios` or `mobilelab up android`")
    raise MobileLabError(
        "several sessions are open; pass --session <id> (or set MOBILELAB_SESSION). "
        "Open sessions: " + ", ".join(f"{s['id']}({s['platform']},{s['status']})" for s in live),
        code="usage", status=2)


def run_op(args, op: str, params: Dict[str, Any], out: Out) -> Any:
    sid = pick_session(args)
    payload = client(args, sid).json("POST", f"/v1/sessions/{sid}/ops",
                                body={"op": op, "args": params})
    out.emit({"session": sid, "op": op, "result": payload.get("result"),
              "seconds": payload.get("seconds")})
    return payload.get("result")


# ── commands ───────────────────────────────────────────────────────────────
def cmd_connect(args) -> int:
    url = args.url.rstrip("/")
    token = getattr(args, "token", None)
    if not token:
        raise MobileLabError("connect needs --token", code="usage", status=2)
    # Save first: the normal sequence is `connect` → `up`, and at that point no
    # daemon exists yet, so a failed probe must not throw the credentials away.
    profile = load_profile()
    profile.update({"url": url, "token": token})
    if getattr(args, "session", None):
        profile["session"] = args.session
    save_profile(profile)
    probe = HttpClient(url, token, timeout=20)
    try:
        health = probe.json("GET", "/v1/health")
        me = probe.json("GET", "/v1/capabilities")
    except MobileLabError as exc:
        # A proxy in front of a dead daemon answers with an HTML error page; do
        # not print a wall of markup at the user.
        reason = " ".join(re.sub(r"<[^>]+>", " ", exc.message or "").split())[:120]
        print(f"saved {url} (profile: {PROFILE_PATH}, 0600)")
        print(f"note: {url} is not answering yet ({reason or exc.code}); "
              f"`mobilelab up ios|android` starts one")
        return EXIT_OK
    if not health.get("ok"):
        raise MobileLabError("server did not answer /v1/health", code="connection_failed", status=502)
    print(f"connected to {url} (mobilelab {me.get('version')}, {len(me.get('operations') or [])} operations)")
    print(f"profile: {PROFILE_PATH} (0600)")
    if getattr(args, "session", None):
        print(f"default session: {args.session}")
    return EXIT_OK


def cmd_disconnect(args) -> int:
    profile = load_profile()
    profile.pop("url", None)
    profile.pop("token", None)
    profile.pop("session", None)
    save_profile(profile)
    print("disconnected")
    return EXIT_OK


def cmd_daemon(args) -> int:
    from .daemon import Daemon
    from .tunnel import SshRelayTunnel, Tunnel, mask, write_step_summary
    import signal

    daemon = Daemon(bind=args.bind, port=args.port, root=args.root,
                    token=args.token or None, verbose=args.verbose,
                    max_upload=args.max_upload)
    mask(daemon.token)
    daemon.log(f"token: {'*' * 12} (masked)")
    tunnel = None
    public_url = args.public_origin
    if public_url:
        daemon.public_origin = public_url
        daemon.log(f"using caller-supplied public origin: {public_url}")
    elif args.tunnel:
        base = f"http://{args.bind}:{args.port}"
        if args.tunnel_mode == "ssh":
            tunnel = SshRelayTunnel(
                args.port, daemon.log,
                target=args.relay or None,
                key=args.relay_key or None,
                remote_port=args.relay_port,
                public_origin=args.relay_public_origin)
            daemon.log(f"ssh relay mode: {tunnel.target} :{tunnel.remote_port}")
        else:
            tunnel = Tunnel(args.port, daemon.log,
                            attempts=1 if args.tunnel_optional else 2)
        try:
            public_url = tunnel.start()
            daemon.tunnel = tunnel
            daemon.public_origin = public_url
        except MobileLabError as exc:
            if not args.tunnel_optional:
                raise
            daemon.log(f"WARNING: tunnel unavailable ({exc.message}); "
                       f"continuing on loopback only — remote access is NOT verified")
            try:
                tunnel.stop()
            except Exception:  # noqa: BLE001
                pass
            tunnel = None
            public_url = None
    if public_url:
        write_step_summary(
            "\n### MobileLab daemon\n\n"
            f"- API: `{public_url}`\n"
            f"- Token: `{daemon.token}`\n"
            f"- Viewer: `{public_url}/#token={daemon.token}`\n")
    else:
        write_step_summary(
            "\n### MobileLab daemon\n\n"
            f"- API: `http://{args.bind}:{args.port}` (loopback only)\n"
            f"- Token: `{daemon.token}`\n")
    if public_url:
        bundle = {"base_url": public_url, "token": daemon.token,
                  "created_at": time.time(), "transport": "cloudflared-quick-tunnel"}
    else:
        bundle = {"base_url": f"http://{args.bind}:{args.port}", "token": daemon.token,
                  "created_at": time.time(), "transport": "loopback"}
    write_json_file(os.path.join(daemon.root, "connection.json"), bundle)
    daemon.log(f"connection bundle written to {os.path.join(daemon.root, 'connection.json')}")
    if args.session_spec:
        spec = json.loads(args.session_spec)
        daemon.manager.create(spec)
        daemon.log(f"auto-created session {spec.get('platform')}")

    def bye(*_a):
        daemon.log("shutdown requested")
        if tunnel:
            tunnel.stop()
        daemon.stop()
        sys.exit(0)
    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)
    try:
        daemon.serve()
    finally:
        if tunnel:
            tunnel.stop()
    return EXIT_OK


def cmd_start(args) -> int:
    body: Dict[str, Any] = {"platform": args.platform}
    for name in ("device", "runtime", "arch", "codec", "app", "bundle_id", "memory_mb"):
        value = getattr(args, name, None)
        if value is not None:
            body[name] = value
    if args.api_level:
        body["api_level"] = args.api_level
    if args.ttl:
        body["ttl"] = args.ttl
    if args.idle:
        body["idle_timeout"] = args.idle
    if args.fps:
        body["max_fps"] = args.fps
    body["recording"] = bool(args.recording)
    http = client(args)
    wait = 300.0 if args.wait is None else float(args.wait)
    # Never hold one request open for the whole boot: a device can take minutes,
    # and any proxy in front of the API (a quick tunnel, for instance) will cut
    # a long request off. Create, then poll.
    payload = http.json("POST", "/v1/sessions", body=body, timeout=60)
    session = payload["session"]
    url, _admin, _s = resolve_connection(args)
    profile = load_profile()
    remember_session(profile, url, session, payload.get("session_token"))
    save_profile(profile)
    deadline = time.time() + wait
    while wait > 0 and session["status"] in ("creating", "booting") and time.time() < deadline:
        time.sleep(2.0)
        session = http.json("GET", f"/v1/sessions/{session['id']}", timeout=60)["session"]
    out = Out(args.json)
    out.emit({"session": session})
    if session["status"] == "failed":
        err = session.get("error") or {}
        raise MobileLabError(
            f"session failed: {err.get('error')}: {err.get('message')}",
            code=err.get("error", "device_error"),
            status=err.get("status", 502), detail=err.get("detail"))
    return EXIT_OK if session["status"] == "ready" else EXIT_STATE


WORKFLOWS = {"ios": "ios-session.yml", "android": "android-session.yml"}


def _gh(argv: List[str], timeout: float = 120.0) -> "subprocess.CompletedProcess":
    if not shutil_which("gh"):
        raise MobileLabError(
            "the GitHub CLI (`gh`) is not installed; install it or run the "
            "workflow yourself with `gh workflow run ios-session.yml`",
            code="usage", status=2)
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def shutil_which(name: str) -> Optional[str]:
    for base in (os.environ.get("PATH") or "").split(os.pathsep):
        candidate = os.path.join(base, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def repo_slug(explicit: Optional[str]) -> str:
    """Which repository owns the runners: flag, env, or the git remote."""
    if explicit:
        return explicit
    env = os.environ.get("MOBILELAB_REPO")
    if env:
        return env
    proc = subprocess.run(["git", "remote", "get-url", "origin"],
                          capture_output=True, text=True)
    match = re.search(r"github\.com[:/]([^/\s]+/[^/\s.]+)", proc.stdout or "")
    if match:
        return match.group(1)
    raise MobileLabError(
        "cannot tell which repository to run the workflow in; pass --repo owner/name "
        "or set MOBILELAB_REPO", code="usage", status=2)


def _pick_dispatched_run(runs: List[Dict[str, Any]], dispatched_at: float) -> Optional[int]:
    """Which of these runs did we just queue?

    `gh run list` returns UTC; comparing it with a local clock needs
    `calendar.timegm`, not `time.mktime` (which would shift by the timezone
    offset and make every run look hours old).
    """
    import calendar

    best: Optional[Dict[str, Any]] = None
    for run in runs:
        created = run.get("createdAt") or ""
        try:
            stamp = float(calendar.timegm(time.strptime(created, "%Y-%m-%dT%H:%M:%SZ")))
        except (ValueError, TypeError):
            continue
        if stamp >= dispatched_at - 120 and (best is None or run["databaseId"] > best["databaseId"]):
            best = run
    return best["databaseId"] if best else None


def _pick_session(sessions: List[Dict[str, Any]], platform: str) -> Optional[Dict[str, Any]]:
    """Reuse a device that is already up instead of booting a second one.

    `up` blocks until the device is ready; if the caller is killed by its own
    timeout, running `up` again must attach to the session that is still booting
    rather than start another runner.
    """
    live = [s for s in sessions if s.get("platform") == platform
            and s.get("status") in ("ready", "booting", "creating")]
    for status in ("ready", "booting", "creating"):
        for session in live:
            if session.get("status") == status:
                return session
    return None


def cmd_up(args) -> int:
    """Bring a device up and do not return until it is ready.

    Two properties matter more than the dispatch itself:

    * it is **resumable** — if a session for this platform is already creating,
      booting or ready, attach to it instead of booting a second device, so a
      caller killed by its own timeout can simply run the command again;
    * it **blocks until ready** — a boot that takes eight minutes is normal, and
      returning "booting" would just move the polling to the caller.
    """
    platform = args.platform
    workflow = args.workflow or WORKFLOWS[platform]

    inputs = ["-f", "mode=interactive", "-f", "e2e=false", "-f", "tunnel=ssh"]
    if args.ttl:
        inputs += ["-f", f"ttl={args.ttl}"]
    if args.input:
        for pair in args.input:
            inputs += ["-f", pair]

    if args.dry_run:
        # --dry-run must work outside a checkout, so do not resolve the repository.
        hint = args.repo or os.environ.get("MOBILELAB_REPO") or "<owner/name>"
        print(" ".join(["gh", "workflow", "run", workflow, "-R", hint] + inputs))
        return EXIT_OK

    repo = repo_slug(args.repo)
    command = ["gh", "workflow", "run", workflow, "-R", repo] + inputs

    url, token, _session = resolve_connection(args)
    out = Out(args.json)
    http = HttpClient(url, token, timeout=60)
    say = (lambda *_a: None) if args.json else print

    def poll_sessions() -> Optional[Dict[str, Any]]:
        """The live session for this platform, or None. Never raises."""
        try:
            payload = http.json("GET", "/v1/sessions", timeout=60)
        except MobileLabError:
            return None
        return _pick_session(payload.get("sessions") or [], platform)

    started = time.time()
    session = poll_sessions()
    run_id: Optional[int] = None
    if session is not None:
        say(f"attaching to session {session['id']} ({session['status']})")
    else:
        dispatched_at = time.time()
        proc = _gh(command)
        if proc.returncode != 0:
            raise MobileLabError(
                f"gh workflow run failed: {proc.stderr.strip() or proc.stdout.strip()}",
                code="state", status=500)
        # Find the run we just queued: newest one created at/after the dispatch.
        deadline = time.time() + 180
        while run_id is None and time.time() < deadline:
            listing = _gh(["gh", "run", "list", "-R", repo, "--workflow", workflow,
                           "--limit", "5", "--json", "databaseId,status,createdAt"])
            if listing.returncode == 0 and listing.stdout.strip():
                try:
                    runs = json.loads(listing.stdout)
                except ValueError:
                    runs = []
                run_id = _pick_dispatched_run(runs, dispatched_at)
            if run_id is None:
                time.sleep(5)
        say(f"dispatched run {run_id}; waiting for the device")

    # One loop for the whole wait: the daemon appearing and the session becoming
    # ready are the same question ("can I use it yet?"), and a slow daemon during
    # a cold boot must not be mistaken for a dead one.
    last_status = None
    while time.time() - started < args.wait:
        session = poll_sessions()
        if session is None:
            waited = int(time.time() - started)
            if waited >= 5 and waited % 40 < 8:   # roughly every 40 s, not every poll
                say(f"  waiting for the daemon ({waited}s)")
            time.sleep(8)
            continue
        if session["status"] != last_status:
            say(f"  {session['id']}: {session['status']}")
            last_status = session["status"]
        if session["status"] == "ready":
            break
        time.sleep(8)

    if session and session["status"] == "failed":
        err = session.get("error") or {}
        raise MobileLabError(
            f"session {session['id']} failed: {err.get('message') or err.get('error') or 'unknown'}",
            code=err.get("error", "device_error"), status=err.get("status", 502),
            detail=err.get("detail"))

    profile = load_profile()
    if session:
        remember_session(profile, url, session, None)
        save_profile(profile)
    out.emit({"run": run_id, "url": url, "session": session})
    if not session or session["status"] != "ready":
        raise MobileLabError(
            f"the device did not become ready within {int(args.wait)}s"
            + (f" (run {run_id})" if run_id else ""),
            code="timeout", status=504)
    return EXIT_OK


def cmd_down(args) -> int:
    """Stop every session and cancel the runner job, so nothing bills minutes."""
    http = client(args)
    stopped = []
    payload = http.json("GET", "/v1/sessions", timeout=30)
    for session in payload.get("sessions", []):
        try:
            http.json("DELETE", f"/v1/sessions/{session['id']}", timeout=60)
            stopped.append(session["id"])
        except MobileLabError:
            pass
    cancelled = None
    if args.repo or os.environ.get("MOBILELAB_REPO") or shutil_which("git"):
        try:
            repo = repo_slug(args.repo)
            workflow = args.workflow or WORKFLOWS[args.platform]
            listing = _gh(["gh", "run", "list", "-R", repo, "--workflow", workflow,
                           "--limit", "5", "--json", "databaseId,status"])
            for run in json.loads(listing.stdout or "[]"):
                if run["status"] in ("queued", "in_progress", "pending"):
                    _gh(["gh", "run", "cancel", str(run["databaseId"]), "-R", repo])
                    cancelled = run["databaseId"]
                    break
        except (MobileLabError, ValueError):
            pass
    Out(args.json).emit({"stopped": stopped, "cancelled_run": cancelled})
    return EXIT_OK


def cmd_sessions(args) -> int:
    payload = client(args).json("GET", "/v1/sessions")
    url, _admin, _s = resolve_connection(args)
    profile = load_profile()
    live = {s["id"] for s in payload.get("sessions", [])
            if s.get("status") in ("creating", "booting", "ready", "stopping")}
    dead = {sid for sid, entry in (profile.get("sessions") or {}).items()
            if entry.get("url") == url and sid not in live}
    if forget_sessions(profile, dead):
        save_profile(profile)
    Out(args.json).emit(payload)
    return EXIT_OK


def cmd_status(args) -> int:
    sid = pick_session(args)
    payload = client(args).json("GET", f"/v1/sessions/{sid}")
    Out(args.json).emit(payload)
    return EXIT_OK


def cmd_stop(args) -> int:
    sid = pick_session(args)
    payload = client(args).json("DELETE", f"/v1/sessions/{sid}")
    Out(args.json).emit(payload)
    return EXIT_OK


def cmd_devices(args) -> int:
    payload = client(args).json("GET", f"/v1/devices?platform={args.platform}")
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        for dev in payload.get("devices", []):
            print(f"{dev.get('id'):<40}{dev.get('state'):<12}{dev.get('name')}")
    return EXIT_OK


def cmd_runtimes(args) -> int:
    payload = client(args).json("GET", f"/v1/runtimes?platform={args.platform}")
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        for rt in payload.get("runtimes", []):
            print(f"{rt.get('id') or rt.get('name'):<60}{rt.get('version') or rt.get('api_level')}")
    return EXIT_OK


def cmd_capabilities(args) -> int:
    http = client(args)
    if args.platform:
        sid = pick_session(args)
        payload = http.json("GET", f"/v1/sessions/{sid}/ops")
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            for op, meta in sorted(payload["operations"].items()):
                mark = "yes" if meta.get("supported") else "no "
                note = meta.get("note") or meta.get("reason") or ""
                print(f"{mark} {op:<20}{note}")
        return EXIT_OK
    payload = http.json("GET", "/v1/capabilities")
    print(json.dumps(payload, indent=2) if args.json else "\n".join(payload["operations"]))
    return EXIT_OK


def cmd_screenshot(args) -> int:
    sid = pick_session(args)
    target = args.output or f"mobilelab-{sid}-{int(time.time())}.png"
    http = client(args)
    http.json("POST", f"/v1/sessions/{sid}/ops",
              body={"op": "screenshot", "args": {"name": os.path.basename(target)}})
    blob = http.get_bytes(f"/v1/sessions/{sid}/artifacts/{urllib.parse.quote(os.path.basename(target))}")
    if args.stdout:
        sys.stdout.buffer.write(blob)
    else:
        with open(target, "wb") as fh:
            fh.write(blob)
        if args.json:
            print(json.dumps({"path": os.path.abspath(target), "bytes": len(blob),
                              "session": sid}))
        else:
            print(f"saved {os.path.abspath(target)} ({len(blob)} bytes)")
    return EXIT_OK


def cmd_inspect(args) -> int:
    result = run_op(args, "get_ui_tree", {}, Out(True))
    if args.json:
        print(json.dumps(result, indent=2))
        return EXIT_OK
    def walk(node, depth=0):
        text = node.get("text") or node.get("label") or node.get("content_desc") or ""
        rid = node.get("resource_id") or node.get("identifier") or ""
        ref = node.get("ref") or ""
        cls = (node.get("class") or node.get("type") or "").split(".")[-1]
        click = "*" if node.get("clickable") else " "
        if text or rid or ref:
            print(f"{'  ' * depth}{click}{cls:<22}{ref:<8}{text[:60]!r} {rid[:40]}")
        for child in node.get("children") or []:
            walk(child, depth + 1)
    tree = result.get("tree") if isinstance(result, dict) else result
    if isinstance(tree, list):
        for item in tree:
            walk(item)
    elif isinstance(tree, dict):
        walk(tree)
    return EXIT_OK


def cmd_logs(args) -> int:
    result = run_op(args, "get_logs", {"seconds": args.seconds, "limit": args.limit,
                                       "filter": args.filter, "priority": args.priority},
                    Out(True))
    if args.json:
        print(json.dumps(result, indent=2))
        return EXIT_OK
    for line in result.get("lines", []):
        print(line)
    if result.get("has_crash"):
        print("\n!! crash signatures found", file=sys.stderr)
    return EXIT_OK


def cmd_record(args) -> int:
    if args.action == "start":
        run_op(args, "start_recording", {}, Out(args.json))
        return EXIT_OK
    sid = pick_session(args)
    name = os.path.basename(args.output or f"recording-{int(time.time())}.mp4")
    http = client(args)
    payload = http.json("POST", f"/v1/sessions/{sid}/ops",
                        body={"op": "stop_recording", "args": {"name": name}}, timeout=400)
    blob = http.get_bytes(f"/v1/sessions/{sid}/artifacts/{urllib.parse.quote(name)}")
    target = args.output or name
    with open(target, "wb") as fh:
        fh.write(blob)
    if args.json:
        print(json.dumps({"path": os.path.abspath(target), "bytes": len(blob),
                          "result": payload.get("result")}, indent=2))
    else:
        print(f"recording saved to {os.path.abspath(target)} ({len(blob)} bytes)")
    return EXIT_OK


def cmd_install(args) -> int:
    sid = pick_session(args)
    http = client(args)
    name = os.path.basename(args.path)
    import urllib.request
    url = f"{http.base_url}/v1/sessions/{sid}/artifacts/{urllib.parse.quote(name)}"
    with open(args.path, "rb") as fh:
        data = fh.read()
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Authorization": f"Bearer {http.token}",
        "Content-Type": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=900) as resp:
        if resp.status not in (200, 201):
            raise MobileLabError(f"upload failed: HTTP {resp.status}", code="upload_failed", status=502)
        uploaded = json.loads(resp.read().decode() or "{}")
    run_op(args, "install_app", {"path": uploaded.get("path") or name}, Out(args.json))
    return EXIT_OK


def dispatch(args) -> int:
    out = Out(getattr(args, "json", False))
    simple_ops = {
        "tap": lambda a: ({"x": a.x, "y": a.y} if not a.ref else {"ref": a.ref,
                                                                  "settle": a.settle}),
        "swipe": lambda a: {"x1": a.x1, "y1": a.y1, "x2": a.x2, "y2": a.y2,
                            "duration_ms": a.duration},
        "scroll": lambda a: {"dy": a.dy, "dx": a.dx},
        "type": lambda a: {"text": a.text},
        "press": lambda a: {"key": a.key},
        "rotate": lambda a: {"orientation": a.orientation},
        "open": lambda a: {"url": a.url},
        "launch": lambda a: {"bundle_id": a.bundle},
        "terminate": lambda a: {"bundle_id": a.bundle},
        "uninstall": lambda a: {"bundle_id": a.bundle},
        "apps": lambda a: {},
        "find": lambda a: {"text": a.text, "timeout": a.wait},
        "idle": lambda a: {"timeout": a.wait},
        "restart": lambda a: {},
        "reset": lambda a: {},
        "info": lambda a: {},
    }
    if args.command == "inspect":
        return cmd_inspect(args)
    payload = simple_ops[args.command](args)
    run_op(args, args.command, payload, out)
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mobilelab",
                                     description="Remote mobile device sessions for humans and agents.")
    parser.add_argument("--version", action="version", version=f"mobilelab {__version__}")
    # Global flags are accepted both before and after the subcommand: agents
    # habitually write `mobilelab tap 10 20 --json`, so the flags have to work
    # in both positions. SUPPRESS keeps the subparser defaults from clobbering
    # values already parsed by the top-level parser.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--server", default=argparse.SUPPRESS,
                        help="daemon base URL (default: profile or MOBILELAB_URL)")
    common.add_argument("--token", default=argparse.SUPPRESS,
                        help="bearer token (default: profile or MOBILELAB_TOKEN)")
    common.add_argument("--session", default=argparse.SUPPRESS,
                        help="session id (default: the only ready session)")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="machine-readable output")
    common.add_argument("--timeout", type=float, default=argparse.SUPPRESS,
                        help="request timeout seconds")
    parser.add_argument("--server", help="daemon base URL (default: profile or MOBILELAB_URL)")
    parser.add_argument("--token", help="bearer token (default: profile or MOBILELAB_TOKEN)")
    parser.add_argument("--session", help="session id (default: the only ready session)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--timeout", type=float, default=120, help="request timeout seconds")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, **kwargs) -> argparse.ArgumentParser:
        return sub.add_parser(name, parents=[common], **kwargs)

    p = add("connect", help="save a server URL + token")
    p.add_argument("url")
    p.set_defaults(func=cmd_connect)

    p = add("disconnect", help="forget the saved server")
    p.set_defaults(func=cmd_disconnect)

    p = add("daemon", help="run the control plane (on the runner)")
    p.add_argument("--bind", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--root", default="./runs")
    p.add_argument("--tunnel", action="store_true")
    p.add_argument("--tunnel-mode", choices=["cloudflared", "ssh"], default="cloudflared",
                   help="cloudflared quick tunnel on the runner, or a reverse SSH "
                        "forward to a relay host that runs cloudflared")
    p.add_argument("--relay", default=None, help="ssh relay target (user@host)")
    p.add_argument("--relay-key", default=None, help="ssh private key for the relay")
    p.add_argument("--relay-port", type=int, default=None,
                   help="loopback port bound on the relay (default 18080)")
    p.add_argument("--relay-public-origin", default=None,
                   help="public origin the relay already serves for that port")
    p.add_argument("--tunnel-optional", action="store_true",
                   help="continue on loopback if the tunnel cannot start")
    p.add_argument("--public-origin", default=None,
                   help="reuse an existing public origin (named tunnel, Tailscale, "
                        "reverse proxy) instead of starting cloudflared")
    p.add_argument("--verbose", action="store_true")
    p.add_argument("--max-upload", type=int, default=512 * 1024 * 1024)
    p.add_argument("--session-spec", help="JSON SessionConfig to create at startup")
    p.set_defaults(func=cmd_daemon)

    p = add("start", help="start a session")
    p.add_argument("platform", choices=["ios", "android"])
    p.add_argument("--device")
    p.add_argument("--runtime")
    p.add_argument("--api-level", type=int)
    p.add_argument("--arch")
    p.add_argument("--ttl", help="e.g. 30m, 3600")
    p.add_argument("--idle", help="idle timeout, e.g. 10m")
    p.add_argument("--fps", type=float, help="live stream frame cap")
    p.add_argument("--codec", default=None)
    p.add_argument("--app", help=".app (iOS) or .apk (Android) path on the runner")
    p.add_argument("--bundle-id")
    p.add_argument("--memory-mb", type=int)
    p.add_argument("--recording", action="store_true")
    p.add_argument("--wait", type=float, default=300, help="seconds to wait for ready (0 = return immediately)")
    p.set_defaults(func=cmd_start)

    p = add("up", help="launch the runner job for a platform and wait for the device")
    p.add_argument("platform", choices=["ios", "android"])
    p.add_argument("--repo", help="owner/name (default: the git remote or MOBILELAB_REPO)")
    p.add_argument("--workflow", help="workflow file to run (default: <platform>-session.yml)")
    p.add_argument("--ttl", default="25m", help="session lifetime handed to the workflow")
    p.add_argument("--wait", type=float, default=1200,
                   help="seconds to wait for the device (default 1200)")
    p.add_argument("--input", action="append", metavar="KEY=VALUE",
                   help="extra workflow input, repeatable")
    p.add_argument("--dry-run", action="store_true",
                   help="print the gh command instead of running it")
    p.set_defaults(func=cmd_up)

    p = add("down", help="stop every session and cancel the runner job")
    p.add_argument("platform", nargs="?", default="ios", choices=["ios", "android"])
    p.add_argument("--repo", help="owner/name (default: the git remote or MOBILELAB_REPO)")
    p.add_argument("--workflow", help="workflow file whose runs to cancel")
    p.set_defaults(func=cmd_down)

    p = add("sessions", help="list sessions")
    p.set_defaults(func=cmd_sessions)

    p = add("status", help="show one session")
    p.set_defaults(func=cmd_status)

    p = add("stop", help="stop a session")
    p.set_defaults(func=cmd_stop)

    p = add("devices", help="list devices known to the runner")
    p.add_argument("--platform", default="ios", choices=["ios", "android"])
    p.set_defaults(func=cmd_devices)

    p = add("runtimes", help="list runtimes / system images")
    p.add_argument("--platform", default="ios", choices=["ios", "android"])
    p.set_defaults(func=cmd_runtimes)

    p = add("capabilities", help="what can this device (or daemon) do")
    p.add_argument("--platform", action="store_true", help="per-session device capabilities")
    p.set_defaults(func=cmd_capabilities)

    p = add("screenshot", help="download a screenshot")
    p.add_argument("-o", "--output")
    p.add_argument("--stdout", action="store_true")
    p.set_defaults(func=cmd_screenshot)

    p = add("tap", help="tap at pixel coordinates or an element ref")
    p.add_argument("x", nargs="?", type=float)
    p.add_argument("y", nargs="?", type=float)
    p.add_argument("--ref")
    p.add_argument("--settle", action="store_true")
    p.set_defaults(func=dispatch)

    p = add("swipe", help="swipe between two pixel points")
    p.add_argument("x1", type=float); p.add_argument("y1", type=float)
    p.add_argument("x2", type=float); p.add_argument("y2", type=float)
    p.add_argument("--duration", type=int, default=400)
    p.set_defaults(func=dispatch)

    p = add("scroll", help="scroll at the screen centre (positive dy = down)")
    p.add_argument("dy", type=float)
    p.add_argument("--dx", type=float, default=0)
    p.set_defaults(func=dispatch)

    p = add("type", help="type text into the focused field")
    p.add_argument("text")
    p.set_defaults(func=dispatch)

    p = add("press", help="press a hardware/named key")
    p.add_argument("key")
    p.set_defaults(func=dispatch)

    p = add("rotate", help="rotate the device")
    p.add_argument("orientation", nargs="?", default="portrait")
    p.set_defaults(func=dispatch)

    p = add("open", help="open a URL or deep link")
    p.add_argument("url")
    p.set_defaults(func=dispatch)

    p = add("inspect", help="dump the UI tree")
    p.set_defaults(func=cmd_inspect)

    p = add("find", help="wait for an element to appear")
    p.add_argument("text")
    p.add_argument("--wait", type=float, default=20, help="seconds to wait")
    p.set_defaults(func=dispatch)

    p = add("idle", help="wait until the UI stops changing")
    p.add_argument("--wait", type=float, default=20, help="seconds to wait")
    p.set_defaults(func=dispatch)

    p = add("install", help="upload and install an app")
    p.add_argument("path")
    p.set_defaults(func=cmd_install)

    p = add("launch", help="launch an app by bundle id")
    p.add_argument("bundle")
    p.set_defaults(func=dispatch)

    p = add("terminate", help="terminate an app")
    p.add_argument("bundle")
    p.set_defaults(func=dispatch)

    p = add("uninstall", help="uninstall an app")
    p.add_argument("bundle")
    p.set_defaults(func=dispatch)

    p = add("apps", help="list installed apps")
    p.set_defaults(func=dispatch)

    p = add("logs", help="fetch device logs")
    p.add_argument("--seconds", type=int, default=30)
    p.add_argument("--limit", type=int, default=200)
    p.add_argument("--filter")
    p.add_argument("--priority", default="V")
    p.set_defaults(func=cmd_logs)

    p = add("record", help="start/stop a screen recording")
    p.add_argument("action", choices=["start", "stop"])
    p.add_argument("-o", "--output")
    p.set_defaults(func=cmd_record)

    p = add("restart", help="restart the device")
    p.set_defaults(func=dispatch)

    p = add("reset", help="wipe and reboot the device")
    p.set_defaults(func=dispatch)

    p = add("info", help="device information")
    p.set_defaults(func=dispatch)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except MobileLabError as exc:
        if getattr(args, "json", False):
            print(json.dumps(exc.to_dict(), indent=2), file=sys.stderr)
        else:
            print(f"error: {exc.message}", file=sys.stderr)
            if exc.detail:
                print(json.dumps(exc.detail, indent=2)[:2000], file=sys.stderr)
        return EXIT_MAP.get(exc.code, EXIT_GENERIC)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())