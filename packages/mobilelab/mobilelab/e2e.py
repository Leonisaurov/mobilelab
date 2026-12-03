#!/usr/bin/env python3
"""End-to-end verification client for a live MobileLab session.

This is deliberately an *independent client*: it only speaks the public HTTP
API, exactly like a remote Linux user or an agent would. It asserts on real
evidence (PNG payloads, decoded pixel content, accessibility text, log lines,
MP4 headers) and never on "the command exited 0".

Usage:
  python3 -m mobilelab.e2e --server URL --token TOKEN [--session ID]
                           [--bundle-id com.acme.app] [--report report.json]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import struct
import sys
import time
import zlib
from typing import Any, Dict, List, Optional

from .errors import MobileLabError
from .util import HttpClient, write_json_file


class Failure(Exception):
    pass


class Report:
    def __init__(self) -> None:
        self.checks: List[Dict[str, Any]] = []
        self.t0 = time.time()

    def ok(self, name: str, detail: Any = None, seconds: Optional[float] = None) -> None:
        entry = {"check": name, "ok": True}
        if detail is not None:
            entry["detail"] = detail
        if seconds is not None:
            entry["seconds"] = seconds
        self.checks.append(entry)
        print(f"  PASS {name}" + (f"  ({seconds}s)" if seconds is not None else ""), flush=True)

    def fail(self, name: str, message: str, detail: Any = None) -> None:
        entry = {"check": name, "ok": False, "message": message}
        if detail is not None:
            entry["detail"] = detail
        self.checks.append(entry)
        print(f"  FAIL {name}: {message}", flush=True)
        raise Failure(f"{name}: {message}")

    def payload(self) -> Dict[str, Any]:
        return {
            "ok": all(c["ok"] for c in self.checks),
            "checks": self.checks,
            "duration_seconds": round(time.time() - self.t0, 2),
        }


def png_size(data: bytes) -> tuple:
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("not a PNG")
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def png_pixel_digest(data: bytes) -> str:
    """Digest of the *decompressed* scanlines, so container noise (timestamps,
    zlib framing) never decides whether the screen changed."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("not a PNG")
    pos = 8
    idat = bytearray()
    while pos < len(data) - 8:
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        if ctype == b"IDAT":
            idat += chunk
        elif ctype == b"IEND":
            break
        pos += 12 + length
    if not idat:
        raise ValueError("no IDAT chunk")
    return hashlib.sha256(zlib.decompress(bytes(idat))).hexdigest()


def collect_text(node: Any, out: Optional[List[str]] = None) -> List[str]:
    out = [] if out is None else out
    if isinstance(node, dict):
        for key in ("text", "label", "value", "title", "content_desc", "name", "identifier"):
            value = node.get(key)
            if isinstance(value, str) and value:
                out.append(value)
        for value in node.values():
            if isinstance(value, (dict, list)):
                collect_text(value, out)
    elif isinstance(node, list):
        for item in node:
            collect_text(item, out)
    return out


def normalize_text(value: str) -> str:
    """Letters and digits only, lowercased.

    iOS autocorrect and predictive input rewrite what you type: `mobilelab e2e`
    arrives as `Mobile lab e2e`. Comparing raw strings made a working keystroke
    look like a failure, so compare what the screen *says*, not its spacing.
    """
    return "".join(ch for ch in value.lower() if ch.isalnum())


def center_of(node: Dict[str, Any]) -> Optional[tuple]:
    """Best-effort centre of an accessibility node, across both tree shapes."""
    if not isinstance(node, dict):
        return None
    # serve-sim (iOS) publishes {"frame": {x,y,w,h}, "center": {x,y}}; the Android
    # tree uses {"bounds": {x,y,width,height}}. Miss both and a semantic tap
    # silently never happens.
    centre = node.get("center")
    if isinstance(centre, dict) and centre.get("x") is not None and centre.get("y") is not None:
        return int(centre["x"]), int(centre["y"])
    for key in ("bounds", "frame", "rect"):
        box = node.get(key)
        if not isinstance(box, dict):
            continue
        if box.get("center_x") is not None and box.get("center_y") is not None:
            return int(box["center_x"]), int(box["center_y"])
        if {"x", "y", "width", "height"} <= set(box):
            return int(box["x"]) + int(box["width"]) // 2, int(box["y"]) + int(box["height"]) // 2
        if {"x", "y", "w", "h"} <= set(box):
            return int(box["x"]) + int(box["w"]) // 2, int(box["y"]) + int(box["h"]) // 2
    for key in ("centerX", "cx"):
        if key in node:
            return int(node[key]), int(node.get("centerY") or node.get("cy") or 0)
    return None


def first_ref(node: Any) -> Optional[Dict[str, Any]]:
    """First accessibility node that carries a serve-sim ref (@eN) and a label."""
    if isinstance(node, dict):
        ref = node.get("ref") or node.get("element_ref")
        label = node.get("label") or node.get("title") or node.get("value") or node.get("text")
        if ref and label:
            return node
        for value in node.values():
            if isinstance(value, (dict, list)):
                found = first_ref(value)
                if found:
                    return found
    elif isinstance(node, list):
        for item in node:
            found = first_ref(item)
            if found:
                return found
    return None


INTERACTIVE_ROLES = {"button", "link", "cell", "tab", "icon", "menuitem", "checkbox"}


def ref_candidates(node: Any, limit: int = 5) -> List[Dict[str, Any]]:
    """Labeled nodes carrying a serve-sim ref, interactive ones first.

    Tapping whichever labeled node happens to come first proves nothing: a static
    title has a ref too, and tapping it changes no pixels. Give the caller a few
    candidates so it can demonstrate a semantic tap on something that responds.
    """
    found: List[Any] = []

    def walk(n: Any) -> None:
        if isinstance(n, dict):
            ref = n.get("ref") or n.get("element_ref")
            label = n.get("label") or n.get("title")
            if ref and label:
                interactive = bool(n.get("clickable")) or \
                    str(n.get("role") or "").lower() in INTERACTIVE_ROLES
                found.append((0 if interactive else 1, n))
            for value in n.values():
                if isinstance(value, (dict, list)):
                    walk(value)
        elif isinstance(n, list):
            for item in n:
                walk(item)

    walk(node)
    found.sort(key=lambda pair: pair[0])
    out: List[Dict[str, Any]] = []
    seen = set()
    for _rank, item in found:
        ref = item.get("ref") or item.get("element_ref")
        if ref in seen:
            continue
        seen.add(ref)
        out.append(item)
        if len(out) >= limit:
            break
    return out


FIELD_HINTS = ("textfield", "text field", "edittext", "textinput", "input")


def find_field(node: Any) -> Optional[Dict[str, Any]]:
    """A text input node, found by what it *is*, not by its placeholder.

    A UITextField with no text yet may publish an empty label, so searching for
    "type here" silently found nothing and the suite typed into nowhere.
    """
    if isinstance(node, dict):
        for key in ("class", "role", "type", "identifier", "name", "content_desc", "label"):
            value = node.get(key)
            if isinstance(value, str) and any(hint in value.lower() for hint in FIELD_HINTS):
                return node
        for value in node.values():
            if isinstance(value, (dict, list)):
                found = find_field(value)
                if found:
                    return found
    elif isinstance(node, list):
        for item in node:
            found = find_field(item)
            if found:
                return found
    return None


def find_by_text(node: Any, needle: str) -> Optional[Dict[str, Any]]:
    if isinstance(node, dict):
        for key in ("text", "label", "value", "title", "content_desc"):
            value = node.get(key)
            if isinstance(value, str) and needle.lower() in value.lower():
                return node
        for value in node.values():
            if isinstance(value, (dict, list)):
                found = find_by_text(value, needle)
                if found:
                    return found
    elif isinstance(node, list):
        for item in node:
            found = find_by_text(item, needle)
            if found:
                return found
    return None


class Client:
    def __init__(self, http: HttpClient, sid: str):
        self.http = http
        self.sid = sid

    def op(self, op_name: str, **args: Any) -> Dict[str, Any]:
        payload = self.http.json("POST", f"/v1/sessions/{self.sid}/ops",
                                 body={"op": op_name, "args": args}, timeout=300)
        return payload.get("result") or {}

    def session(self) -> Dict[str, Any]:
        return self.http.json("GET", f"/v1/sessions/{self.sid}")["session"]

    def artifact(self, name: str) -> bytes:
        import urllib.parse
        return self.http.get_bytes(f"/v1/sessions/{self.sid}/artifacts/"
                                   f"{urllib.parse.quote(name)}", timeout=300)

    def screenshot(self) -> bytes:
        self.op("screenshot", name="e2e-shot.png")
        return self.artifact("e2e-shot.png")


def wait_ready(http: HttpClient, sid: str, timeout: float = 600) -> Dict[str, Any]:
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        session = http.json("GET", f"/v1/sessions/{sid}")["session"]
        last = session
        if session["status"] == "ready":
            return session
        if session["status"] in ("failed", "stopped"):
            raise Failure(f"session {session['status']}: {session.get('error')}")
        time.sleep(2)
    raise Failure(f"session not ready after {timeout}s: {last.get('status')}")


def verify_streams(report, args, sid: str) -> None:
    """Both stream paths. Cheap, needs no accessibility bridge, runs early.

    MJPEG is what the browser falls back to; H.264 is what the capture helper feeds
    (and what serve-sim produces natively). An empty 200 on either is a failure; 404/
    501 on H.264 is reported, not failed, because Android does not offer it.
    """
    http = HttpClient(args.server, args.token, timeout=60)
    t = time.time()
    frames, stream_bytes, stream_status = count_stream_frames(
        args.server, args.token, sid, seconds=6)
    if frames == 0:
        print(f"  warn: no frames in 6s (status={stream_status}, "
              f"bytes={stream_bytes})", flush=True)
    probe = {}
    try:
        probe = http.json("GET", f"/v1/sessions/{sid}/stream.probe?seconds=4", timeout=30)
    except MobileLabError as exc:
        probe = {"error": exc.message}
    report.ok("stream_frames", {"frames": frames, "bytes": stream_bytes,
                                "http_status": stream_status, "backend_probe": probe},
              round(time.time() - t, 2))
    if frames == 0 or not probe.get("frames"):
        report.fail("stream_verified", "the live stream carried no frames",
                    {"client_frames": frames, "backend_probe": probe})

    t = time.time()
    aframes, abytes, astatus, atags = count_avcc_frames(
        args.server, args.token, sid, seconds=6)
    if astatus in (404, 501):
        report.ok("stream_avcc", {"http_status": astatus,
                                  "note": "not offered on this platform"})
    else:
        report.ok("stream_avcc", {"frames": aframes, "bytes": abytes,
                                  "http_status": astatus, "tags": atags},
                  round(time.time() - t, 2))
        if astatus != 200 or aframes == 0:
            report.fail("stream_avcc_frames",
                        "the H.264 stream carried no frames",
                        {"frames": aframes, "http_status": astatus, "tags": atags})


def count_avcc_frames(server: str, token: str, sid: str, seconds: float = 6.0):
    """Count H.264 frames in /stream.avcc: 4-byte length (tag + payload), then a tag.

    Tags 2 and 3 are keyframe and delta. This is the path the capture helper feeds, so
    counting here is the only way to know the daemon relays it and not just serve-sim.
    """
    import http.client
    import socket
    import urllib.parse
    parsed = urllib.parse.urlparse(server)
    if parsed.scheme == "https":
        conn = http.client.HTTPSConnection(parsed.hostname or "127.0.0.1", parsed.port, timeout=5)
    else:
        conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port, timeout=5)
    frames, total, status, tags = 0, 0, 0, {}
    buffer = bytearray()
    deadline = time.time() + seconds
    try:
        conn.request("GET", f"/v1/sessions/{sid}/stream.avcc",
                     headers={"Authorization": f"Bearer {token}"})
        resp = conn.getresponse()
        status = resp.status
        if status != 200:
            return 0, 0, status, tags
        # read1() returns whatever is available instead of blocking for 64 KB, and it
        # still goes through http.client, so chunked framing stays intact.
        read = getattr(resp, "read1", None) or resp.read
        raw_sock = getattr(getattr(resp.fp, "raw", None), "_sock", None)
        if raw_sock is not None:
            raw_sock.settimeout(2)
        while time.time() < deadline:
            chunk = read(65536)
            if not chunk:
                break
            total += len(chunk)
            buffer.extend(chunk)
            while len(buffer) >= 4:
                length = int.from_bytes(buffer[:4], "big")
                if length <= 0 or len(buffer) < 4 + length:
                    break
                tag = buffer[4]
                del buffer[:4 + length]
                tags[str(tag)] = tags.get(str(tag), 0) + 1
                if tag in (2, 3):
                    frames += 1
    except (socket.timeout, TimeoutError):
        pass
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return frames, total, status, tags


def count_stream_frames(server: str, token: str, sid: str, seconds: float = 6.0):
    """Read the MJPEG relay for `seconds` and count JPEG frames in it."""
    import http.client
    import urllib.parse
    parsed = urllib.parse.urlparse(server)
    if parsed.scheme == "https":
        conn = http.client.HTTPSConnection(parsed.hostname or "127.0.0.1", parsed.port, timeout=5)
    else:
        conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port, timeout=5)
    path = f"/v1/sessions/{sid}/stream.mjpeg?fps=5"
    frames, payload, status = 0, 0, 0
    try:
        conn.request("GET", path, headers={"Authorization": f"Bearer {token}"})
        resp = conn.getresponse()
        status = resp.status
        if status != 200:
            return 0, 0, status
        deadline = time.time() + seconds
        buffer = b""
        while time.time() < deadline:
            chunk = resp.read(8192)
            if not chunk:
                break
            buffer += chunk
            payload += len(chunk)
            # Android screencap frames are PNG, iOS/serve-sim frames are JPEG.
            frames = buffer.count(b"\xff\xd8\xff") + buffer.count(b"\x89PNG\r\n\x1a\n")
            if len(buffer) > 2_000_000:
                buffer = buffer[-1_000_000:]
    except Exception as exc:  # noqa: BLE001 - the read is best-effort by design
        print(f"  note: stream read stopped early: {exc}", flush=True)
    finally:
        try:
            conn.close()
        except OSError:
            pass
    return frames, payload, status


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="MobileLab end-to-end verification")
    parser.add_argument("--server", required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--session", help="existing session id")
    parser.add_argument("--platform", default="ios", choices=["ios", "android"])
    parser.add_argument("--device")
    parser.add_argument("--bundle-id", help="app bundle id to install/launch, if any")
    parser.add_argument("--typed", default="mobilelab e2e")
    parser.add_argument("--wait", type=float, default=420)
    parser.add_argument("--keep", action="store_true", help="do not stop the session at the end")
    parser.add_argument("--report", default="e2e-report.json")
    args = parser.parse_args(argv)

    report = Report()
    http = HttpClient(args.server, args.token, timeout=120)
    sid = args.session
    created = False
    try:
        if not sid:
            body = {"platform": args.platform, "ttl": "20m", "max_fps": 6}
            if args.device:
                body["device"] = args.device
            t = time.time()
            sid = http.json("POST", "/v1/sessions?wait=1", body=body)["session"]["id"]
            created = True
            report.ok("create_session", {"id": sid})

        session = wait_ready(http, sid, args.wait)
        report.ok("session_ready", {"device": session.get("device"),
                                    "info": session.get("info")},
                  round(session.get("ready_at", 0) - session.get("created_at", 0), 2))

        client = Client(http, sid)

        info = client.op("get_device_info")
        screen = info.get("screen") or {}
        if not screen.get("width") or not screen.get("height"):
            report.fail("device_info", "no screen size reported", info)
        report.ok("device_info", {"screen": screen,
                                  "serve_sim_routes": info.get("serve_sim_routes")})

        t = time.time()
        shot = client.screenshot()
        w, h = png_size(shot)
        if len(shot) < 5000:
            report.fail("screenshot", f"PNG too small ({len(shot)} bytes)")
        report.ok("screenshot", {"bytes": len(shot), "size": [w, h]},
                  round(time.time() - t, 2))

        # Streams before the UI checks: they need no accessibility bridge, they are
        # cheap, and they are the part most likely to regress. The AX tree has failed
        # here (503 while the bridge attaches) and it used to abort the run before the
        # stream was ever counted.
        verify_streams(report, args, sid)

        tree = client.op("get_ui_tree")
        texts = collect_text(tree)
        if not texts:
            report.fail("ui_tree", "accessibility tree has no text", {"keys": list(tree)[:5]})
        report.ok("ui_tree", {"texts": len(texts), "sample": texts[:8]})

        # 1) screen must change after a real interaction
        before = png_pixel_digest(shot)
        cx, cy = w // 2, int(h * 0.62)
        t = time.time()
        client.op("tap", x=cx, y=cy)
        time.sleep(2.0)
        after_shot = client.screenshot()
        after = png_pixel_digest(after_shot)
        report.ok("tap_pixel", {"x": cx, "y": cy, "changed": before != after},
                  round(time.time() - t, 2))
        if before == after:
            print("  note: tapping the app grid centre did not change pixels "
                  "(may be an empty home-screen area); continuing", flush=True)

        # 1b) semantic interaction: tap an element ref and require a real change
        if args.platform == "ios":
            # A ref belongs to the snapshot that produced it, and the screen is
            # often mid-transition right after the previous tap: a tree fetched
            # half a second ago can already be stale. Allow up to three rounds of
            # "settle, re-snapshot, try up to three labeled refs", and still
            # require that a semantic tap visibly changed the screen.
            t = time.time()
            moved = False
            used: Optional[Dict[str, Any]] = None
            after_texts: set = set()
            new_texts: List[str] = []
            attempts = 0
            tried = 0
            tree_ref = client.op("get_ui_tree")
            while not moved and attempts < 3:
                attempts += 1
                candidates = ref_candidates(tree_ref)
                if not candidates:
                    break
                before_texts = set(collect_text(tree_ref))
                after_texts = before_texts
                retry_round = False
                for candidate in candidates[:3]:
                    tried += 1
                    try:
                        client.op("tap", ref=candidate["ref"])
                    except MobileLabError as exc:
                        if "stale" not in exc.message.lower():
                            raise
                        print(f"  note: ref {candidate['ref']} went stale; settling", flush=True)
                        retry_round = True
                        break
                    time.sleep(1.8)
                    tree_after = client.op("get_ui_tree")
                    after_texts = set(collect_text(tree_after))
                    if after_texts != before_texts:
                        moved, used = True, candidate
                        new_texts = sorted(after_texts - before_texts)[:5]
                        break
                    before_texts = after_texts
                    tree_ref = tree_after
                if retry_round:
                    time.sleep(2.0)
                    tree_ref = client.op("get_ui_tree")
                elif not moved:
                    time.sleep(1.0)
                    tree_ref = client.op("get_ui_tree")
            chosen = used or (ref_candidates(tree_ref) or [{"ref": "?"}])[0]
            report.ok("tap_by_ref", {"ref": chosen["ref"],
                                     "label": chosen.get("label") or chosen.get("title"),
                                     "tree_changed": moved,
                                     "rounds": attempts, "taps_tried": tried,
                                     "new_texts": new_texts},
                      round(time.time() - t, 2))
            if not moved:
                report.fail("tap_by_ref_changed",
                            f"no labeled ref changed the screen in {attempts} rounds ({tried} taps)")
            client.op("press_key", key="home")
            time.sleep(1.5)

        # 2) swipe + home button must not break the session
        client.op("swipe", x1=w // 2, y1=int(h * 0.75), x2=w // 2, y2=int(h * 0.35),
                  duration_ms=350)
        client.op("press_key", key="home")
        time.sleep(1.5)
        home_shot = client.screenshot()
        report.ok("gestures", {"bytes": len(home_shot)})

        # 3) typing must land in the accessibility tree
        if args.bundle_id:
            try:
                client.op("launch_app", bundle_id=args.bundle_id)
                time.sleep(3)
                tree = client.op("get_ui_tree")
                report.ok("launch_app", {"bundle": args.bundle_id,
                                         "texts": len(collect_text(tree))})
                typed = args.typed
                target = (find_by_text(tree, "type here") or find_by_text(tree, "input")
                          or find_by_text(tree, "type") or find_field(tree))
                focused = None
                if target is None:
                    # Do not type into nowhere and call it a typo: say what the
                    # tree actually contained, so the next run is diagnosable.
                    sample = sorted(set(collect_text(tree)))[:12]
                    report.fail("type_text_target",
                                "no input field found in the app tree; texts: " + ", ".join(sample))
                if target:
                    # prefer a semantic ref (iOS serve-sim @eN) over coordinates
                    if target.get("ref"):
                        try:
                            client.op("tap", ref=target["ref"])
                            focused = "ref"
                        except MobileLabError as exc:
                            print(f"  note: ref tap failed ({exc.message}); using bounds", flush=True)
                    if not focused:
                        point = center_of(target)
                        if point:
                            client.op("tap", x=point[0], y=point[1])
                            focused = "bounds"
                    time.sleep(1.2)
                t = time.time()
                client.op("type_text", text=typed)
                # The field does not publish its text the instant the HID event
                # lands: poll instead of reading once at a fixed 2 s, which is
                # what made this check flap on a slow Intel simulator.
                landed = False
                match = None
                seen = ""
                tree2 = client.op("get_ui_tree")
                # The simulator's accessibility snapshot can lag a text change by
                # ~20 s (measured live: the field and the Echo label showed the
                # text well after 12 s), so poll for 30 s before calling it a miss.
                deadline = time.time() + 30
                while time.time() < deadline:
                    joined = " ".join(collect_text(tree2))
                    if typed.lower() in joined.lower():
                        landed, match = True, "exact"
                        break
                    if normalize_text(typed) in normalize_text(joined):
                        landed, match, seen = True, "normalized", joined[:120]
                        break
                    time.sleep(1.5)
                    tree2 = client.op("get_ui_tree")
                report.ok("type_text", {"text": typed, "focused_by": focused,
                                        "visible_in_tree": landed, "match": match,
                                        "observed": seen,
                                        "visible_after_s": round(time.time() - t, 1)},
                          round(time.time() - t, 2))
                if not landed:
                    tree_focus = client.op("get_ui_tree")
                    sample = sorted(set(collect_text(tree_focus)))[:12]
                    report.fail("type_text_visible",
                                f"typed text did not appear in the UI tree "
                                f"(focused_by={focused}; texts now: {', '.join(sample)})")

                # navigation: tap a control whose label says 'next'/'second'
                nav = (find_by_text(tree2, "next") or find_by_text(tree2, "second")
                       or find_by_text(tree2, "forward"))
                if nav:
                    point = center_of(nav)
                    if nav.get("ref"):
                        try:
                            client.op("tap", ref=nav["ref"])
                        except MobileLabError:
                            if point:
                                client.op("tap", x=point[0], y=point[1])
                    elif point:
                        client.op("tap", x=point[0], y=point[1])
                    time.sleep(2.0)
                    tree3 = client.op("get_ui_tree")
                    texts3 = " ".join(collect_text(tree3)).lower()
                    navigated = any(word in texts3 for word in ("second", "screen 2", "detail"))
                    report.ok("navigation", {"moved": navigated,
                                             "texts": collect_text(tree3)[:6]})
                    if not navigated:
                        print("  warn: no expected text after navigation tap", flush=True)
                    client.op("press_key", key="back" if args.platform == "android" else "home")
            except MobileLabError as exc:
                report.fail("app_flow", exc.message, exc.detail)

        # 4) logs
        t = time.time()
        logs = client.op("get_logs", seconds=30, limit=120)
        if not logs.get("lines"):
            report.fail("logs", "no log lines returned")
        report.ok("logs", {"lines": logs.get("count"), "has_crash": logs.get("has_crash")},
                  round(time.time() - t, 2))

        # 5) recording
        t = time.time()
        client.op("start_recording", fps=30)
        client.op("tap", x=w // 2, y=int(h * 0.5))
        time.sleep(4)
        result = client.op("stop_recording", name="e2e.mp4")
        video = client.artifact("e2e.mp4")
        if b"ftyp" not in video[:64] or len(video) < 10_000:
            report.fail("recording", "not a usable MP4",
                        {"bytes": len(video), "head": video[:32].hex()})
        report.ok("recording", {"bytes": len(video), "result": result},
                  round(time.time() - t, 2))

        # 6) unauthorized access must be rejected
        import urllib.error
        import urllib.request
        bad = HttpClient(args.server, "not-the-token", timeout=20)
        try:
            bad.json("GET", f"/v1/sessions/{sid}")
            report.fail("auth_rejects_bad_token", "request with a wrong token succeeded")
        except MobileLabError as exc:
            if exc.status == 401:
                report.ok("auth_rejects_bad_token", {"status": 401})
            else:
                report.fail("auth_rejects_bad_token", f"unexpected status {exc.status}")

        # 7) / 7b) the streams were verified earlier, right after the screenshot.

        session = client.session()
        report.ok("artifacts", {"files": session.get("artifacts"),
                                "metrics": session.get("metrics")})
    except (Failure, MobileLabError) as exc:
        # Record it as a failed check too, so the report never claims ok=True
        # just because the failure was raised rather than asserted.
        if not report.checks or report.checks[-1]["ok"]:
            report.checks.append({
                "check": "unexpected_error", "ok": False,
                "message": getattr(exc, "message", str(exc)),
                "detail": getattr(exc, "detail", None),
            })
        print(f"E2E FAILED: {exc}", file=sys.stderr, flush=True)
        write_json_file(args.report, report.payload())
        return 1
    finally:
        if created and sid and not args.keep:
            try:
                http.json("DELETE", f"/v1/sessions/{sid}", timeout=300)
                report.ok("session_stopped")
            except MobileLabError as exc:
                print(f"  warn: could not stop session: {exc.message}", flush=True)

    write_json_file(args.report, report.payload())
    print(json.dumps({"ok": True, "checks": len(report.checks),
                      "duration_seconds": report.payload()["duration_seconds"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
