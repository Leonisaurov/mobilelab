"""Android backend: Linux runner + Android SDK + Android Emulator + ADB.

The emulator is launched and owned by this backend (not by a CI action) so that
start / stop / restart / reset and TTL cleanup have exactly one owner. The
KVM setup and emulator flags follow ReactiveCircus/android-emulator-runner's
documented practice; see docs/RESOURCES.md for what was adopted and what was
replaced.

ADB never leaves loopback: the daemon talks to ``127.0.0.1:5554/5555`` locally.
Only the authenticated MobileLab HTTP API is reachable from outside the runner.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .base import Backend, Frame, SessionConfig
from .errors import BackendError, DeviceError, EnvironmentBlocked, MobileLabError, NotFound, UnsupportedOperation
from .util import Log, run, run_text, tail_file, wait_for

KEYCODES = {
    "home": 3, "back": 4, "menu": 82, "enter": 66, "tab": 61, "delete": 67,
    "backspace": 67, "power": 26, "volume_up": 24, "volume_down": 25, "mute": 164,
    "camera": 27, "app_switch": 187, "search": 84, "escape": 111,
    "up": 19, "down": 20, "left": 21, "right": 22, "space": 62,
    "wakeup": 224, "sleep": 223,
}

#: input text can only carry ASCII through `input text`; anything else needs a
#: guest IME. We refuse instead of silently dropping characters.
_ASCII_TEXT = re.compile(r"^[\x20-\x7e\t\n\r]*$")


def _screenrecord_started(pid_probe: str, remote_size: str) -> bool:
    """Is the take actually running?

    `pidof`/`pgrep` can be unavailable or match the wrong thing on some images,
    so a growing file on the device counts as evidence too. Either signal is
    enough; silence from both is a failure worth reporting.
    """
    if (pid_probe or "").strip():
        return True
    size = (remote_size or "").strip()
    return size.isdigit() and int(size) > 0


def _decode_install(proc) -> str:
    """adb writes some of its install chatter to stdout and some to stderr."""
    return ((proc.stdout or b"") + b"\n" + (proc.stderr or b"")).decode("utf-8", "replace").strip()


def _conflicting_package(output: str) -> Optional[str]:
    """Package name from INSTALL_FAILED_UPDATE_INCOMPATIBLE, if that is the error.

    Seen on a cached AVD that still holds an older build of the demo app: the
    signature changed, so `install -r` refuses to replace it and the fix is to
    uninstall the stale copy first.
    """
    if "INSTALL_FAILED_UPDATE_INCOMPATIBLE" not in output:
        return None
    match = re.search(r"Existing package ([\w.]+) signatures do not match", output)
    if match:
        return match.group(1)
    match = re.search(r"package:?\s+([a-zA-Z][\w.]*)\s+signatures", output)
    return match.group(1) if match else None


class AndroidBackend(Backend):
    platform = "android"
    SUPPORTED: Dict[str, Optional[str]] = {
        "start_device": None,
        "stop_device": "powers the emulator off; the session ends with it",
        "restart_device": "adb reboot + wait for sys.boot_completed",
        "reset_device": "restarts the emulator with -wipe-data",
        "get_device_info": None,
        "screenshot": "PNG via `adb exec-out screencap -p`",
        "get_ui_tree": "uiautomator window dump, normalized to JSON",
        "tap": "pixel coordinates; `input tap`",
        "swipe": None,
        "scroll": "one `input swipe` flick over the screen centre",
        "type_text": "ASCII only via `input text`; non-ASCII needs a guest IME",
        "press_key": "keycodes in KEYCODES; arbitrary characters unsupported",
        "rotate": "user_rotation with accelerometer rotation disabled",
        "install_app": "APK via `adb install -r -t`",
        "uninstall_app": None,
        "launch_app": "resolves the launcher component, then `am start -W`",
        "terminate_app": "`am force-stop`",
        "list_apps": "third-party packages with versions",
        "open_url": "ACTION_VIEW intent",
        "get_logs": "`adb logcat -d`, plus crash and ANR extraction",
        "start_recording": "`adb shell screenrecord` (device encoder, 180 s cap)",
        "stop_recording": None,
        "wait_for_element": None,
        "wait_for_idle": "waits until the uiautomator tree stops changing",
    }

    def __init__(self, cfg: SessionConfig, log: Log, artifact_dir: str):
        super().__init__(cfg, log, artifact_dir)
        self.sdk = self._resolve_sdk()
        self.adb = os.path.join(self.sdk, "platform-tools", "adb") if self.sdk else "adb"
        self.emulator_bin = os.path.join(self.sdk, "emulator", "emulator") if self.sdk else "emulator"
        self.serial: Optional[str] = None
        self.avd_name: Optional[str] = None
        self.proc: Optional[subprocess.Popen] = None
        self._boot_seconds: Optional[float] = None
        self._recording: Dict[str, Any] = {}
        self._serial_seen: List[str] = []

    # ── SDK plumbing ────────────────────────────────────────────────────────
    def avd_home(self) -> str:
        """One directory, given to every tool, so they cannot disagree.

        ``avdmanager`` (cmdline-tools ≥ 9) resolves AVDs from
        ``$ANDROID_AVD_HOME``, then ``$ANDROID_USER_HOME/avd``, then
        ``~/.android/avd``; ``emulator`` has its own order. Passing both
        variables explicitly to both is what makes them agree.
        """
        explicit = os.environ.get("MOBILELAB_AVD_HOME")
        if explicit:
            return explicit
        return os.environ.get("ANDROID_AVD_HOME") or os.path.expanduser("~/.android/avd")

    def _tool_env(self) -> Dict[str, str]:
        home = self.avd_home()
        return {
            "ANDROID_SDK_ROOT": self.sdk,
            "ANDROID_HOME": self.sdk,
            "ANDROID_AVD_HOME": home,
            "ANDROID_USER_HOME": os.path.dirname(home.rstrip("/")),
        }

    @staticmethod
    def _resolve_sdk() -> str:
        for candidate in (os.environ.get("MOBILELAB_ANDROID_SDK"),
                          os.environ.get("ANDROID_SDK_ROOT"),
                          os.environ.get("ANDROID_HOME"),
                          "/usr/local/lib/android/sdk"):
            if candidate and os.path.isdir(candidate):
                return candidate
        raise EnvironmentBlocked(
            "Android SDK not found; set ANDROID_SDK_ROOT or MOBILELAB_ANDROID_SDK")

    def _sdkmanager(self, *args: str, timeout: float = 1800) -> str:
        binary = os.path.join(self.sdk, "cmdline-tools", "latest", "bin", "sdkmanager")
        if not os.path.exists(binary):
            binary = shutil.which("sdkmanager") or ""
        if not binary:
            raise EnvironmentBlocked("sdkmanager not found")
        return run_text([binary, *args], timeout=timeout, env=self._tool_env())

    def _avdmanager(self, *args: str, timeout: float = 600) -> str:
        binary = os.path.join(self.sdk, "cmdline-tools", "latest", "bin", "avdmanager")
        if not os.path.exists(binary):
            binary = shutil.which("avdmanager") or ""
        if not binary:
            raise EnvironmentBlocked("avdmanager not found")
        return run_text([binary, *args], timeout=timeout, env=self._tool_env())

    def check_kvm(self) -> Dict[str, Any]:
        present = os.path.exists("/dev/kvm")
        readable = os.access("/dev/kvm", os.R_OK | os.W_OK) if present else False
        detail = {"path": "/dev/kvm", "present": present, "accessible": readable}
        if present:
            try:
                st = os.stat("/dev/kvm")
                detail["mode"] = oct(st.st_mode & 0o777)
                detail["gid"] = st.st_gid
                detail["groups"] = os.getgroups()
            except OSError:
                pass
        if not readable:
            raise EnvironmentBlocked(
                "KVM is not usable by this user; the emulator would fall back to "
                "software emulation (or refuse to start). On GitHub-hosted Ubuntu "
                "runners add the documented udev rule `KERNEL==\"kvm\", GROUP=\"kvm\", "
                "MODE=\"0666\"` before starting the emulator.",
                detail=detail)
        return detail

    # ── inventory ───────────────────────────────────────────────────────────
    def system_images(self) -> List[Dict[str, Any]]:
        root = os.path.join(self.sdk, "system-images")
        out: List[Dict[str, Any]] = []
        if not os.path.isdir(root):
            return out
        for api_dir in sorted(os.listdir(root)):
            api_path = os.path.join(root, api_dir)
            if not os.path.isdir(api_path):
                continue
            # directory is "android-35", "android-35-ext9", ...; api_level is "35"
            api_level = api_dir[len("android-"):] if api_dir.startswith("android-") else api_dir
            for tag in sorted(os.listdir(api_path)):
                tag_dir = os.path.join(api_path, tag)
                if not os.path.isdir(tag_dir):
                    continue
                for arch in sorted(os.listdir(tag_dir)):
                    if os.path.isdir(os.path.join(tag_dir, arch)):
                        out.append({"id": f"system-images;{api_dir};{tag};{arch}",
                                    "api_level": api_level, "tag": tag, "arch": arch,
                                    "platform": "android"})
        return out

    def devices(self) -> List[Dict[str, Any]]:
        proc = run([self.adb, "devices", "-l"], timeout=60, check=False)
        text = (proc.stdout or b"").decode("utf-8", "replace")
        out = []
        for line in text.splitlines()[1:]:
            line = line.strip()
            if not line or "\t" not in line:
                continue
            serial, rest = line.split("\t", 1)
            state = rest.split()[0] if rest.split() else "unknown"
            out.append({"platform": "android", "id": serial, "name": serial,
                        "state": state, "detail": rest})
        return out

    # ── lifecycle ───────────────────────────────────────────────────────────
    def _image_spec(self) -> Dict[str, Any]:
        api = str(self.cfg.api_level or 35)
        want = (self.cfg.runtime or "").replace("android-", "").strip()
        if want:
            api = want
        images = [i for i in self.system_images() if i["api_level"] == api]
        if self.cfg.arch:
            images = [i for i in images if i["arch"] == self.cfg.arch] or images
        if not images:
            # The backend owns its dependency: install the image it needs instead of
            # asking the caller to have guessed it in a workflow step.
            tag = "google_apis"
            arch = self.cfg.arch or "x86_64"
            package = f"system-images;android-{api};{tag};{arch}"
            self.log(f"system image for API {api} missing; installing {package}")
            self._sdkmanager("--install", package, timeout=3600)
            images = [i for i in self.system_images() if i["api_level"] == api]
            if self.cfg.arch:
                images = [i for i in images if i["arch"] == self.cfg.arch] or images
        if not images:
            raise EnvironmentBlocked(
                f"no system image installed for API {api} even after installing it; "
                f"found: {[i['id'] for i in self.system_images()][:8]} "
                f"(sdk root: {self.sdk})")
        # prefer google_apis over aosp for app compatibility, then x86_64
        images.sort(key=lambda i: (i["tag"] != "google_apis", i["arch"] != "x86_64"))
        return images[0]

    def _ensure_avd(self) -> Tuple[str, Dict[str, Any]]:
        image = self._image_spec()
        self._sdkmanager("--install", image["id"], timeout=2400)
        profile = (self.cfg.device or "pixel_7").strip()
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", f"mobilelab_{image['api_level']}_{profile}")
        listing = self._avdmanager("list", "avd", timeout=180)
        if f"Name: {name}" not in listing:
            self._avdmanager("create", "avd", "-n", name, "-k", image["id"],
                             "-d", profile, "--force", timeout=600)
            self.log(f"created AVD {name} from {image['id']}")
        else:
            self.log(f"reusing AVD {name}")
        self.avd_name = name
        self._verify_avd_exists()
        return name, image

    def _verify_avd_exists(self) -> None:
        """`avdmanager create` and `emulator -avd` have to agree on where AVDs live.

        They only agree when both are given the same ANDROID_AVD_HOME (or neither
        is). This check turns a silent "Unknown AVD name" into a clear error.
        """
        proc = run([self.emulator_bin, "-list-avds"], timeout=120, check=False,
                   env={**os.environ, **self._tool_env()})
        avds = (proc.stdout or b"").decode("utf-8", "replace").split()
        if self.avd_name not in avds:
            avd_home = self.avd_home()
            raise EnvironmentBlocked(
                f"AVD {self.avd_name!r} is not visible to the emulator "
                f"(ANDROID_AVD_HOME={avd_home}); emulator lists: {avds}",
                detail={"avd_home": avd_home,
                        "dir": sorted(os.listdir(avd_home)) if os.path.isdir(avd_home) else []})

    def _launch_emulator(self, wipe: bool = False) -> None:
        assert self.avd_name
        port = 5554
        args = [
            self.emulator_bin, "-avd", self.avd_name,
            "-port", str(port),
            "-no-audio", "-no-boot-anim", "-no-metrics",
            "-gpu", "swiftshader_indirect",
            "-camera-back", "none", "-camera-front", "none",
            "-netdelay", "none", "-netspeed", "full",
        ]
        # Headless CI must not try to open a window, and must not persist a
        # snapshot that a later run would boot from (that makes runs non-reproducible).
        if self.cfg.headless:
            args.append("-no-window")
        args.append("-no-snapshot-save")
        if self.cfg.memory_mb:
            args += ["-memory", str(int(self.cfg.memory_mb))]
        if wipe:
            args.append("-wipe-data")
        log_path = self.artifact_path("emulator.log")
        fh = open(log_path, "ab", buffering=0)
        self.log(f"starting {' '.join(args)}")
        started = time.time()
        self.proc = subprocess.Popen(args, stdout=fh, stderr=subprocess.STDOUT,
                                     start_new_session=True,
                                     env={**os.environ, **self._tool_env()})
        self.serial = f"emulator-{port}"
        self._wait_boot(timeout=float(os.environ.get("MOBILELAB_BOOT_TIMEOUT", 420)))
        self._boot_seconds = round(time.time() - started, 2)
        self.log(f"emulator booted in {self._boot_seconds}s ({self.serial})")

    def _wait_boot(self, timeout: float) -> None:
        def ready() -> bool:
            proc = run([self.adb, "-s", self.serial or "", "shell", "getprop", "sys.boot_completed"],
                       timeout=20, check=False)
            state = (proc.stdout or b"").decode("utf-8", "replace").strip()
            if state != "1":
                return False
            anim = run([self.adb, "-s", self.serial or "", "shell", "getprop",
                        "init.svc.bootanim"], timeout=20, check=False)
            return (anim.stdout or b"").decode("utf-8", "replace").strip() in ("stopped", "")
        wait_for(ready, timeout=timeout, interval=2.0, what="android boot_completed")
        # `input` is not usable until the window manager answers; probe it.
        wait_for(lambda: self._adb("shell", "wm", "size", check=False).returncode == 0,
                 timeout=120, interval=2.0, what="window manager")
        self._adb("shell", "settings", "put", "global", "window_animation_scale", "0", check=False)
        self._adb("shell", "settings", "put", "global", "transition_animation_scale", "0", check=False)
        self._adb("shell", "settings", "put", "global", "animator_duration_scale", "0", check=False)

    def prepare(self) -> None:
        kvm = self.check_kvm()
        name, image = self._ensure_avd()
        self._launch_emulator()
        self.info = {
            "avd": name,
            "system_image": image["id"],
            "api_level": image["api_level"],
            "arch": image["arch"],
            "serial": self.serial,
            "boot_seconds": self._boot_seconds,
            "kvm": kvm,
        }
        self.info["screen"] = self.screen_config()
        if self.cfg.app:
            self.install_app({"path": self.cfg.app})
        if self.cfg.bundle_id:
            self.launch_app({"bundle_id": self.cfg.bundle_id})
        if self.cfg.recording:
            self.start_recording({})

    def teardown(self) -> None:
        if self._recording.get("active"):
            try:
                self.stop_recording({})
            except MobileLabError as exc:
                self.log(f"recording stop during teardown failed: {exc}")
        if self.serial:
            run([self.adb, "-s", self.serial, "emu", "kill"], timeout=60, check=False)
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                self.proc.wait(timeout=20)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
                except OSError:
                    pass
        self.log("emulator stopped")

    def _adb(self, *args: str, timeout: float = 120, check: bool = True,
             binary: bool = False) -> subprocess.CompletedProcess:
        cmd = [self.adb]
        if self.serial:
            cmd += ["-s", self.serial]
        return run([*cmd, *args], timeout=timeout, check=check)

    def _shell(self, *args: str, timeout: float = 120, check: bool = True) -> str:
        proc = self._adb("shell", *args, timeout=timeout, check=check)
        return (proc.stdout or b"").decode("utf-8", "replace")

    def start_device(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if self.proc and self.proc.poll() is None:
            return {"state": "running", "serial": self.serial}
        self._launch_emulator()
        return {"state": "running", "serial": self.serial,
                "boot_seconds": self._boot_seconds}

    def stop_device(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if self.serial:
            run([self.adb, "-s", self.serial, "emu", "kill"], timeout=60, check=False)
        if self.proc:
            try:
                self.proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
                except OSError:
                    pass
        return {"state": "stopped", "note": "the session is unusable after stop_device; create a new session"}

    def restart_device(self, params: Dict[str, Any]) -> Dict[str, Any]:
        started = time.time()
        self._adb("reboot", timeout=60)
        time.sleep(5)
        self._wait_boot(timeout=float(params.get("timeout", 420)))
        return {"state": "running", "seconds": round(time.time() - started, 2)}

    def reset_device(self, params: Dict[str, Any]) -> Dict[str, Any]:
        started = time.time()
        self.teardown()
        self._closed.clear()
        self._launch_emulator(wipe=True)
        return {"state": "running", "wiped": True,
                "seconds": round(time.time() - started, 2)}

    # ── info / screen ───────────────────────────────────────────────────────
    def screen_config(self) -> Dict[str, Any]:
        out = self._shell("wm", "size", check=False)
        match = re.search(r"Override size:\s*(\d+)x(\d+)", out) or re.search(r"Physical size:\s*(\d+)x(\d+)", out)
        width, height = (int(match.group(1)), int(match.group(2))) if match else (0, 0)
        return {"width": width, "height": height, "raw": out.strip()}

    def get_device_info(self, params: Dict[str, Any]) -> Dict[str, Any]:
        props = {}
        for prop in ("ro.build.version.release", "ro.build.version.sdk", "ro.product.model",
                     "ro.product.cpu.abi"):
            props[prop] = self._shell("getprop", prop, check=False).strip()
        return {**self.info, "properties": props,
                "screen": self.screen_config(), "capabilities": self.capabilities()}

    def screenshot(self, params: Dict[str, Any]) -> Dict[str, Any]:
        proc = self._adb("exec-out", "screencap", "-p", timeout=120, binary=True)
        payload = proc.stdout or b""
        if not payload.startswith(b"\x89PNG"):
            raise DeviceError("screencap did not return a PNG",
                              detail={"head": payload[:64].hex()})
        name = params.get("name") or f"screenshot-{int(time.time() * 1000)}.png"
        return self._record_artifact(name, payload)

    # ── UI tree ─────────────────────────────────────────────────────────────
    def _dump_xml(self) -> str:
        for _attempt in range(3):
            self._adb("shell", "uiautomator", "dump", "/sdcard/mobilelab-ui.xml",
                      timeout=120, check=False)
            proc = self._adb("exec-out", "cat", "/sdcard/mobilelab-ui.xml", timeout=60, check=False)
            text = (proc.stdout or b"").decode("utf-8", "replace")
            if "<hierarchy" in text:
                return text
            time.sleep(1)
        raise DeviceError("uiautomator dump produced no hierarchy")

    @staticmethod
    def _bounds(raw: str) -> Optional[Dict[str, int]]:
        match = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", raw or "")
        if not match:
            return None
        x1, y1, x2, y2 = (int(g) for g in match.groups())
        return {"x": x1, "y": y1, "width": x2 - x1, "height": y2 - y1,
                "center_x": (x1 + x2) // 2, "center_y": (y1 + y2) // 2}

    def _node(self, el: ET.Element) -> Dict[str, Any]:
        attrs = el.attrib
        return {
            "class": attrs.get("class"),
            "text": attrs.get("text") or "",
            "resource_id": attrs.get("resource-id") or "",
            "content_desc": attrs.get("content-desc") or "",
            "clickable": attrs.get("clickable") == "true",
            "enabled": attrs.get("enabled") == "true",
            "focused": attrs.get("focused") == "true",
            "scrollable": attrs.get("scrollable") == "true",
            "checkable": attrs.get("checkable") == "true",
            "checked": attrs.get("checked") == "true",
            "package": attrs.get("package"),
            "bounds": self._bounds(attrs.get("bounds", "")),
            "children": [self._node(child) for child in list(el)],
        }

    def get_ui_tree(self, params: Dict[str, Any]) -> Dict[str, Any]:
        text = self._dump_xml()
        root = ET.fromstring(text)
        nodes = [self._node(el) for el in list(root)]
        if params.get("path"):
            path = self.artifact_path(str(params["path"]))
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
        return {"tree": nodes[0] if len(nodes) == 1 else {"children": nodes}}

    def _find(self, node: Dict[str, Any], selector: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        query = selector.get("text") or selector.get("label") or ""
        rid = selector.get("resource_id") or selector.get("id") or ""
        desc = selector.get("content_desc") or ""
        exact = bool(selector.get("exact"))
        haystack = [node.get("text"), node.get("content_desc"), node.get("resource_id")]
        if query:
            for value in haystack[:2]:
                if value and ((value == query) if exact else (query.lower() in value.lower())):
                    return node
        if rid and (node.get("resource_id") or "").endswith(rid):
            return node
        if desc and desc.lower() in (node.get("content_desc") or "").lower():
            return node
        for child in node.get("children", []):
            found = self._find(child, selector)
            if found:
                return found
        return None

    # ── input ───────────────────────────────────────────────────────────────
    def tap(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if params.get("ref"):
            raise UnsupportedOperation("tap", "android",
                                       "element refs are iOS/serve-sim specific; "
                                       "use wait_for_element + tap(center_x, center_y)")
        x, y = int(float(params["x"])), int(float(params["y"]))
        self._shell("input", "tap", str(x), str(y), timeout=60)
        return {"tapped": {"x": x, "y": y}}

    def swipe(self, params: Dict[str, Any]) -> Dict[str, Any]:
        x1, y1 = int(float(params["x1"])), int(float(params["y1"]))
        x2, y2 = int(float(params["x2"])), int(float(params["y2"]))
        ms = int(params.get("duration_ms", 300))
        self._shell("input", "swipe", str(x1), str(y1), str(x2), str(y2), str(ms), timeout=90)
        return {"swiped": {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "duration_ms": ms}}

    def scroll(self, params: Dict[str, Any]) -> Dict[str, Any]:
        screen = self.screen_config()
        cx, cy = screen["width"] // 2, screen["height"] // 2
        dy = int(float(params.get("dy", -400)))
        self._shell("input", "swipe", str(cx), str(cy), str(cx), str(cy + dy), "250", timeout=90)
        return {"scrolled": {"dy": dy}}

    def type_text(self, params: Dict[str, Any]) -> Dict[str, Any]:
        text = params.get("text")
        if not isinstance(text, str) or text == "":
            raise MobileLabError("type_text needs a non-empty 'text'", code="bad_request", status=400)
        if not _ASCII_TEXT.match(text):
            raise UnsupportedOperation(
                "type_text", "android",
                "`input text` only carries ASCII; non-ASCII input needs a guest IME "
                "(e.g. ADBKeyboard) which this session does not install")
        escaped = text.replace(" ", "%s")
        self._shell("input", "text", escaped, timeout=90)
        return {"typed": text}

    def press_key(self, params: Dict[str, Any]) -> Dict[str, Any]:
        name = str(params.get("key", "home")).strip().lower()
        if name.isdigit():
            code = int(name)
        else:
            code = KEYCODES.get(name) or 0
        if not code:
            raise UnsupportedOperation("press_key", "android",
                                       f"key {name!r} is not mapped; supported: "
                                       + ", ".join(sorted(KEYCODES)))
        self._shell("input", "keyevent", str(code), timeout=60)
        return {"pressed": name, "keycode": code}

    def rotate(self, params: Dict[str, Any]) -> Dict[str, Any]:
        want = str(params.get("orientation", "portrait")).strip().lower()
        rotation = {"portrait": 0, "landscape_left": 1, "portrait_upside_down": 2,
                    "landscape_right": 3, "landscape": 1, "upside_down": 2}.get(want)
        if rotation is None:
            raise MobileLabError(f"unknown orientation {want!r}", code="bad_request", status=400)
        self._shell("settings", "put", "system", "accelerometer_rotation", "0", check=False)
        self._shell("settings", "put", "system", "user_rotation", str(rotation), timeout=60)
        return {"orientation": want, "user_rotation": rotation}

    # ── apps ────────────────────────────────────────────────────────────────
    def install_app(self, app_or_params: Any) -> Dict[str, Any]:
        path = app_or_params if isinstance(app_or_params, str) else (app_or_params or {}).get("path")
        if not path:
            raise MobileLabError("install_app needs 'path'", code="bad_request", status=400)
        path = os.path.abspath(path)
        if not os.path.exists(path):
            raise NotFound(f"APK not found: {path}")
        if not path.endswith(".apk"):
            raise DeviceError(f"not an .apk: {path}")
        started = time.time()
        proc = self._adb("install", "-r", "-t", path, timeout=600, check=False)
        out = _decode_install(proc)
        package = _conflicting_package(out)
        if proc.returncode != 0 and package:
            # `adb install -r` cannot replace a package signed with another key —
            # and a cached AVD can perfectly well still hold an older build of the
            # demo app. Uninstall the stale one and install again, saying so.
            self.log(f"{package} is installed with a different signature; replacing it")
            self._shell("pm", "uninstall", package, timeout=180, check=False)
            proc = self._adb("install", "-r", "-t", path, timeout=600, check=False)
            out = _decode_install(proc)
        if proc.returncode != 0 or "Success" not in out:
            raise DeviceError(f"adb install failed: {out[:400]}")
        return {"installed": path, "seconds": round(time.time() - started, 2),
                "replaced": package, "output": out}

    def uninstall_app(self, params: Dict[str, Any]) -> Dict[str, Any]:
        package = params.get("bundle_id") or params.get("package")
        if not package:
            raise MobileLabError("uninstall_app needs 'bundle_id'", code="bad_request", status=400)
        out = self._shell("pm", "uninstall", package, timeout=180, check=False).strip()
        if "Success" not in out:
            raise DeviceError(f"pm uninstall failed: {out[:300]}")
        return {"uninstalled": package}

    def launch_app(self, app_or_params: Any) -> Dict[str, Any]:
        params = {"bundle_id": app_or_params} if isinstance(app_or_params, str) else (app_or_params or {})
        package = params.get("bundle_id") or params.get("package")
        if not package:
            raise MobileLabError("launch_app needs 'bundle_id'", code="bad_request", status=400)
        activity = params.get("activity")
        if not activity:
            resolved = self._shell("cmd", "package", "resolve-activity", "--brief",
                                   package, check=False).strip().splitlines()
            activity = resolved[-1].strip() if resolved and "/" in resolved[-1] else None
        if not activity:
            raise DeviceError(f"cannot resolve a launcher activity for {package}")
        started = time.time()
        out = self._shell("am", "start", "-W", "-n", activity, timeout=120, check=False)
        if "Error" in out or "Exception" in out:
            raise DeviceError(f"am start failed: {out[:400]}")
        return {"launched": activity, "seconds": round(time.time() - started, 2),
                "output": out.strip()[:600]}

    def terminate_app(self, params: Dict[str, Any]) -> Dict[str, Any]:
        package = params.get("bundle_id") or params.get("package")
        if not package:
            raise MobileLabError("terminate_app needs 'bundle_id'", code="bad_request", status=400)
        out = self._shell("am", "force-stop", package, timeout=60, check=False)
        return {"terminated": package, "output": out.strip()}

    def list_apps(self, params: Dict[str, Any]) -> Dict[str, Any]:
        out = self._shell("pm", "list", "packages", "-3", "--show-versioncode", check=False)
        apps = []
        for line in out.splitlines():
            line = line.strip()
            if not line.startswith("package:"):
                continue
            parts = line.split()
            pkg = parts[0].split(":", 1)[1]
            version = next((p.split("=", 1)[1] for p in parts if p.startswith("versionCode=")), None)
            apps.append({"bundle_id": pkg, "version": version})
        return {"apps": sorted(apps, key=lambda a: a["bundle_id"])}

    def open_url(self, params: Dict[str, Any]) -> Dict[str, Any]:
        url = params.get("url")
        if not url:
            raise MobileLabError("open_url needs 'url'", code="bad_request", status=400)
        scheme = str(url).split(":", 1)[0].lower()
        if scheme in ("file", "javascript", "data"):
            raise MobileLabError(f"scheme {scheme!r} is not allowed", code="bad_request", status=400)
        out = self._shell("am", "start", "-a", "android.intent.action.VIEW", "-d", str(url),
                          timeout=90, check=False)
        if "Error" in out:
            raise DeviceError(f"am start failed: {out[:400]}")
        return {"opened": url}

    # ── logs ────────────────────────────────────────────────────────────────
    def get_logs(self, params: Dict[str, Any]) -> Dict[str, Any]:
        limit = int(params.get("limit", 400))
        priority = params.get("priority", "V")
        args = ["logcat", "-d", "-v", "threadtime", "-t", str(limit)]
        if params.get("filter"):
            args += ["-s", *[str(p) for p in str(params["filter"]).split(",")]]
        else:
            args += [f"*:{priority}"]
        proc = self._adb(*args, timeout=120, check=False)
        text = (proc.stdout or b"").decode("utf-8", "replace")
        lines = [ln for ln in text.splitlines() if ln.strip()]
        crashes = [ln for ln in lines if "FATAL EXCEPTION" in ln or "AndroidRuntime" in ln and "E " in ln]
        anrs = [ln for ln in lines if "ANR in" in ln]
        if crashes or anrs:
            path = self.artifact_path(f"crash-{int(time.time())}.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(crashes + anrs))
        return {"lines": lines, "count": len(lines), "crashes": crashes[:40],
                "anr": anrs[:20], "has_crash": bool(crashes), "has_anr": bool(anrs)}

    # ── recording ───────────────────────────────────────────────────────────
    def start_recording(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if self._recording.get("active"):
            raise MobileLabError("a recording is already running", code="conflict", status=409)
        remote = "/sdcard/mobilelab-rec.mp4"
        limit = int(min(float(params.get("max_seconds", 180)), 180))
        self._shell("rm", "-f", remote, check=False)
        # `adb shell screenrecord` runs in the foreground on the device for the
        # whole take, so it must be a background process here: waiting on it
        # blocks until the time limit and looks like a hang.
        cmd = [self.adb]
        if self.serial:
            cmd += ["-s", self.serial]
        cmd += ["shell", "screenrecord", "--time-limit", str(limit),
                "--bit-rate", str(int(float(params.get("bitrate_mbps", 8)) * 1_000_000)),
                remote]
        # Keep what screenrecord prints: without it a failure on the device is
        # indistinguishable from a failure of ours.
        log_path = self.artifact_path("screenrecord.log")
        self._rec_log = open(log_path, "wb", buffering=0)
        self._rec_proc = subprocess.Popen(cmd, stdout=self._rec_log,
                                          stderr=subprocess.STDOUT,
                                          start_new_session=True)
        self._recording = {"active": True, "remote": remote, "started_at": time.time()}
        time.sleep(2.0)
        # Two independent signals: the process exists, and the file is growing.
        running = self._shell("pidof", "screenrecord", check=False).strip()
        if not running:
            running = self._shell("pgrep", "-x", "screenrecord", check=False).strip()
        size = self._shell("stat", "-c", "%s", remote, check=False).strip()
        if not _screenrecord_started(running, size):
            self._recording = {}
            raise DeviceError("screenrecord did not start",
                              detail={"probe": running, "bytes": size,
                                      "log": tail_file(log_path, 2000)})
        return {"recording": True, "remote": remote, "max_seconds": limit,
                "pid": running or None, "bytes": int(size) if size.isdigit() else None}

    def stop_recording(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._recording.get("active"):
            raise MobileLabError("no recording is running", code="conflict", status=409)
        remote = self._recording["remote"]
        # SIGINT makes screenrecord finalise the MP4 (SIGKILL would leave it broken).
        self._shell("pkill", "-INT", "screenrecord", check=False)
        proc = getattr(self, "_rec_proc", None)
        if proc is not None:
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
            self._rec_proc = None
        time.sleep(1.5)
        name = params.get("name") or f"recording-{int(time.time())}.mp4"
        local = self.artifact_path(name)
        self._adb("pull", remote, local, timeout=180, check=False)
        self._shell("rm", "-f", remote, check=False)
        self._recording = {}
        log_path = self.artifact_path("screenrecord.log")
        log = getattr(self, "_rec_log", None)
        if log is not None:
            try:
                log.close()
            except OSError:
                pass
            self._rec_log = None
        try:
            size = os.path.getsize(local)
        except OSError:
            size = 0
        if size < 1000:
            raise DeviceError("screenrecord produced no video",
                              detail={"path": local, "bytes": size,
                                      "log": tail_file(log_path, 2000)})
        with open(local, "rb") as fh:
            head = fh.read(64)
        if b"ftyp" not in head:
            raise DeviceError("pulled file is not an MP4",
                              detail={"head": head.hex(),
                                      "log": tail_file(log_path, 2000)})
        return {"name": name, "path": local, "bytes": size,
                "log": tail_file(log_path, 500)}

    # ── waiting ─────────────────────────────────────────────────────────────
    def wait_for_element(self, params: Dict[str, Any]) -> Dict[str, Any]:
        timeout = float(params.get("timeout", 20))
        selector = params.get("selector") or params
        started = time.time()
        state: Dict[str, Any] = {}

        def found():
            tree = self.get_ui_tree({})["tree"]
            node = self._find(tree, selector)
            if node:
                state["node"] = node
            return node
        node = wait_for(found, timeout=timeout, interval=0.7, what=f"element {selector}")
        return {"found": node, "after_seconds": round(time.time() - started, 2)}

    def _tree_signature(self) -> str:
        import hashlib
        tree = self.get_ui_tree({})["tree"]
        return hashlib.sha256(repr(tree).encode()).hexdigest()

    def wait_for_idle(self, params: Dict[str, Any]) -> Dict[str, Any]:
        timeout = float(params.get("timeout", 20))
        settle = float(params.get("settle_ms", 800)) / 1000.0
        started = time.time()
        last = None
        stable_since = time.time()
        while time.time() - started < timeout:
            sig = self._tree_signature()
            if sig != last:
                last = sig
                stable_since = time.time()
            elif time.time() - stable_since >= settle:
                return {"idle": True, "after_seconds": round(time.time() - started, 2)}
            time.sleep(0.3)
        return {"idle": False, "after_seconds": round(time.time() - started, 2),
                "note": "UI tree kept changing until the timeout"}

    # ── streaming ───────────────────────────────────────────────────────────
    def stream_frames(self) -> Iterator[Frame]:
        interval = 1.0 / max(1.0, self.cfg.max_fps)
        while True:
            started = time.time()
            try:
                proc = self._adb("exec-out", "screencap", "-p", timeout=30, check=False)
                payload = proc.stdout or b""
                if payload.startswith(b"\x89PNG"):
                    # Android returns PNG; the relay advertises image/png per frame,
                    # so no re-encoding (and no quality loss) is involved.
                    yield Frame(payload=payload, at=time.time(), content_type="image/png")
            except MobileLabError:
                time.sleep(1.0)
            elapsed = time.time() - started
            if elapsed < interval:
                time.sleep(interval - elapsed)
