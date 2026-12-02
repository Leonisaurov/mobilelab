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
from typing import List, Optional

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


class SshRelayTunnel:
    """Reverse SSH port forward to a relay host that runs cloudflared.

    Why this exists: GitHub-hosted runners share IPs that Cloudflare rate-limits
    for quick-tunnel provisioning (``429 [10000] Tunnelstore request failed``).
    A relay you control solves it without opening inbound ports and without DNS
    changes, because the tunnel is created *from the relay's IP*:

        runner 127.0.0.1:8787 --ssh -R--> relay 127.0.0.1:18080
                                           relay cloudflared --> https://<random>.trycloudflare.com

    The relay needs: an account, an ``authorized_keys`` entry with
    ``restrict,port-forwarding,permitlisten="127.0.0.1:18080"``, and the
    ``cloudflared`` binary. If the relay *already* fronts that port with a named
    tunnel or a reverse proxy, set ``MOBILELAB_RELAY_PUBLIC_ORIGIN`` and no remote
    cloudflared is started at all.

    The remote cloudflared runs in the foreground of its SSH channel, so it dies
    with the channel: no orphaned processes on the relay, and the public URL is
    read straight from its stdout.
    """

    def __init__(self, local_port: int, log: Log, *, target: Optional[str] = None,
                 key: Optional[str] = None, remote_port: Optional[int] = None,
                 remote_binary: Optional[str] = None,
                 public_origin: Optional[str] = None):
        self.local_port = local_port
        self.log = log
        self.target = target or os.environ.get("MOBILELAB_RELAY_TARGET") or ""
        self.key = key or os.environ.get("MOBILELAB_RELAY_KEY") or ""
        self.remote_port = int(remote_port or os.environ.get("MOBILELAB_RELAY_PORT") or 0)
        self.remote_binary = (remote_binary or os.environ.get("MOBILELAB_RELAY_CLOUDFLARED")
                              or "cloudflared")
        self.public_origin = public_origin or os.environ.get("MOBILELAB_RELAY_PUBLIC_ORIGIN")
        self.fwd: Optional[subprocess.Popen] = None
        self.cf: Optional[subprocess.Popen] = None
        self.public_url: Optional[str] = None
        self._thread: Optional[threading.Thread] = None
        self._error: Optional[str] = None

    # ── helpers ─────────────────────────────────────────────────────────────
    def _ssh_base(self) -> List[str]:
        if not self.target:
            raise EnvironmentBlocked("ssh relay mode needs MOBILELAB_RELAY_TARGET (user@host)")
        if not self.key or not os.path.isfile(self.key):
            raise EnvironmentBlocked(
                "ssh relay mode needs a readable key file (MOBILELAB_RELAY_KEY), "
                f"got {self.key!r}")
        return [
            "ssh", "-T", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=3",
            "-o", "ConnectTimeout=15",
            "-i", self.key,
        ]

    def _run_remote(self, command: str, timeout: float = 20.0) -> str:
        cmd = self._ssh_base() + [self.target, command]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise MobileLabError(f"relay command timed out: {command}",
                                 code="tunnel_failed", status=503) from exc
        if proc.returncode != 0:
            raise MobileLabError(
                f"relay command failed ({proc.returncode}): {command}: "
                f"{(proc.stderr or proc.stdout).strip()[:400]}",
                code="tunnel_failed", status=503,
                detail={"stderr": (proc.stderr or "")[-1000:]})
        return proc.stdout

    # ── lifecycle ───────────────────────────────────────────────────────────
    def _pick_port(self) -> int:
        if self.remote_port:
            return self.remote_port
        # Random loopback port on the relay: avoids collisions with a stale
        # forward from a previous run and with concurrent sessions. The
        # authorized_keys entry must allow the range (permitlisten="127.0.0.1:*").
        import random
        return random.randint(20000, 29999)

    def start(self, timeout: float = 60.0) -> str:
        last: Optional[MobileLabError] = None
        for attempt in range(1, 4):
            port = self._pick_port()
            try:
                return self._start_on_port(port, timeout)
            except MobileLabError as exc:
                last = exc
                self.log(f"relay attempt {attempt}/3 failed: {exc.message}")
                self._stop_processes()
                if "remote port forwarding failed" not in exc.message:
                    raise
        assert last is not None
        raise last

    def _start_on_port(self, port: int, timeout: float) -> str:
        self.remote_port = port
        self._cleanup_remote()
        self.log(f"reverse forward {self.target} 127.0.0.1:{port} "
                 f"-> 127.0.0.1:{self.local_port}")
        self.fwd = subprocess.Popen(
            self._ssh_base() + [
                "-N", "-o", "ExitOnForwardFailure=yes",
                "-R", f"127.0.0.1:{port}:127.0.0.1:{self.local_port}",
                self.target,
            ],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            start_new_session=True)
        time.sleep(1.5)
        if self.fwd.poll() is not None:
            out = self.fwd.stdout.read()[-1500:] if self.fwd.stdout else ""
            raise MobileLabError(
                f"reverse forward refused: {out.strip() or 'ssh exited'}",
                code="tunnel_failed", status=503, detail={"ssh": out})
        self._wait_remote_listen()

        if self.public_origin:
            self.public_url = self.public_origin.rstrip("/")
            self.log(f"relay already publishes this port at {self.public_url}")
            return self.public_url
        return self._start_remote_cloudflared(timeout)

    def _wait_remote_listen(self) -> None:
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                out = self._run_remote(
                    f"ss -tln 2>/dev/null | grep -q ':{self.remote_port} ' && echo listening")
                if "listening" in out:
                    self.log(f"relay listening on 127.0.0.1:{self.remote_port}")
                    return
            except MobileLabError:
                pass
            time.sleep(1)
        raise MobileLabError("reverse forward never appeared on the relay",
                             code="tunnel_failed", status=503)

    def _start_remote_cloudflared(self, timeout: float) -> str:
        remote_cmd = (f"exec {self.remote_binary} tunnel --no-autoupdate "
                      f"--url http://127.0.0.1:{self.remote_port}")
        self.log(f"starting remote tunnel: {remote_cmd}")
        self.cf = subprocess.Popen(
            self._ssh_base() + [self.target, remote_cmd],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            bufsize=1, start_new_session=True)
        ready = threading.Event()
        recent: List[str] = []

        def pump() -> None:
            assert self.cf and self.cf.stdout
            for line in self.cf.stdout:
                line = line.rstrip()
                recent.append(line)
                del recent[:-40]
                if os.environ.get("MOBILELAB_TUNNEL_DEBUG"):
                    self.log(f"[relay-cloudflared] {line}")
                match = URL_RE.search(line)
                if match and not self.public_url:
                    self.public_url = match.group(0)
                    self.log(f"tunnel ready: {self.public_url}")
                    ready.set()
                if "failed" in line.lower() and "error" in line.lower():
                    self._error = line.strip()[:400]
        self._thread = threading.Thread(target=pump, name="relay-tunnel-log", daemon=True)
        self._thread.start()
        if not ready.wait(timeout):
            detail = self._error or " / ".join(recent[-3:]) or "no output"
            self._cleanup_remote()
            raise MobileLabError(f"remote cloudflared did not come up: {detail}",
                                 code="tunnel_failed", status=503,
                                 detail={"output": recent[-20:]})
        # Do NOT block on public DNS here: the daemon is not listening yet, so
        # nothing can answer. Callers verify the public URL after the daemon is up
        # (run-session.sh polls /v1/health through the public origin).
        if os.environ.get("MOBILELAB_TUNNEL_WAIT") == "1":
            self._wait_public(self.public_url or "", timeout=45.0)
        return self.public_url or ""

    def _wait_public(self, url: str, timeout: float = 45.0) -> str:
        """A brand-new trycloudflare hostname takes seconds to resolve.

        Without this, the first client request fails with a DNS error and looks
        like a broken tunnel.
        """
        import urllib.error
        import urllib.request
        deadline = time.time() + timeout
        last: Optional[Exception] = None
        while time.time() < deadline:
            try:
                req = urllib.request.Request(url + "/v1/health",
                                             headers={"User-Agent": "mobilelab"})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    resp.read(200)
                self.log(f"public endpoint reachable: {url}")
                return url
            except urllib.error.HTTPError:
                # any HTTP answer means DNS + TLS + tunnel all work
                self.log(f"public endpoint reachable: {url}")
                return url
            except Exception as exc:  # noqa: BLE001 - DNS not ready yet
                last = exc
                time.sleep(2)
        self.log(f"warning: public endpoint not confirmed yet ({last})")
        return url

    def _cleanup_remote(self) -> None:
        try:
            self._run_remote(
                "pkill -f 'cloudflared tunnel --url http://127.0.0.1:"
                f"{self.remote_port}' || true", timeout=15)
        except MobileLabError:
            pass

    def _stop_processes(self) -> None:
        for proc in (self.cf, self.fwd):
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=10)
                except (subprocess.TimeoutExpired, OSError):
                    try:
                        proc.kill()
                    except OSError:
                        pass
        self.cf = None
        self.fwd = None

    def stop(self) -> None:
        self._stop_processes()
        self._cleanup_remote()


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
