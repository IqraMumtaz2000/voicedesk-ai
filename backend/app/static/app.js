import { MicListener } from "./audio.js";

const $ = (id) => document.getElementById(id);
const PHASE_LABELS = {
  idle: "Ready", connecting: "Connecting…", listening: "Listening", hearing: "Hearing you…",
  thinking: "Thinking…", speaking: "Speaking", ended: "Call ended",
};
const STATE_LABELS = {
  goal: "Goal", service: "Service", date: "Date", chosen: "Chosen slot", name: "Name",
  phone: "Phone", confirmation: "Confirmation", awaiting: "Waiting for",
};

const call = { id: null, listener: null, audio: null, speaking: false, busy: false, ended: false, queued: null,
  lastAgentBubble: null, newConfirmation: null };

// ------------------------------------------------------------------ helpers

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

async function api(path, options = {}) {
  const response = await fetch(path, options);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.detail || `Request failed (${response.status})`);
  return body;
}

function setPhase(phase) {
  $("phase").dataset.phase = phase;
  $("phase-label").textContent = PHASE_LABELS[phase];
}

function showError(message) {
  $("phone-error").textContent = message || "";
}

function emitAudioEvent(type, detail) {
  window.dispatchEvent(new CustomEvent("voicedesk:audio", { detail: { type, ...detail } }));
}

// ------------------------------------------------------------------ transcript

function addBubble(speaker, text) {
  const box = $("transcript");
  box.querySelector(".empty")?.remove();
  const bubble = el("div", `bubble ${speaker}`);
  if (speaker !== "system") bubble.append(el("span", "who", speaker === "agent" ? "Receptionist" : "Caller"));
  bubble.append(document.createTextNode(text));
  box.append(bubble);
  box.scrollTo({ top: box.scrollHeight, behavior: "smooth" });
  return bubble;
}

function markInterrupted(bubble) {
  if (!bubble || bubble.classList.contains("interrupted")) return;
  bubble.classList.add("interrupted");
  bubble.querySelector(".who")?.append(el("span", "tag", "interrupted"));
}

// ------------------------------------------------------------------ agent audio

function stopAgentAudio() {
  if (call.audio) {
    call.audio.pause();
    call.audio = null;
  }
  window.speechSynthesis?.cancel();
  if (call.speaking) emitAudioEvent("stop", {});
  call.speaking = false;
  if (call.listener) call.listener.agentSpeaking = false;
  const finish = call.finishSpeech;
  call.finishSpeech = null;
  finish?.();
}

function speak(text, audioUrl) {
  stopAgentAudio();
  return new Promise((resolve) => {
    let settled = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      if (call.speaking) emitAudioEvent("end", {});
      call.speaking = false;
      if (call.listener) call.listener.agentSpeaking = false;
      resolve();
    };
    const browserVoice = () => {
      // Fallback: the browser's built-in voice keeps the call audible if neural TTS is unavailable.
      const utterance = new SpeechSynthesisUtterance(text);
      utterance.onstart = () => { reportFirstAudio(); emitAudioEvent("start", { src: null, text }); };
      utterance.onend = finish;
      utterance.onerror = finish;
      window.speechSynthesis.speak(utterance);
    };
    call.speaking = true;
    call.finishSpeech = finish;
    if (call.listener) call.listener.agentSpeaking = true;
    setPhase("speaking");
    if (!audioUrl) return browserVoice();
    const audio = new Audio(audioUrl);
    call.audio = audio;
    let started = false;
    audio.onplaying = () => {
      if (started) return;
      started = true;
      reportFirstAudio();
      emitAudioEvent("start", { src: audioUrl, text });
    };
    audio.onended = finish;
    audio.onerror = () => { if (call.audio === audio) { call.audio = null; browserVoice(); } else finish(); };
    audio.play().catch(() => { if (call.audio === audio) { call.audio = null; browserVoice(); } });
  });
}

function reportFirstAudio() {
  if (!call.turnStarted) return;
  const ms = Math.round(performance.now() - call.turnStarted);
  call.turnStarted = null;
  const list = $("latency");
  list.append(el("dt", "", "Reply audio starts after"), el("dd", "", `${ms} ms`));
}

async function agentSays(text, audioUrl) {
  call.lastAgentBubble = addBubble("agent", text);
  await speak(text, audioUrl);
  if (call.ended) return finishCall();
  if (call.id && !call.busy && !call.listener?.speaking) setPhase("listening");
}

// ------------------------------------------------------------------ call lifecycle

async function startCall() {
  showError("");
  $("call-button").disabled = true;
  setPhase("connecting");
  $("transcript").replaceChildren();
  $("tools").replaceChildren(el("p", "empty", "No tool calls yet."));
  $("latency").replaceChildren();
  call.ended = false;
  call.newConfirmation = null;
  try {
    call.listener = await createListener();
  } catch (error) {
    call.listener = null;
    showError("Microphone unavailable — you can still type the caller's words below.");
  }
  try {
    const data = await api("/api/calls", { method: "POST" });
    call.id = data.call_id;
    $("engine-label").textContent = `Engine: ${data.engine}`;
    renderState(data.state);
    toggleCallUi(true);
    addBubble("system", "Call connected");
    await agentSays(data.reply, data.audio_url);
  } catch (error) {
    showError(error.message);
    teardown();
  }
}

async function createListener() {
  const listener = new MicListener({
    onLevel: (level) => { $("mic-level").style.width = `${Math.round(level * 100)}%`; },
    onSpeechStart: () => handleSpeechStart(),
    onUtterance: (wav) => {
      // Still waiting for the last reply? Keep this speech; it replaces the stale reply.
      if (call.busy) call.queued = wav;
      else sendTurn({ audio: wav });
    },
  });
  await listener.start();
  return listener;
}

function handleSpeechStart() {
  if (!call.id) return;
  if (call.speaking) {
    // Barge-in: the caller talks over the receptionist, so she stops immediately.
    stopAgentAudio();
    markInterrupted(call.lastAgentBubble);
    api(`/api/calls/${call.id}/interrupt`, { method: "POST" }).catch(() => {});
  }
  if (!call.busy) setPhase("hearing");
}

async function sendTurn({ audio, text }) {
  if (!call.id || call.busy) return;
  call.busy = true;
  call.queued = null;
  call.turnStarted = performance.now();
  stopAgentAudio();
  setPhase("thinking");
  const form = new FormData();
  if (audio) form.append("audio", audio, "caller.wav");
  else form.append("text", text);
  let pendingBubble = text ? addBubble("caller", text) : null;
  try {
    const data = await api(`/api/calls/${call.id}/turn`, { method: "POST", body: form });
    if (!pendingBubble) pendingBubble = addBubble("caller", data.transcript || "(silence)");
    renderTools(data.tool_calls);
    renderLatency(data.latency);
    renderState(data.state);
    if (data.state.confirmation) call.newConfirmation = data.state.confirmation;
    if (data.tool_calls.some((t) => ["book_appointment", "cancel_appointment"].includes(t.tool))) loadSchedule();
    call.ended = data.ended;
    call.busy = false;
    if (call.queued && !call.ended) {
      // The caller kept talking while this reply was prepared: skip it and answer the newer speech.
      call.lastAgentBubble = addBubble("agent", data.reply);
      markInterrupted(call.lastAgentBubble);
      api(`/api/calls/${call.id}/interrupt`, { method: "POST" }).catch(() => {});
      return sendTurn({ audio: call.queued });
    }
    await agentSays(data.reply, data.audio_url);
  } catch (error) {
    call.busy = false;
    showError(error.message);
    if (call.id) setPhase("listening");
  }
}

async function hangUp() {
  if (!call.id) return;
  const id = call.id;
  stopAgentAudio();
  teardown();
  addBubble("system", "Call ended by caller");
  await api(`/api/calls/${id}/end`, { method: "POST" }).catch(() => {});
  loadCalls();
}

function finishCall() {
  addBubble("system", "Call ended");
  teardown();
  loadCalls();
  loadSchedule();
}

function teardown() {
  call.listener?.stop();
  call.listener = null;
  call.id = null;
  call.busy = false;
  $("mic-level").style.width = "0";
  toggleCallUi(false);
  setPhase(call.ended ? "ended" : "idle");
}

function toggleCallUi(active) {
  const button = $("call-button");
  button.disabled = false;
  button.dataset.state = active ? "active" : "idle";
  button.textContent = active ? "Hang up" : "Start call";
  $("text-input").disabled = !active;
  $("text-send").disabled = !active;
}

// ------------------------------------------------------------------ side panels

function renderTools(toolCalls) {
  const box = $("tools");
  if (!toolCalls.length) return;
  box.querySelector(".empty")?.remove();
  for (const call of toolCalls) {
    const card = el("div", `tool${call.result?.error ? " failed" : ""}`);
    card.append(el("div", "tool-name", `${call.tool}()`));
    card.append(el("div", "tool-args", JSON.stringify(call.args)));
    card.append(el("div", "tool-result", summariseResult(call)));
    for (const http of call.http || []) {
      const line = el("div", "http");
      const code = http.status ?? "timeout";
      const status = el("span", `s${String(code)[0]}`, String(code));
      const retry = http.attempt > 1 ? ` (retry ${http.attempt - 1})` : "";
      line.append(`${http.request} → `, status, ` · ${http.ms} ms${retry}`);
      card.append(line);
    }
    box.prepend(card);
  }
}

function summariseResult(entry) {
  const r = entry.result || {};
  if (r.error) return `Error: ${r.error}${r.detail ? ` (${r.detail})` : ""}`;
  if (r.slots) return `${r.slots.length} free slot(s)`;
  if (r.days) return r.days.length ? `next opening ${r.days[0].date} (${r.days[0].slots.length} slots)` : "no openings";
  if (r.confirmation && r.status === "booked") return `Booked ✓ ${r.confirmation}`;
  if (r.status === "cancelled") return "Cancelled ✓";
  if (r.appointments) return `${r.appointments.length} appointment(s) found`;
  if (r.answer) return r.answer;
  if (r.transferred) return "Transferred to front desk";
  return `${entry.ms} ms`;
}

function renderLatency(latency) {
  const rows = [["Speech-to-text", latency.stt_ms], ["Agent + tools", latency.agent_ms],
    ["Server total", latency.total_ms]];
  $("latency").replaceChildren(...rows.filter(([, v]) => v !== null && v !== undefined)
    .flatMap(([label, value]) => [el("dt", "", label), el("dd", "", `${value} ms`)]));
}

const AWAITING_LABELS = {
  service: "type of visit", day: "preferred day", slot: "time choice", name: "caller's name",
  phone: "phone number", confirm: "booking confirmation", anything_else: "anything else?",
  cancel_pick: "which appointment", cancel_confirm: "cancel confirmation", callback_confirm: "callback yes/no",
};

function renderState(state) {
  const shown = { ...state, awaiting: AWAITING_LABELS[state.awaiting] || state.awaiting,
    chosen: state.chosen && new Date(state.chosen).toLocaleString([], { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) };
  const items = Object.entries(STATE_LABELS).filter(([key]) => shown[key]);
  $("call-state").replaceChildren(...items.flatMap(([key, label]) => [el("dt", "", label), el("dd", "", shown[key])]));
}

const fmtTime = (iso) => new Date(iso).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });

async function loadSchedule() {
  const box = $("schedule");
  try {
    const data = await api("/api/schedule?days=5");
    const today = new Date(`${data.today}T00:00`);
    const columns = [];
    for (let offset = 0; offset < 6; offset++) {
      const day = new Date(today);
      day.setDate(today.getDate() + offset);
      const key = day.toLocaleDateString("en-CA");
      const column = el("div", "day");
      const heading = el("h3", "", day.toLocaleDateString([], { weekday: "short" }) + " ");
      heading.append(el("span", "", day.toLocaleDateString([], { month: "short", day: "numeric" })));
      column.append(heading);
      const items = data.appointments.filter((a) => a.start.startsWith(key));
      if (day.getDay() === 0) column.append(el("p", "closed", "Closed"));
      else if (!items.length) column.append(el("p", "closed", "No bookings"));
      for (const a of items) {
        const isNew = a.confirmation === call.newConfirmation;
        column.append(el("div", `slot${isNew ? " new" : ""}`, `${fmtTime(a.start)} · ${a.service} · ${a.patient_name}`));
      }
      columns.push(column);
    }
    box.replaceChildren(...columns);
  } catch (error) {
    box.replaceChildren(el("p", "schedule-error", `Calendar API unavailable: ${error.message}`));
  }
}

async function loadCalls() {
  try {
    const data = await api("/api/calls?limit=8");
    const s = data.stats;
    $("call-stats").textContent = `${s.calls} calls · avg response ${s.avg_response_ms} ms · ${s.interruptions} interruptions`;
    $("call-log").replaceChildren(...data.calls.map((c) => {
      const row = el("tr");
      const outcome = el("span", `outcome ${c.outcome.split("+")[0]}`, c.outcome);
      const started = new Date(c.started_at).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
      [started, c.engine].forEach((v) => row.append(el("td", "", v)));
      const cell = el("td");
      cell.append(outcome);
      row.append(cell, el("td", "", String(c.turns)), el("td", "", String(c.interruptions || 0)));
      return row;
    }));
  } catch (error) {
    $("call-stats").textContent = error.message;
  }
}

async function loadStatus() {
  try {
    const s = await api("/api/status");
    $("clinic-name").textContent = `${s.clinic} · receptionist "${s.agent}"`;
    const chips = [["Calendar API: " + s.calendar, s.calendar === "online"], ["Brain: " + s.engine, true],
      ["STT: " + s.stt, true], ["TTS: " + s.tts, true]];
    $("status-chips").replaceChildren(...chips.map(([text, ok]) => el("span", `chip ${ok ? "ok" : "bad"}`, text)));
    if (!call.id) $("engine-label").textContent = `Engine: ${s.engine}`;
  } catch (error) {
    $("status-chips").replaceChildren(el("span", "chip bad", "Server unreachable"));
  }
}

async function toggleChaos(event) {
  const enabled = event.target.checked;
  try {
    await api("/api/chaos", {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ failure_rate: enabled ? 1 : 0, latency_ms: 0 }),
    });
  } catch (error) {
    showError(error.message);
  }
  loadStatus();
  loadSchedule();
}

// ------------------------------------------------------------------ wiring

$("call-button").addEventListener("click", () => (call.id ? hangUp() : startCall()));
$("text-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const text = $("text-input").value.trim();
  if (!text) return;
  $("text-input").value = "";
  if (call.speaking) {
    stopAgentAudio();
    markInterrupted(call.lastAgentBubble);
    api(`/api/calls/${call.id}/interrupt`, { method: "POST" }).catch(() => {});
  }
  sendTurn({ text });
});
$("chaos-toggle").addEventListener("change", toggleChaos);

loadStatus();
loadSchedule();
loadCalls();
setInterval(loadStatus, 15000);
