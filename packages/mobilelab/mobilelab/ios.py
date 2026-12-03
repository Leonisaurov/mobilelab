"""iOS backend: GitHub macOS runner + CoreSimulator + serve-sim.

Division of labour, deliberately narrow:

* lifecycle / app management / logs  → ``xcrun simctl`` (Apple's own tool)
* streaming, HID input, accessibility, screenshots, recording → ``serve-sim``
  over its local HTTP + WebSocket routes (the same routes its browser preview
  and CLI use). We do not re-implement capture, encoding or HID injection.

Everything is loopback-only: serve-sim has no auth token here and never
listens on a public interface. The MobileLab daemon is the single
authenticated boundary (see ``daemon.py``).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.parse
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .base import Backend, Frame, SessionConfig, parse_mjpeg_stream
from .errors import (BackendError, BadRequest, DeviceError, EnvironmentBlocked,
                     MobileLabError, NotFound, UnsupportedOperation)
from .util import HttpClient, Log, free_port, run, run_text, tail_file, wait_for, write_json_file
from .wsclient import WebSocket

# serve-sim binary frames: tag → handler is documented in device-session.ts.
TAG_TOUCH = 0x03
TAG_BUTTON = 0x04
TAG_MULTI_TOUCH = 0x05
TAG_KEY = 0x06
TAG_ORIENTATION = 0x07
TAG_SCROLL = 0x0B

HID = {  # USB HID keyboard usages needed for modifiers + clipboard paste
    "gui": 0xE3,
    "shift": 0xE1,
    "alt": 0xE2,
    "ctrl": 0xE0,
}

#: Plain keyboard usages (HID usage page 0x07) that the simulator accepts through
#: the same HID channel as the clipboard paste — this is what makes typing a key
#: like Return or Backspace possible on a device whose `press_key` only knows the
#: hardware buttons.
KEY_USAGES = {
    "enter": 0x28,
    "return": 0x28,
    "escape": 0x29,
    "esc": 0x29,
    "backspace": 0x2A,
    "delete": 0x4C,
    "tab": 0x2B,
    "space": 0x2C,
    "right": 0x4F,
    "left": 0x50,
    "down": 0x51,
    "up": 0x52,
}

#: Model tier when several devices share a number: the plain model wins.
_DEVICE_TIERS = {"pro max": 4, "pro": 3, "plus": 2, "mini": 1}


def _device_rank(name: str) -> Tuple[int, int]:
    """Rank a simulator model: newest number first, plain model before variants."""
    match = re.search(r"(\d+)", name)
    number = int(match.group(1)) if match else 0
    lowered = name.lower()
    tier = max((value for key, value in _DEVICE_TIERS.items() if key in lowered), default=0)
    return (number, -tier)

BUTTON_ALIASES = {
    "home": "home",
    "lock": "power",
    "power": "power",
    "volume_up": "volumeUp",
    "volumeup": "volumeUp",
    "volume_down": "volumeDown",
    "volumedown": "volumeDown",
    "siri": "siri",
    "action": "action",
    "shake": "shake",
}

ORIENTATIONS = {
    "portrait": "portrait",
    "portrait_upside_down": "portrait_upside_down",
    "landscape_left": "landscape_left",
    "landscape_right": "landscape_right",
    "upside_down": "portrait_upside_down",
    "landscape": "landscape_left",
}


def _udid_ok(value: str) -> bool:
    return bool(re.fullmatch(r"[0-9A-Fa-f-]{8,64}", value))


def _pgrep(name: str) -> bool:
    try:
        proc = subprocess.run(["pgrep", "-x", name], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _ref_count(node: Any, seen: Optional[set] = None) -> int:
    """How many ref-bearing elements a serve-sim AX payload carries."""
    count = 0
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if item.get("ref") or item.get("element_ref"):
                count += 1
            stack.extend(v for v in item.values() if isinstance(v, (dict, list)))
        elif isinstance(item, list):
            stack.extend(item)
    return count


class IOSBackend(Backend):
    platform = "ios"
    SUPPORTED: Dict[str, Optional[str]] = {
        "start_device": None,
        "stop_device": None,
        "restart_device": None,
        "reset_device": "erases all device data and reinstalls nothing",
        "get_device_info": None,
        "screenshot": None,
        "get_ui_tree": "serve-sim accessibility snapshot with @eN refs",
        "tap": "pixel coordinates of the native screenshot, or a snapshot ref",
        "swipe": None,
        "scroll": "discrete scroll-wheel steps via the simulator HID channel",
        "type_text": "stages the guest pasteboard, then sends Cmd+V (any Unicode)",
        "press_key": "hardware buttons plus HID keyboard usages "
                      "(enter, escape, backspace, tab, space, arrows)",
        "rotate": None,
        "install_app": "simulator .app bundles (or a .zip containing one); not device IPAs",
        "uninstall_app": None,
        "launch_app": None,
        "terminate_app": None,
        "list_apps": None,
        "open_url": "https and custom schemes; file/javascript/data are refused",
        "get_logs": "unified logging via `simctl spawn log show`",
        "start_recording": "native framebuffer H.264, honouring the codec/fps caps",
        "stop_recording": None,
        "wait_for_element": None,
        "wait_for_idle": "content-change counter through /ax/settle",
    }

    def __init__(self, cfg: SessionConfig, log: Log, artifact_dir: str):
        super().__init__(cfg, log, artifact_dir)
        self.port: Optional[int] = None
        self.proc: Optional[subprocess.Popen] = None
        self.http: Optional[HttpClient] = None
        self._config_cache: Optional[Dict[str, Any]] = None
        self._ws: Optional[WebSocket] = None
        self._ws_lock = None
        self._recording: Dict[str, Any] = {}
        self._serve_sim_bin: Optional[str] = None
        self._boot_seconds: Optional[float] = None
        self._routes: Dict[str, bool] = {}
        # Optional ScreenCaptureKit helper (tools/sck-capture). Opt-in: it captures the
        # Simulator window instead of the device framebuffer, measured at 27.9 fps
        # still / 14.2 rotating against serve-sim's 2.6, but it is newer surface.
        self.helper_port: Optional[int] = None
        self._helper_proc: Optional[subprocess.Popen] = None

    def capabilities(self) -> Dict[str, Dict[str, Any]]:
        caps = super().capabilities()
        if self._routes:
            if not self._routes.get("ax_act"):
                caps["tap"] = {"supported": True,
                               "note": "pixel coordinates only on this serve-sim build "
                                       "(no /ax/act route for element refs)"}
            if not self._routes.get("pasteboard"):
                caps["type_text"] = {"supported": True,
                                     "note": "US keyboard only on this serve-sim build; "
                                             "install 0.1.50-beta for Unicode via pasteboard"}
        return caps

    # ── simctl inventory ────────────────────────────────────────────────────
    def _simctl(self, *args: str, timeout: float = 180.0, check: bool = True):
        return run(["xcrun", "simctl", *args], timeout=timeout, check=check)

    def _json(self, *args: str, timeout: float = 420.0) -> Any:
        out = self._simctl(*args, "-j", timeout=timeout).stdout
        text = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
        return json.loads(text)

    def _listing(self, *args: str, timeout: float = 420.0) -> Any:
        """`simctl list`, tolerant of a cold CoreSimulator.

        The first simctl call on a fresh macOS VM starts CoreSimulator and has
        been measured at 2-4 minutes; one run died on `list runtimes` after 180 s
        while the device was perfectly fine. Retry once instead of failing a
        session because the tooling was still waking up.
        """
        try:
            return self._json(*args, timeout=timeout)
        except MobileLabError as exc:
            if "timed out" not in str(exc).lower():
                raise
            self.log(f"simctl {' '.join(args)} timed out; retrying once (cold CoreSimulator)")
            return self._json(*args, timeout=timeout)

    def runtimes(self) -> List[Dict[str, Any]]:
        data = self._listing("list", "runtimes")
        out = []
        for rt in data.get("runtimes", []):
            if not rt.get("identifier", "").startswith("com.apple.CoreSimulator.SimRuntime.iOS"):
                continue
            out.append({
                "id": rt.get("identifier"),
                "name": rt.get("name"),
                "version": rt.get("version"),
                "available": bool(rt.get("isAvailable")),
                "platform": "ios",
                # simctl lists which device types this runtime can actually run;
                # creating anything else fails with "403 Incompatible device".
                # The entries are objects ({"identifier": ...}), not strings.
                "supported_device_types": [
                    d.get("identifier") if isinstance(d, dict) else d
                    for d in (rt.get("supportedDeviceTypes") or [])
                ],
            })
        return sorted(out, key=lambda r: [int(p) for p in re.findall(r"\d+", r["version"] or "0")])

    def device_types(self) -> List[Dict[str, Any]]:
        data = self._listing("list", "devicetypes")
        return [{"id": d["identifier"], "name": d["name"]}
                for d in data.get("devicetypes", [])]

    def devices(self) -> List[Dict[str, Any]]:
        data = self._listing("list", "devices")
        out = []
        for runtime, items in data.get("devices", {}).items():
            for dev in items:
                out.append({
                    "platform": "ios",
                    "id": dev.get("udid"),
                    "name": dev.get("name"),
                    "runtime": runtime,
                    "state": dev.get("state"),
                    "available": bool(dev.get("isAvailable")),
                    "device_type": dev.get("deviceTypeIdentifier"),
                })
        return out

    def _pick_runtime(self) -> Dict[str, Any]:
        runtimes = [r for r in self.runtimes() if r["available"]]
        if not runtimes:
            raise EnvironmentBlocked(
                "no available iOS simulator runtime on this runner "
                "(install one with `xcrun simctl runtime add`)")
        want = (self.cfg.runtime or "").strip()
        if not want:
            return runtimes[-1]
        for rt in runtimes:
            if want in (rt["name"], rt["version"], rt["id"]) or want.lower() in (rt["name"] or "").lower():
                return rt
        raise NotFound(f"iOS runtime {want!r} not available; have "
                       + ", ".join(r["name"] for r in runtimes))

    def _pick_device_type(self, runtime: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Newest model of the requested family that this runtime can create.

        Sorting model names alphabetically picks "iPhone Xʀ" over "iPhone 17", and
        simctl then refuses it with "403 Incompatible device". Rank by the model
        number instead, and prefer the plain model over Pro/Max/mini variants.
        """
        types = self.device_types()
        raw_supported = (runtime.get("supported_device_types") or []) if runtime else []
        supported = {
            (item.get("identifier") if isinstance(item, dict) else item)
            for item in raw_supported
        } - {None}

        def usable(t: Dict[str, Any]) -> bool:
            return not supported or t["id"] in supported

        want = (self.cfg.device or "iPhone").strip()
        exact = next((t for t in types if t["name"] == want), None)
        if exact and usable(exact):
            return exact
        if not want.lower().startswith(("iphone", "ipad")):
            raise NotFound(f"no simulator device type matching {want!r}; "
                           f"examples: " + ", ".join(t["name"] for t in types[:5]))
        family = [t for t in types if t["name"].lower().startswith(want.lower()) and usable(t)]
        if not family and supported:
            # the exact model cannot run on this runtime: take the closest one that can
            base = "ipad" if want.lower().startswith("ipad") else "iphone"
            family = [t for t in types if t["name"].lower().startswith(base) and usable(t)]
        if not family and not supported:
            family = [t for t in types if t["name"].lower().startswith(want.lower())]
        if not family:
            raise NotFound(f"no simulator device type matching {want!r} on this runtime")
        chosen = max(family, key=lambda t: _device_rank(t["name"]))
        if exact and chosen["id"] != exact["id"]:
            self.log(f"{want} is not supported by this runtime; using {chosen['name']}")
        return chosen

    def _find_or_create_device(self, runtime: Dict[str, Any], dtype: Dict[str, Any]) -> str:
        wanted_state = "Booted"
        for dev in self.devices():
            if (dev["device_type"] == dtype["id"] and dev["runtime"] == runtime["id"]
                    and dev["available"]):
                self.log(f"reusing simulator {dev['name']} ({dev['id']}) state={dev['state']}")
                if dev["state"] != wanted_state:
                    pass
                return dev["id"]
        name = f"mobilelab-{dtype['name']}".replace(" ", "-")
        out = run_text(["xcrun", "simctl", "create", name, dtype["id"], runtime["id"]],
                       timeout=180).strip()
        udid = out.splitlines()[-1].strip()
        if not _udid_ok(udid):
            raise BackendError(f"unexpected simctl create output: {out!r}")
        self.log(f"created simulator {name} ({udid})")
        return udid

    # ── serve-sim ───────────────────────────────────────────────────────────
    def _resolve_serve_sim(self) -> str:
        if self._serve_sim_bin:
            return self._serve_sim_bin
        env = os.environ.get("MOBILELAB_SERVE_SIM")
        if env:
            self._serve_sim_bin = env
            return env
        found = shutil.which("serve-sim")
        if found:
            self._serve_sim_bin = found
            return found
        raise EnvironmentBlocked(
            "serve-sim CLI not found; install it with "
            "`npm i -g serve-sim@0.1.49` or set MOBILELAB_SERVE_SIM")

    def _start_serve_sim(self) -> None:
        binary = self._resolve_serve_sim()
        self.port = free_port(3200)
        log_path = self.artifact_path("serve-sim.log")
        log_fh = open(log_path, "ab", buffering=0)
        cmd = [binary, "-p", str(self.port), "--codec", self.cfg.codec, self.device_id]
        self.log(f"starting {' '.join(cmd)}")
        self.proc = subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT,
                                     start_new_session=True)
        self.http = HttpClient(f"http://127.0.0.1:{self.port}", timeout=30)
        http = self.http

        def healthy() -> bool:
            try:
                return http.request("GET", f"/helper/{self.device_id}/health", timeout=2)[0] == 200
            except MobileLabError:
                return False
        try:
            wait_for(healthy, timeout=200, interval=1.0, what="serve-sim helper health")
        except MobileLabError:
            raise BackendError("serve-sim did not become healthy",
                               detail={"log": tail_file(log_path, 4000)})
        self.log(f"serve-sim healthy on port {self.port}")
        self._routes = self._probe_routes()
        self.log(f"serve-sim routes: " + ", ".join(sorted(k for k, v in self._routes.items() if v)))

    def _probe_routes(self) -> Dict[str, bool]:
        """Discover which optional serve-sim routes this build actually serves.

        serve-sim's agent-facing routes (``/ax/snapshot``, ``/pasteboard``, ...)
        exist in 0.1.50 betas but not in the 0.1.49 stable release. Guessing
        would produce silent 404s mid-session, so we probe once at boot and
        degrade explicitly (see ``docs/COMPATIBILITY.md``).
        """
        assert self.http is not None
        routes: Dict[str, bool] = {}
        for name, path in (("ax_snapshot", "/ax/snapshot"),
                           ("ax_act", "/ax/act"),
                           ("screenshot", "/screenshot"),
                           ("pasteboard", "/pasteboard"),
                           ("buffer", "/buffer")):
            routes[name] = self._probe_route(path)
        # /stream.avcc is an endless binary stream that may stay silent until the
        # encoder produces its first chunk, so trust the response status and close
        # immediately — reading here would mark a working route as missing.
        import urllib.error
        import urllib.request
        try:
            resp = urllib.request.urlopen(
                urllib.request.Request(f"{self.http.base_url}{self.base}/stream.avcc"),
                timeout=6)
            routes["avcc"] = resp.status == 200
            resp.close()
        except urllib.error.HTTPError as exc:
            routes["avcc"] = exc.code not in (404, 501)
        except Exception as exc:  # noqa: BLE001
            self.log(f"route probe avcc failed: {exc}")
            routes["avcc"] = False
        return routes

    def _probe_route(self, path: str) -> bool:
        """Does this build serve `path`? A slow device must not read as "absent".

        The first call after boot can take seconds (the accessibility bridge is
        still warming), so a timeout is retried once before we give up and
        degrade — the alternative is a session that silently refuses element refs.
        """
        assert self.http is not None
        for attempt in (1, 2):
            try:
                status, _payload, _headers = self.http.request(
                    "GET", f"{self.base}{path}", timeout=15)
                # 200 = served; 405/415 = route exists but wants POST/JSON; 404 = absent
                return status not in (404, 501)
            except Exception as exc:  # noqa: BLE001 - a probe must never break boot
                if attempt == 2:
                    self.log(f"route probe {path} failed: {exc}")
                    return False
                time.sleep(1.5)
        return False

    # ── optional ScreenCaptureKit helper ───────────────────────────────────
    def _helper_binary(self) -> Optional[str]:
        """Build tools/sck-capture on demand; None if it cannot be produced."""
        root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))))
        out_dir = os.path.join(root, "build", "sck")
        binary = os.path.join(out_dir, "sck-stream")
        if os.path.isfile(binary):
            return binary
        script = os.path.join(root, "tools", "sck-capture", "build.sh")
        if not os.path.isfile(script):
            return None
        try:
            run(["bash", script, out_dir], timeout=300, check=False)
        except Exception as exc:  # noqa: BLE001
            self.log(f"capture helper build failed: {exc}")
        return binary if os.path.isfile(binary) else None

    def _maybe_start_capture_helper(self) -> None:
        """Start the window-capture helper when asked, never failing the session.

        Off by default: it captures the Simulator window instead of the framebuffer,
        so it depends on the window being visible and unfitted — a real difference in
        behaviour, not just a faster pipe.
        """
        if os.environ.get("MOBILELAB_CAPTURE_HELPER", "").lower() not in ("1", "on", "true"):
            return
        try:
            self._start_capture_helper()
        except Exception as exc:  # noqa: BLE001
            # Optional surface: never let it break a session. (It did once: the
            # artifact directory did not exist yet when opening the helper's log, and
            # the exception killed prepare() after serve-sim was already healthy.)
            self.log(f"capture helper not started: {type(exc).__name__}: {exc}")
            self._stop_capture_helper()

    def _start_capture_helper(self) -> None:
        binary = self._helper_binary()
        if not binary:
            self.log("capture helper requested but not available; using serve-sim")
            return
        self.helper_port = free_port(3210)
        log_path = self.artifact_path("sck-stream.log")
        os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
        handle = open(log_path, "ab", buffering=0)
        self._helper_proc = subprocess.Popen(
            [binary, "--port", str(self.helper_port)],
            stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.time() + 30
        while time.time() < deadline:
            if self._helper_healthy():
                self.log(f"capture helper streaming on port {self.helper_port}")
                return
            if self._helper_proc.poll() is not None:
                self.log("capture helper exited during startup; using serve-sim")
                self._stop_capture_helper()
                return
            time.sleep(1)
        self.log("capture helper did not answer /health in 30s; using serve-sim")
        self._stop_capture_helper()

    def _helper_healthy(self) -> bool:
        if not self.helper_port:
            return False
        import urllib.request
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.helper_port}/health", timeout=3) as resp:
                return resp.status == 200
        except Exception:  # noqa: BLE001
            return False

    def _helper_chunks(self) -> Iterator[bytes]:
        assert self.helper_port
        import urllib.request
        resp = urllib.request.urlopen(
            urllib.request.Request(
                f"http://127.0.0.1:{self.helper_port}/stream.avcc",
                headers={"Accept": "application/octet-stream"}),
            timeout=30)
        self.log("avcc client attached (capture helper)")
        read = getattr(resp, "read1", None) or resp.read
        try:
            while True:
                data = read(65536)
                if not data:
                    break
                yield data
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

    def _stop_capture_helper(self) -> None:
        proc, self._helper_proc = self._helper_proc, None
        self.helper_port = None
        if proc and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except (OSError, ProcessLookupError):
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except (OSError, ProcessLookupError):
                    pass

    def _stop_serve_sim(self) -> None:
        self._stop_capture_helper()
        self._drop_ws()
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            except (OSError, ProcessLookupError):
                try:
                    self.proc.terminate()
                except OSError:
                    pass
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
                except OSError:
                    pass
        self.proc = None
        self.http = None
        self.port = None

    # ── lifecycle ───────────────────────────────────────────────────────────
    def prepare(self) -> None:
        if shutil.which("xcrun") is None:
            raise EnvironmentBlocked("xcrun not found: iOS needs a macOS runner")
        runtime = self._pick_runtime()
        dtype = self._pick_device_type(runtime)
        self.log(f"runtime={runtime['name']} device_type={dtype['name']}")
        udid = self._find_or_create_device(runtime, dtype)
        self.device_id = udid

        started = time.time()
        self._boot(udid)
        self._boot_seconds = round(time.time() - started, 2)
        self.log(f"booted {udid} in {self._boot_seconds}s")

        self._start_serve_sim()
        self._maybe_start_capture_helper()
        self.info = {
            "udid": udid,
            "model": dtype["name"],
            "runtime": runtime["name"],
            "runtime_version": runtime["version"],
            "serve_sim_port": self.port,
            "serve_sim_routes": sorted(k for k, v in self._routes.items() if v),
            "capture_helper_port": self.helper_port,
            "boot_seconds": self._boot_seconds,
        }
        if self.cfg.app:
            self.install_app(self.cfg.app)
        if self.cfg.bundle_id:
            # A launch that does not come back must not destroy a session that is
            # otherwise usable: the screenshots and the window still exist, and
            # the caller can inspect what happened. Record it and carry on.
            try:
                self.info["app_launch"] = self.launch_app(self.cfg.bundle_id)
            except MobileLabError as exc:
                self.info["app_launch"] = {"bundle_id": self.cfg.bundle_id,
                                           "error": exc.message,
                                           "detail": exc.detail}
                self.log(f"app {self.cfg.bundle_id} did not launch: {exc.message}")
        if self.cfg.recording:
            self.start_recording({})

    def _boot(self, udid: str) -> None:
        state = self._device_state(udid)
        if state == "Booted":
            self.log("device already booted")
        else:
            run(["xcrun", "simctl", "boot", udid], timeout=180)
        try:
            run(["xcrun", "simctl", "bootstatus", udid, "-b"], timeout=420, check=True)
        except MobileLabError as exc:
            # A simulator left shut down mid-session can wedge: bootstatus waits
            # forever and the runner burns minutes. Erase + boot is the one
            # recovery that works without a human, and it is destructive only to
            # the simulator's own data (which a throwaway session does not keep).
            self.log(f"bootstatus failed ({exc.message}); erasing {udid} and booting again")
            run(["xcrun", "simctl", "shutdown", udid], timeout=120, check=False)
            run(["xcrun", "simctl", "erase", udid], timeout=300, check=False)
            run(["xcrun", "simctl", "boot", udid], timeout=240)
            run(["xcrun", "simctl", "bootstatus", udid, "-b"], timeout=420, check=True)
            self.log(f"recovered {udid} after erase")
        # The accessibility bridge (serve-sim /ax, /ax/snapshot) needs the
        # Simulator GUI process; a purely headless boot renders frames and takes
        # HID input but reports "Accessibility unavailable on this simulator".
        # serve-sim's own CI does exactly this (`open -ga Simulator`) after boot.
        self._ensure_simulator_gui()

    def _ensure_simulator_gui(self, wait_seconds: float = 90.0) -> bool:
        """Make sure Simulator.app is running: serve-sim's AX bridge needs it.

        `open -ga` is not enough on its own — on a cold runner it can return
        without a window ever appearing, and then every AX call answers
        "Accessibility unavailable on this simulator". Ask, then verify.
        """
        if os.environ.get("MOBILELAB_SIMULATOR_GUI", "1") == "0":
            return False
        if _pgrep("Simulator"):
            self.log("Simulator.app already running; accessibility bridge can attach")
            return True
        try:
            subprocess.Popen(["open", "-ga", "Simulator"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError as exc:  # noqa: BLE001
            self.log(f"could not request Simulator.app ({exc}); continuing")
            return False
        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            if _pgrep("Simulator"):
                self.log("Simulator.app started; accessibility bridge can attach")
                return True
            time.sleep(2)
        self.log(f"Simulator.app did not start within {int(wait_seconds)}s; "
                 f"AX operations may be unavailable")
        return False

    def _nudge_simulator(self) -> None:
        """Ask the Simulator window to come forward so its AX space repopulates.

        Purely best effort: if it does not help, the retry loop fails with the
        bridge's own message instead of pretending the screen had no controls.
        """
        if os.environ.get("MOBILELAB_SIMULATOR_GUI", "1") == "0":
            return
        try:
            subprocess.Popen(["open", "-ga", "Simulator"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            run(["osascript", "-e", 'tell application "Simulator" to activate'],
                timeout=20, check=False)
            self.log("asked Simulator.app to come forward; retrying accessibility")
        except Exception as exc:  # noqa: BLE001
            self.log(f"could not nudge Simulator.app ({exc}); continuing")

    def _device_state(self, udid: str) -> str:
        for dev in self.devices():
            if dev["id"] == udid:
                return dev["state"] or "Unknown"
        raise NotFound(f"simulator {udid} not found")

    def teardown(self) -> None:
        udid = self.device_id
        try:
            if self._recording.get("active"):
                try:
                    self.stop_recording({})
                except MobileLabError as exc:
                    self.log(f"recording stop during teardown failed: {exc}")
        finally:
            self._stop_serve_sim()
        if udid:
            run(["xcrun", "simctl", "shutdown", udid], timeout=120, check=False)
            self.log(f"shut down {udid}")

    def start_device(self, params: Dict[str, Any]) -> Dict[str, Any]:
        self._boot(self.device_id or "")
        return {"state": "booted"}

    def stop_device(self, params: Dict[str, Any]) -> Dict[str, Any]:
        self._simctl("shutdown", self.device_id or "", timeout=120, check=False)
        return {"state": "shutdown"}

    def restart_device(self, params: Dict[str, Any]) -> Dict[str, Any]:
        self._stop_serve_sim()
        self._simctl("shutdown", self.device_id or "", timeout=120, check=False)
        started = time.time()
        self._boot(self.device_id or "")
        self._start_serve_sim()
        self._config_cache = None
        return {"state": "booted", "seconds": round(time.time() - started, 2)}

    def reset_device(self, params: Dict[str, Any]) -> Dict[str, Any]:
        self._stop_serve_sim()
        self._simctl("shutdown", self.device_id or "", timeout=120, check=False)
        self._simctl("erase", self.device_id or "", timeout=300)
        self._boot(self.device_id or "")
        self._start_serve_sim()
        self._config_cache = None
        return {"state": "booted", "erased": True}

    # ── HTTP plumbing ───────────────────────────────────────────────────────
    @property
    def base(self) -> str:
        return f"/helper/{self.device_id}"

    def _get_json(self, path: str, timeout: float = 60.0) -> Any:
        assert self.http is not None
        return self.http.json("GET", path, timeout=timeout)

    def _post_json(self, path: str, body: Any, timeout: float = 60.0) -> Any:
        assert self.http is not None
        return self.http.json("POST", path, body=body, timeout=timeout)

    def screen_config(self) -> Dict[str, Any]:
        if self._config_cache is None:
            self._config_cache = self._get_json(f"{self.base}/config")
        cached = self._config_cache
        if cached is None:  # pragma: no cover - _get_json either returns or raises
            raise DeviceError("serve-sim /config returned nothing")
        return cached

    # ── HID channel ─────────────────────────────────────────────────────────
    def _ensure_ws(self) -> WebSocket:
        if self._ws is not None:
            return self._ws
        assert self.port is not None
        self._ws = WebSocket("127.0.0.1", self.port, f"{self.base}/ws", timeout=15)
        return self._ws

    def _drop_ws(self) -> None:
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:  # noqa: BLE001 - closing a dead socket
                pass
        self._ws = None

    def _hid(self, tag: int, payload: Dict[str, Any]) -> None:
        ws = self._ensure_ws()
        try:
            ws.send_binary(bytes([tag]) + json.dumps(payload).encode())
        except (OSError, BackendError):
            self._drop_ws()
            raise

    def _screen_size(self) -> Tuple[int, int]:
        cfg = self.screen_config()
        width, height = int(cfg.get("width") or 0), int(cfg.get("height") or 0)
        if width <= 0 or height <= 0:
            raise DeviceError("serve-sim reported no framebuffer size",
                              detail={"config": cfg})
        return width, height

    def _ratio(self, x: float, y: float) -> Tuple[float, float]:
        width, height = self._screen_size()
        return x / width, y / height

    # ── operations ──────────────────────────────────────────────────────────
    def get_device_info(self, params: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self.screen_config()
        return {**self.info, "screen": cfg, "state": self._device_state(self.device_id or ""),
                "capabilities": self.capabilities()}

    def screenshot(self, params: Dict[str, Any]) -> Dict[str, Any]:
        fmt = params.get("format", "png")
        name = params.get("name") or f"screenshot-{int(time.time() * 1000)}.{fmt}"
        target = self.artifact_path(name)
        if self._routes.get("screenshot"):
            assert self.http is not None
            try:
                payload = self.http.get_bytes(f"{self.base}/screenshot?format={fmt}", timeout=60)
                if payload.startswith(b"\x89PNG") or payload.startswith(b"\xff\xd8"):
                    return self._record_artifact(name, payload)
                self.log("serve-sim /screenshot returned a non-image; falling back to simctl")
            except MobileLabError as exc:
                self.log(f"serve-sim /screenshot failed ({exc.message}); using simctl")
        # serve-sim <0.1.50 has no /screenshot route: simctl writes the PNG directly.
        started = time.time()
        run(["xcrun", "simctl", "io", self.device_id or "", "screenshot", target],
            timeout=120, check=True)
        with open(target, "rb") as fh:
            payload = fh.read()
        if not payload.startswith(b"\x89PNG"):
            raise DeviceError("simctl screenshot did not produce a PNG",
                              detail={"bytes": len(payload)})
        return {"name": name, "path": target, "bytes": len(payload),
                "via": "simctl", "seconds": round(time.time() - started, 2)}

    def get_ui_tree(self, params: Dict[str, Any]) -> Dict[str, Any]:
        attempts = int(params.get("attempts", 10))
        last: Optional[MobileLabError] = None
        for attempt in range(1, attempts + 1):
            try:
                if self._routes.get("ax_snapshot"):
                    all_flag = "1" if params.get("all", True) else "0"
                    payload = self._get_json(f"{self.base}/ax/snapshot?all={all_flag}", timeout=90)
                else:
                    payload = self._get_json(f"{self.base}/ax", timeout=90)
                if params.get("all", True) and _ref_count(payload) == 0:
                    # serve-sim answers an empty tree ("native AX returned 0
                    # elements in 0x0 AX space") when its AX space was torn down,
                    # typically right after an app launch. Retry, and halfway
                    # through ask the Simulator GUI to come back.
                    raise MobileLabError(
                        "accessibility tree is empty (0 elements)",
                        code="ax_empty", status=503)
                return payload
            except MobileLabError as exc:
                last = exc
                if exc.status != 503:
                    raise
                # serve-sim answers 503 ax_unavailable while the bridge warms up
                # (or when Simulator.app has not been opened yet).
                if attempt < attempts:
                    if attempt == 5:
                        self._nudge_simulator()
                    self.log(f"accessibility not ready (attempt {attempt}/{attempts}): "
                             f"{exc.message[:80]}; retrying")
                    time.sleep(min(3 + 2 * attempt, 12))
        assert last is not None
        raise DeviceError(
            f"accessibility bridge unavailable after {attempts} attempts: {last.message}",
            detail={"hint": "the simulator needs Simulator.app running "
                            "(MOBILELAB_SIMULATOR_GUI=1) for the AX bridge",
                    "serve_sim_routes": self.info.get("serve_sim_routes")}) from last

    def tap(self, params: Dict[str, Any]) -> Dict[str, Any]:
        ref = params.get("ref")
        if ref:
            if not self._routes.get("ax_act"):
                raise UnsupportedOperation(
                    "tap", "ios",
                    "element refs need serve-sim's /ax/act route (0.1.50+); "
                    "tap pixel coordinates instead")
            body = {"ref": ref}
            if params.get("action"):
                body["action"] = params["action"]
            if params.get("settle"):
                body["settle"] = True
            if params.get("timeout_ms"):
                body["timeoutMs"] = params["timeout_ms"]
            return self._post_json(f"{self.base}/ax/act", body, timeout=120)
        x, y = float(params["x"]), float(params["y"])
        rx, ry = self._ratio(x, y)
        self._hid(TAG_TOUCH, {"type": "begin", "x": rx, "y": ry})
        time.sleep(0.05)
        self._hid(TAG_TOUCH, {"type": "end", "x": rx, "y": ry})
        return {"tapped": {"x": x, "y": y}, "normalized": {"x": round(rx, 5), "y": round(ry, 5)}}

    def _drag(self, x1: float, y1: float, x2: float, y2: float,
              duration_ms: int = 400, steps: int = 12) -> None:
        rx1, ry1 = self._ratio(x1, y1)
        rx2, ry2 = self._ratio(x2, y2)
        self._hid(TAG_TOUCH, {"type": "begin", "x": rx1, "y": ry1})
        delay = max(0.01, duration_ms / 1000.0 / max(1, steps))
        for i in range(1, steps + 1):
            t = i / steps
            self._hid(TAG_TOUCH, {"type": "move",
                                  "x": rx1 + (rx2 - rx1) * t,
                                  "y": ry1 + (ry2 - ry1) * t})
            time.sleep(delay)
        self._hid(TAG_TOUCH, {"type": "end", "x": rx2, "y": ry2})

    def swipe(self, params: Dict[str, Any]) -> Dict[str, Any]:
        self._drag(float(params["x1"]), float(params["y1"]),
                   float(params["x2"]), float(params["y2"]),
                   int(params.get("duration_ms", 400)))
        return {"swiped": {k: params[k] for k in ("x1", "y1", "x2", "y2")}}

    def scroll(self, params: Dict[str, Any]) -> Dict[str, Any]:
        dy = float(params.get("dy", -120))
        dx = float(params.get("dx", 0))
        payload: Dict[str, Any] = {"dx": dx, "dy": dy}
        if "x" in params and "y" in params:
            rx, ry = self._ratio(float(params["x"]), float(params["y"]))
            payload.update({"x": rx, "y": ry})
        self._hid(TAG_SCROLL, payload)
        return {"scrolled": {"dx": dx, "dy": dy}}

    def type_text(self, params: Dict[str, Any]) -> Dict[str, Any]:
        text = params.get("text")
        if not isinstance(text, str) or text == "":
            raise MobileLabError("type_text needs a non-empty 'text'", code="bad_request", status=400)
        if not self._routes.get("pasteboard"):
            return self._type_via_cli(text)
        assert self.http is not None
        status, payload, _ = self.http.request(
            "POST", f"/pasteboard?device={self.device_id}", body={"text": text}, timeout=60)
        if status >= 400:
            raise DeviceError("pasteboard staging failed",
                              detail={"status": status, "body": payload[:500].decode("utf-8", "replace")})
        # Cmd+V: GUI modifier + V (USB HID usage 0x19), through the HID channel.
        for msg in ({"type": "down", "usage": HID["gui"]},
                    {"type": "down", "usage": 0x19},
                    {"type": "up", "usage": 0x19},
                    {"type": "up", "usage": HID["gui"]}):
            self._hid(TAG_KEY, msg)
            time.sleep(0.02)
        return {"typed": text, "via": "pasteboard+cmd-v"}

    def _type_via_cli(self, text: str) -> Dict[str, Any]:
        """serve-sim 0.1.49 has no pasteboard route; its CLI types through the
        same HID channel using the simulator's US keyboard."""
        if any(ord(ch) > 0x7E for ch in text):
            raise UnsupportedOperation(
                "type_text", "ios",
                "this serve-sim build has no /pasteboard route, so it can only type "
                "through a US keyboard; non-ASCII text is refused rather than mangled "
                "(install a build that serves /pasteboard to type Unicode)")
        binary = self._resolve_serve_sim()
        proc = run([binary, "type", "--stdin", "-d", self.device_id or ""],
                   timeout=90, check=False, input_bytes=text.encode())
        if proc.returncode != 0:
            raise DeviceError("serve-sim type failed",
                              detail={"stderr": (proc.stderr or b"").decode("utf-8", "replace")[:600]})
        return {"typed": text, "via": "serve-sim type (US keyboard)"}

    def press_key(self, params: Dict[str, Any]) -> Dict[str, Any]:
        name = str(params.get("key", "home")).strip().lower()
        button = BUTTON_ALIASES.get(name)
        if button:
            self._hid(TAG_BUTTON, {"button": button})
            return {"pressed": name, "via": "hardware button"}
        usage = KEY_USAGES.get(name)
        if usage is None:
            raise UnsupportedOperation(
                "press_key", "ios",
                f"key {name!r} is not mapped; supported: "
                + ", ".join(sorted(set(BUTTON_ALIASES) | set(KEY_USAGES))))
        self._hid(TAG_KEY, {"type": "down", "usage": usage})
        time.sleep(0.02)
        self._hid(TAG_KEY, {"type": "up", "usage": usage})
        return {"pressed": name, "via": "hid keyboard", "usage": usage}

    def rotate(self, params: Dict[str, Any]) -> Dict[str, Any]:
        want = str(params.get("orientation", "portrait")).strip().lower()
        value = ORIENTATIONS.get(want)
        if not value:
            raise MobileLabError(f"unknown orientation {want!r}", code="bad_request", status=400)
        self._hid(TAG_ORIENTATION, {"orientation": value})
        self._config_cache = None
        return {"orientation": value}

    def install_app(self, app_or_params: Any) -> Dict[str, Any]:
        path = app_or_params if isinstance(app_or_params, str) else (app_or_params or {}).get("path")
        if not path:
            raise MobileLabError("install_app needs 'path'", code="bad_request", status=400)
        path = os.path.abspath(path)
        if not os.path.exists(path):
            raise NotFound(f"app bundle not found: {path}")
        if path.endswith(".ipa"):
            raise UnsupportedOperation(
                "install_app", "ios",
                "device .ipa archives are not installable on a simulator; build for "
                "the simulator (xcodebuild -sdk iphonesimulator) and pass the .app")
        bundle_path = path
        tmpdir = None
        if path.endswith(".zip"):
            tmpdir = tempfile.mkdtemp(prefix="mobilelab-app-")
            run(["unzip", "-q", path, "-d", tmpdir], timeout=300, check=True)
            found = []
            for root, dirs, _files in os.walk(tmpdir):
                for d in dirs:
                    if d.endswith(".app"):
                        found.append(os.path.join(root, d))
                dirs[:] = [d for d in dirs if not d.endswith(".app")]
            if not found:
                raise DeviceError("no .app bundle inside the archive", detail={"path": path})
            bundle_path = found[0]
        if not os.path.isdir(bundle_path):
            raise DeviceError(f"not an .app bundle: {bundle_path}")
        started = time.time()
        run(["xcrun", "simctl", "install", self.device_id or "", bundle_path],
            timeout=300, check=True)
        bundle_id = self._bundle_id_of(bundle_path)
        self.log(f"installed {bundle_path} ({bundle_id}) in {round(time.time() - started, 2)}s")
        return {"installed": bundle_path, "bundle_id": bundle_id,
                "seconds": round(time.time() - started, 2)}

    @staticmethod
    def _bundle_id_of(app_path: str) -> Optional[str]:
        plist = os.path.join(app_path, "Info.plist")
        if not os.path.exists(plist):
            return None
        try:
            out = run_text(["plutil", "-extract", "CFBundleIdentifier", "raw", "-o", "-", plist],
                           timeout=30)
            return out.strip() or None
        except MobileLabError:
            return None

    def uninstall_app(self, params: Dict[str, Any]) -> Dict[str, Any]:
        bundle = params.get("bundle_id") or params.get("bundle")
        if not bundle:
            raise MobileLabError("uninstall_app needs 'bundle_id'", code="bad_request", status=400)
        run(["xcrun", "simctl", "uninstall", self.device_id or "", bundle], timeout=120, check=True)
        return {"uninstalled": bundle}

    def launch_app(self, app_or_params: Any) -> Dict[str, Any]:
        if isinstance(app_or_params, str):
            params: Dict[str, Any] = {"bundle_id": app_or_params}
        else:
            params = app_or_params or {}
        bundle = params.get("bundle_id") or params.get("bundle")
        if not bundle:
            raise MobileLabError("launch_app needs 'bundle_id'", code="bad_request", status=400)
        args = ["xcrun", "simctl", "launch"]
        if params.get("terminate", True):
            args.append("--terminate-running-process")
        args += [self.device_id or "", bundle]
        extra = params.get("args") or []
        if isinstance(extra, list):
            args += [str(a) for a in extra]

        # A cold simulator can spend minutes in SpringBoard: `simctl launch` then
        # blocks past any sensible timeout while the app is in fact starting.
        # Retry once with a longer budget, and after a timeout ask the device
        # whether the process exists instead of reporting a failure we cannot
        # substantiate.
        out = ""
        last_error: Optional[BaseException] = None
        for attempt, timeout in enumerate((60.0, 180.0), start=1):
            try:
                out = run_text(args, timeout=timeout).strip()
                break
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                self.log(f"launch attempt {attempt} for {bundle} did not return: {exc}")
                pid_now = self._running_pid(bundle)
                if pid_now is not None:
                    return {"launched": bundle, "pid": pid_now, "output": out,
                            "note": "simctl launch blocked but the process is running"}
                time.sleep(3.0)

        pid = None
        match = re.search(r":\s*(\d+)\s*$", out)
        if match:
            pid = int(match.group(1))
        if pid is None and not out:
            pid = self._running_pid(bundle)
            if pid is None:
                raise DeviceError(
                    f"could not launch {bundle} on {self.device_id}",
                    detail={"attempts": 2, "last_error": str(last_error) if last_error else "",
                            "hint": "the simulator may still be booting; screenshot "
                                    "before retrying"})
        return {"launched": bundle, "pid": pid, "output": out}

    def _running_pid(self, bundle: str) -> Optional[int]:
        """Is the app actually up? launchctl is the authority, not our patience."""
        try:
            listing = run_text(["xcrun", "simctl", "spawn", self.device_id or "",
                                "launchctl", "list"], timeout=60)
        except Exception:  # noqa: BLE001
            return None
        for line in listing.splitlines():
            if bundle in line and "UIKitApplication" in line:
                head = line.split()
                if head and head[0].isdigit():
                    return int(head[0])
        return None

    def terminate_app(self, params: Dict[str, Any]) -> Dict[str, Any]:
        bundle = params.get("bundle_id") or params.get("bundle")
        if not bundle:
            raise MobileLabError("terminate_app needs 'bundle_id'", code="bad_request", status=400)
        proc = run(["xcrun", "simctl", "terminate", self.device_id or "", bundle],
                   timeout=60, check=False)
        return {"terminated": bundle, "returncode": proc.returncode}

    def list_apps(self, params: Dict[str, Any]) -> Dict[str, Any]:
        data = self._json("listapps", self.device_id or "", timeout=120)
        apps = []
        for bundle_id, meta in (data or {}).items():
            if not isinstance(meta, dict):
                continue
            apps.append({
                "bundle_id": bundle_id,
                "name": meta.get("CFBundleDisplayName") or meta.get("CFBundleName"),
                "version": meta.get("CFBundleShortVersionString"),
                "type": meta.get("ApplicationType"),
            })
        return {"apps": sorted(apps, key=lambda a: a["bundle_id"])}

    def open_url(self, params: Dict[str, Any]) -> Dict[str, Any]:
        url = params.get("url")
        if not url:
            raise MobileLabError("open_url needs 'url'", code="bad_request", status=400)
        url = str(url)
        scheme = url.split(":", 1)[0].lower()
        if scheme in ("file", "javascript", "data", "vbscript", "blob"):
            raise BadRequest(f"scheme {scheme!r} is not allowed")
        if any(ch.isspace() for ch in url):
            raise BadRequest("url contains whitespace")
        # simctl owns this: no serve-sim version dependency, fixed argv.
        run(["xcrun", "simctl", "openurl", self.device_id or "", url], timeout=60, check=True)
        return {"opened": url, "via": "simctl"}

    def get_logs(self, params: Dict[str, Any]) -> Dict[str, Any]:
        seconds = int(params.get("seconds", 30))
        limit = int(params.get("limit", 400))
        predicate = params.get("predicate")
        args = ["xcrun", "simctl", "spawn", self.device_id or "", "log", "show",
                "--last", f"{seconds}s", "--style", "compact"]
        if predicate:
            args += ["--predicate", str(predicate)]
        try:
            proc = run(args, timeout=float(params.get("timeout", 45)), check=False)
        except MobileLabError as exc:
            raise DeviceError(f"log show failed: {exc.message}") from exc
        text = (proc.stdout or b"").decode("utf-8", "replace")
        lines = [ln for ln in text.splitlines() if ln.strip()][-limit:]
        return {"lines": lines, "count": len(lines), "seconds": seconds,
                "returncode": proc.returncode}

    # ── recording ───────────────────────────────────────────────────────────
    def start_recording(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if self._recording.get("active"):
            raise MobileLabError("a recording is already running",
                                 code="conflict", status=409)
        assert self.http is not None
        query = urllib.parse.urlencode({
            "codec": params.get("codec", "h264"),
            "fps": int(params.get("fps", 30)),
            "index": "1",
        })
        status, payload, _ = self.http.request(
            "POST", f"{self.base}/recording/start?{query}", timeout=60)
        body = payload.decode("utf-8", "replace")
        if status >= 400:
            raise DeviceError(f"recording start failed: {body[:400]}", detail={"status": status})
        self._recording = {"active": True, "started_at": time.time(), "query": query}
        return {"recording": True, "detail": body[:400]}

    def stop_recording(self, params: Dict[str, Any]) -> Dict[str, Any]:
        assert self.http is not None
        status, payload, headers = self.http.request(
            "POST", f"{self.base}/recording/stop", timeout=300)
        self._recording = {}
        if status >= 400:
            raise DeviceError("recording stop failed",
                              detail={"status": status,
                                      "body": payload[:400].decode("utf-8", "replace")})
        if len(payload) < 1000 or b"ftyp" not in payload[:64]:
            raise DeviceError("recording stop did not return an MP4",
                              detail={"bytes": len(payload),
                                      "head": payload[:64].hex()})
        name = params.get("name") or f"recording-{int(time.time())}.mp4"
        info = self._record_artifact(name, payload)
        info["content_type"] = headers.get("Content-Type")
        return info

    # ── waiting ─────────────────────────────────────────────────────────────
    def wait_for_idle(self, params: Dict[str, Any]) -> Dict[str, Any]:
        timeout = float(params.get("timeout", 15))
        started = time.time()
        if self._routes.get("ax_snapshot"):
            timeout_ms = int(timeout * 1000)
            result = self._get_json(f"{self.base}/ax/settle?timeoutMs={timeout_ms}",
                                    timeout=timeout + 30)
            return {"idle_after_seconds": round(time.time() - started, 2), "result": result}
        # No /ax/settle on this build: poll the accessibility tree until it stops changing.
        settle = float(params.get("settle_ms", 900)) / 1000.0
        last = None
        stable_since = time.time()
        while time.time() - started < timeout:
            tree = self.get_ui_tree({"all": True})
            signature = json.dumps(tree, sort_keys=True)[:20000]
            if signature != last:
                last = signature
                stable_since = time.time()
            elif time.time() - stable_since >= settle:
                return {"idle_after_seconds": round(time.time() - started, 2),
                        "via": "tree-stability"}
            time.sleep(0.35)
        return {"idle": False, "idle_after_seconds": round(time.time() - started, 2),
                "note": "accessibility tree kept changing until the timeout"}

    @staticmethod
    def _walk(node: Any) -> Iterator[Dict[str, Any]]:
        if isinstance(node, dict):
            yield node
            for value in node.values():
                yield from IOSBackend._walk(value)
        elif isinstance(node, list):
            for item in node:
                yield from IOSBackend._walk(item)

    def _match_element(self, tree: Any, selector: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        keys = ("label", "identifier", "title", "value", "text", "name")
        query = str(selector.get("text") or selector.get("label") or selector.get("id") or "")
        exact = bool(selector.get("exact"))
        ref_wanted = selector.get("ref")
        for node in self._walk(tree):
            if ref_wanted and str(node.get("ref")) == str(ref_wanted):
                return node
            if not query:
                continue
            for key in keys:
                value = node.get(key)
                if isinstance(value, str) and value:
                    if (value == query) if exact else (query.lower() in value.lower()):
                        return node
        return None

    def wait_for_element(self, params: Dict[str, Any]) -> Dict[str, Any]:
        timeout = float(params.get("timeout", 20))
        selector = params.get("selector") or params
        started = time.time()
        last: Dict[str, Any] = {}

        def found():
            nonlocal last
            tree = self.get_ui_tree({"all": True})
            match = self._match_element(tree, selector)
            if match:
                return match
            last = {"nodes": sum(1 for _ in self._walk(tree))}
            return None
        node = wait_for(found, timeout=timeout, interval=0.75,
                        what=f"element {selector}")
        return {"found": node, "after_seconds": round(time.time() - started, 2)}

    # ── streaming ───────────────────────────────────────────────────────────
    def stream_avcc(self) -> Iterator[bytes]:
        """Raw H.264 chunks from serve-sim, forwarded untouched.

        Framing is serve-sim's: 4-byte big-endian length (tag + payload), then a
        tag byte — 0x01 avcC description, 0x02 keyframe, 0x03 delta, 0x04 a seed
        JPEG for the first paint. The browser's VideoDecoder owns the meaning, so
        this layer only moves bytes.

        The route check is eager on purpose: this must raise *before* the daemon
        writes a 200, otherwise an unsupported build answers with an empty body.
        """
        if self.helper_port and self._helper_healthy():
            # The capture helper measures ~11x the frame rate of serve-sim's own path.
            return self._helper_chunks()
        assert self.http is not None, "session not started"
        if not self._routes.get("avcc"):
            raise UnsupportedOperation(
                "get_stream", "ios",
                "this serve-sim build has no /stream.avcc; use the MJPEG relay")
        return self._avcc_chunks()

    def _avcc_chunks(self) -> Iterator[bytes]:
        assert self.http is not None
        import urllib.request
        resp = urllib.request.urlopen(
            urllib.request.Request(f"{self.http.base_url}{self.base}/stream.avcc",
                                   headers={"Accept": "application/octet-stream"}),
            timeout=30)
        self.log("avcc client attached")
        read = getattr(resp, "read1", None) or resp.read  # read1 = whatever is ready, no 64 KB wait
        try:
            while True:
                data = read(65536)
                if not data:
                    break
                yield data
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

    def stream_small_frames(self, fps: float = 8.0, size: int = 960,
                            quality: float = 0.6) -> Iterator[Frame]:
        """Poll serve-sim's rolling buffer of small frames.

        The full-resolution path is capped around 2 fps by serve-sim's per-frame
        work — measured at 1.99 fps for MJPEG and 1.92 for hardware H.264 on arm64.
        The buffer encodes *small* frames on its own cadence and hands back the
        latest one already encoded: 5.5 fps at 960 px and ~53 KB per frame on the
        same device. It is a "see what the app is doing" mode, not a video stream.
        """
        assert self.http is not None, "session not started"
        assert self.base
        start = self.http.request(
            "POST", f"{self.base}/buffer/start?fps={int(fps)}&size={int(size)}&quality={quality}")
        status, body, _ = start
        if status != 200:
            raise UnsupportedOperation(
                "get_stream", "ios",
                f"this serve-sim build has no rolling buffer (HTTP {status}: "
                f"{body[:120].decode('latin-1', 'replace')})")
        interval = 1.0 / max(1.0, min(fps, 15.0))
        last = b""
        try:
            while True:
                status, payload, headers = self.http.request("GET", f"{self.base}/buffer/frame", timeout=20)
                if status == 200 and payload and payload != last:
                    last = payload
                    yield Frame(payload=payload, at=time.time(), content_type="image/jpeg")
                elif status not in (200, 404):
                    self.log(f"buffer frame HTTP {status}; stopping")
                    break
                time.sleep(interval)
        finally:
            try:
                self.http.request("POST", f"{self.base}/buffer/stop", timeout=10)
            except Exception as exc:  # noqa: BLE001
                self.log(f"could not stop the buffer: {exc}")

    def stream_frames(self) -> Iterator[Frame]:
        assert self.http is not None, "session not started"
        url = f"{self.http.base_url}{self.base}/stream.mjpeg"
        import urllib.request
        resq = urllib.request.Request(url, headers={"Accept": "multipart/x-mixed-replace"})
        resp = urllib.request.urlopen(resq, timeout=30)
        self.log("mjpeg client attached")

        def chunks() -> Iterator[bytes]:
            while True:
                data = resp.read(16384)
                if not data:
                    break
                yield data
        try:
            for jpeg in parse_mjpeg_stream(chunks()):
                yield Frame(payload=jpeg, at=time.time(), content_type="image/jpeg")
        finally:
            try:
                resp.close()
            except OSError:
                pass
