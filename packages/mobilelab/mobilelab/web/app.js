// MobileLab web client — vanilla JS, no build step.
//
// Auth is an HttpOnly cookie set by the server's bootstrap page (the token
// arrives in the URL fragment, is exchanged for the cookie and removed from the
// address bar), so every call here is same-origin and header-free.
//
// Two details make the device usable rather than merely visible:
//   1. the image is sized in explicit CSS pixels (fit or a chosen scale), so its
//      bounding box is exactly the picture — no letterboxing to skew taps;
//   2. every device operation reports its result through a toast, because a
//      silent click is indistinguishable from a broken device.

const $ = (sel) => document.querySelector(sel);
const state = {
  session: null,
  fps: 15,            // ceiling, not a guarantee: the server only sends frames that changed
  zoom: "fit",
  timer: null,
  recording: false,
  natural: { w: 0, h: 0 },
  typed: "",          // keyboard buffer, flushed as one type_text call
  typeTimer: null,
  pointers: new Map(),
  pinch: null,
  fast: false,        // small frames from the rolling buffer instead of full-res MJPEG
  abort: null,        // AbortController for the current stream
  decoder: null,      // VideoDecoder when h264 is in use
  avcc: null,         // null = not tried yet, false = this session has no h264
};

// ── plumbing ───────────────────────────────────────────────────────────────
async function api(method, path, body) {
  const res = await fetch(path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const text = await res.text();
  let data = {};
  try { data = text ? JSON.parse(text) : {}; } catch { data = { raw: text }; }
  if (!res.ok) throw new Error(data.message || data.error || `HTTP ${res.status}`);
  return data;
}

function toast(message, kind = "") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = message;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

const fmt = (s) => {
  s = Math.max(0, Math.round(s));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
};

const ready = () => state.session && state.session.status === "ready";

async function op(name, args = {}) {
  if (!ready()) throw new Error("no ready session");
  const { result } = await api("POST", `/v1/sessions/${state.session.id}/ops`, { op: name, args });
  return result;
}

// ── sizing: the image box always equals the rendered picture ───────────────
const surface = () => ($("#canvas").hidden ? $("#screen") : $("#canvas"));

function fitScale() {
  const viewport = $("#viewport");
  if (!state.natural.w) return 1;
  return Math.min(
    (viewport.clientWidth - 28) / state.natural.w,
    (viewport.clientHeight - 28) / state.natural.h
  );
}

function applyZoom() {
  const el = surface();
  if (!state.natural.w || el.hidden) return;
  const scale = state.zoom === "fit" ? fitScale() : Number(state.zoom);
  el.style.width = `${Math.round(state.natural.w * scale)}px`;
  el.style.height = `${Math.round(state.natural.h * scale)}px`;
  $("#zoom-label").textContent = state.zoom === "fit"
    ? `fit · ${Math.round(scale * 100)}%`
    : `${Math.round(scale * 100)}%`;
}

function setZoom(next) {
  if (next === "fit") state.zoom = "fit";
  else if (next === "in") state.zoom = Math.min(4, (state.zoom === "fit" ? fitScale() : Number(state.zoom)) * 1.25);
  else if (next === "out") state.zoom = Math.max(0.1, (state.zoom === "fit" ? fitScale() : Number(state.zoom)) / 1.25);
  else if (next === "1") state.zoom = 1;
  applyZoom();
}

new ResizeObserver(() => applyZoom()).observe(document.body);

// ── session wiring ─────────────────────────────────────────────────────────
function renderFacts(session) {
  const dl = $("#session-facts");
  dl.innerHTML = "";
  if (!session) {
    dl.innerHTML = "<dt>—</dt><dd>no session</dd>";
    return;
  }
  const info = session.info || {};
  const rows = [
    ["id", session.id],
    ["status", session.status],
    ["platform", session.platform],
    ["device", info.model || session.device || "—"],
    ["runtime", info.runtime || session.runtime || "—"],
    ["screen", info.screen ? `${info.screen.width}×${info.screen.height}` : "—"],
    ["boot", info.boot_seconds ? `${info.boot_seconds}s` : "—"],
    ["ops", session.metrics ? `${session.metrics.ops} (${session.metrics.errors} errors)` : "—"],
    ["frames", session.metrics
      ? `${session.metrics.frames_served} sent · ${session.metrics.frames_skipped || 0} skipped`
      : "—"],
    ["traffic", session.metrics && session.metrics.bytes_served
      ? `${(session.metrics.bytes_served / 1048576).toFixed(1)} MB`
      : "—"],
    ["artifacts", String((session.artifacts || []).length)],
  ];
  if (info.serve_sim_routes) rows.push(["serve-sim", info.serve_sim_routes.join(", ")]);
  if (session.expires_at) rows.push(["expires", new Date(session.expires_at * 1000).toLocaleTimeString()]);
  for (const [k, v] of rows) {
    const dt = document.createElement("dt");
    dt.textContent = k;
    const dd = document.createElement("dd");
    dd.textContent = v;
    dl.append(dt, dd);
  }
}

function startStream() {
  stopStream();
  state.abort = new AbortController();
  const session = state.session;
  // H.264 first: on iOS serve-sim encodes it at a fraction of the MJPEG cost.
  // Anything unexpected (no route, no WebCodecs, decoder error) drops to MJPEG
  // rather than leaving a blank screen.
  if (state.fast && session.platform === "ios") {
    startMjpeg(session, "buffer");
    return;
  }
  const wantAvcc = session.platform === "ios" && "VideoDecoder" in window && state.avcc !== false;
  if (wantAvcc) {
    startAvcc(session).catch((err) => {
      console.info("h264 stream unavailable:", err.message);
      state.avcc = false;
      if (state.session && state.session.id === session.id) startMjpeg(session);
    });
  } else {
    startMjpeg(session);
  }
}

function startMjpeg(session, mode = "mjpeg") {
  const img = $("#screen");
  $("#canvas").hidden = true;
  img.hidden = false;
  // The rolling buffer is the fastest thing a 0.1.50 helper offers: it encodes
  // small frames on its own cadence, so the client sees ~2.7x more updates at a
  // fraction of the bytes. Softer image, and only on iOS.
  const url = mode === "buffer"
    ? `/v1/sessions/${session.id}/stream.buffer?size=960&fps=8&t=${Date.now()}`
    : `/v1/sessions/${session.id}/stream.mjpeg?fps=${state.fps}&t=${Date.now()}`;
  img.src = url;
  $("#fps-badge").hidden = false;
  $("#fps-badge").textContent = mode === "buffer"
    ? "fast mode · 960 px · buffer"
    : `${state.fps} fps ceiling · mjpeg`;
}

function stopStream() {
  if (state.abort) {
    try { state.abort.abort(); } catch { /* already closed */ }
    state.abort = null;
  }
  if (state.decoder) {
    try { state.decoder.close(); } catch { /* already closed */ }
    state.decoder = null;
  }
}

// serve-sim's AVCC envelope: 4-byte big-endian length (tag + payload), then tag.
const AVCC = { DESCRIPTION: 0x01, KEYFRAME: 0x02, DELTA: 0x03, SEED: 0x04 };

function concatBytes(a, b) {
  if (!a.length) return b.slice();
  const out = new Uint8Array(a.length + b.length);
  out.set(a, 0);
  out.set(b, a.length);
  return out;
}

async function startAvcc(session) {
  const res = await fetch(`/v1/sessions/${session.id}/stream.avcc`, { signal: state.abort.signal });
  if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);

  const canvas = $("#canvas");
  const ctx = canvas.getContext("2d", { alpha: false });
  let configured = false;
  let timestamp = 0;

  const paintSeed = async (jpeg) => {
    const bitmap = await createImageBitmap(new Blob([jpeg], { type: "image/jpeg" }));
    canvas.width = bitmap.width;
    canvas.height = bitmap.height;
    ctx.drawImage(bitmap, 0, 0);
    bitmap.close();
    state.natural = { w: canvas.width, h: canvas.height };
    canvas.hidden = false;
    $("#screen").hidden = true;
    applyZoom();
  };

  const onFrame = (frame) => {
    if (canvas.width !== frame.displayWidth || canvas.height !== frame.displayHeight) {
      canvas.width = frame.displayWidth;
      canvas.height = frame.displayHeight;
      state.natural = { w: frame.displayWidth, h: frame.displayHeight };
      applyZoom();
    }
    ctx.drawImage(frame, 0, 0);
    frame.close();
    if (canvas.hidden) {
      canvas.hidden = false;
      $("#screen").hidden = true;
      applyZoom();
    }
  };

  const configure = (avcc) => {
    // avcC: [0]=version [1]=profile [2]=compat [3]=level ...
    const codec = "avc1." + [...avcc.slice(1, 4)]
      .map((b) => b.toString(16).padStart(2, "0")).join("");
    state.decoder = new VideoDecoder({
      output: onFrame,
      error: (err) => {
        toast(`h264 decoder: ${err.message}`, "err");
        state.avcc = false;
        if (state.session) startStream();
      },
    });
    state.decoder.configure({ codec, description: avcc, optimizeForLatency: true });
    configured = true;
    $("#fps-badge").textContent = `${codec} · h264`;
  };

  const reader = res.body.getReader();
  let buf = new Uint8Array(0);
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf = concatBytes(buf, value);
    while (buf.length >= 4) {
      const length = new DataView(buf.buffer, buf.byteOffset, 4).getUint32(0);
      if (length <= 0 || buf.length < 4 + length) break;
      const tag = buf[4];
      const payload = buf.slice(5, 4 + length);
      buf = buf.slice(4 + length);

      if (tag === AVCC.DESCRIPTION) configure(payload);
      else if (tag === AVCC.SEED) paintSeed(payload).catch(() => {});
      else if ((tag === AVCC.KEYFRAME || tag === AVCC.DELTA) && configured) {
        timestamp += 1000;
        state.decoder.decode(new EncodedVideoChunk({
          type: tag === AVCC.KEYFRAME ? "key" : "delta",
          timestamp,
          data: payload,
        }));
        // keep the decoder queue short: a long queue means latency, not smoothness
        while (state.decoder.decodeQueueSize > 6) {
          await new Promise((r) => setTimeout(r, 4));
        }
      }
    }
  }
  throw new Error("h264 stream closed");
}

function startCountdown() {
  clearInterval(state.timer);
  const el = $("#countdown");
  el.hidden = false;
  let remaining = state.session.remaining_seconds || 0;
  const tick = () => {
    el.textContent = remaining > 0 ? `expires in ${fmt(remaining)}` : "expired";
    el.classList.toggle("low", remaining < 120);
    if (remaining <= 0) { clearInterval(state.timer); return; }
    remaining -= 1;
  };
  tick();
  state.timer = setInterval(tick, 1000);
}

function attach(session) {
  const previous = state.session;
  const mustReloadStream = !previous || previous.id !== session.id ||
    (previous.status !== "ready" && session.status === "ready");
  state.session = session;
  $("#btn-stop").disabled = false;
  $("#pulse").classList.toggle("live", session.status === "ready");

  if (session.status !== "ready") {
    $("#screen").hidden = true;
    $("#canvas").hidden = true;
    $("#stage-empty").hidden = false;
    $("#fps-badge").hidden = true;
    $("#session-meta").textContent = `${session.status} · ${session.platform}` +
      (session.error ? ` — ${session.error.message}` : "");
    clearInterval(state.timer);
    $("#countdown").hidden = true;
    renderFacts(session);
    return;
  }

  $("#stage-empty").hidden = true;
  $("#screen").hidden = false;
  $("#session-meta").textContent = `ready · ${session.platform} · ${session.info?.model || session.device || ""}`;
  if (mustReloadStream) { startStream(); loadCaps(); }
  startCountdown();
  renderFacts(session);
}

function detach() {
  state.session = null;
  stopStream();
  state.avcc = null;   // a new session gets its own h264 attempt
  const img = $("#screen");
  img.hidden = true;
  img.removeAttribute("src");
  $("#canvas").hidden = true;
  state.natural = { w: 0, h: 0 };
  $("#stage-empty").hidden = false;
  $("#session-meta").textContent = "no session";
  $("#pulse").classList.remove("live");
  $("#btn-stop").disabled = true;
  $("#countdown").hidden = true;
  $("#fps-badge").hidden = true;
  clearInterval(state.timer);
  renderFacts(null);
}

async function refreshSessions() {
  try {
    const { sessions } = await api("GET", "/v1/sessions");
    const select = $("#session-select");
    const current = state.session?.id;
    select.innerHTML = "";
    for (const s of sessions) {
      const opt = document.createElement("option");
      opt.value = s.id;
      opt.textContent = `${s.platform} · ${s.info?.model || s.device || "auto"} · ${s.status}`;
      select.appendChild(opt);
    }
    const pick = sessions.find((s) => s.id === current) || sessions.find((s) => s.status === "ready");
    if (pick) {
      select.value = pick.id;
      attach(pick);
    } else if (!sessions.length) {
      detach();
    }
  } catch (err) {
    toast(err.message, "err");
  }
}

// ── device input ───────────────────────────────────────────────────────────
// Explicit pixel sizing means the element rect == the picture, so this mapping
// is exact at any zoom level.
function toDevice(evt) {
  const rect = surface().getBoundingClientRect();
  const nx = (evt.clientX - rect.left) / rect.width;
  const ny = (evt.clientY - rect.top) / rect.height;
  return {
    x: Math.round(nx * state.natural.w),
    y: Math.round(ny * state.natural.h),
    inside: nx >= 0 && nx <= 1 && ny >= 0 && ny <= 1,
  };
}

let drag = null;

function pinchDistance() {
  const pts = [...state.pointers.values()];
  if (pts.length < 2) return 0;
  return Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
}

$("#screen").addEventListener("load", (evt) => {
  const img = evt.target;
  if (img.naturalWidth) {
    state.natural = { w: img.naturalWidth, h: img.naturalHeight };
    applyZoom();
  }
});

$("#viewport").addEventListener("pointerdown", (evt) => {
  if (!ready() || surface().hidden) return;
  state.pointers.set(evt.pointerId, { x: evt.clientX, y: evt.clientY });
  $("#viewport").setPointerCapture(evt.pointerId);
  if (state.pointers.size === 2) {
    // two fingers = pinch; stop being a drag
    state.pinch = {
      distance: pinchDistance(),
      scale: state.zoom === "fit" ? fitScale() : Number(state.zoom),
    };
    drag = null;
    return;
  }
  if (state.pointers.size > 2) return;
  const p = toDevice(evt);
  if (!p.inside) return;
  drag = { ...p, t: Date.now(), pointer: evt.pointerId };
});

$("#viewport").addEventListener("pointermove", (evt) => {
  if (!state.pointers.has(evt.pointerId)) return;
  state.pointers.set(evt.pointerId, { x: evt.clientX, y: evt.clientY });
  if (state.pinch && state.pointers.size === 2) {
    const ratio = pinchDistance() / Math.max(1, state.pinch.distance);
    state.zoom = Math.max(0.1, Math.min(4, state.pinch.scale * ratio));
    applyZoom();
  }
});

$("#viewport").addEventListener("pointerup", async (evt) => {
  const tracked = state.pointers.delete(evt.pointerId);
  if (!tracked) return;
  if (state.pinch) {
    if (state.pointers.size < 2) state.pinch = null;
    drag = null;
    return;
  }
  if (!drag || drag.pointer !== evt.pointerId) return;
  const end = toDevice(evt);
  const start = drag;
  drag = null;
  const distance = Math.hypot(end.x - start.x, end.y - start.y);
  try {
    if (distance < 14) {
      await op("tap", { x: end.x, y: end.y });
      $("#tap-info").textContent = `tap ${end.x},${end.y}`;
    } else {
      const duration = Math.max(120, Date.now() - start.t);
      await op("swipe", { x1: start.x, y1: start.y, x2: end.x, y2: end.y, duration_ms: duration });
      $("#tap-info").textContent = `swipe ${start.x},${start.y} → ${end.x},${end.y}`;
    }
  } catch (err) {
    toast(err.message, "err");
  }
});

$("#viewport").addEventListener("pointercancel", (evt) => {
  state.pointers.delete(evt.pointerId);
  if (state.pointers.size < 2) state.pinch = null;
  drag = null;
});

// trackpad pinch arrives as wheel+ctrlKey; plain wheel keeps scrolling the page
$("#viewport").addEventListener("wheel", (evt) => {
  if (!evt.ctrlKey || !ready()) return;
  evt.preventDefault();
  setZoom(evt.deltaY < 0 ? "in" : "out");
}, { passive: false });

$("#viewport").addEventListener("dblclick", () => {
  if (!state.natural.w) return;
  setZoom(state.zoom === "fit" ? "1" : "fit");
});

// ── keyboard passthrough ──────────────────────────────────────────────────
// Characters are batched for ~90 ms so typing a word is one request instead of
// one per key; named keys go through press_key, which the backends map to HID
// usages (iOS) or keycodes (Android).
const KEY_TO_OP = {
  Enter: "enter",
  Backspace: "backspace",
  Tab: "tab",
  Escape: "escape",
  Delete: "delete",
  ArrowUp: "up",
  ArrowDown: "down",
  ArrowLeft: "left",
  ArrowRight: "right",
};

function flushTyped() {
  const text = state.typed;
  state.typed = "";
  state.typeTimer = null;
  if (!text) return;
  op("type_text", { text })
    .then(() => { $("#tap-info").textContent = `typed ${text.length} chars`; })
    .catch((err) => toast(err.message, "err"));
}

window.addEventListener("keydown", (evt) => {
  if (!ready()) return;
  const t = evt.target;
  if (t && (t.tagName === "INPUT" || t.tagName === "SELECT" ||
            t.tagName === "TEXTAREA" || t.isContentEditable)) return;
  if (evt.metaKey || evt.ctrlKey || evt.altKey) return;  // browser shortcuts stay browser's
  const mapped = KEY_TO_OP[evt.key];
  if (mapped) {
    evt.preventDefault();
    if (state.typed) flushTyped();
    op("press_key", { key: mapped })
      .then((res) => { $("#tap-info").textContent = `${mapped}${res && res.via ? ` (${res.via})` : ""}`; })
      .catch((err) => toast(err.message, "err"));
    return;
  }
  if (evt.key.length === 1) {
    evt.preventDefault();
    state.typed += evt.key;
    clearTimeout(state.typeTimer);
    state.typeTimer = setTimeout(flushTyped, 90);
  }
});

document.querySelectorAll("[data-key]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    try { await op("press_key", { key: btn.dataset.key }); }
    catch (err) { toast(err.message, "err"); }
  });
});

$("#btn-fast").addEventListener("click", () => {
  state.fast = !state.fast;
  $("#btn-fast").classList.toggle("is-on", state.fast);
  if (state.session) startStream();
});

$("#btn-rotate").addEventListener("click", async () => {
  try {
    await op("rotate", { orientation: "landscape_left" });
    setTimeout(async () => {
      try {
        await op("rotate", { orientation: "portrait" });
        toast("rotated and back to portrait", "ok");
      } catch (err) { toast(err.message, "err"); }
    }, 900);
  } catch (err) { toast(err.message, "err"); }
});

$("#btn-type").addEventListener("click", async () => {
  const input = $("#text-input");
  if (!input.value) return;
  try {
    await op("type_text", { text: input.value });
    input.value = "";
  } catch (err) { toast(err.message, "err"); }
});
$("#text-input").addEventListener("keydown", (evt) => {
  if (evt.key === "Enter") $("#btn-type").click();
});

async function download(path, filename) {
  const res = await fetch(path);
  if (!res.ok) throw new Error(`download failed: HTTP ${res.status}`);
  const blob = await res.blob();
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 30000);
}

$("#btn-shot").addEventListener("click", async () => {
  if (!ready()) return toast("no ready session", "err");
  try {
    const name = `shot-${Date.now()}.png`;
    await op("screenshot", { name });
    await download(`/v1/sessions/${state.session.id}/artifacts/${name}`, name);
    toast("screenshot saved", "ok");
  } catch (err) { toast(err.message, "err"); }
});

$("#btn-record").addEventListener("click", async () => {
  const btn = $("#btn-record");
  if (!ready()) return toast("no ready session", "err");
  try {
    if (!state.recording) {
      await op("start_recording", { fps: 30 });
      state.recording = true;
      btn.classList.add("on");
      btn.textContent = "■ Stop";
      toast("recording started", "ok");
    } else {
      const name = `rec-${Date.now()}.mp4`;
      await op("stop_recording", { name });
      state.recording = false;
      btn.classList.remove("on");
      btn.textContent = "● Record";
      await download(`/v1/sessions/${state.session.id}/artifacts/${name}`, name);
      toast("recording saved", "ok");
    }
  } catch (err) { toast(err.message, "err"); }
});

$("#fps").addEventListener("input", (evt) => {
  state.fps = Number(evt.target.value);
  $("#fps-out").textContent = state.fps;
});
$("#fps").addEventListener("change", () => { if (ready()) startStream(); });

$("#zoom-in").addEventListener("click", () => setZoom("in"));
$("#zoom-out").addEventListener("click", () => setZoom("out"));
$("#zoom-fit").addEventListener("click", () => setZoom("fit"));
$("#zoom-1").addEventListener("click", () => setZoom("1"));

// ── panel ──────────────────────────────────────────────────────────────────
document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("is-active", t === tab));
    document.querySelectorAll(".tab-body").forEach((b) => {
      b.classList.toggle("is-active", b.id === `tab-${tab.dataset.tab}`);
    });
  });
});

async function pollUntilReady(id) {
  for (let i = 0; i < 240; i++) {
    await new Promise((r) => setTimeout(r, 2000));
    try {
      const { session } = await api("GET", `/v1/sessions/${id}`);
      $("#start-status").textContent = `${session.id} · ${session.status}` +
        (session.error ? ` — ${session.error.message}` : "");
      if (session.status === "ready") { attach(session); refreshSessions(); return; }
      if (session.status === "failed" || session.status === "stopped") {
        toast(`session ${session.status}`, "err");
        return;
      }
    } catch (err) {
      $("#start-status").textContent = err.message;
      return;
    }
  }
}

$("#btn-start").addEventListener("click", async () => {
  const body = {
    platform: $("#platform").value,
    device: $("#device").value || undefined,
    runtime: $("#runtime").value || undefined,
    ttl: $("#ttl").value || undefined,
  };
  if ($("#app").value) body.app = $("#app").value;
  if ($("#bundle").value) body.bundle_id = $("#bundle").value;
  $("#start-status").textContent = "starting…";
  try {
    const { session } = await api("POST", "/v1/sessions", body);
    $("#start-status").textContent = `${session.id} · ${session.status}`;
    pollUntilReady(session.id);
  } catch (err) {
    $("#start-status").textContent = err.message;
    toast(err.message, "err");
  }
});

$("#btn-stop").addEventListener("click", async () => {
  if (!state.session) return;
  try {
    await api("DELETE", `/v1/sessions/${state.session.id}`);
    detach();
    refreshSessions();
    toast("session stopped", "ok");
  } catch (err) { toast(err.message, "err"); }
});

$("#btn-tree").addEventListener("click", async () => {
  try {
    const result = await op("get_ui_tree", { all: true });
    $("#tree-out").textContent = JSON.stringify(result, null, 2).slice(0, 60000);
  } catch (err) { $("#tree-out").textContent = err.message; }
});

$("#btn-logs").addEventListener("click", async () => {
  try {
    const seconds = Number($("#log-seconds").value) || 30;
    const result = await op("get_logs", { seconds, limit: 200 });
    $("#logs-out").textContent = (result.lines || []).join("\n") || "(no lines)";
  } catch (err) { $("#logs-out").textContent = err.message; }
});

async function loadCaps() {
  if (!state.session) return;
  try {
    const { operations } = await api("GET", `/v1/sessions/${state.session.id}/ops`);
    const list = $("#caps-out");
    list.innerHTML = "";
    for (const [name, meta] of Object.entries(operations).sort()) {
      const li = document.createElement("li");
      const mark = document.createElement("span");
      mark.className = meta.supported ? "yes" : "no";
      mark.textContent = meta.supported ? "✔" : "✕";
      const label = document.createElement("span");
      label.textContent = name;
      li.append(mark, label);
      const note = meta.note || meta.reason;
      if (note) {
        const small = document.createElement("span");
        small.className = "note";
        small.textContent = ` — ${note}`;
        li.appendChild(small);
      }
      list.appendChild(li);
    }
  } catch (err) { toast(err.message, "err"); }
}

$("#btn-caps").addEventListener("click", loadCaps);
$("#session-select").addEventListener("change", async (evt) => {
  const { session } = await api("GET", `/v1/sessions/${evt.target.value}`);
  attach(session);
});

// ── boot ───────────────────────────────────────────────────────────────────
$("#fps-out").textContent = state.fps;
refreshSessions();
setInterval(() => {
  if (!state.session) { refreshSessions(); return; }
  api("GET", `/v1/sessions/${state.session.id}`)
    .then(({ session }) => {
      const wasReady = state.session.status === "ready";
      if (session.status !== state.session.status) attach(session);
      if (wasReady && session.status !== "ready") refreshSessions();
    })
    .catch(() => {});
}, 5000);
