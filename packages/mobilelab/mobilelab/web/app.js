// MobileLab web client — vanilla JS, no build step.
//
// Auth is an HttpOnly cookie set by the server's bootstrap page (the token
// arrives in the URL fragment, is exchanged for the cookie and removed from the
// address bar). All API calls here are same-origin, so nothing needs a header.

const $ = (sel) => document.querySelector(sel);
const state = { session: null, timer: null, recording: false, fps: 8 };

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

function fmtSeconds(s) {
  s = Math.max(0, Math.round(s));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}:${String(r).padStart(2, "0")}`;
}

function setStatus(text) { $("#session-meta").textContent = text; }

// ── sessions ───────────────────────────────────────────────────────────────
async function refreshSessions() {
  try {
    const { sessions } = await api("GET", "/v1/sessions");
    const select = $("#session-select");
    const current = state.session?.id;
    select.innerHTML = "";
    for (const s of sessions) {
      const opt = document.createElement("option");
      opt.value = s.id;
      opt.textContent = `${s.platform} · ${s.device || "auto"} · ${s.status}`;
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
    setStatus(err.message);
  }
}

function attach(session) {
  const changed = !state.session || state.session.id !== session.id || state.session.status !== session.status;
  state.session = session;
  $("#btn-stop").disabled = false;
  setStatus(`${session.status} · ${session.platform} · ${session.info?.model || session.device || ""}`);
  if (session.status !== "ready") {
    $("#screen").hidden = true;
    $("#stage-empty").hidden = false;
    clearInterval(state.timer);
    return;
  }
  $("#stage-empty").hidden = true;
  if (changed) startStream();
  startCountdown();
  if (changed) loadCaps();
}

function detach() {
  state.session = null;
  $("#screen").hidden = true;
  $("#stage-empty").hidden = false;
  $("#session-meta").textContent = "no session";
  $("#btn-stop").disabled = true;
  $("#countdown").hidden = true;
  clearInterval(state.timer);
}

function startStream() {
  const img = $("#screen");
  img.hidden = false;
  img.src = `/v1/sessions/${state.session.id}/stream.mjpeg?fps=${state.fps}&t=${Date.now()}`;
}

function startCountdown() {
  clearInterval(state.timer);
  const el = $("#countdown");
  el.hidden = false;
  let remaining = state.session.remaining_seconds || 0;
  const tick = () => {
    el.textContent = `session ${fmtSeconds(remaining)}`;
    if (remaining <= 0) { el.textContent = "session expired"; clearInterval(state.timer); return; }
    remaining -= 1;
  };
  tick();
  state.timer = setInterval(tick, 1000);
}

async function loadCaps() {
  try {
    const { operations } = await api("GET", `/v1/sessions/${state.session.id}/ops`);
    const list = $("#caps-out");
    list.innerHTML = "";
    for (const [op, meta] of Object.entries(operations).sort()) {
      const li = document.createElement("li");
      const mark = document.createElement("span");
      mark.className = meta.supported ? "yes" : "no";
      mark.textContent = meta.supported ? "✔" : "✕";
      const text = document.createElement("span");
      text.textContent = op + (meta.note || meta.reason ? ` — ${meta.note || meta.reason}` : "");
      li.append(mark, text);
      list.appendChild(li);
    }
  } catch (err) {
    $("#caps-out").textContent = err.message;
  }
}

// ── device input ───────────────────────────────────────────────────────────
// Coordinates are sent in *device pixels*: the mapping uses the image's natural
// size, so a scaled-down viewport never shifts a tap.
function toDevice(evt) {
  const img = $("#screen");
  const rect = img.getBoundingClientRect();
  const nx = (evt.clientX - rect.left) / rect.width;
  const ny = (evt.clientY - rect.top) / rect.height;
  return {
    x: Math.round(nx * img.naturalWidth),
    y: Math.round(ny * img.naturalHeight),
  };
}

async function op(name, args = {}) {
  if (!state.session || state.session.status !== "ready") throw new Error("no ready session");
  return api("POST", `/v1/sessions/${state.session.id}/ops`, { op: name, args });
}

let dragStart = null;

$("#screen-wrap").addEventListener("pointerdown", (e) => {
  if (!state.session || state.session.status !== "ready") return;
  dragStart = { ...toDevice(e), t: Date.now(), pointer: e.pointerId };
  $("#screen-wrap").setPointerCapture(e.pointerId);
});

$("#screen-wrap").addEventListener("pointerup", async (e) => {
  if (!dragStart || dragStart.pointer !== e.pointerId) return;
  const end = toDevice(e);
  const start = dragStart;
  dragStart = null;
  const distance = Math.hypot(end.x - start.x, end.y - start.y);
  try {
    if (distance < 12) {
      await op("tap", { x: end.x, y: end.y });
      $("#tap-info").textContent = `tap ${end.x},${end.y}`;
    } else {
      const duration = Math.max(120, Date.now() - start.t);
      await op("swipe", { x1: start.x, y1: start.y, x2: end.x, y2: end.y, duration_ms: duration });
      $("#tap-info").textContent = `swipe ${start.x},${start.y} → ${end.x},${end.y}`;
    }
  } catch (err) {
    $("#tap-info").textContent = err.message;
  }
});

document.querySelectorAll("[data-key]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    try { await op("press_key", { key: btn.dataset.key }); }
    catch (err) { $("#tap-info").textContent = err.message; }
  });
});

$("#btn-type").addEventListener("click", async () => {
  const input = $("#text-input");
  if (!input.value) return;
  try {
    await op("type_text", { text: input.value });
    input.value = "";
  } catch (err) { $("#tap-info").textContent = err.message; }
});

$("#text-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") $("#btn-type").click();
});

$("#btn-rotate").addEventListener("click", async () => {
  try {
    const { result } = await op("rotate", { orientation: "landscape_left" });
    await op("rotate", { orientation: "portrait" });
    $("#tap-info").textContent = `rotated (${JSON.stringify(result)})`;
  } catch (err) { $("#tap-info").textContent = err.message; }
});

$("#btn-shot").addEventListener("click", async () => {
  if (!state.session) return;
  try {
    await op("screenshot", { name: "ui-shot.png" });
    const res = await fetch(`/v1/sessions/${state.session.id}/artifacts/ui-shot.png`);
    const blob = await res.blob();
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = "mobilelab-shot.png";
    link.click();
    URL.revokeObjectURL(link.href);
  } catch (err) { $("#tap-info").textContent = err.message; }
});

$("#btn-record").addEventListener("click", async () => {
  const btn = $("#btn-record");
  try {
    if (!state.recording) {
      await op("start_recording", { fps: 30 });
      state.recording = true;
      btn.classList.add("on");
      btn.textContent = "■ Stop recording";
    } else {
      const name = `ui-recording-${Date.now()}.mp4`;
      await op("stop_recording", { name });
      state.recording = false;
      btn.classList.remove("on");
      btn.textContent = "● Record";
      const res = await fetch(`/v1/sessions/${state.session.id}/artifacts/${name}`);
      const blob = await res.blob();
      const link = document.createElement("a");
      link.href = URL.createObjectURL(blob);
      link.download = name;
      link.click();
      URL.revokeObjectURL(link.href);
    }
  } catch (err) { $("#tap-info").textContent = err.message; }
});

$("#fps").addEventListener("change", (e) => {
  state.fps = Number(e.target.value);
  if (state.session && state.session.status === "ready") startStream();
});

// ── panel actions ──────────────────────────────────────────────────────────
document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t === tab));
    for (const name of ["new", "tree", "logs", "caps"]) {
      $(`#tab-${name}`).hidden = name !== tab.dataset.tab;
    }
  });
});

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
    const { session } = await api("POST", "/v1/sessions?wait=1", body);
    $("#start-status").textContent = `session ${session.id} ${session.status}`;
    pollUntilReady(session.id);
  } catch (err) {
    $("#start-status").textContent = err.message;
  }
});

async function pollUntilReady(id) {
  for (let i = 0; i < 240; i++) {
    const { session } = await api("GET", `/v1/sessions/${id}`);
    $("#start-status").textContent = `${session.status}${session.error ? ": " + session.error.message : ""}`;
    if (session.status === "ready") { attach(session); return; }
    if (session.status === "failed" || session.status === "stopped") return;
    await new Promise((r) => setTimeout(r, 2000));
  }
}

$("#btn-stop").addEventListener("click", async () => {
  if (!state.session) return;
  try {
    await api("DELETE", `/v1/sessions/${state.session.id}`);
    detach();
    refreshSessions();
  } catch (err) { setStatus(err.message); }
});

$("#btn-tree").addEventListener("click", async () => {
  try {
    const { result } = await op("get_ui_tree", { all: true });
    $("#tree-out").textContent = JSON.stringify(result, null, 2).slice(0, 40000);
  } catch (err) { $("#tree-out").textContent = err.message; }
});

$("#btn-logs").addEventListener("click", async () => {
  try {
    const seconds = Number($("#log-seconds").value) || 30;
    const { result } = await op("get_logs", { seconds, limit: 200 });
    $("#logs-out").textContent = (result.lines || []).join("\n") || "(no lines)";
  } catch (err) { $("#logs-out").textContent = err.message; }
});

$("#btn-caps").addEventListener("click", loadCaps);
$("#session-select").addEventListener("change", async (e) => {
  const { session } = await api("GET", `/v1/sessions/${e.target.value}`);
  attach(session);
});

refreshSessions();
setInterval(() => {
  if (state.session) {
    api("GET", `/v1/sessions/${state.session.id}`)
      .then(({ session }) => {
        if (session.status !== "ready" && state.session.status === "ready") {
          attach(session);
          refreshSessions();
        }
      })
      .catch(() => {});
  } else {
    refreshSessions();
  }
}, 5000);
