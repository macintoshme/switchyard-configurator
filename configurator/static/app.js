/* NeMo Switchyard web configurator - frontend logic. */
"use strict";

const S = { state: null, tab: "overview" };
// UI‑level configuration constants
const UI_CONFIG = {
  SLIDER_MAX: 20,
  SLIDER_STEP: 0.5,
};

const ROUTE_TYPE_DESCRIPTIONS = {
  passthrough:
    "Direct to a single target. The route id is the upstream model name clients send (e.g. GLM-5.3). No routing logic - just forwards the request through switchyard's metrics and translation layer.",
  random:
    "Weighted random selection across multiple targets. Weights are relative and do not need to sum to one. Useful for A/B testing, load balancing, or canary deployments. Omit weights for equal weighting.",
  llm_classifier_capability:
    "A judge model scores each task's difficulty and routes to a weak or strong target based on a threshold. Anything the judge cannot decide routes to the strong target. Good for cost optimization.",
  llm_classifier_escalation:
    "Like capability, but escalates to the strong target after N judge confirmations within a turn window. Keeps sessions on the weak model until it's clearly struggling, then upgrades for the rest of the session.",
  llm_classifier_custom:
    "Custom-mode classifier: the judge returns JSON matching a schema you supply, and a policy reads a selector from the verdict to pick one of several named targets. Good for routing across more than two tiers.",
  stage_router:
    "Scores tool-result and agent-progress signals from recent turns to pick a capable or efficient tier per turn, without an extra classifier call on every turn. Good for agentic workloads.",
  advisor:
    "An executor target runs, then an advisor reviews its output; gates further execution after max reviews or stall turns. The advisor is judge-only and never a routing destination.",
  composite:
    "Composes an LLM classifier with a stage router: the classifier picks the tier per user turn (or once per session), and the stage router runs the tool-execution loop on its own signals until the next user turn.",
  vgr:
    "Verification-Gated Routing: the efficient tier answers, a judge verifies the candidate answer, and failures fall back to the capable tier. Tool errors escalate earlier and a circuit breaker pauses verification while the efficient tier is unhealthy. Roll out with mode = shadow, then evaluate, then active.",
};

const ROUTE_TYPES = [
  ["passthrough", "Passthrough"],
  ["random", "Random (A/B Split)"],
  ["llm_classifier_capability", "LLM Classifier - Capability"],
  ["llm_classifier_escalation", "LLM Classifier - Escalation"],
  ["llm_classifier_custom", "LLM Classifier - Custom"],
  ["stage_router", "Stage Router"],
  ["advisor", "Advisor Gate"],
  ["composite", "Composite (Classifier -> Stage)"],
  ["vgr", "Verification-Gated Routing"],
];

const SECTION_FOR_TYPE = {
  passthrough: ["passthrough"],
  random: ["random"],
  llm_classifier_capability: ["llm_classifier_capability"],
  llm_classifier_escalation: ["llm_classifier_escalation"],
  llm_classifier_custom: ["llm_classifier_custom"],
  stage_router: ["stage_router"],
  advisor: ["advisor"],
  composite: ["composite"],
  vgr: ["vgr"],
};

// Capability flags recognized by the Models tab. All of them ride in the
// target's extra_body (documentation + extension policies); the Images,
// Tools and Reasoning-effort selects are additionally mirrored onto the
// model's passthrough route as the route-level keys the server enforces
// and publishes: vision, tool_calling, reasoning_levels.
// [key, label, chip, description]
const CAPABILITY_FLAGS = [
  ["supports_images", "Images", "images", "accepts image content blocks"],
  ["supports_audio", "Audio", "audio", "accepts audio content blocks"],
  ["supports_video", "Video", "video", "accepts video content blocks"],
  ["supports_files", "Files", "files", "accepts file content blocks"],
  ["supports_tools", "Tools", "tools", "tool / function calling"],
  ["supports_parallel_tool_calls", "Parallel tool calls", "parallel tools", "multiple tool calls per turn"],
  ["supports_reasoning_effort", "Reasoning effort", "reasoning effort", "accepts the reasoning_effort parameter"],
  ["supports_json_schema_response_format", "JSON schema output", "json schema", "structured output via response_format json_schema"],
  ["supports_code_execution", "Code execution", "code exec", "built-in code tools"],
  ["supports_safety_settings", "Safety settings", "safety", "provider-specific safety tuning"],
  ["openai_compatible", "OpenAI-compatible", "openai-compat", "speaks the OpenAI chat API"],
];

const CAPABILITY_KEYS = new Set(CAPABILITY_FLAGS.map((c) => c[0]));

// ---------------------------------------------------------------------------
// Fetch helpers
// ---------------------------------------------------------------------------

async function api(path, opts = {}) {
  const init = { method: opts.method || "GET", headers: {} };
  if (opts.body !== undefined) {
    init.method = opts.method || "POST";
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.body);
  }
  // Client-side timeout: a silently-dead port-forward tunnel never
  // delivers a response (or an error), which would leave the request —
  // and any busy spinner — hanging forever.
  const timeoutMs = opts.timeout ?? 60000;
  const ctrl = new AbortController();
  init.signal = ctrl.signal;
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    let resp;
    try {
      resp = await fetch(path, init);
    } catch (e) {
      const msg = e && e.name === "AbortError"
        ? `request timed out after ${Math.round(timeoutMs / 1000)}s - is the port-forward tunnel to the cluster still alive?`
        : `Network error: ${e.message || e}`;
      return { ok: false, error: msg };
    }
    const data = await resp.json().catch(() => ({ ok: false, error: `HTTP ${resp.status}` }));
    if (!resp.ok && !("ok" in data)) return { ok: false, error: `HTTP ${resp.status}` };
    return data;
  } finally {
    clearTimeout(timer);
  }
}

function toast(title, body = "", severity = "warn") {
  const el = document.createElement("div");
  el.className = `toast ${severity}`;
  el.innerHTML = `<div class="t-title">${escapeHtml(title)}</div>${
    body ? `<div class="t-body">${escapeHtml(body)}</div>` : ""
  }`;
  document.getElementById("toasts").appendChild(el);
  setTimeout(() => el.remove(), 6000);
}

// Run an async action with the button disabled and a spinner shown; the
// guard makes double-clicks a no-op while a request is already in flight.
function busyButton(btn, label, fn) {
  if (btn.disabled) return Promise.resolve();
  btn.disabled = true;
  const orig = btn.innerHTML;
  btn.innerHTML = `<span class="spinner" aria-hidden="true"></span>${escapeHtml(label)}`;
  return Promise.resolve()
    .then(fn)
    .finally(() => { btn.disabled = false; btn.innerHTML = orig; });
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

async function load() {
  const s = await api("/api/state", { timeout: 15000 });
  if (!s.ok && s.error) { toast("Failed to load config", s.error, "err"); return; }
  S.state = s;
  // Model hints are optional metadata — a broken definitions file must not
  // take the configurator down, just the suggestion badges.
  const h = await api("/api/model-hints", { timeout: 15000 });
  S.hints = h && h.ok ? h : { hints: [] };
  if (h && h.error) toast("Model hints", h.error, "warn");
  await renderStatus(); // platform info must be known before the first tab render
  renderTab(S.tab);
}

function renderStatus() {
  const pill = document.getElementById("status-pill");
  const unsaved = document.getElementById("unsaved-pill");
  return api("/api/status").then((st) => {
    S.status = st;
    if (st.switchyard_running) {
      pill.textContent = "switchyard running";
      pill.className = "pill ok";
    } else {
      pill.textContent = "switchyard not running";
      pill.className = "pill bad";
    }
    if (st.has_unsaved_changes) {
      unsaved.classList.remove("hidden");
    } else {
      unsaved.classList.add("hidden");
    }
  }).catch(() => {
    pill.textContent = "status unavailable";
    pill.className = "pill";
  });
  if (S.state && S.state.has_unsaved_changes) unsaved.classList.remove("hidden");
}

// ---------------------------------------------------------------------------
// Tabs
// ---------------------------------------------------------------------------

function setTab(name) {
  S.tab = name;
  document.querySelectorAll(".tab").forEach((t) => {
    const isActive = t.dataset.tab === name;
    t.classList.toggle("active", isActive);
    t.setAttribute("aria-selected", isActive ? "true" : "false");
  });
  document.querySelectorAll(".pane").forEach((p) => p.classList.toggle("active", p.id === `pane-${name}`));
  renderTab(name);
  window.scrollTo({ top: 0 });
}

function renderTab(name) {
  if (!S.state) return;
  if (name === "providers") renderProviders();
  else if (name === "models") renderModels();
  else if (name === "routes") renderRoutes();
  else if (name === "review") renderReview();
  else renderOverview();
}

// ---------------------------------------------------------------------------
// Overview
// ---------------------------------------------------------------------------

function renderOverview() {
  const st = S.state;
  const visibleProviders = st.providers.filter((p) => !p.is_self && !p.is_canned);
  const notes = [];
  if (st.draft_recovered) notes.push("<strong>Recovered unsaved changes</strong> from a previous session - save them on the Review screen to commit.");
  if (st.load_errors && st.load_errors.length)
    notes.push(`<strong>Config parse error:</strong> ${escapeHtml(st.load_errors.join("; "))}. Starting with an empty config is not applied - resolve the file or it will be overwritten on save.`);
  if (st.load_notes && st.load_notes.length)
    notes.push(`<strong>Config updated on load:</strong> ${escapeHtml(st.load_notes.join("; "))}. Save on the Review screen to write the updated config.`);
  if (st.broken_route_indices && st.broken_route_indices.length) {
    const names = st.broken_route_indices.map((i) => escapeHtml(st.routes[i].name)).join(", ");
    notes.push(`<strong>${st.broken_route_indices.length} route(s) reference missing models:</strong> ${names}. Edit them before saving.`);
  }

  const el = document.getElementById("pane-overview");
  el.innerHTML = `
    <h2 class="section">Welcome</h2>
    <p class="sub">This page configures the NeMo Switchyard compose stack: add LLM providers (probed automatically),
    build routes, then review &amp; save <code>routes.toml</code> and <code>.env</code>.</p>
    ${notes.length ? `<div class="card" style="border-color:var(--warn)">${notes.map((n) => `<p style="margin:4px 0">${n}</p>`).join("")}</div>` : ""}
    <div class="card">
      <h2 class="section">Status</h2>
<div class="table-wrapper"><table>
  <tr><td style="width:200px">Providers</td><td><b>${visibleProviders.length}</b> configured</td></tr>
  <tr><td>Selected models</td><td><b>${st.selected_models.length}</b></td></tr>
  <tr><td>Custom routes</td><td><b>${st.custom_route_indices.length}</b> (+ ${st.passthrough_count} auto-passthrough)</td></tr>
  <tr><td>Files</td><td class="mono">${escapeHtml(st.files.routes)}<br>${escapeHtml(st.files.env)}</td></tr>
</table></div>
    </div>
    <div style="display:flex; gap:10px; flex-wrap:wrap">
      <button class="btn primary" id="go-providers">${visibleProviders.length ? "Edit Providers" : "Add Providers"}</button>
      <button class="btn" id="go-models">Configure Models</button>
      <button class="btn" id="go-routes">Configure Routes</button>
      <button class="btn" id="go-review">Review &amp; Save</button>
    </div>
  `;
  el.querySelector("#go-providers").onclick = () => setTab("providers");
  el.querySelector("#go-models").onclick = () => setTab("models");
  el.querySelector("#go-routes").onclick = () => setTab("routes");
  el.querySelector("#go-review").onclick = () => setTab("review");
}

// ---------------------------------------------------------------------------
// Providers tab
// ---------------------------------------------------------------------------

function renderProviders() {
  const st = S.state;
  const visible = st.providers.filter((p) => !p.is_self && !p.is_canned);
  let html = `<h2 class="section">Step 1: LLM Providers</h2>
    <p class="sub">OpenAI-compatible LLM endpoints (OpenAI, Ollama, LM Studio, vLLM, ...). Each is probed and its model
    list fetched automatically. Use <code>host.docker.internal</code> to reach services running on the host machine.</p>`;
  if (st.broken_route_indices && st.broken_route_indices.length) {
    html += `<p class="card" style="border-color:var(--danger);color:var(--danger)">Some routes reference models that are no longer selected - fix or delete them on the Routes tab before saving.</p>`;
  }
  if (!visible.length) {
    html += `<div class="empty">No providers yet - click "Add Provider" below.</div>`;
  } else {
    html += `<div class="table-wrapper"><table>
      <tr><th>Provider</th><th>Endpoint</th><th>Models</th><th style="text-align:right">Actions</th></tr>`;
    let idx = 0;
    for (const p of st.providers) {
      if (p.is_self || p.is_canned) continue;
      html += `<tr>
        <td><b>${escapeHtml(p.display_label)}</b> <span class="tag">${escapeHtml(p.name)}</span>${p.format && p.format !== "openai_chat" ? ` <span class="tag" title="Wire protocol">${escapeHtml(p.format)}</span>` : ""}${p.forward_auth ? ' <span class="tag" title="Caller headers (Authorization, user-agent) are forwarded to this endpoint">forward_auth</span>' : ""}</td>
        <td class="mono">${escapeHtml(p.endpoint)}</td>
        <td><span class="tag ok">${p.selected_models.length} selected</span></td>
        <td style="text-align:right">
          <button class="btn small" data-edit-provider="${idx}">Edit</button>
          <button class="btn small danger" data-del-provider="${idx}">Delete</button>
        </td>
      </tr>`;
      idx++;
    }
    html += `</table></div>`;
  }
  html += `<div style="display:flex; gap:10px; margin-top:16px">
    <button class="btn primary" id="add-provider">Add Provider</button>
    <button class="btn" id="refresh-all">Refresh Models (all)</button>
  </div>`;

  html += decisionModelsHtml();
  html += cannedHtml();
  const el = document.getElementById("pane-providers");
  el.innerHTML = html;

  el.querySelector("#add-provider").onclick = () => openProviderModal(null, -1);
  const ref = el.querySelector("#refresh-all");
  ref.onclick = () =>
    busyButton(ref, "Refreshing...", async () => {
      const r = await api("/api/providers/refresh", { method: "POST" });
      if (!r.ok) { toast("Refresh failed", r.error, "err"); return; }
      applyState(r);
      renderProviders();
      if (r.errors && r.errors.length) toast("Some providers failed", r.errors.join("\n"), "warn");
      else toast("Models refreshed", r.providers.join("\n"), "ok");
    });
  el.querySelectorAll("[data-edit-provider]").forEach((b) =>
    b.onclick = () => {
      const i = parseInt(b.dataset.editProvider, 10);
      const si = stateProviderIndex(i);
      if (si < 0) return;
      openProviderModal(S.state.providers[si], si);
    });
  el.querySelectorAll("[data-del-provider]").forEach((b) =>
    b.onclick = async () => {
      const i = parseInt(b.dataset.delProvider, 10);
      const si = stateProviderIndex(i);
      if (si < 0) return;
      if (!confirm("Delete this provider and its auto-passthrough routes?")) return;
      const r = await api(`/api/providers/${si}`, { method: "DELETE" });
      if (!r.ok) { toast("Delete failed", r.error, "err"); return; }
      applyState(r); renderProviders();
    });
  wireDecisionModelsPane(el);
  wireCannedPane(el);
}

// ---------------------------------------------------------------------------
// Decision models (v0.4.0): [decision_clients] endpoints and
// [decision_targets] named decisions usable as classifier judges.
// ---------------------------------------------------------------------------

function decisionModelsHtml() {
  const st = S.state;
  const dcs = st.decision_clients || [];
  const dts = st.decision_targets || [];
  let html = `<h2 class="section">Decision models</h2>
    <p class="sub">Decision endpoints (<code>[decision_clients]</code>) and named decisions (<code>[decision_targets]</code>).
    A decision model answers structured choice questions instead of acting as an LLM judge: capability, stage-router and
    composite routes can pick a decision target as their classifier judge.</p>`;
  if (!dcs.length) {
    html += `<div class="empty">No decision clients yet.</div>`;
  } else {
    html += `<div class="table-wrapper"><table>
      <tr><th>Client</th><th>Format</th><th>Endpoint</th><th>Env var</th><th style="text-align:right">Actions</th></tr>`;
    dcs.forEach((c, i) => {
      html += `<tr>
        <td><b>${escapeHtml(c.name)}</b></td>
        <td><span class="tag">${escapeHtml(c.format)}</span></td>
        <td class="mono">${escapeHtml(c.endpoint)}</td>
        <td class="mono">${escapeHtml(c.api_key_env)}</td>
        <td style="text-align:right">
          <button class="btn small" data-edit-dclient="${i}">Edit</button>
          <button class="btn small danger" data-del-dclient="${i}">Delete</button>
        </td>
      </tr>`;
    });
    html += `</table></div>`;
  }
  if (dts.length) {
    html += `<div class="table-wrapper" style="margin-top:10px"><table>
      <tr><th>Judge name</th><th>Decision id</th><th>Client</th><th style="text-align:right">Actions</th></tr>`;
    dts.forEach((t, i) => {
      html += `<tr>
        <td><b>${escapeHtml(t.name)}</b></td>
        <td class="mono">${escapeHtml(t.id)}</td>
        <td class="mono">${escapeHtml(t.decision_client)}</td>
        <td style="text-align:right">
          <button class="btn small" data-edit-dtarget="${i}">Edit</button>
          <button class="btn small danger" data-del-dtarget="${i}">Delete</button>
        </td>
      </tr>`;
    });
    html += `</table></div>`;
  }
  html += `<div style="display:flex; gap:10px; margin-top:10px">
    <button class="btn primary" id="add-dclient">Add Decision Client</button>
    <button class="btn" id="add-dtarget" ${dcs.length ? "" : "disabled title=\"Add a decision client first\""}>Add Decision Target</button>
  </div>`;
  return html;
}

function wireDecisionModelsPane(el) {
  el.querySelector("#add-dclient").onclick = () => openDecisionClientModal(null, -1);
  el.querySelector("#add-dtarget").onclick = () => openDecisionTargetModal(null, -1);
  el.querySelectorAll("[data-edit-dclient]").forEach((b) =>
    b.onclick = () => {
      const i = parseInt(b.dataset.editDclient, 10);
      openDecisionClientModal((S.state.decision_clients || [])[i], i);
    });
  el.querySelectorAll("[data-del-dclient]").forEach((b) =>
    b.onclick = async () => {
      const i = parseInt(b.dataset.delDclient, 10);
      if (!confirm("Delete this decision client?")) return;
      const r = await api(`/api/decision-clients/${i}`, { method: "DELETE" });
      if (!r.ok) { toast("Delete failed", r.error, "err"); return; }
      applyState(r); renderProviders();
    });
  el.querySelectorAll("[data-edit-dtarget]").forEach((b) =>
    b.onclick = () => {
      const i = parseInt(b.dataset.editDtarget, 10);
      openDecisionTargetModal((S.state.decision_targets || [])[i], i);
    });
  el.querySelectorAll("[data-del-dtarget]").forEach((b) =>
    b.onclick = async () => {
      const i = parseInt(b.dataset.delDtarget, 10);
      if (!confirm("Delete this decision target?")) return;
      const r = await api(`/api/decision-targets/${i}`, { method: "DELETE" });
      if (!r.ok) { toast("Delete failed", r.error, "err"); return; }
      applyState(r); renderProviders();
    });
}

// ---------------------------------------------------------------------------
// Canned responses: static conversation-ending replies served by the
// configurator itself (/canned). Policy/PII declines a decision can route
// to; they behave like models everywhere a target is picked.
// ---------------------------------------------------------------------------

function cannedHtml() {
  const st = S.state;
  const list = st.canned || [];
  const endpoint = ((st.providers.find((p) => p.is_canned) || {}).endpoint)
    || "/canned/v1";
  let html = `<h2 class="section">Canned responses</h2>
    <p class="sub">Static decline replies the configurator serves itself (endpoint <code>${escapeHtml(endpoint)}</code>,
    synthetic provider <code>switchyard_canned</code>). Point a classifier decision, stage tier, or any route target at one
    and the conversation ends with its message instead of a model call — the request is never forwarded anywhere.
    ${st.canned_auth ? "Serving requires the shared bearer token (chart-managed)." : "Auth token not configured: the endpoint is open to in-cluster callers only."}</p>`;
  if (!list.length) {
    html += `<div class="empty">No canned responses yet.</div>`;
  } else {
    html += `<div class="table-wrapper"><table>
      <tr><th>Name</th><th>Model ID</th><th>Reply</th><th>Finish</th><th>Served</th><th style="text-align:right">Actions</th></tr>`;
    list.forEach((c, i) => {
      const msg = c.message.length > 70 ? c.message.slice(0, 70) + "…" : c.message;
      html += `<tr>
        <td><b>${escapeHtml(c.name)}</b></td>
        <td class="mono">${escapeHtml(c.model_id)}</td>
        <td>${escapeHtml(msg)}</td>
        <td><span class="tag">${escapeHtml(c.finish_reason)}</span></td>
        <td><b>${c.served}</b></td>
        <td style="text-align:right">
          <button class="btn small" data-edit-canned="${i}">Edit</button>
          <button class="btn small danger" data-del-canned="${i}">Delete</button>
        </td>
      </tr>`;
    });
    html += `</table></div>`;
  }
  html += `<div style="display:flex; gap:10px; margin-top:10px">
    <button class="btn primary" id="add-canned">Add Canned Response</button>
  </div>`;
  return html;
}

function wireCannedPane(el) {
  el.querySelector("#add-canned").onclick = () => openCannedModal(null, -1);
  el.querySelectorAll("[data-edit-canned]").forEach((b) =>
    b.onclick = () => {
      const i = parseInt(b.dataset.editCanned, 10);
      openCannedModal((S.state.canned || [])[i], i);
    });
  el.querySelectorAll("[data-del-canned]").forEach((b) =>
    b.onclick = async () => {
      const i = parseInt(b.dataset.delCanned, 10);
      if (!confirm("Delete this canned response?")) return;
      const r = await api(`/api/canned/${i}`, { method: "DELETE" });
      if (!r.ok) { toast("Delete failed", r.error, "err"); return; }
      applyState(r); renderProviders();
    });
}

let CANNED = { editingIdx: -1 };

function openCannedModal(c, index) {
  CANNED.editingIdx = index;
  document.getElementById("canned-modal-title").textContent =
    index >= 0 ? "Edit Canned Response" : "Add Canned Response";
  document.getElementById("cr-name").value = c ? c.name : "";
  document.getElementById("cr-model-id").value = c ? c.model_id : "";
  document.getElementById("cr-finish").value = c ? c.finish_reason : "stop";
  document.getElementById("cr-message").value = c ? c.message : "";
  showModal("canned-modal");
}

function wireCannedModals() {
  document.getElementById("cr-name").addEventListener("input", () => {
    // The model-ID field is a default preview of what the backend derives
    // from the name; anything the user types themselves is left alone.
    const mid = document.getElementById("cr-model-id");
    if (CANNED.editingIdx < 0 && (!mid.value || mid.value.startsWith("switchyard/decline-"))) {
      const n = document.getElementById("cr-name").value.trim();
      mid.value = n ? `switchyard/decline-${n}` : "";
    }
  });
  document.getElementById("cr-save").onclick = () =>
    busyButton(document.getElementById("cr-save"), "Saving...", async () => {
      const canned = {
        name: document.getElementById("cr-name").value.trim(),
        model_id: document.getElementById("cr-model-id").value.trim(),
        finish_reason: document.getElementById("cr-finish").value,
        message: document.getElementById("cr-message").value.trim(),
      };
      const body = { canned };
      const r = CANNED.editingIdx >= 0
        ? await api(`/api/canned/${CANNED.editingIdx}`, { method: "PUT", body })
        : await api("/api/canned", { body });
      if (!r.ok) { toast("Validation", r.error, "err"); return; }
      applyState(r);
      closeModal("canned-modal");
      renderProviders();
      toast(r.notification || "Canned response saved", "", "ok");
    });
}

let DCLI = { editingIdx: -1 };
let DTGT = { editingIdx: -1 };

function openDecisionClientModal(dc, index) {
  DCLI.editingIdx = index;
  document.getElementById("dclient-modal-title").textContent =
    index >= 0 ? "Edit Decision Client" : "Add Decision Client";
  document.getElementById("dc-name").value = dc ? dc.name : "";
  document.getElementById("dc-format").value = dc ? dc.format : "system_one";
  document.getElementById("dc-endpoint").value = dc ? dc.endpoint : "";
  document.getElementById("dc-envvar").value = dc ? dc.api_key_env : "";
  document.getElementById("dc-timeout").value = dc ? dc.timeout_ms : "";
  document.getElementById("dc-apikey").value = "";
  showModal("dclient-modal");
}

function openDecisionTargetModal(dt, index) {
  DTGT.editingIdx = index;
  document.getElementById("dtarget-modal-title").textContent =
    index >= 0 ? "Edit Decision Target" : "Add Decision Target";
  document.getElementById("dt-name").value = dt ? dt.name : "";
  document.getElementById("dt-id").value = dt ? dt.id : "";
  const sel = document.getElementById("dt-client");
  sel.innerHTML = (S.state.decision_clients || [])
    .map((c) => `<option value="${escapeHtml(c.name)}">${escapeHtml(c.name)}</option>`)
    .join("");
  if (dt && dt.decision_client) sel.value = dt.decision_client;
  showModal("dtarget-modal");
}

function wireDecisionModals() {
  document.getElementById("dc-key-toggle").onclick = () => {
    const inp = document.getElementById("dc-apikey");
    const showing = inp.type === "password";
    inp.type = showing ? "text" : "password";
    const btn = document.getElementById("dc-key-toggle");
    btn.textContent = showing ? "hide" : "show";
    btn.setAttribute("aria-label", showing ? "Hide API key" : "Show API key");
  };
  document.getElementById("dc-save").onclick = () =>
    busyButton(document.getElementById("dc-save"), "Saving...", async () => {
      const client = {
        name: document.getElementById("dc-name").value.trim(),
        format: document.getElementById("dc-format").value,
        endpoint: document.getElementById("dc-endpoint").value.trim(),
        api_key_env: document.getElementById("dc-envvar").value.trim(),
        api_key: document.getElementById("dc-apikey").value.trim(),
        timeout_ms: document.getElementById("dc-timeout").value.trim(),
      };
      const body = { client };
      const r = DCLI.editingIdx >= 0
        ? await api(`/api/decision-clients/${DCLI.editingIdx}`, { method: "PUT", body })
        : await api("/api/decision-clients", { body });
      if (!r.ok) { toast("Validation", r.error, "err"); return; }
      applyState(r);
      closeModal("dclient-modal");
      renderProviders();
      toast(r.notification || "Decision client saved", "", "ok");
    });
  document.getElementById("dt-save").onclick = () =>
    busyButton(document.getElementById("dt-save"), "Saving...", async () => {
      const target = {
        name: document.getElementById("dt-name").value.trim(),
        id: document.getElementById("dt-id").value.trim(),
        decision_client: document.getElementById("dt-client").value,
      };
      const body = { target };
      const r = DTGT.editingIdx >= 0
        ? await api(`/api/decision-targets/${DTGT.editingIdx}`, { method: "PUT", body })
        : await api("/api/decision-targets", { body });
      if (!r.ok) { toast("Validation", r.error, "err"); return; }
      applyState(r);
      closeModal("dtarget-modal");
      renderProviders();
      toast(r.notification || "Decision target saved", "", "ok");
    });
}

// Map displayed provider row index -> index in state.providers (skips self provider).
function stateProviderIndex(displayIdx) {
  let d = -1;
  for (let i = 0; i < S.state.providers.length; i++) {
    if (S.state.providers[i].is_self || S.state.providers[i].is_canned) continue;
    d++;
    if (d === displayIdx) return i;
  }
  return -1;
}

// ---------------------------------------------------------------------------
// Provider modal
// ---------------------------------------------------------------------------

let PROV = { editingIdx: -1, available: [], selected: [], probedUrl: null, existingEnvVar: "" };

// The env var name routes.toml will read the key from. Derived from the
// local name when the user types a key and no explicit name exists (e.g.
// "my-provider" -> MY_PROVIDER_API_KEY); an env var set on an existing
// provider is preserved so edits never silently rename it.
function derivedEnvVar(name) {
  const base = name.toUpperCase().replace(/[^A-Z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  return base ? base + "_API_KEY" : "";
}

function providerEnvVar() {
  if (!PROV.existingEnvVar) {
    const key = document.getElementById("p-apikey").value.trim();
    if (!key) return "";
  }
  return PROV.existingEnvVar || derivedEnvVar(document.getElementById("p-name").value.trim());
}

function updateEnvVarHint() {
  const hint = document.getElementById("p-envvar-hint");
  if (!hint) return;
  const key = document.getElementById("p-apikey").value.trim();
  if (!key && !PROV.existingEnvVar) {
    hint.textContent = "Blank = no auth. A typed key is only used for probing; runtime keys come from Kubernetes Secrets.";
    return;
  }
  hint.textContent = `Switchyard reads the key from the env var ${providerEnvVar()} at runtime ` +
    "(set it via a Kubernetes Secret and the chart's providers values); the typed key is only used for probing.";
}

function openProviderModal(provider, index) {
  PROV = {
    editingIdx: index,
    available: provider ? [...provider.available_models] : [],
    selected: provider ? [...provider.selected_models] : [],
  };
  document.getElementById("provider-modal-title").textContent =
    index >= 0 ? "Edit Provider" : "Add Provider";
  const p = index >= 0 && S.state ? S.state.providers[index] : null;
  document.getElementById("p-name").value = p ? p.name : "";
  document.getElementById("p-display").value = p ? p.display_name : "";
  document.getElementById("p-endpoint").value = p ? p.endpoint : "";
  document.getElementById("p-apikey").value = p ? p.api_key : "";
  document.getElementById("p-retries").value = p ? p.max_retries : 2;
  document.getElementById("p-format").value = p && p.format ? p.format : "openai_chat";
  updateFormatHint();
  document.getElementById("p-forward-auth").checked = p ? !!p.forward_auth : false;
  PROV.existingEnvVar = p ? p.api_key_env : "";
  const status = document.getElementById("p-probe-status");
  status.textContent = ""; status.className = "probe-status";
  renderModelChecklist();
  updateEnvVarHint();
  showModal("provider-modal");
}

function renderModelChecklist() {
  const section = document.getElementById("p-models-section");
  const box = document.getElementById("p-models");
  box.innerHTML = "";
  if (!PROV.available.length) { section.classList.add("hidden"); return; }
  section.classList.remove("hidden");
  document.getElementById("p-model-count").textContent = `(${PROV.selected.length}/${PROV.available.length} selected)`;
  for (const m of PROV.available) {
    const l = document.createElement("label");
    const cb = document.createElement("input");
    cb.type = "checkbox"; cb.checked = PROV.selected.includes(m);
    cb.onchange = () => {
      if (cb.checked && !PROV.selected.includes(m)) PROV.selected.push(m);
      else PROV.selected = PROV.selected.filter((x) => x !== m);
      document.getElementById("p-model-count").textContent = `(${PROV.selected.length}/${PROV.available.length} selected)`;
    };
    l.appendChild(cb); l.appendChild(document.createTextNode(" " + m));
    box.appendChild(l);
  }
  document.getElementById("p-select-all").onclick = (e) => {
    e.preventDefault(); PROV.selected = [...PROV.available]; renderModelChecklist();
  };
  document.getElementById("p-select-none").onclick = (e) => {
    e.preventDefault(); PROV.selected = []; renderModelChecklist();
  };
}

function providerPayload() {
  return {
    name: document.getElementById("p-name").value.trim(),
    display_name: document.getElementById("p-display").value.trim(),
    endpoint: document.getElementById("p-endpoint").value.trim(),
    api_key: document.getElementById("p-apikey").value.trim(),
    api_key_env: providerEnvVar(),
    max_retries: parseInt(document.getElementById("p-retries").value, 10) || 0,
    format: document.getElementById("p-format").value || "openai_chat",
    forward_auth: document.getElementById("p-forward-auth").checked,
    available_models: PROV.available,
    selected_models: PROV.selected,
  };
}

function updateFormatHint() {
  const hint = document.getElementById("p-format-help");
  if (!hint) return;
  const fmt = document.getElementById("p-format").value;
  hint.textContent = fmt === "amazon_converse"
    ? "Amazon Bedrock Converse requires Switchyard >= v0.5: a v0.4 server rejects this format and will not start."
    : "Wire protocol spoken by this endpoint (the [llm_clients.<name>] \"format\" key).";
  hint.classList.toggle("err", fmt === "amazon_converse");
}

function wireProviderModal() {
  document.getElementById("p-format").addEventListener("change", updateFormatHint);
  document.getElementById("p-name").addEventListener("input", updateEnvVarHint);
  document.getElementById("p-apikey").addEventListener("input", updateEnvVarHint);
  document.getElementById("p-probe").onclick = () =>
    busyButton(document.getElementById("p-probe"), "Testing...", async () => {
      const endpoint = document.getElementById("p-endpoint").value.trim();
      const apiKey = document.getElementById("p-apikey").value.trim();
      const status = document.getElementById("p-probe-status");
      if (!endpoint) { status.textContent = "Endpoint is required"; status.className = "probe-status err"; return; }
      status.textContent = "Probing endpoint (trying http/https and common ports)...";
      status.className = "probe-status";
      const r = await api("/api/providers/probe", { body: { endpoint, api_key: apiKey }, timeout: 30000 });
      if (!r.ok) {
        status.textContent = "Error: " + r.error;
        status.className = "probe-status err";
        return;
      }
      document.getElementById("p-endpoint").value = r.url;
      PROV.available = r.models; PROV.selected = [...r.models];
      status.textContent = `Found ${r.models.length} models (all selected). Uncheck any you don't want.`;
      status.className = "probe-status ok";
      renderModelChecklist();
    });
  document.getElementById("p-refresh").onclick = () =>
    busyButton(document.getElementById("p-refresh"), "Refreshing...", async () => {
      const r = await api("/api/providers/refresh", { method: "POST" });
      if (!r.ok) { toast("Refresh failed", r.error, "err"); return; }
      applyState(r);
      const p = PROV.editingIdx >= 0 && S.state ? S.state.providers[PROV.editingIdx] : null;
      if (p) { PROV.available = [...p.available_models]; PROV.selected = [...p.selected_models]; }
      renderModelChecklist();
      toast("Models refreshed", (r.providers || []).join("\n") + (r.errors && r.errors.length ? "\nErrors:\n" + r.errors.join("\n") : ""), r.errors && r.errors.length ? "warn" : "ok");
    });
  document.getElementById("p-manual-add").onclick = () => {
    const inp = document.getElementById("p-manual");
    const added = [];
    for (const m of inp.value.split(",")) {
      const t = m.trim();
      if (!t) continue;
      if (!PROV.available.includes(t)) PROV.available.push(t);
      if (!PROV.selected.includes(t)) { PROV.selected.push(t); added.push(t); }
    }
    inp.value = "";
    renderModelChecklist();
    if (added.length) toast("Added models", added.join(", "), "ok");
  };
  document.getElementById("p-manual").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); document.getElementById("p-manual-add").click(); }
  });
document.getElementById("p-key-toggle").onclick = () => {
  const inp = document.getElementById("p-apikey");
  const showing = inp.type === "password";
  inp.type = showing ? "text" : "password";
  const btn = document.getElementById("p-key-toggle");
  btn.textContent = showing ? "hide" : "show";
  btn.setAttribute("aria-label", showing ? "Hide API key" : "Show API key");
};
  document.getElementById("p-save").onclick = () =>
    busyButton(document.getElementById("p-save"), "Saving...", async () => {
      const body = { provider: providerPayload() };
      const r = PROV.editingIdx >= 0
        ? await api(`/api/providers/${PROV.editingIdx}`, { method: "PUT", body })
        : await api("/api/providers", { body });
      if (!r.ok) { toast("Validation", r.error, "err"); return; }
      applyState(r);
      closeModal("provider-modal");
      renderProviders();
      toast(r.notification || "Provider saved", "", "ok");
    });
}

// ---------------------------------------------------------------------------
// Routes tab
// ---------------------------------------------------------------------------

// Collapsible, per-provider chip list of available models. Keeps the routes
// tab compact when there are many models — the summary line shows the count,
// and the <details> expands to show each provider's models grouped together.
function renderModelLegend(providers) {
  const chips = (models) =>
    models
      .map((m) => `<span class="chip">${escapeHtml(m)}</span>`)
      .join("");
  const blocks = providers
    .map((p) => {
      const n = p.selected_models.length;
      if (!n) return "";
      return `<div class="legend-group">
        <div class="legend-head">
          <span class="legend-label">${escapeHtml(p.display_label || p.name)}</span>
          <span class="tag">${n}</span>
        </div>
        <div class="chip-row">${chips(p.selected_models)}</div>
      </div>`;
    })
    .filter(Boolean)
    .join("");
  if (!blocks) return "";
  return `<details class="legend">
    <summary>Show available models</summary>
    ${blocks}
  </details>`;
}

function renderRoutes() {
  const st = S.state;
  const visibleProviders = st.providers.filter((p) => !p.is_self && !p.is_canned);
  const modelCount = st.selected_models.length;
  const provCount = visibleProviders.length;
  const summary = modelCount
    ? `${modelCount} available model${modelCount === 1 ? "" : "s"} across ${provCount} provider${provCount === 1 ? "" : "s"}`
    : "(no models available — add a provider on the Providers tab)";
  let html = `<h2 class="section">Step 3: Route Configuration</h2>
    <p class="sub">${summary}</p>
    ${modelCount ? renderModelLegend(visibleProviders) : ""}
    <p class="help">${st.passthrough_count} auto-passthrough route(s) hidden - one per selected model.</p>`;
  const custom = st.custom_route_indices.map((i) => ({ idx: i, r: st.routes[i] }));
  if (!custom.length) {
    html += `<div class="empty">No custom routes - click "Add Route" to create one (passthrough, random, classifier, stage router, advisor, ...).</div>`;
  } else {
    html += `<div class="table-wrapper"><table>
      <tr><th>Name</th><th>Route ID</th><th>Type</th><th>Targets</th><th>Status</th><th style="text-align:right">Actions</th></tr>`;
    for (const { idx, r } of custom) {
      const broken = st.broken_route_indices.includes(idx);
      const validRefs = new Set();
      for (const t of (st.targets || [])) {
        validRefs.add(t.ref);
        validRefs.add(t.model);
      }
      // Classifier judges may name a decision target instead of a model.
      for (const t of (st.decision_targets || [])) validRefs.add(t.name);
      const missing = [];
      for (const m of (refsFor(r))) if (!validRefs.has(m)) missing.push(m);
      // Routes using v0.5-only keys: these need a >= v0.5 server to boot.
      const v05 = [];
      if ((r.pool_targets || []).length) v05.push("pool");
      if (String(r.hold_turns || "") !== "") v05.push(`hold_turns=${r.hold_turns}`);
      if (r.capable_sticky === "true" || r.efficient_sticky === "true") v05.push("sticky pins");
      if (r.cache_aware === "true" || String(r.max_cache_penalty || "") !== "") v05.push("cache-aware switching");
      if (String(r.vgr_verifier_reasoning_tokens || "") !== "") v05.push("verifier_reasoning_tokens");
      if (r.vgr_turn_judge_single_message === "true") v05.push("turn_judge_single_message");
      const v05tag = v05.length
        ? ` <span class="tag v05" title="Requires Switchyard v0.5: ${escapeHtml(v05.join(", "))}">v0.5</span>`
        : "";
      html += `<tr>
        <td>${escapeHtml(r.name)}</td>
        <td class="mono">${escapeHtml(r.id)}</td>
        <td><span class="tag">${escapeHtml(r.type_label)}</span></td>
        <td class="mono">${escapeHtml(r.targets_summary)}${v05tag}</td>
        <td>${broken ? `<span class="tag err">missing: ${escapeHtml(missing.join(", "))}</span>` : `<span class="tag ok">OK</span>`}</td>
        <td style="text-align:right">
          <button class="btn small" data-edit-route="${idx}">Edit</button>
          <button class="btn small danger" data-del-route="${idx}">Delete</button>
        </td>
      </tr>`;
    }
    html += `</table></div>`;
  }
  html += `<div style="display:flex; gap:10px; margin-top:16px">
    <button class="btn primary" id="add-route">Add Route</button>
  </div>`;
  const el = document.getElementById("pane-routes");
  el.innerHTML = html;
  el.querySelector("#add-route").onclick = () => openRouteModal(null, -1);
  el.querySelectorAll("[data-edit-route]").forEach((b) =>
    b.onclick = () => { const i = parseInt(b.dataset.editRoute, 10); openRouteModal(S.state.routes[i], i); });
  el.querySelectorAll("[data-del-route]").forEach((b) =>
    b.onclick = async () => {
      const i = parseInt(b.dataset.delRoute, 10);
      if (!confirm("Delete this route?")) return;
      const r = await api(`/api/routes/${i}`, { method: "DELETE" });
      if (!r.ok) { toast("Delete failed", r.error, "err"); return; }
      applyState(r); renderRoutes();
    });
}

function refsFor(r) {
  switch (r.type) {
    case "passthrough": return r.target ? [r.target] : [];
    case "random": return r.targets;
    case "llm_classifier_custom":
      return [r.classifier_target, ...(r.targets || []), r.default_target].filter(Boolean);
    case "composite":
      return [r.stage_classifier_target, r.capable_target, r.efficient_target].filter(Boolean);
    case "vgr":
      return [r.efficient_target, r.capable_target, r.vgr_judge_target,
              r.vgr_capable_judge_target].filter(Boolean);
    default: {
      const keys = ["classifier_target", "weak_target", "strong_target", "capable_target", "efficient_target", "executor_target", "advisor_target"];
      return keys.map((k) => r[k]).filter(Boolean);
    }
  }
}

// ---------------------------------------------------------------------------
// Models tab (per-model capabilities & extra_body)
// ---------------------------------------------------------------------------

// The hint for a model, matched by the backend (snapshot models rows carry
// it). Patterns stay server-side: they are Python-flavored regexes (e.g.
// (?i) inline flags) that JavaScript's RegExp rejects.
function hintFor(model) {
  const row = (S.state && S.state.models || []).find((m) => m.model === model);
  return (row && row.hint) || null;
}

// First-class controls declared by the model's hint (nested provider
// params like a Gemini thinking level), as opposed to free-form rows.
function tunablesFor(model) {
  const hint = hintFor(model);
  return (hint && hint.tunables) || [];
}

function tunableOwnedKeys(model) {
  return new Set(tunablesFor(model).map((t) => t.path.split(".")[0]));
}

// Dot-path access into the model's extra_body object.
function getAtPath(obj, path) {
  let cur = obj;
  for (const seg of path.split(".")) {
    if (cur == null || typeof cur !== "object") return undefined;
    cur = cur[seg];
  }
  return cur;
}

function setAtPath(obj, path, value) {
  const segs = path.split(".");
  let cur = obj;
  for (let i = 0; i < segs.length - 1; i++) {
    if (typeof cur[segs[i]] !== "object" || cur[segs[i]] == null) cur[segs[i]] = {};
    cur = cur[segs[i]];
  }
  cur[segs[segs.length - 1]] = value;
}

// Remove the leaf at path and prune ancestors that become empty, so no
// empty provider envelopes (e.g. google: {}) linger in the request body.
function deleteAtPath(obj, path) {
  const segs = path.split(".");
  let cur = obj;
  for (let i = 0; i < segs.length - 1; i++) {
    if (cur == null || typeof cur !== "object") return;
    cur = cur[segs[i]];
  }
  if (cur == null || typeof cur !== "object") return;
  delete cur[segs[segs.length - 1]];
  const chain = [obj];
  let c = obj;
  for (let i = 0; i < segs.length - 1; i++) { c = c[segs[i]]; chain.push(c); }
  for (let i = chain.length - 1; i > 0; i--) {
    if (typeof chain[i] === "object" && chain[i] !== null && !Object.keys(chain[i]).length) {
      delete chain[i - 1][segs[i - 1]];
    }
  }
}

// Chip rendering for an extra value (nested structures as compact JSON).
function valueText(v) {
  return typeof v === "object" && v !== null ? JSON.stringify(v) : String(v);
}

// Token counts read easier with thousands separators.
function fmtTokens(v) {
  const n = Number(v);
  return Number.isFinite(n) ? n.toLocaleString("en-US") : String(v);
}

// Suggested values must be deep-copied when applied: the hint object is
// shared across renders, and in-place edits (e.g. tunable selects writing
// nested paths) would otherwise mutate the suggestion itself.
function deepClone(v) {
  return JSON.parse(JSON.stringify(v));
}

// Suggestion state for a model: which suggested keys are still unset,
// which are set to a DIFFERENT value, and whether the selections match
// the hint's defaults exactly. "Set" alone is not "matched" — a blocked
// capability that the hint suggests allowing counts as differing.
function suggestionState(model, extras) {
  const hint = hintFor(model);
  if (!hint || !hint.suggest) return null;
  const e = extras || {};
  const entries = Object.entries(hint.suggest);
  const unset = entries.filter(([k]) => !(k in e));
  // Deep-compare: suggested values may be nested (tunable envelopes).
  const differing = entries.filter(([k, v]) =>
    k in e && JSON.stringify(e[k]) !== JSON.stringify(v));
  return { hint, unset, differing, matches: !unset.length && !differing.length };
}

function capShortLabel(key) {
  const cap = CAPABILITY_FLAGS.find((c) => c[0] === key);
  return cap ? cap[2] : key;
}

// Chips for suggested keys whose current value differs from the suggestion.
function differsChips(differing, extras, tunables) {
  return differing.map(([k, v]) => {
    const cur = extras[k];
    const curTxt = CAPABILITY_KEYS.has(k)
      ? (cur === true ? "allow" : "block") : valueText(cur);
    const sugTxt = CAPABILITY_KEYS.has(k)
      ? (v === true ? "allow" : "block") : valueText(v);
    return `<span class="tag err">${escapeHtml(capShortLabel(k))}: ${escapeHtml(curTxt)} (suggested ${escapeHtml(sugTxt)})</span>`;
  }).join(" ");
}

function capChip(key, value, tunables) {
  const cap = CAPABILITY_FLAGS.find((c) => c[0] === key);
  if (cap) {
    return value === false
      ? `<span class="tag">${escapeHtml(cap[2])}: no</span>`
      : `<span class="tag ok">${escapeHtml(cap[2])}</span>`;
  }
  // Tunable-owned keys chip as "Label=leaf value" instead of the full
  // nested envelope (e.g. Thinking=minimal).
  const tun = (tunables || []).find((t) => t.path.split(".")[0] === key);
  if (tun) {
    const leaf = getAtPath(value, tun.path.split(".").slice(1).join("."));
    return `<span class="chip">${escapeHtml(tun.label)}=${leaf === undefined ? "unset" : escapeHtml(String(leaf))}</span>`;
  }
  return `<span class="chip">${escapeHtml(key)}=${escapeHtml(valueText(value))}</span>`;
}

function extrasChips(extras, tunables) {
  const entries = Object.entries(extras || {});
  if (!entries.length) return `<span class="tag">—</span>`;
  return entries.map(([k, v]) => capChip(k, v, tunables)).join(" ");
}

function suggestedChips(pending, tunables) {
  return pending
    .map(([k, v]) => capChip(k, v, tunables).replace('class="tag ok"', 'class="tag warn"'))
    .join(" ");
}

function renderModels() {
  const st = S.state;
  const models = st.models || [];
  let html = `<h2 class="section">Step 2: Models &amp; Capabilities</h2>
    <p class="sub">Per-model settings, stored in each target's <code>extra_body</code> in routes.toml. Capability flags document what a model
    accepts (switchyard passes content through by default); extra parameters are merged into every request body sent to the provider.</p>`;
  if (!models.length) {
    html += `<div class="empty">No models selected - add a provider and select models first.</div>`;
  } else {
    let suggestAll = 0;
    const rows = models.map((m) => {
      const sug = suggestionState(m.model, m.extra_body);
      const tunables = tunablesFor(m.model);
      if (sug && sug.unset.length) suggestAll++;
      const suggestCol = !sug
        ? `<span class="tag">—</span>`
        : sug.matches
          ? `<span class="tag ok">all set</span>`
          : `${sug.unset.length ? suggestedChips(sug.unset, tunables) : ""}${sug.differing.length ? `<span class="tag err">${sug.differing.length} value(s) differ</span>` : ""}`;
      const ctxCol = m.context_window
        ? `<span class="tag ok" title="advertised context_length in GET /v1/models">${fmtTokens(m.context_window)}</span>`
        : m.detected_context
          ? `<span class="tag warn" title="detected from the provider - open Settings to apply it">${fmtTokens(m.detected_context)} (detected)</span>`
          : `<span class="help">—</span>`;
      const effParts = [];
      if (m.reasoning_effort) effParts.push(`effort ${escapeHtml(m.reasoning_effort)}`);
      if (Object.keys(m.reasoning_effort_map || {}).length) effParts.push("effort map");
      if (m.reasoning_media) effParts.push("base64 media");
      const effCol = effParts.length
        ? ` <span class="tag v05" title="v0.5 reasoning settings: ${effParts.join(", ")}">reasoning</span>`
        : "";
      return `<tr>
        <td class="mono">${escapeHtml(m.model)}</td>
        <td>${escapeHtml(m.provider_label || m.provider)}</td>
        <td>${ctxCol}${effCol}</td>
        <td>${extrasChips(m.extra_body, tunables)}</td>
        <td>${suggestCol}</td>
        <td style="text-align:right"><button class="btn small" data-model-settings="${escapeHtml(m.ref)}">Settings</button></td>
      </tr>`;
    }).join("");
    html += `<div class="table-wrapper"><table>
      <tr><th>Model</th><th>Provider</th><th>Context</th><th>Settings</th><th>Suggested</th><th style="text-align:right">Actions</th></tr>
      ${rows}
    </table></div>`;
    if (suggestAll) {
      html += `<div style="display:flex; gap:10px; margin-top:16px">
        <button class="btn" id="apply-all-suggestions">Apply all suggestions (${suggestAll})</button>
      </div>`;
    }
    if (S.hints && S.hints.hints && S.hints.hints.length) {
      html += `<p class="help" style="margin-top:10px">Suggestions come from the model hints definitions`
        + `${S.hints.source ? ` (<span class="mono">${escapeHtml(S.hints.source)}</span>)` : ""}; first matching pattern wins.</p>`;
    }
  }
  const el = document.getElementById("pane-models");
  el.innerHTML = html;

  el.querySelectorAll("[data-model-settings]").forEach((b) =>
    b.onclick = () => openModelModal(b.dataset.modelSettings));
  const applyAll = el.querySelector("#apply-all-suggestions");
  if (applyAll) applyAll.onclick = () =>
    busyButton(applyAll, "Applying...", async () => {
      let applied = 0;
      const failures = [];
      for (const m of (S.state.models || [])) {
        const sug = suggestionState(m.model, m.extra_body);
        if (!sug || !sug.unset.length) continue;
        const merged = { ...(m.extra_body || {}) };
        for (const [k, v] of sug.unset) merged[k] = v;
        const r = await api("/api/models/extras", { body: { model: m.ref, extra_body: merged } });
        if (r.ok) applied++;
        else failures.push(`${m.model}: ${r.error}`);
      }
      if (failures.length) toast("Some suggestions failed", failures.join("\n"), "err");
      if (applied) toast("Suggestions applied", `${applied} model(s) updated - review & save to commit`, "ok");
      renderModels();
    });
}

// ---------------------------------------------------------------------------
// Model settings modal
// ---------------------------------------------------------------------------

let MODEX = { ref: null, model: null, provider: null, provider_label: null, extras: {} };

function openModelModal(ref) {
  const row = (S.state.models || []).find((m) => m.ref === ref);
  MODEX = {
    ref,
    model: row ? row.model : (ref || "").split("|").pop(),
    provider: row ? row.provider : null,
    provider_label: row ? row.provider_label : null,
    context: row ? String(row.context_window || "") : "",
    contextOriginal: row ? String(row.context_window || "") : "",
    provider_format: row ? (row.provider_format || "openai_chat") : "openai_chat",
    reasoningEffort: row ? String(row.reasoning_effort || "") : "",
    reasoningEffortOriginal: row ? String(row.reasoning_effort || "") : "",
    reasoningEffortMap: row && row.reasoning_effort_map ? row.reasoning_effort_map : null,
    media: row && row.reasoning_media ? "true" : "false",
    mediaOriginal: row && row.reasoning_media ? "true" : "false",
    routeCaps: row && row.route_caps ? row.route_caps : null,
    extras: JSON.parse(JSON.stringify((row && row.extra_body) || {})),
  };
  renderModelModal();
  showModal("model-modal");
}

function renderModelModal() {
  const extras = MODEX.extras;
  document.getElementById("model-modal-title").textContent = `Model Settings`;
  const prov = document.getElementById("m-provider");
  const row = (S.state.models || []).find((m) => m.ref === MODEX.ref);
  prov.innerHTML = `<span class="mono">${escapeHtml(MODEX.model || "")}</span>`
    + (MODEX.provider_label ? ` &mdash; ${escapeHtml(MODEX.provider_label)}` : "");

  // Context window: written onto the model's passthrough route (the route
  // whose id clients call), not into extra_body. Detected values only
  // prefill the placeholder - the operator's number is authoritative.
  const ctxInput = document.getElementById("m-context-window");
  const ctxHelp = document.getElementById("m-context-help");
  const detected = row ? row.detected_context : null;
  const hasRoute = row ? row.has_passthrough_route : false;
  ctxInput.value = MODEX.context || "";
  ctxInput.disabled = !hasRoute;
  ctxInput.placeholder = detected ? `${detected} (detected)` : "blank = not advertised";
  if (!hasRoute) {
    ctxHelp.textContent = (detected
      ? `Provider reports ${fmtTokens(detected)} tokens, but `
      : "") + `this model is shared by several providers and has no passthrough route of its own - set the context window on the routes that target it.`;
  } else if (detected && String(detected) !== String(MODEX.context || "")) {
    ctxHelp.innerHTML = `Provider reports <b>${fmtTokens(detected)}</b> tokens. Stored as <code>context_window</code> on the model's passthrough route and advertised as <code>context_length</code> in GET /v1/models; requests are not limited by it.`;
  } else {
    ctxHelp.innerHTML = `Stored as <code>context_window</code> on the model's passthrough route and advertised as <code>context_length</code> in GET /v1/models. Advertise-only - requests are not limited by it.`;
  }

  // v0.5 reasoning controls. The effort is free-form on OpenAI endpoints;
  // anthropic_messages / amazon_converse endpoints only accept the locked
  // levels (the server rejects the others at boot). A hand-authored
  // reasoning_effort_map is mutually exclusive with the single effort.
  const effInput = document.getElementById("m-reasoning-effort");
  const effList = document.getElementById("effort-options");
  const effHelp = document.getElementById("m-reasoning-help");
  const mediaBox = document.getElementById("m-reasoning-media");
  const mapBox = document.getElementById("m-effort-map");
  const locked = MODEX.provider_format === "anthropic_messages"
    || MODEX.provider_format === "amazon_converse";
  const efforts = locked
    ? ["low", "medium", "high", "xhigh", "max"]
    : ["none", "minimal", "low", "medium", "high", "xhigh"];
  effList.innerHTML = efforts.map((e) => `<option value="${e}"></option>`).join("");
  effInput.value = MODEX.reasoningEffort || "";
  effInput.disabled = !!MODEX.reasoningEffortMap;
  mediaBox.checked = MODEX.media === "true";
  if (MODEX.reasoningEffortMap) {
    const pairs = Object.entries(MODEX.reasoningEffortMap)
      .map(([k, v]) => `${escapeHtml(k)} → ${escapeHtml(String(v))}`).join(", ");
    effHelp.innerHTML = `<span class="tag warn">reasoning_effort_map set</span> the map overrides per requested effort (${pairs}); it cannot coexist with a single override.`;
    mapBox.innerHTML = `<span class="help">The map was hand-authored in routes.toml; edit it there.</span>`;
  } else {
    effHelp.innerHTML = locked
      ? `Stored as <code>reasoning_effort</code> on this target. <b>${escapeHtml(MODEX.provider_format)}</b> accepts only: ${efforts.join(", ")}.`
      : `Stored as <code>reasoning_effort</code> on this target; ${escapeHtml(MODEX.provider_format)} endpoints accept any non-empty value (the common levels are suggested).`;
    mapBox.innerHTML = "";
  }

  // Hint box with description, match state, and one-click actions.
  const sug = suggestionState(MODEX.model, extras);
  const hint = sug && sug.hint;
  const tunables = tunablesFor(MODEX.model);
  const hintBox = document.getElementById("m-hint-box");
  if (hint) {
    hintBox.classList.remove("hidden");
    hintBox.classList.toggle("matched", sug.matches);
    const status = sug.matches
      ? `<p class="help" style="margin:0">All suggested values are set.</p>`
      : [
          sug.unset.length ? `<div>${suggestedChips(sug.unset, tunables)}</div>` : "",
          sug.differing.length ? `<div>${differsChips(sug.differing, extras, tunables)}</div>` : "",
        ].join("");
    const buttons = [
      // Apply fills only unset keys; intentional choices survive.
      sug.unset.length ? `<button type="button" class="btn small" id="m-apply-hint">Apply suggestions</button>` : "",
      // Restore overwrites every suggested key with the suggested value.
      Object.keys(hint.suggest || {}).length ? `<button type="button" class="btn small" id="m-restore-hint">Restore to suggestions</button>` : "",
    ].filter(Boolean).join("");
    hintBox.innerHTML = `
      <p class="help" style="margin:0 0 6px">${escapeHtml(hint.description || "Matching model hint")}</p>
      ${status}
      ${buttons ? `<div style="margin-top:6px">${buttons}</div>` : ""}
    `;
    const apply = hintBox.querySelector("#m-apply-hint");
    if (apply) apply.onclick = () => {
      for (const [k, v] of Object.entries(hint.suggest || {})) {
        if (!(k in extras)) extras[k] = deepClone(v);
      }
      renderModelModal();
    };
    const restore = hintBox.querySelector("#m-restore-hint");
    if (restore) restore.onclick = () => {
      for (const [k, v] of Object.entries(hint.suggest || {})) {
        extras[k] = deepClone(v);
      }
      renderModelModal();
    };
  } else {
    hintBox.classList.add("hidden");
    hintBox.classList.remove("matched");
    hintBox.innerHTML = "";
  }

  // Capability tri-state selects.
  const caps = document.getElementById("m-capabilities");
  caps.innerHTML = CAPABILITY_FLAGS.map(([key, label, , desc]) => {
    const cur = key in extras ? String(extras[key]) : "";
    const suggested = hint && hint.suggest && key in hint.suggest && !(key in extras)
      ? ` <span class="tag warn">suggested: ${escapeHtml(String(hint.suggest[key]))}</span>` : "";
    return `<div class="cap-row${cur !== "" ? " set" : ""}">
      <div class="cap-name"><b>${escapeHtml(label)}</b>${suggested}<br><span class="help">${escapeHtml(desc)}</span></div>
      <select data-cap="${escapeHtml(key)}" aria-label="${escapeHtml(label)}">
        <option value="" ${cur === "" ? "selected" : ""}>unset</option>
        <option value="true" ${cur === "true" ? "selected" : ""}>allow</option>
        <option value="false" ${cur === "false" ? "selected" : ""}>block</option>
      </select>
    </div>`;
  }).join("");
  caps.querySelectorAll("select[data-cap]").forEach((sel) =>
    sel.onchange = () => {
      const key = sel.dataset.cap;
      if (sel.value === "") delete extras[key];
      else extras[key] = sel.value === "true";
      renderModelModal();
    });

  // What the passthrough route currently enforces/advertises (route-level
  // keys the switchyard server reads), so selects and policy line up.
  const capsLine = document.getElementById("m-route-caps");
  const rc = MODEX.routeCaps;
  if (capsLine) {
    if (!rc) {
      capsLine.classList.add("hidden");
      capsLine.innerHTML = "";
    } else {
      const parts = [];
      const fmt = (v) => (v === true ? "yes" : v === false ? "blocked" : "default");
      parts.push(`vision = ${fmt(rc.vision)}`, `tool_calling = ${fmt(rc.tool_calling)}`);
      parts.push(Array.isArray(rc.reasoning_levels)
        ? (rc.reasoning_levels.length
            ? `reasoning levels: ${escapeHtml(rc.reasoning_levels.join(", "))}`
            : "reasoning: blocked")
        : "reasoning: any effort");
      capsLine.innerHTML =
        `Currently enforced on this model's route: <span class="mono">${parts.join(" · ")}</span>`
        + ` - publishing <span class="mono">supports_vision</span>,`
        + ` <span class="mono">tool_calling</span> and`
        + ` <span class="mono">supported_reasoning_efforts</span> in GET /v1/models.`;
      capsLine.classList.remove("hidden");
    }
  }

  // Provider tunables declared by the hint: one select each, writing the
  // value at its hinted dot path inside extra_body.
  const tunWrap = document.getElementById("m-tunables");
  const tunSection = document.getElementById("m-tunables-section");
  if (!tunables.length) {
    tunSection.classList.add("hidden");
    tunWrap.innerHTML = "";
  } else {
    tunSection.classList.remove("hidden");
    tunWrap.innerHTML = tunables.map((t) => {
      const cur = getAtPath(extras, t.path);
      const opts = ["", ...t.values].map((v) =>
        `<option value="${escapeHtml(v)}" ${cur === v ? "selected" : ""}>`
        + `${v === "" ? "unset" : escapeHtml(v) + (v === t.default ? " (suggested)" : "")}</option>`
      ).join("");
      return `<div class="cap-row${cur !== undefined ? " set" : ""}">
        <div class="cap-name"><b>${escapeHtml(t.label)}</b><br><span class="help">${escapeHtml(t.help || "")}</span></div>
        <select data-tunable="${escapeHtml(t.name)}" aria-label="${escapeHtml(t.label)}">${opts}</select>
      </div>`;
    }).join("");
    tunWrap.querySelectorAll("select[data-tunable]").forEach((sel) =>
      sel.onchange = () => {
        const t = tunables.find((x) => x.name === sel.dataset.tunable);
        if (!t) return;
        if (sel.value === "") deleteAtPath(extras, t.path);
        else setAtPath(extras, t.path, sel.value);
        renderModelModal();
      });
  }

  renderExtraRows();
}

// Free-form parameter rows for keys outside the capability vocabulary and
// not owned by a hint tunable (tunables get their own selects).
function renderExtraRows() {
  const wrap = document.getElementById("m-extras");
  const extras = MODEX.extras;
  const owned = tunableOwnedKeys(MODEX.model);
  const keys = Object.keys(extras).filter((k) => !CAPABILITY_KEYS.has(k) && !owned.has(k));
  if (!keys.length) {
    wrap.innerHTML = `<p class="help">(none)</p>`;
    return;
  }
  wrap.innerHTML = "";
  for (const key of keys) {
    const v = extras[key];
    const type = typeof v === "boolean" ? "boolean"
      : typeof v === "number" ? "number"
      : typeof v === "string" ? "string" : "json";
    const text = type === "json" ? JSON.stringify(v) : String(v);
    const row = document.createElement("div");
    row.className = "ex-row";
    row.innerHTML = `
      <input class="ex-key mono" value="${escapeHtml(key)}" aria-label="Parameter name" />
      <input class="ex-val mono" value="${escapeHtml(text)}" aria-label="Parameter value" />
      <select class="ex-type" aria-label="Value type">
        ${["auto", "string", "number", "boolean", "json"].map((t) =>
          `<option value="${t}" ${t === type ? "selected" : ""}>${t}</option>`).join("")}
      </select>
      <button type="button" class="btn small danger ex-del" aria-label="Remove parameter">&times;</button>
    `;
    row.querySelector(".ex-del").onclick = () => { delete extras[key]; renderExtraRows(); };
    row.querySelector(".ex-key").onchange = (e) => {
      const nk = e.target.value.trim();
      if (!nk || nk === key) { e.target.value = key; return; }
      if (nk in extras) { toast("Duplicate key", `${nk} is already set`, "err"); e.target.value = key; return; }
      const val = extras[key];
      delete extras[key];
      extras[nk] = val;
    };
    const store = () => {
      const t = row.querySelector(".ex-type").value;
      const r = parseExtraValue(row.querySelector(".ex-val").value, t);
      if (!r.ok) {
        toast("Invalid value", `Cannot parse '${row.querySelector(".ex-val").value}' as ${t}`, "err");
        return;
      }
      extras[row.querySelector(".ex-key").value.trim()] = r.value;
    };
    row.querySelector(".ex-val").onchange = store;
    row.querySelector(".ex-type").onchange = store;
    wrap.appendChild(row);
  }
}

// Parse a free-form row value per its type select.
function parseExtraValue(text, type) {
  const s = text.trim();
  if (type === "string") return { ok: true, value: text };
  if (type === "boolean") {
    if (/^(true|yes|on)$/i.test(s)) return { ok: true, value: true };
    if (/^(false|no|off)$/i.test(s)) return { ok: true, value: false };
    return { ok: false };
  }
  if (type === "number") {
    const n = Number(s);
    return s !== "" && Number.isFinite(n) ? { ok: true, value: n } : { ok: false };
  }
  // auto / json
  try { return { ok: true, value: JSON.parse(text) }; }
  catch (e) {
    if (type === "json") return { ok: false };
    return { ok: true, value: text };
  }
}

function wireModelModal() {
  // Keep the modal state in sync so re-renders (capability changes) do not
  // discard a half-typed context window.
  document.getElementById("m-context-window").oninput = (e) => {
    MODEX.context = e.target.value.trim();
  };
  document.getElementById("m-reasoning-effort").oninput = (e) => {
    MODEX.reasoningEffort = e.target.value.trim().toLowerCase();
  };
  document.getElementById("m-reasoning-media").onchange = (e) => {
    MODEX.media = e.target.checked ? "true" : "false";
  };
  document.getElementById("m-add-extra").onclick = () => {
    const wrap = document.getElementById("m-extras");
    if (wrap.querySelector("p.help")) wrap.innerHTML = "";
    const key = prompt("Parameter name (e.g. top_k):", "");
    if (key === null) return;
    const k = key.trim();
    if (!k) return;
    if (k in MODEX.extras) { toast("Duplicate key", `${k} is already set`, "err"); return; }
    MODEX.extras[k] = "";
    renderExtraRows();
    const row = wrap.querySelector(`.ex-row:last-child`);
    if (row) row.querySelector(".ex-key").value = k;
    const val = row && row.querySelector(".ex-val");
    if (val) val.focus();
  };
  document.getElementById("m-save").onclick = () =>
    busyButton(document.getElementById("m-save"), "Saving...", async () => {
      const r = await api("/api/models/extras", {
        body: { model: MODEX.ref, extra_body: MODEX.extras },
      });
      if (!r.ok) { toast("Validation", r.error, "err"); return; }
      applyState(r);
      const msgs = [r.notification || "Model settings saved"];
      // The context window lives on the model's passthrough route, not in
      // extra_body, so it is a separate call - only when it changed.
      const ctxNew = String(MODEX.context || "");
      if (ctxNew !== String(MODEX.contextOriginal || "")) {
        const c = await api("/api/models/context", {
          body: { model: MODEX.ref, context_window: ctxNew },
        });
        if (c.ok) {
          applyState(c);
          if (c.notification) msgs.push(c.notification);
        } else {
          toast("Context window not applied", c.error, "warn");
        }
      }
      // v0.5 reasoning effort / media live on the [targets.X] table too,
      // also a separate call - only when either changed.
      const effNew = String(MODEX.reasoningEffort || "");
      const mediaChanged = MODEX.media !== MODEX.mediaOriginal;
      if (!MODEX.reasoningEffortMap
          && (effNew !== String(MODEX.reasoningEffortOriginal || "") || mediaChanged)) {
        const g = await api("/api/models/reasoning", {
          body: {
            model: MODEX.ref,
            reasoning_effort: effNew,
            media: MODEX.media === "true",
          },
        });
        if (g.ok) {
          applyState(g);
          if (g.notification) msgs.push(g.notification);
        } else {
          toast("Reasoning settings not applied", g.error, "warn");
        }
      }
      closeModal("model-modal");
      renderModels();
      toast(msgs.join(" - "), "", "ok");
    });
}

// ---------------------------------------------------------------------------
// Route modal
// ---------------------------------------------------------------------------

let ROUTE = { editingIdx: -1, type: "passthrough", randomWeights: {} };

function openRouteModal(route, index) {
  ROUTE = { editingIdx: index, type: route ? route.type : "passthrough" };
  document.getElementById("route-modal-title").textContent =
    index >= 0 ? "Edit Route" : "Add Route";
  document.getElementById("r-name").value = route ? route.name : "";
  document.getElementById("r-id").value = route ? route.id : "";
  document.getElementById("r-context-window").value = route ? (route.context_window || "") : "";
  const typeSel = document.getElementById("r-type");
  typeSel.innerHTML = ROUTE_TYPES.map(([k, l]) => `<option value="${k}">${escapeHtml(l)}</option>`).join("");
  typeSel.value = ROUTE.type;
  typeSel.onchange = () => { ROUTE.type = typeSel.value; renderRouteType(); };

  // Fill per-type fields from the route (or defaults)
  const v = (key, def) => (route && route[key]) || def;
  // passthrough
  setSelectVal("r-passthrough-target", v("target", ""), true);
  // random
  setRandomTargets((route ? route.targets : []), v("weights", ""));
  // llm_classifier_capability
  setJudgeSelectVal("r-cap-classifier", v("classifier_target", ""));
  setSelectVal("r-cap-weak", v("weak_target", ""));
  setSelectVal("r-cap-strong", v("strong_target", ""));
  setVal("r-cap-threshold", v("base_threshold", "0.5"));
  setVal("r-cap-threshold-step", v("threshold_step", "0.0"));
  setVal("r-cap-trigger", v("classify_trigger", "every_request"));
  setCheck("r-cap-hash-fallback", v("message_hash_fallback", "false"));
  setVal("r-cap-window", v("recent_turn_window", ""));
  setVal("r-cap-rft", v("response_format_type", "json_schema"));
  setVal("r-cap-max-tokens", v("max_output_tokens", "4096"));
  setVal("r-cap-prompt", v("prompt", ""));
  setVal("r-cap-unmatched-steps", v("unmatched_steps", ""));
  setVal("r-cap-dec-cutoff", v("decision_cutoff", ""));
  setVal("r-cap-dec-apply", v("decision_apply_cutoff_to", ""));
  setVal("r-cap-dec-instructions", v("decision_instructions", ""));
  // llm_classifier_escalation
  setSelectVal("r-esc-judge", v("classifier_target", ""));
  setSelectVal("r-esc-weak", v("weak_target", ""));
  setSelectVal("r-esc-strong", v("strong_target", ""));
  setVal("r-esc-confirmations", v("confirmations", "2"));
  setVal("r-esc-window", v("recent_turn_window", "28"));
  setVal("r-esc-msg-chars", v("window_message_chars", "500"));
  setVal("r-esc-rft", v("response_format_type", "json_schema"));
  setVal("r-esc-max-tokens", v("max_output_tokens", "4096"));
  setVal("r-esc-prompt", v("prompt", ""));
  // llm_classifier_custom
  setSelectVal("r-cust-classifier", v("classifier_target", ""));
  setChecklist("r-cust-targets", (route ? route.targets : []));
  setSelectVal("r-cust-default", v("default_target", ""), true);
  setVal("r-cust-selector", v("policy_selector", ""));
  setVal("r-cust-schema", v("response_schema", ""));
  setVal("r-cust-trigger", v("classify_trigger", "every_request"));
  setVal("r-cust-rft", v("response_format_type", "json_schema"));
  setVal("r-cust-window", v("recent_turn_window", ""));
  setVal("r-cust-max-tokens", v("max_output_tokens", "4096"));
  setVal("r-cust-prompt", v("prompt", ""));
  // stage_router
  setSelectVal("r-stage-capable", v("capable_target", ""));
  setSelectVal("r-stage-efficient", v("efficient_target", ""));
  setVal("r-stage-picker", v("picker", "efficient_first"));
  setVal("r-stage-confidence", v("confidence_threshold", "0.5"));
  setVal("r-stage-cap-first-threshold", v("capable_first_threshold", ""));
  setVal("r-stage-hold", v("hold_turns", ""));
  setCheck("r-stage-capable-sticky", v("capable_sticky", "false"));
  setCheck("r-stage-efficient-sticky", v("efficient_sticky", "false"));
  setCheck("r-stage-cache-aware", v("cache_aware", "false"));
  setVal("r-stage-max-cache", v("max_cache_penalty", ""));
  renderPoolRows("r-stage-pool-rows", route ? route.pool_targets : [],
                 splitPositions(route ? route.pool_positions : ""));
  setVal("r-stage-window", v("recent_turn_window", ""));
  setVal("r-stage-cap-prompt", v("capable_system_prompt", ""));
  setVal("r-stage-eff-prompt", v("efficient_system_prompt", ""));
  setVal("r-stage-handoff-esc", v("handoff_escalation_note", ""));
  setVal("r-stage-handoff-deesc", v("handoff_deescalation_note", ""));
  setCheck("r-stage-handoff-only", v("handoff_only_on_wrong_signal_escalation", "true"));
  setCheck("r-stage-cls-enabled", v("stage_classifier_enabled", "false"));
  setJudgeSelectVal("r-stage-cls-target", v("stage_classifier_target", ""));
  setVal("r-stage-cls-threshold", v("stage_classifier_base_threshold", "0.5"));
  setVal("r-stage-cls-step", v("stage_classifier_threshold_step", "0.1"));
  setVal("r-stage-cls-window", v("stage_classifier_recent_turn_window", "3"));
  setVal("r-stage-cls-rft", v("stage_classifier_response_format_type", "json_schema"));
  setVal("r-stage-cls-prompt", v("stage_classifier_prompt", ""));
  setVal("r-stage-cls-dec-cutoff", v("decision_cutoff", ""));
  setVal("r-stage-cls-dec-apply", v("decision_apply_cutoff_to", ""));
  setVal("r-stage-cls-dec-instructions", v("decision_instructions", ""));
  // advisor
  setSelectVal("r-adv-executor", v("executor_target", ""));
  setSelectVal("r-adv-advisor", v("advisor_target", ""));
  setVal("r-adv-reviews", v("max_reviews", "3"));
  setVal("r-adv-stall", v("gate_stall_turns", "30"));
  setVal("r-adv-trigger", v("gate_trigger", "no_tool_call"));
  setVal("r-adv-trigger-pattern", v("gate_trigger_pattern", ""));
  setVal("r-adv-min-tool", v("gate_min_tool_results", "0"));
  setVal("r-adv-max-tokens", v("advisor_max_tokens", "2048"));
  setVal("r-adv-temp", v("advisor_temperature", ""));
  setVal("r-adv-transcript", v("transcript_max_chars", "200000"));
  setCheck("r-adv-fail-open", v("fail_open", "true"));
  setVal("r-adv-reviewer-prompt", v("reviewer_system_prompt", ""));
  setVal("r-adv-redo-prefix", v("redo_feedback_prefix", ""));
  // composite
  setJudgeSelectVal("r-comp-judge", v("stage_classifier_target", ""));
  setSelectVal("r-comp-capable", v("capable_target", ""));
  setSelectVal("r-comp-efficient", v("efficient_target", ""));
  setVal("r-comp-confidence", v("confidence_threshold", "0.5"));
  setVal("r-comp-cap-first-threshold", v("capable_first_threshold", ""));
  setVal("r-comp-hold", v("hold_turns", ""));
  setCheck("r-comp-capable-sticky", v("capable_sticky", "false"));
  setCheck("r-comp-efficient-sticky", v("efficient_sticky", "false"));
  renderPoolRows("r-comp-pool-rows", route ? route.pool_targets : [],
                 splitPositions(route ? route.pool_positions : ""));
  setVal("r-comp-trigger", v("classify_trigger", "user_turn"));
  setVal("r-comp-dec-cutoff", v("decision_cutoff", ""));
  setVal("r-comp-dec-apply", v("decision_apply_cutoff_to", ""));
  setVal("r-comp-dec-instructions", v("decision_instructions", ""));
  setVal("r-comp-cls-threshold", v("stage_classifier_base_threshold", "0.5"));
  setVal("r-comp-cls-step", v("stage_classifier_threshold_step", "0.1"));
  setVal("r-comp-window", v("recent_turn_window", ""));
  setCheck("r-comp-hash-fallback", v("message_hash_fallback", "false"));
  setVal("r-comp-cap-prompt", v("capable_system_prompt", ""));
  setVal("r-comp-eff-prompt", v("efficient_system_prompt", ""));
  setVal("r-comp-handoff-esc", v("handoff_escalation_note", ""));
  setVal("r-comp-handoff-deesc", v("handoff_deescalation_note", ""));
  setCheck("r-comp-handoff-only", v("handoff_only_on_wrong_signal_escalation", "true"));
  // vgr (serving tiers reuse the stage fields: capable/efficient_target)
  setSelectVal("r-vgr-efficient", v("efficient_target", ""));
  setSelectVal("r-vgr-capable", v("capable_target", ""));
  setSelectVal("r-vgr-judge", v("vgr_judge_target", ""));
  setSelectVal("r-vgr-capable-judge", v("vgr_capable_judge_target", ""));
  setVal("r-vgr-mode", v("vgr_mode", "off"));
  setVal("r-vgr-active-approval", v("vgr_active_approval", ""));
  setVal("r-vgr-deadline", v("vgr_deadline_seconds", ""));
  setCheck("r-vgr-bounded", v("vgr_bounded_efficient", "true"));
  setCheck("r-vgr-typing", v("vgr_task_typing", "true"));
  setCheck("r-vgr-latch", v("vgr_latch_escalation", "false"));
  setCheck("r-vgr-agentic", v("vgr_agentic_handoff", "false"));
  setCheck("r-vgr-compact", v("vgr_compact_handoff", "false"));
  setCheck("r-vgr-attach", v("vgr_efficient_supports_attachments", "false"));
  setVal("r-vgr-breaker-threshold", v("vgr_breaker_threshold", ""));
  setVal("r-vgr-breaker-cooldown", v("vgr_breaker_cooldown_seconds", ""));
  setVal("r-vgr-recovery-tail", v("vgr_confirmed_recovery_min_clean_tail", ""));
  setVal("r-vgr-turn-budget", v("vgr_efficient_turn_budget_seconds", ""));
  setVal("r-vgr-verifier-tokens", v("vgr_verifier_reasoning_tokens", ""));
  setCheck("r-vgr-single-message", v("vgr_turn_judge_single_message", "false"));

  document.getElementById("r-type-desc").textContent = ROUTE_TYPE_DESCRIPTIONS[ROUTE.type] || "";
  renderRouteType();
  showModal("route-modal");
}

function renderRouteType() {
  // Hide all sections except the one for the current type
  const sections = new Set(Object.values(SECTION_FOR_TYPE).flat());
  for (const sec of sections) {
    document.getElementById(`sec-${sec}`).classList.toggle("hidden", sec !== ROUTE.type);
  }
  document.getElementById("r-type-desc").textContent = ROUTE_TYPE_DESCRIPTIONS[ROUTE.type] || "";
  document.getElementById("r-type").value = ROUTE.type;
}

function modelOptions(current) {
  // Models usable as targets: one option per (provider, model) — a model
  // served by several providers shows an option per provider, qualified so
  // a load balancer can route traffic to each. Self-loop prevention uses the
  // route's own id.
  const ownId = document.getElementById("r-id").value.trim();
  const targets = (S.state.targets || []).filter((t) => t.model !== ownId);
  const label = (t) => t.ambiguous
    ? `${t.model} (${t.provider_label || t.provider})`
    : t.model;
  // Legacy: a bare model id stored on the route that maps to a provider copy.
  const defaultRefFor = (bare) => {
    const t = targets.find((x) => x.model === bare);
    return t ? t.ref : null;
  };
  let opts = "";
  if (!targets.length) {
    return { any: false, options: `<option value="">(no models available)</option>` };
  }
  const has = (ref) => targets.some((t) => t.ref === ref);
  if (current && !has(current)) {
    const dr = defaultRefFor(current);
    if (dr) current = dr;
  }
  if (!has(current)) {
    opts += `<option value="">-- select a model --</option>`;
  }
  for (const t of targets) {
    opts += `<option value="${escapeHtml(t.ref)}" ${t.ref === current ? "selected" : ""}>${escapeHtml(label(t))}</option>`;
  }
  if (current && !has(current)) {
    opts += `<option value="${escapeHtml(current)}" selected>(missing) ${escapeHtml(current)}</option>`;
  }
  return { any: true, options: opts };
}

function setSelectVal(id, current, required) {
  const opts = modelOptions(current);
  const wrap = document.getElementById(id);
  if (!wrap) return;
  // Build the select via DOM so it can carry an accessible label.
  const selectEl = document.createElement("select");
  if (required) selectEl.className = "mselect";
  selectEl.innerHTML = opts.options;
  const labelEl = wrap.previousElementSibling;
  if (labelEl && labelEl.tagName.toLowerCase() === "label") {
    selectEl.setAttribute("aria-label", labelEl.textContent.trim());
  }
  wrap.innerHTML = "";
  wrap.appendChild(selectEl);
  if (!opts.any && current) {
    // Only option is a missing model - keep the select showing "(missing)".
    selectEl.value = current;
  }
}

// Classifier judges may also name a v0.4.0 decision target
// ([decision_targets] table key). Those names are stable across saves (never
// renumbered like target_N), so they bypass the model/target machinery and
// ride in an extra option group on judge-only selects.
function setJudgeSelectVal(id, current) {
  const dts = (S.state && S.state.decision_targets) || [];
  const isDecision = dts.some((t) => t.name === current);
  // Pass "" when the current value is a decision name so modelOptions does
  // not render it as a "(missing)" model.
  setSelectVal(id, isDecision ? "" : current);
  const wrap = document.getElementById(id);
  const sel = wrap && wrap.querySelector("select");
  if (!sel || !dts.length) return;
  const group = document.createElement("optgroup");
  group.label = "Decision judges";
  for (const t of dts) {
    const o = document.createElement("option");
    o.value = t.name;
    o.textContent = `${t.name} (${t.id})`;
    group.appendChild(o);
  }
  sel.appendChild(group);
  if (isDecision) sel.value = current;
}

// ---------------------------------------------------------------------------
// v0.5 target pool editor: ordered rows of (target, optional position).
// ---------------------------------------------------------------------------
function addPoolRow(containerId, target, position) {
  const wrap = document.getElementById(containerId);
  if (!wrap) return;
  const row = document.createElement("div");
  row.className = "pool-row";
  const selWrap = document.createElement("div");
  const opts = modelOptions(target || "");
  const sel = document.createElement("select");
  sel.setAttribute("aria-label", "Pool target");
  sel.innerHTML = opts.options;
  selWrap.appendChild(sel);
  const pos = document.createElement("input");
  pos.type = "number"; pos.step = "0.05"; pos.min = "0"; pos.max = "1";
  pos.placeholder = "auto"; pos.value = position || "";
  const del = document.createElement("button");
  del.type = "button"; del.className = "pool-del"; del.title = "Remove tier";
  del.textContent = "✕";
  del.onclick = () => row.remove();
  row.append(selWrap, pos, del);
  wrap.appendChild(row);
}

function renderPoolRows(containerId, targets, positions) {
  const wrap = document.getElementById(containerId);
  if (!wrap) return;
  wrap.innerHTML = "";
  (targets || []).forEach((t, i) =>
    addPoolRow(containerId, t, String((positions || [])[i] || "")));
}

// { pool_targets, pool_positions } from the current rows. pool_positions is
// the comma string the backend expects, "" when every position is left auto.
function collectPoolRows(containerId) {
  const targets = [], positions = [];
  document.querySelectorAll(`#${containerId} .pool-row`).forEach((row) => {
    const sel = row.querySelector("select");
    const t = sel ? sel.value : "";
    if (!t) return;
    targets.push(t);
    positions.push(row.querySelector("input").value.trim());
  });
  const anyPos = positions.some((p) => p !== "");
  return { pool_targets: targets, pool_positions: anyPos ? positions.join(", ") : "" };
}

function splitPositions(str) {
  return String(str || "").split(",").map((p) => p.trim());
}

function setChecklist(id, selected) {
  const wrap = document.getElementById(id);
  wrap.innerHTML = "";
  const ownId = document.getElementById("r-id").value.trim();
  const targets = (S.state.targets || []).filter((t) => t.model !== ownId);
  if (!targets.length) { wrap.innerHTML = `<p class="help">(no models available)</p>`; return; }
  for (const t of targets) {
    const label = t.ambiguous ? `${t.model} (${t.provider_label || t.provider})` : t.model;
    const l = document.createElement("label");
    const cb = document.createElement("input");
    cb.type = "checkbox"; cb.value = t.ref; cb.checked = selected.includes(t.ref);
    l.appendChild(cb); l.appendChild(document.createTextNode(" " + label));
    wrap.appendChild(l);
  }
}

// --- Random route: per-target weight sliders ---
// Replaces the comma-separated weights text input with a slider per checked
// target, showing the weight value and the live percentage of traffic each
// target receives. Weights are relative (don't need to sum to 1); a weight
// of 0 disables that target.
function setRandomTargets(selected, weightsStr) {
  const wrap = document.getElementById("r-random-targets");
  wrap.innerHTML = "";
  ROUTE.randomWeights = {};
  const ownId = document.getElementById("r-id").value.trim();
  const targets = (S.state.targets || []).filter((t) => t.model !== ownId);
  if (!targets.length) {
    wrap.innerHTML = `<p class="help">(no models available)</p>`;
    return;
  }
  // Pair the positional weights string with the selected targets.
  const parts = (weightsStr || "").split(",").map((s) => s.trim()).filter(Boolean);
  selected.forEach((t, i) => { ROUTE.randomWeights[t] = parts[i] || "1"; });

  for (const t of targets) {
    const isSel = selected.includes(t.ref);
    const item = document.createElement("div");
    item.className = "rw-item";
    const row = document.createElement("label");
    row.className = "rw-row";
    const cb = document.createElement("input");
    cb.type = "checkbox"; cb.value = t.ref; cb.checked = isSel;
    cb.onchange = () => {
      if (cb.checked && !ROUTE.randomWeights[t.ref]) ROUTE.randomWeights[t.ref] = "1";
      renderRandomWeights();
    };
    const name = document.createElement("span");
    name.className = "rw-name";
    name.textContent = t.ambiguous
      ? `${t.model} (${t.provider_label || t.provider})`
      : t.model;
    row.appendChild(cb); row.appendChild(name);
    const wc = document.createElement("div");
    wc.className = "rw-weight"; wc.dataset.model = t.ref;
    item.appendChild(row); item.appendChild(wc);
    wrap.appendChild(item);
  }
  renderRandomWeights();
}

function renderRandomWeights() {
  const wrap = document.getElementById("r-random-targets");
  if (!wrap) return;
  const items = wrap.querySelectorAll(".rw-item");
  const checked = [];
  items.forEach((item) => {
    const cb = item.querySelector("input[type=checkbox]");
    if (cb.checked) checked.push(cb.value);
  });
  const vals = checked.map((m) => parseFloat(ROUTE.randomWeights[m] || "1") || 0);
  const total = vals.reduce((a, b) => a + b, 0);

  items.forEach((item) => {
    const cb = item.querySelector("input[type=checkbox]");
    const m = cb.value;
    const wc = item.querySelector(".rw-weight");
    const visible = cb.checked;
    wc.style.display = visible ? "flex" : "none";
    if (!visible) return;

    // Build the slider once per row, then just update values on re-render.
    let slider = wc.querySelector("input[type=range]");
    if (!slider) {
      slider = document.createElement("input");
      slider.type = "range"; slider.min = "0"; slider.max = UI_CONFIG.SLIDER_MAX; slider.step = UI_CONFIG.SLIDER_STEP;
      slider.oninput = () => {
        ROUTE.randomWeights[m] = slider.value;
        renderRandomWeights();
      };
      const num = document.createElement("span");
      num.className = "rw-num";
      const pct = document.createElement("span");
      pct.className = "rw-pct";
      wc.appendChild(slider); wc.appendChild(num); wc.appendChild(pct);
    }
    const w = parseFloat(ROUTE.randomWeights[m] || "1") || 0;
    // Don't clobber the slider position while the user is dragging it.
    if (Math.abs(parseFloat(slider.value) - w) > 0.01) slider.value = w;
    wc.querySelector(".rw-num").textContent = w.toFixed(1);
    const pct = total > 0 ? (w / total) * 100 : 0;
    wc.querySelector(".rw-pct").textContent = total > 0 ? pct.toFixed(0) + "%" : "\u2014";
  });
}

function randomWeightsString() {
  const wrap = document.getElementById("r-random-targets");
  if (!wrap) return "";
  const checked = Array.from(wrap.querySelectorAll(".rw-item input[type=checkbox]:checked")).map((c) => c.value);
  return checked.map((m) => ROUTE.randomWeights[m] || "1").join(", ");
}

// Set an input/textarea/select value, tolerating a missing element (so a
// field that doesn't exist for the current route type is a no-op).
function setVal(id, val) {
  const el = document.getElementById(id);
  if (el) el.value = val || "";
}

// Check a checkbox from a form-string bool ("true"/"false"/""/...).
function setCheck(id, val) {
  const el = document.getElementById(id);
  if (el) el.checked = /^(true|1|yes|on)$/i.test(String(val || "").trim());
}

// Read an input/textarea/select value ("" if the element is absent).
function getVal(id) {
  const el = document.getElementById(id);
  return el ? el.value.trim() : "";
}

// Read a checkbox as a "true"/"false" string.
function getCheck(id) {
  const el = document.getElementById(id);
  return el && el.checked ? "true" : "false";
}

function routePayload() {
  const type = ROUTE.type;
  const p = {
    name: document.getElementById("r-name").value.trim(),
    id: document.getElementById("r-id").value.trim(),
    type,
    context_window: document.getElementById("r-context-window").value.trim(),
  };
  const selVal = (wrapId) => (document.getElementById(wrapId).querySelector("select") || {}).value || "";
  const checked = (wrapId) => Array.from(document.querySelectorAll(`#${wrapId} input:checked`)).map((c) => c.value);
  switch (type) {
    case "passthrough":
      p.target = selVal("r-passthrough-target");
      break;
    case "random":
      p.targets = checked("r-random-targets");
      p.weights = randomWeightsString();
      break;
    case "llm_classifier_capability":
      p.classifier_target = selVal("r-cap-classifier");
      p.weak_target = selVal("r-cap-weak");
      p.strong_target = selVal("r-cap-strong");
      p.base_threshold = getVal("r-cap-threshold");
      p.threshold_step = getVal("r-cap-threshold-step");
      p.classify_trigger = getVal("r-cap-trigger");
      p.message_hash_fallback = getCheck("r-cap-hash-fallback");
      p.recent_turn_window = getVal("r-cap-window");
      p.response_format_type = getVal("r-cap-rft");
      p.max_output_tokens = getVal("r-cap-max-tokens");
      p.prompt = getVal("r-cap-prompt");
      p.unmatched_steps = getVal("r-cap-unmatched-steps");
      p.decision_cutoff = getVal("r-cap-dec-cutoff");
      p.decision_apply_cutoff_to = getVal("r-cap-dec-apply");
      p.decision_instructions = getVal("r-cap-dec-instructions");
      break;
    case "llm_classifier_escalation":
      p.classifier_target = selVal("r-esc-judge");
      p.weak_target = selVal("r-esc-weak");
      p.strong_target = selVal("r-esc-strong");
      p.confirmations = getVal("r-esc-confirmations");
      p.recent_turn_window = getVal("r-esc-window");
      p.window_message_chars = getVal("r-esc-msg-chars");
      p.response_format_type = getVal("r-esc-rft");
      p.max_output_tokens = getVal("r-esc-max-tokens");
      p.prompt = getVal("r-esc-prompt");
      break;
    case "llm_classifier_custom":
      p.classifier_target = selVal("r-cust-classifier");
      p.targets = checked("r-cust-targets");
      p.default_target = selVal("r-cust-default");
      p.policy_type = "target_selector";
      p.policy_selector = getVal("r-cust-selector");
      p.response_schema = getVal("r-cust-schema");
      p.classify_trigger = getVal("r-cust-trigger");
      p.response_format_type = getVal("r-cust-rft");
      p.recent_turn_window = getVal("r-cust-window");
      p.max_output_tokens = getVal("r-cust-max-tokens");
      p.prompt = getVal("r-cust-prompt");
      break;
    case "stage_router":
      p.capable_target = selVal("r-stage-capable");
      p.efficient_target = selVal("r-stage-efficient");
      p.picker = getVal("r-stage-picker");
      p.confidence_threshold = getVal("r-stage-confidence");
      p.capable_first_threshold = getVal("r-stage-cap-first-threshold");
      p.hold_turns = getVal("r-stage-hold");
      p.capable_sticky = getCheck("r-stage-capable-sticky");
      p.efficient_sticky = getCheck("r-stage-efficient-sticky");
      p.cache_aware = getCheck("r-stage-cache-aware");
      p.max_cache_penalty = getVal("r-stage-max-cache");
      Object.assign(p, collectPoolRows("r-stage-pool-rows"));
      p.recent_turn_window = getVal("r-stage-window");
      p.capable_system_prompt = getVal("r-stage-cap-prompt");
      p.efficient_system_prompt = getVal("r-stage-eff-prompt");
      p.handoff_escalation_note = getVal("r-stage-handoff-esc");
      p.handoff_deescalation_note = getVal("r-stage-handoff-deesc");
      p.handoff_only_on_wrong_signal_escalation = getCheck("r-stage-handoff-only");
      p.stage_classifier_enabled = getCheck("r-stage-cls-enabled");
      p.stage_classifier_target = selVal("r-stage-cls-target");
      p.stage_classifier_base_threshold = getVal("r-stage-cls-threshold");
      p.stage_classifier_threshold_step = getVal("r-stage-cls-step");
      p.stage_classifier_recent_turn_window = getVal("r-stage-cls-window");
      p.stage_classifier_response_format_type = getVal("r-stage-cls-rft");
      p.stage_classifier_prompt = getVal("r-stage-cls-prompt");
      p.decision_cutoff = getVal("r-stage-cls-dec-cutoff");
      p.decision_apply_cutoff_to = getVal("r-stage-cls-dec-apply");
      p.decision_instructions = getVal("r-stage-cls-dec-instructions");
      break;
    case "advisor":
      p.executor_target = selVal("r-adv-executor");
      p.advisor_target = selVal("r-adv-advisor");
      p.max_reviews = getVal("r-adv-reviews");
      p.gate_stall_turns = getVal("r-adv-stall");
      p.gate_trigger = getVal("r-adv-trigger");
      p.gate_trigger_pattern = getVal("r-adv-trigger-pattern");
      p.gate_min_tool_results = getVal("r-adv-min-tool");
      p.advisor_max_tokens = getVal("r-adv-max-tokens");
      p.advisor_temperature = getVal("r-adv-temp");
      p.transcript_max_chars = getVal("r-adv-transcript");
      p.fail_open = getCheck("r-adv-fail-open");
      p.reviewer_system_prompt = getVal("r-adv-reviewer-prompt");
      p.redo_feedback_prefix = getVal("r-adv-redo-prefix");
      break;
    case "composite":
      p.stage_classifier_target = selVal("r-comp-judge");
      p.capable_target = selVal("r-comp-capable");
      p.efficient_target = selVal("r-comp-efficient");
      p.confidence_threshold = getVal("r-comp-confidence");
      p.capable_first_threshold = getVal("r-comp-cap-first-threshold");
      p.hold_turns = getVal("r-comp-hold");
      p.capable_sticky = getCheck("r-comp-capable-sticky");
      p.efficient_sticky = getCheck("r-comp-efficient-sticky");
      Object.assign(p, collectPoolRows("r-comp-pool-rows"));
      p.classify_trigger = getVal("r-comp-trigger");
      p.stage_classifier_base_threshold = getVal("r-comp-cls-threshold");
      p.stage_classifier_threshold_step = getVal("r-comp-cls-step");
      p.recent_turn_window = getVal("r-comp-window");
      p.message_hash_fallback = getCheck("r-comp-hash-fallback");
      p.capable_system_prompt = getVal("r-comp-cap-prompt");
      p.efficient_system_prompt = getVal("r-comp-eff-prompt");
      p.handoff_escalation_note = getVal("r-comp-handoff-esc");
      p.handoff_deescalation_note = getVal("r-comp-handoff-deesc");
      p.handoff_only_on_wrong_signal_escalation = getCheck("r-comp-handoff-only");
      p.decision_cutoff = getVal("r-comp-dec-cutoff");
      p.decision_apply_cutoff_to = getVal("r-comp-dec-apply");
      p.decision_instructions = getVal("r-comp-dec-instructions");
      break;
    case "vgr":
      p.efficient_target = selVal("r-vgr-efficient");
      p.capable_target = selVal("r-vgr-capable");
      p.vgr_judge_target = selVal("r-vgr-judge");
      p.vgr_capable_judge_target = selVal("r-vgr-capable-judge");
      p.vgr_mode = getVal("r-vgr-mode");
      p.vgr_active_approval = getVal("r-vgr-active-approval");
      p.vgr_deadline_seconds = getVal("r-vgr-deadline");
      p.vgr_bounded_efficient = getCheck("r-vgr-bounded");
      p.vgr_task_typing = getCheck("r-vgr-typing");
      p.vgr_latch_escalation = getCheck("r-vgr-latch");
      p.vgr_agentic_handoff = getCheck("r-vgr-agentic");
      p.vgr_compact_handoff = getCheck("r-vgr-compact");
      p.vgr_efficient_supports_attachments = getCheck("r-vgr-attach");
      p.vgr_breaker_threshold = getVal("r-vgr-breaker-threshold");
      p.vgr_breaker_cooldown_seconds = getVal("r-vgr-breaker-cooldown");
      p.vgr_confirmed_recovery_min_clean_tail = getVal("r-vgr-recovery-tail");
      p.vgr_efficient_turn_budget_seconds = getVal("r-vgr-turn-budget");
      p.vgr_verifier_reasoning_tokens = getVal("r-vgr-verifier-tokens");
      p.vgr_turn_judge_single_message = getCheck("r-vgr-single-message");
      break;
  }
  return p;
}

function wireRouteModal() {
  document.getElementById("r-id").addEventListener("focus", () => {
    const id = document.getElementById("r-id").value.trim();
    const name = document.getElementById("r-name").value.trim();
    if (!id && name) document.getElementById("r-id").value = `switchyard/${name}`;
  });
  // Plan/Execute preset (upstream stage-router docs): start capable, pin
  // efficient after the first switch, planning prompt on the capable tier.
  const preset = document.getElementById("r-stage-preset");
  if (preset) preset.onclick = () => {
    setVal("r-stage-picker", "capable_first");
    setVal("r-stage-confidence", "0");
    setVal("r-stage-hold", "0");
    setCheck("r-stage-efficient-sticky", "true");
    const pp = document.getElementById("r-stage-cap-prompt");
    if (pp && !pp.value.trim())
      pp.value = "Inspect the task and plan before modifying files.";
    toast("Plan/Execute preset applied",
          "Hold turns and sticky pins need a v0.5 server.", "ok");
  };
  const stagePoolAdd = document.getElementById("r-stage-pool-add");
  if (stagePoolAdd) stagePoolAdd.onclick = () => addPoolRow("r-stage-pool-rows", "", "");
  const compPoolAdd = document.getElementById("r-comp-pool-add");
  if (compPoolAdd) compPoolAdd.onclick = () => addPoolRow("r-comp-pool-rows", "", "");
  document.getElementById("r-save").onclick = () =>
    busyButton(document.getElementById("r-save"), "Saving...", async () => {
      const body = { route: routePayload() };
      const r = ROUTE.editingIdx >= 0
        ? await api(`/api/routes/${ROUTE.editingIdx}`, { method: "PUT", body })
        : await api("/api/routes", { body });
      if (!r.ok) {
        toast("Validation", r.error, "err");
        offerRefNormalization(r);
        return;
      }
      applyState(r);
      closeModal("route-modal");
      renderRoutes();
      toast(r.notification || "Route saved", "", "ok");
    });
}

// ---------------------------------------------------------------------------
// Review & Save
// ---------------------------------------------------------------------------

async function renderReview() {
  const st = S.state;
  const el = document.getElementById("pane-review");
  const visible = st.providers.filter((p) => !p.is_self && !p.is_canned);
  // Kubernetes: restarts are automatic on save (Reloader); the button
  // would be a no-op that only shows an explanation, so show a hint instead.
  const k8s = S.status && S.status.platform === "kubernetes";
  let provLines = visible.map((p) =>
    `${escapeHtml(p.display_label)} [${escapeHtml(p.name)}] ${escapeHtml(p.endpoint)} - key: ${p.api_key ? "****(set)" : "(not set)"}${p.forward_auth ? " - forward_auth" : ""} - ${p.selected_models.length} models`);
  if (!provLines.length) provLines = ["(none)"];
  const custom = st.custom_route_indices.map((i) => ({ idx: i, r: st.routes[i] }));
  let routeRows = custom.map(({ idx, r }) => {
    const broken = st.broken_route_indices.includes(idx);
    return `<tr>
      <td>${escapeHtml(r.id)}</td><td>${escapeHtml(r.name)}</td>
      <td><span class="tag">${escapeHtml(r.type_label)}</span></td>
      <td class="mono">${escapeHtml(r.targets_summary)}</td>
      <td>${broken ? `<span class="tag err">missing models</span>` : `<span class="tag ok">OK</span>`}</td>
    </tr>`;
  }).join("");

  el.innerHTML = `
    <h2 class="section">Step 4: Review &amp; Save</h2>
    <div class="card">
      <h2 class="section">Providers (${visible.length})</h2>
      ${provLines.map((l) => `<p class="help" style="margin:2px 0">${l}</p>`).join("")}
      ${st.providers.some((p) => p.is_self) ? `<p class="help">[self] synthetic provider for route chaining (${st.providers.find((p) => p.is_self).selected_models.length} route(s))</p>` : ""}
      ${(st.canned || []).length ? `<p class="help">[switchyard_canned] synthetic provider serving ${st.canned.length} canned response(s) from the configurator - ${(st.canned || []).map((c) => escapeHtml(c.model_id)).join(", ")}</p>` : ""}
      <p class="sub" style="margin-top:10px">Selected models: <b>${st.selected_models.length}</b></p>
    </div>
    <div class="card">
      <h2 class="section">Routes (${custom.length} custom + ${st.passthrough_count} auto-passthrough)</h2>
      ${custom.length ? `<div class=\"table-wrapper\"><table><tr><th>Route ID</th><th>Name</th><th>Type</th><th>Targets</th><th>Status</th></tr>${routeRows}</table></div>` : `<div class=\"empty\">(none)</div>`}
    </div>
    <div class="card">
      <h2 class="section">Config files</h2>
      <p class="help">Configuration written on save (see below for where it lives — files locally, the config ConfigMap in Kubernetes):</p>
      <p class="help mono">${escapeHtml(st.files.routes)}<br>${escapeHtml(st.files.env)}<br>${escapeHtml(st.files.meta)}</p>
      <div id="save-status"></div>
      <div style="display:flex; gap:10px; margin-top:14px; flex-wrap:wrap">
        <button class="btn success" id="do-save">Save Configuration</button>
        ${k8s ? "" : '<button class="btn" id="do-restart">Restart switchyard</button>'}
        <button class="btn ghost" id="do-discard" ${st.has_unsaved_changes ? "" : "disabled"} title="Drop unsaved edits and reload the last saved configuration">Discard unsaved changes</button>
        <button class="btn ghost" id="do-preview">Show generated file preview</button>
      </div>
      ${k8s ? `<p class="help" style="margin-top:10px">Restarts are automatic: saving updates the ConfigMap and Stakater Reloader rolls the switchyard Deployment. If Reloader is not installed, run <span class="mono">kubectl rollout restart deployment/&lt;switchyard&gt; -n &lt;namespace&gt;</span>.</p>` : ""}
    </div>
    <div class="card hidden" id="preview-card"></div>
  `;

  el.querySelector("#do-save").onclick = () =>
    busyButton(el.querySelector("#do-save"), "Saving...", async () => {
      const r = await api("/api/save", { method: "POST", body: {} });
      const statusBox = el.querySelector("#save-status");
      if (!r.ok) {
        statusBox.className = "statusline err";
        statusBox.textContent = (r.title ? r.title + ": " : "") + r.error;
        toast(r.title || "Validation", r.error, "err");
        offerRefNormalization(r, statusBox, async () => {
          const s = await api("/api/save", { method: "POST", body: {} });
          if (!s.ok) {
            statusBox.className = "statusline err";
            statusBox.textContent = (s.title ? s.title + ": " : "") + s.error;
            toast(s.title || "Validation", s.error, "err");
            return;
          }
          statusBox.className = "statusline ok";
          statusBox.textContent = s.message + "\n" + s.files.join("\n");
          applyState(s);
          document.getElementById("unsaved-pill").classList.add("hidden");
          renderStatus();
          toast(s.message, s.files.join("\n"), "ok");
          renderRoutes();
        });
        return;
      }
      statusBox.className = "statusline ok";
      statusBox.textContent = r.message + "\n" + r.files.join("\n");
      applyState(r);
      document.getElementById("unsaved-pill").classList.add("hidden");
      renderStatus();
      toast(r.message, r.files.join("\n"), "ok");
      renderRoutes();
    });

  const restartBtn = el.querySelector("#do-restart");
  if (restartBtn) restartBtn.onclick = () =>
    busyButton(restartBtn, "Restarting...", async () => {
      const r = await api("/api/restart", { method: "POST", body: {} });
      const statusBox = el.querySelector("#save-status");
      statusBox.className = r.ok ? "statusline ok" : "statusline err";
      statusBox.textContent = r.message;
      if (r.ok) toast("Switchyard restarted", "", "ok");
      else toast("Restart failed", r.message, "err");
      renderStatus();
    });

  const discardBtn = el.querySelector("#do-discard");
  if (discardBtn) discardBtn.onclick = () => {
    if (!confirm("Discard all unsaved changes and reload the last saved configuration?")) return;
    busyButton(discardBtn, "Discarding...", async () => {
      const r = await api("/api/discard", { method: "POST", body: {} });
      if (!r.ok) {
        toast("Discard failed", r.error || "unknown error", "err");
        return;
      }
      applyState(r);
      document.getElementById("unsaved-pill").classList.add("hidden");
      toast(r.message, "", "ok");
      renderTab(S.tab);
    });
  };

  el.querySelector("#do-preview").onclick = () =>
    busyButton(el.querySelector("#do-preview"), "Loading...", async () => {
      const card = el.querySelector("#preview-card");
      if (!card.classList.contains("hidden")) { card.classList.add("hidden"); return; }
      card.classList.remove("hidden");
      card.innerHTML = `<div class="preview-head"><strong>Generated files</strong><span class="copy-hint">Copy-paste into the terminal, or save from the UI above.</span></div>`;
      const r = await api("/api/preview");
      if (!r.ok) { card.innerHTML = `<p class="statusline err">Preview failed: ${escapeHtml(r.error || "unknown")}</p>`; return; }
    const toml = document.createElement("div");
    toml.innerHTML = `<div class="preview-head"><strong>routes.toml</strong><button class="btn small" data-copy>Copy</button></div><textarea readonly></textarea>`;
    toml.querySelector("textarea").value = r.toml;
    toml.querySelector("[data-copy]").onclick = () => {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(r.toml).then(() => toast("Copied routes.toml", "", "ok"));
        } else {
          const ta = document.createElement('textarea');
          ta.value = r.toml;
          document.body.appendChild(ta);
          ta.select();
          document.execCommand('copy');
          ta.remove();
          toast("Copied routes.toml (fallback)", "", "ok");
        }
      };
    const envwrap = document.createElement("div");
    envwrap.innerHTML = `<div class="preview-head"><strong>.env (updated API keys)</strong><button class="btn small" data-copy>Copy</button></div><textarea readonly style="min-height:180px"></textarea>`;
    envwrap.querySelector("textarea").value = r.env;
    envwrap.querySelector("[data-copy]").onclick = () => {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(r.env).then(() => toast("Copied .env", "", "ok"));
        } else {
          const ta = document.createElement('textarea');
          ta.value = r.env;
          document.body.appendChild(ta);
          ta.select();
          document.execCommand('copy');
          ta.remove();
          toast("Copied .env (fallback)", "", "ok");
        }
      };
    card.appendChild(toml); card.appendChild(envwrap);
    });
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function applyState(r) {
  if (r && r.state) {
    S.state = r.state;
    renderStatus();
  }
}

// The server flags a (provider, model) pair referenced under two different
// spellings (bare vs qualified). The generated routes.toml would then carry
// duplicate target tables and the server drops all but one - with the
// dropped copy's extra_body. Consolidate the refs to one spelling, then
// let the caller retry (onFixed) what was blocked.
async function offerRefNormalization(r, statusBox, onFixed) {
  const fix = r && r.fix;
  if (!fix || fix.action !== "normalize-refs") return;
  const ok = confirm(
    `The switchyard server keeps only one target per (provider, model) pair ` +
    `and drops the rest - the dropped copy's extra_body is silently lost.\n\n` +
    `Consolidate the duplicate references to one spelling?`
  );
  if (!ok) return;
  const res = await api("/api/normalize-refs", { method: "POST", body: {} });
  if (!res.ok) {
    toast("Consolidation failed", res.error, "err");
    if (statusBox) {
      statusBox.className = "statusline err";
      statusBox.textContent = res.error;
    }
    return;
  }
  applyState(res);
  renderRoutes();
  closeModal("route-modal");
  toast(res.notification || "References consolidated", "", "ok");
  if (onFixed) await onFixed();
}

let previousFocus = null;

function trapFocus(modal) {
  const focusableSelectors = 'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])';
  const focusable = modal.querySelectorAll(focusableSelectors);
  if (focusable.length === 0) return;
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  const handler = (e) => {
    if (e.key !== 'Tab') return;
    if (e.shiftKey) {
      if (document.activeElement === first) {
        e.preventDefault();
        last.focus();
      }
    } else {
      if (document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    }
  };
  modal.addEventListener('keydown', handler);
  modal._focusHandler = handler;
}

function showModal(id) {
  const modal = document.getElementById(id);
  previousFocus = document.activeElement;
  modal.classList.remove('hidden');
  trapFocus(modal);
  // focus the first focusable element inside the modal
  const firstInput = modal.querySelector('button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])');
  if (firstInput) firstInput.focus();
}

function closeModal(id) {
  const modal = document.getElementById(id);
  modal.classList.add('hidden');
  if (modal._focusHandler) {
    modal.removeEventListener('keydown', modal._focusHandler);
    delete modal._focusHandler;
  }
  if (previousFocus && typeof previousFocus.focus === 'function') {
    previousFocus.focus();
  }
}


// ---------------------------------------------------------------------------
// Init
// ---------------------------------------------------------------------------

function init() {
  document.getElementById("tabs").addEventListener("click", (e) => {
    const tab = e.target.closest(".tab");
    if (tab) setTab(tab.dataset.tab);
  });
  document.querySelectorAll("[data-close]").forEach((b) =>
    b.addEventListener("click", () => closeModal(b.dataset.close)));
  document.querySelectorAll(".modal").forEach((m) =>
    m.addEventListener("mousedown", (e) => { if (e.target === m) closeModal(m.id); }));
document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") document.querySelectorAll(".modal").forEach((m) => closeModal(m.id));
    });
  wireProviderModal();
  wireDecisionModals();
  wireCannedModals();
  wireRouteModal();
  wireModelModal();
  load();
}

document.addEventListener("DOMContentLoaded", init);
