"""Public connectivity for a daemon on a private runner.

We deliberately do not implement a tunnel: ``cloudflared`` quick tunnels are an
existing, maintained mechanism (and serve-sim itself recommends them for the
same problem). What we own is the *policy* around it — the tunnel only ever
fronts the authenticated MobileLab API, the token is generated per run, is
written to an artifact only when explicitly asked for, and is masked in logs.

Alternatives considered (docs/RESOURCES.md): serve-sim's own ``--tunnel`` (iOS
stream viewer only, not a control API), Tailscale (needs an account and a
device auth key), named Cloudflare tunnels (needs a domain). A quick tunnel
needs neither account nor secret, which is what makes it usable from a
throwaway CI run.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from typing import Optional

from .errors import EnvironmentBlocked, MobileLabError
from .util import Log, run


RELEASE_API = "https://api.github.com/repos/cloudflare/cloudflared/releases/latest"
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


class Tunnel:
    def __init__(self, local_port: int, log: Log, *, binary: Optional[str] = None,
                 attempts: int = 2):
        self.local_port = local_port
        self.log = log
        self.binary = binary or os.environ.get("MOBILELAB_CLOUDFLARED")
        self.proc: Optional[subprocess.Popen] = None
        self.public_url: Optional[str] = None
        self._thread: Optional[threading.Thread] = None
        self._error: Optional[str] = None
        self.attempts = max(1, attempts)

    # ── binary resolution ───────────────────────────────────────────────────
    def _asset_name(self) -> str:
        system = platform.system().lower()
        machine = platform.machine().lower()
        arch = "arm64" if machine in ("arm64", "aarch64") else "amd64"
        if system == "linux":
            return f"cloudflared-linux-{arch}"
        if system == "darwin":
            # macOS ships the binary inside a .tgz (there is no bare darwin asset)
            return f"cloudflared-darwin-{arch}.tgz"
        raise EnvironmentBlocked(f"cloudflared not supported on {system}")

    def ensure_binary(self) -> str:
        if self.binary and (os.path.isfile(self.binary) or shutil.which(self.binary)):
            self.binary = shutil.which(self.binary) or self.binary
            return self.binary
        found = shutil.which("cloudflared")
        if found:
            self.binary = found
            return found
        version = os.environ.get("MOBILELAB_CLOUDFLARED_VERSION") or "latest"
        asset = self._asset_name()
        if version == "latest":
            url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/{asset}"
        else:
            url = (f"https://github.com/cloudflare/cloudflared/releases/download/"
                   f"{version}/{asset}")
        workdir = tempfile.mkdtemp(prefix="mobilelab-cloudflared-")
        download = os.path.join(workdir, asset)
        self.log(f"downloading {url}")
        req = urllib.request.Request(url, headers={"User-Agent": "mobilelab"})
        with urllib.request.urlopen(req, timeout=180) as resp, open(download, "wb") as fh:
            shutil.copyfileobj(resp, fh)
        target = os.path.join(workdir, "cloudflared")
        if asset.endswith(".tgz"):
            import tarfile
            with tarfile.open(download, "r:gz") as tar:
                member = next((m for m in tar.getmembers()
                               if m.isfile() and m.name.endswith("cloudflared")), None)
                if member is None:
                    raise EnvironmentBlocked("cloudflared archive has no binary inside")
                extracted = tar.extractfile(member)
                assert extracted is not None
                with open(target, "wb") as fh:
                    shutil.copyfileobj(extracted, fh)
        else:
            shutil.move(download, target)
        os.chmod(target, 0o755)
        self.log(f"cloudflared ready: {target} ({os.path.getsize(target)} bytes)")
        self.binary = target
        return target

    # ── lifecycle ───────────────────────────────────────────────────────────
    def start(self, timeout: float = 60.0) -> str:
        last_error = None
        for attempt in range(1, self.attempts + 1):
            try:
                return self._start_once(timeout)
            except MobileLabError as exc:
                last_error = exc
                self.log(f"tunnel attempt {attempt}/{self.attempts} failed: {exc.message}")
                self.stop()
                self.public_url = None
                self._error = None
                if attempt < self.attempts:
                    time.sleep(5)
        assert last_error is not None
        raise last_error

    def _start_once(self, timeout: float) -> str:
        binary = self.ensure_binary()
        cmd = [binary, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.local_port}"]
        self.log(f"starting tunnel: {' '.join(cmd)}")
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, bufsize=1, start_new_session=True)
        ready = threading.Event()
        recent: list = []

        def pump() -> None:
            assert self.proc and self.proc.stdout
            for line in self.proc.stdout:
                line = line.rstrip()
                recent.append(line)
                del recent[:-40]
                match = URL_RE.search(line)
                if match and not self.public_url:
                    self.public_url = match.group(0)
                    self.log(f"tunnel ready: {self.public_url}")
                    ready.set()
                if "failed" in line.lower() and "error" in line.lower():
                    self._error = line.strip()[:500]
                if os.environ.get("MOBILELAB_TUNNEL_DEBUG"):
                    self.log(f"[cloudflared] {line}")
        self._thread = threading.Thread(target=pump, name="tunnel-log", daemon=True)
        self._thread.start()
        if not ready.wait(timeout):
            detail = self._error or " / ".join(recent[-4:]) or "no output"
            raise MobileLabError(f"cloudflared tunnel did not come up: {detail}",
                                 code="tunnel_failed", status=503,
                                 detail={"output": recent[-20:]})
        return self.public_url or ""

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=15)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    self.proc.kill()
                except OSError:
                    pass
        self.proc = None


def mask(value: str) -> None:
    """Ask GitHub Actions to mask a secret in logs (no-op elsewhere)."""
    if value and os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{value}", flush=True)


def write_step_summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    except OSError:
        pass
