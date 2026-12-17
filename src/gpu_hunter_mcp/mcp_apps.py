"""
Open-Standard MCP Apps (SEP-1865) Interactive Chat Cards for Capacity Hunter.

Works natively across:
- External Google Antigravity (inline chat cards + optional aux_pane view)
- Internal Jetski
- Claude (Remote MCP Apps)

Zero external CDN dependencies (100% self-contained HTML + inline CSS/JS so default
strict CSP `default-src 'none'` works out of the box), theme-adaptive via standard
SEP-1865 host CSS variables (`--color-background-*`, `--color-text-*`, `--color-border-*`,
`--font-sans`), and XSS-hardened with HTML escaping on every dynamic field.
"""

from typing import Any

SCORECARD_APP_URI = "ui://capacity-hunter/scorecard.html"
MISSIONS_APP_URI = "ui://capacity-hunter/missions.html"
MCP_APP_MIME_TYPE = "text/html;profile=mcp-app"

SCORECARD_TOOL_META: dict[str, Any] = {
    "ui": {"resourceUri": SCORECARD_APP_URI},
}

MISSIONS_TOOL_META: dict[str, Any] = {
    "ui": {"resourceUri": MISSIONS_APP_URI},
}

MISSIONS_PANE_TOOL_META: dict[str, Any] = {
    "ui": {"resourceUri": MISSIONS_APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Capacity Hunter"},
        ]
    },
}

RESOURCE_META: dict[str, Any] = {
    "ui": {"prefersBorder": False},
}

_SHARED_CSS = """
:root {
  --bg: var(--color-background-primary, #ffffff);
  --bg-2: var(--color-background-secondary, #f6f8fa);
  --bg-3: var(--color-background-tertiary, #eef2f6);
  --fg: var(--color-text-primary, #1f2328);
  --fg-2: var(--color-text-secondary, #59636e);
  --border: var(--color-border-primary, #d0d7de);
  --accent: var(--color-text-info, #1a73e8);
  --accent-bg: var(--color-background-info, rgba(26, 115, 232, 0.12));
  --ok: var(--color-text-success, #137333);
  --ok-bg: var(--color-background-success, rgba(19, 115, 51, 0.12));
  --warn: var(--color-text-warning, #b06000);
  --warn-bg: var(--color-background-warning, rgba(176, 96, 0, 0.12));
  --err: var(--color-text-danger, #c5221f);
  --err-bg: var(--color-background-danger, rgba(197, 34, 31, 0.12));
  --font: var(--font-sans, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif);
}
* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  background: var(--bg);
  color: var(--fg);
  font-family: var(--font);
  font-size: 13px;
  line-height: 1.45;
}
.shell {
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: 10px;
  background: var(--bg);
}
.hdr {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
  flex-wrap: wrap;
}
.title {
  font-size: 14px;
  font-weight: 700;
  display: flex;
  align-items: center;
  gap: 8px;
}
.sub { color: var(--fg-2); font-size: 12px; margin-bottom: 10px; }
.badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  border: 1px solid var(--border);
  background: var(--bg-2);
  color: var(--fg);
}
.badge.ok { background: var(--ok-bg); color: var(--ok); border-color: transparent; }
.badge.warn { background: var(--warn-bg); color: var(--warn); border-color: transparent; }
.badge.err { background: var(--err-bg); color: var(--err); border-color: transparent; }
.badge.info { background: var(--accent-bg); color: var(--accent); border-color: transparent; }
.grid { display: grid; gap: 8px; }
.card {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 12px;
  background: var(--bg-2);
}
.card-top {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 8px;
  flex-wrap: wrap;
}
.card-title { font-weight: 700; font-size: 13px; }
.meta { color: var(--fg-2); font-size: 11.5px; margin-top: 3px; }
.price { font-weight: 700; font-size: 13px; text-align: right; }
.price-sub { color: var(--fg-2); font-size: 11px; font-weight: 400; }
.actions { display: flex; gap: 6px; margin-top: 8px; flex-wrap: wrap; }
button {
  appearance: none;
  border: 1px solid var(--border);
  background: var(--bg);
  color: var(--fg);
  font-family: var(--font);
  font-size: 11.5px;
  font-weight: 600;
  padding: 5px 10px;
  border-radius: 6px;
  cursor: pointer;
}
button:hover { background: var(--bg-3); }
button.primary {
  background: var(--accent);
  color: #ffffff;
  border-color: var(--accent);
}
button.primary:hover { opacity: 0.92; }
button:disabled { opacity: 0.55; cursor: default; }
.banner {
  border-radius: 8px;
  padding: 9px 11px;
  margin-bottom: 10px;
  font-size: 12px;
  background: var(--accent-bg);
  color: var(--fg);
  border: 1px solid var(--border);
}
.banner.warn { background: var(--warn-bg); }
.banner.err { background: var(--err-bg); }
.toast {
  margin-top: 8px;
  padding: 7px 10px;
  border-radius: 6px;
  font-size: 12px;
  background: var(--bg-3);
  border: 1px solid var(--border);
  display: none;
}
.toast.show { display: block; }
.empty { color: var(--fg-2); text-align: center; padding: 18px 8px; font-size: 12.5px; }
.section-lbl {
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--fg-2);
  margin: 12px 0 6px;
}
"""

_SHARED_BRIDGE_JS = """
const MCP_APP = (() => {
  let nextId = 1;
  const pending = new Map();
  const listeners = new Map();
  let hostCapabilities = {};

  function applyTheme(hostCtx) {
    if (!hostCtx) return;
    const vars = (hostCtx.styles && hostCtx.styles.variables) || {};
    const root = document.documentElement;
    for (const [k, v] of Object.entries(vars)) {
      if (typeof k === "string" && k.startsWith("--") && typeof v === "string") {
        root.style.setProperty(k, v);
      }
    }
    if (hostCtx.theme === "dark" && !vars["--color-background-primary"]) {
      root.style.setProperty("--color-background-primary", "#14161a");
      root.style.setProperty("--color-background-secondary", "#1c1f26");
      root.style.setProperty("--color-background-tertiary", "#252932");
      root.style.setProperty("--color-text-primary", "#e6edf3");
      root.style.setProperty("--color-text-secondary", "#9ba3b0");
      root.style.setProperty("--color-border-primary", "#30363d");
    }
  }

  function post(msg) {
    window.parent.postMessage(msg, "*");
  }

  function request(method, params) {
    const id = nextId++;
    return new Promise((resolve, reject) => {
      pending.set(id, { resolve, reject });
      post({ jsonrpc: "2.0", id, method, params: params || {} });
    });
  }

  function notify(method, params) {
    post({ jsonrpc: "2.0", method, params: params || {} });
  }

  function on(method, fn) {
    if (!listeners.has(method)) listeners.set(method, []);
    listeners.get(method).push(fn);
  }

  function reportSize() {
    const h = Math.min(780, Math.max(160, document.documentElement.scrollHeight + 4));
    notify("ui/notifications/size-changed", { height: h });
  }

  window.addEventListener("message", (ev) => {
    const msg = ev.data;
    if (!msg || typeof msg !== "object" || msg.jsonrpc !== "2.0") return;

    if (msg.id !== undefined && !msg.method) {
      const p = pending.get(msg.id);
      if (p) {
        pending.delete(msg.id);
        if (msg.error) p.reject(new Error(msg.error.message || JSON.stringify(msg.error)));
        else p.resolve(msg.result);
      }
      return;
    }

    if (msg.method === "ping") {
      post({ jsonrpc: "2.0", id: msg.id, result: {} });
      return;
    }
    if (msg.method === "ui/resource-teardown") {
      if (msg.id !== undefined) post({ jsonrpc: "2.0", id: msg.id, result: {} });
      return;
    }
    if (msg.method === "ui/notifications/host-context-changed") {
      applyTheme(msg.params);
      return;
    }

    const cbs = listeners.get(msg.method) || [];
    for (const cb of cbs) cb(msg.params);
  });

  async function init(appName) {
    try {
      const res = await request("ui/initialize", {
        protocolVersion: "2025-03-26",
        appInfo: { name: appName, version: "2.3.0" },
        appCapabilities: {},
      });
      hostCapabilities = (res && res.hostCapabilities) || {};
      if (res && res.hostContext) applyTheme(res.hostContext);
      notify("ui/notifications/initialized", {});
      reportSize();
    } catch (e) {
      // Standalone preview outside host
    }
  }

  function extractPayload(toolResult) {
    if (!toolResult) return null;
    if (toolResult.structuredContent && typeof toolResult.structuredContent === "object") {
      return toolResult.structuredContent;
    }
    const content = toolResult.content || [];
    for (const item of content) {
      if (item && item.type === "text" && item.text) {
        try { return JSON.parse(item.text); } catch (_) {}
      }
    }
    return toolResult;
  }

  function esc(v) {
    return String(v ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  return {
    init,
    on,
    reportSize,
    extractPayload,
    esc,
    canMessage: () => Boolean(hostCapabilities.message),
    canOpenLinks: () => Boolean(hostCapabilities.openLinks),
    callTool: (name, args) => request("tools/call", { name, arguments: args || {} }),
    sendMessage: (text) => request("ui/message", { role: "user", content: [{ type: "text", text }] }),
    openLink: (url) => request("ui/open-link", { url }),
  };
})();
"""


def build_scorecard_app_html() -> str:
    """Interactive Capacity & Cost Scorecard MCP App (recommend_gpu_architecture, hunt_gpu_capacity, diagnose_capacity_blockers)."""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Capacity Hunter Scorecard</title>
<style>{_SHARED_CSS}</style>
</head>
<body>
<div class="shell">
  <div class="hdr">
    <div class="title"><span>Capacity Hunter</span><span id="mode-badge" class="badge info">Scorecard</span></div>
    <span id="price-badge" class="badge">Live SKU Pricing</span>
  </div>
  <div id="root"><div class="empty">Waiting for capacity telemetry...</div></div>
  <div id="toast" class="toast"></div>
</div>
<script>{_SHARED_BRIDGE_JS}
const rootEl = document.getElementById("root");
const modeBadge = document.getElementById("mode-badge");
const priceBadge = document.getElementById("price-badge");
const toastEl = document.getElementById("toast");

function showToast(msg) {{
  toastEl.textContent = msg;
  toastEl.classList.add("show");
  MCP_APP.reportSize();
}}

function catBadge(cat) {{
  const c = (cat || "GPU").toUpperCase();
  if (c === "TPU") return '<span class="badge info">Cloud TPU</span>';
  if (c === "CPU_MEM") return '<span class="badge warn">High-Mem CPU</span>';
  return '<span class="badge ok">NVIDIA GPU</span>';
}}

function fmtCostSub(bd) {{
  if (!bd) return "";
  const parts = [];
  if (bd.accelerator_hourly_usd > 0) parts.push("Accel $" + bd.accelerator_hourly_usd);
  if (bd.vcpu_hourly_usd > 0) parts.push("vCPU $" + bd.vcpu_hourly_usd);
  if (bd.ram_hourly_usd > 0) parts.push("RAM $" + bd.ram_hourly_usd);
  return parts.join(" + ");
}}

async function triggerPatch(zone, gpuType, machineType, count, model, hourlyUsd) {{
  const prompt =
    "Patch my open workspace Terraform / GKE / Ray / launch config to use Capacity Hunter's verified option: " +
    count + "x " + gpuType + " (" + machineType + ") in " + (zone || "best zone") +
    " via " + (model || "DWS_FLEX_START") + " (~$" + hourlyUsd + "/hr). Show the diff before any apply.";
  try {{
    await MCP_APP.sendMessage(prompt);
    showToast("Sent Patch My Repo instructions to chat!");
  }} catch (e) {{
    showToast("Could not message chat: " + e.message);
  }}
}}

async function triggerHunt(gpuType, gpuCount, model, geo) {{
  showToast("Running live GCP hunt for " + gpuCount + "x " + gpuType + "...");
  try {{
    const res = await MCP_APP.callTool("hunt_gpu_capacity", {{
      gpu_type: gpuType,
      gpu_count: Number(gpuCount) || 1,
      consumption_model: model || "ANY",
      geo_constraint: geo || "GLOBAL",
    }});
    render(MCP_APP.extractPayload(res));
    showToast("Live GCP hunt complete!");
  }} catch (e) {{
    showToast("Hunt error: " + e.message);
  }}
}}

async function triggerWatch(gpuType, gpuCount, geo) {{
  showToast("Starting $0 7-day autonomous hunt...");
  try {{
    const res = await MCP_APP.callTool("start_background_hunt", {{
      gpu_type: gpuType,
      gpu_count: Number(gpuCount) || 1,
      geo_constraint: geo || "GLOBAL",
      action_mode: "NOTIFY_AND_PROPOSE",
      duration_days: 7,
    }});
    const d = MCP_APP.extractPayload(res) || {{}};
    if (d.cloud_agent_required) {{
      showToast("Connect your 7-Day Cloud Agent first (ask chat to connect_cloud_agent).");
    }} else {{
      showToast("7-day watch started! Mission ID: " + (d.mission_id || (d.mission && d.mission.mission_id) || "active"));
    }}
  }} catch (e) {{
    showToast("Watch error: " + e.message);
  }}
}}

async function triggerPropose(zone, gpuType, gpuCount, model) {{
  showToast("Creating locked $0 proposal in " + zone + "...");
  try {{
    const res = await MCP_APP.callTool("propose_gpu_provisioning", {{
      zone,
      gpu_type: gpuType,
      gpu_count: Number(gpuCount) || 1,
      provisioning_model: model === "SPOT" || model === "ON_DEMAND" ? model : "DWS_FLEX_START",
    }});
    const d = MCP_APP.extractPayload(res) || {{}};
    if (d.cloud_agent_required) {{
      showToast("Connect your Cloud Agent to save $0 proposals.");
    }} else {{
      showToast("Created $0 proposal: " + (d.request_id || "saved"));
    }}
  }} catch (e) {{
    showToast("Proposal error: " + e.message);
  }}
}}

function renderRecommendations(data) {{
  modeBadge.textContent = "Architecture Advisor";
  const ws = data.workload_summary || {{}};
  const recs = data.recommendations || [];
  const src = recs[0] && recs[0].pricing_source === "live_cloud_billing_api" ? "Live Billing API" : "Regional SKU Model";
  priceBadge.textContent = src;

  let html = `<div class="banner"><strong>${{MCP_APP.esc(ws.vram_explanation || "Compute sizing summary")}}</strong><br/>Strategy: <span class="badge info">${{MCP_APP.esc(data.recommended_consumption_model)}}</span> — ${{MCP_APP.esc(data.strategy_rationale)}}</div>`;
  html += '<div class="grid">';
  recs.forEach((r, i) => {{
    const bd = r.cost_breakdown_ondemand || {{}};
    const topo = r.tpu_topology ? ` · Topology ${{MCP_APP.esc(r.tpu_topology)}}` : "";
    const budgetCls = r.within_budget_spot ? "ok" : "warn";
    const budgetLbl = r.within_budget_spot ? "Fits Budget" : "Over Cap";
    html += `<div class="card">
      <div class="card-top">
        <div>
          <div class="card-title">${{i + 1}}. ${{MCP_APP.esc(r.gpu_count)}}x ${{MCP_APP.esc(r.display_name)}} ${{catBadge(r.resource_category)}}</div>
          <div class="meta">Shape: <code>${{MCP_APP.esc(r.machine_type)}}</code>${{topo}} · ${{MCP_APP.esc(r.total_vram_gb)}}GB VRAM/RAM · <span class="badge ${{budgetCls}}">${{budgetLbl}}</span></div>
        </div>
        <div class="price">
          $${{MCP_APP.esc(r.est_ondemand_hourly_usd)}}/hr OD · $${{MCP_APP.esc(r.est_spot_hourly_usd)}}/hr Spot
          <div class="price-sub">${{MCP_APP.esc(fmtCostSub(bd))}}</div>
        </div>
      </div>
      <div class="actions">
        <button class="primary" data-act="hunt" data-gpu="${{MCP_APP.esc(r.gpu_type)}}" data-cnt="${{MCP_APP.esc(r.gpu_count)}}" data-model="${{MCP_APP.esc(data.recommended_consumption_model)}}" data-geo="${{MCP_APP.esc(ws.geo_constraint || 'GLOBAL')}}">Hunt Live Zones</button>
        <button data-act="watch" data-gpu="${{MCP_APP.esc(r.gpu_type)}}" data-cnt="${{MCP_APP.esc(r.gpu_count)}}" data-geo="${{MCP_APP.esc(ws.geo_constraint || 'GLOBAL')}}">Watch 7 Days ($0)</button>
        <button data-act="patch" data-zone="${{MCP_APP.esc(ws.representative_region || 'europe-west4')}}-a" data-gpu="${{MCP_APP.esc(r.gpu_type)}}" data-mt="${{MCP_APP.esc(r.machine_type)}}" data-cnt="${{MCP_APP.esc(r.gpu_count)}}" data-model="${{MCP_APP.esc(data.recommended_consumption_model)}}" data-hr="${{MCP_APP.esc(r.est_dws_flex_hourly_usd || r.est_ondemand_hourly_usd)}}">Patch My Repo &rarr;</button>
      </div>
    </div>`;
  }});
  html += '</div>';
  rootEl.innerHTML = html;
}}

function renderHunt(data) {{
  modeBadge.textContent = "Live GCP Hunt";
  const opts = (data.top_options || []).slice(0, 6);
  const src = opts[0] && opts[0].cost_breakdown && opts[0].cost_breakdown.pricing_source === "live_cloud_billing_api" ? "Live Billing API" : "Regional SKU Model";
  priceBadge.textContent = src;

  let html = `<div class="banner">${{MCP_APP.esc(data.diagnosis || "Live GCP capacity hunt results")}}</div>`;
  if (!opts.length) {{
    html += '<div class="empty">No matching zones returned. Try expanding region or enabling fallbacks.</div>';
  }} else {{
    html += '<div class="grid">';
    opts.forEach((o) => {{
      const sCls = o.score >= 80 ? "ok" : (o.score >= 50 ? "warn" : "err");
      const spotStr = o.spot_obtainability != null ? ` · Spot ${{Math.round(o.spot_obtainability * 100)}}%` : "";
      const topoStr = o.tpu_topology ? ` · Topo ${{MCP_APP.esc(o.tpu_topology)}}` : "";
      html += `<div class="card">
        <div class="card-top">
          <div>
            <div class="card-title">${{MCP_APP.esc(o.zone)}} — ${{MCP_APP.esc(o.total_gpus)}}x ${{MCP_APP.esc(o.gpu_display || o.gpu_type)}} ${{catBadge(o.resource_category)}}</div>
            <div class="meta"><code>${{MCP_APP.esc(o.machine_type)}}</code>${{topoStr}} · <span class="badge ${{sCls}}">Score ${{MCP_APP.esc(o.score)}}</span> · ${{MCP_APP.esc(o.consumption_path)}} · Free OD:${{MCP_APP.esc(o.quota_od_free)}} / Spot:${{MCP_APP.esc(o.quota_spot_free)}}${{spotStr}}</div>
          </div>
          <div class="price">
            $${{MCP_APP.esc(o.est_hourly_usd)}}/hr
            <div class="price-sub">${{MCP_APP.esc(fmtCostSub(o.cost_breakdown))}}</div>
          </div>
        </div>
        <div class="actions">
          <button class="primary" data-act="patch" data-zone="${{MCP_APP.esc(o.zone)}}" data-gpu="${{MCP_APP.esc(o.gpu_type)}}" data-mt="${{MCP_APP.esc(o.machine_type)}}" data-cnt="${{MCP_APP.esc(o.total_gpus)}}" data-model="${{MCP_APP.esc(o.consumption_path)}}" data-hr="${{MCP_APP.esc(o.est_hourly_usd)}}">Patch My Repo &rarr;</button>
          <button data-act="propose" data-zone="${{MCP_APP.esc(o.zone)}}" data-gpu="${{MCP_APP.esc(o.gpu_type)}}" data-cnt="${{MCP_APP.esc(o.total_gpus)}}" data-model="${{MCP_APP.esc(o.consumption_path)}}">Create $0 Proposal</button>
          <button data-act="watch" data-gpu="${{MCP_APP.esc(o.gpu_type)}}" data-cnt="${{MCP_APP.esc(o.total_gpus)}}" data-geo="${{MCP_APP.esc((data.requested && data.requested.geo_constraint) || 'GLOBAL')}}">Watch 7 Days ($0)</button>
        </div>
      </div>`;
    }});
    html += '</div>';
  }}
  rootEl.innerHTML = html;
}}

function renderBlocker(data) {{
  modeBadge.textContent = "Blocker Diagnostics";
  const cls = data.blocker_type === "QUOTA_EXHAUSTED" ? "err" : "warn";
  const qm = data.quota_metrics || {{}};
  let html = `<div class="banner ${{cls}}"><strong>${{MCP_APP.esc(data.blocker_type)}}</strong>: ${{MCP_APP.esc(data.summary)}}</div>`;
  if (qm.console_od_quota_url) {{
    html += `<div class="actions" style="margin-bottom:10px;">
      <button class="primary" data-act="open" data-url="${{MCP_APP.esc(qm.console_od_quota_url)}}">Open GCP Quotas (${{MCP_APP.esc(qm.on_demand_metric)}})</button>
    </div>`;
  }}
  const fbs = data.fallback_gpus || [];
  if (fbs.length) {{
    html += '<div class="section-lbl">Fallback Compute Families</div><div class="grid">';
    fbs.forEach((fb) => {{
      html += `<div class="card">
        <div class="card-top">
          <div>
            <div class="card-title">${{MCP_APP.esc(fb.display_name)}}</div>
            <div class="meta"><code>${{MCP_APP.esc(fb.machine_type)}}</code> · Quota: <code>${{MCP_APP.esc(fb.od_quota_metric)}}</code></div>
          </div>
          <div class="price">$${{MCP_APP.esc(fb.est_ondemand_hourly_usd)}}/hr OD · $${{MCP_APP.esc(fb.est_spot_hourly_usd)}}/hr Spot</div>
        </div>
        <div class="actions">
          <button class="primary" data-act="hunt" data-gpu="${{MCP_APP.esc(fb.gpu_type)}}" data-cnt="${{MCP_APP.esc((data.requested_shape && data.requested_shape.total_gpus) || 8)}}" data-model="ANY" data-geo="GLOBAL">Hunt Fallback Now</button>
          <button data-act="watch" data-gpu="${{MCP_APP.esc(fb.gpu_type)}}" data-cnt="${{MCP_APP.esc((data.requested_shape && data.requested_shape.total_gpus) || 8)}}" data-geo="GLOBAL">Watch 7 Days ($0)</button>
        </div>
      </div>`;
    }});
    html += '</div>';
  }}
  rootEl.innerHTML = html;
}}

function render(data) {{
  if (!data || typeof data !== "object") {{
    rootEl.innerHTML = '<div class="empty">No structured capacity data received.</div>';
    MCP_APP.reportSize();
    return;
  }}
  if (data.error) {{
    rootEl.innerHTML = `<div class="banner err">${{MCP_APP.esc(data.error)}}</div>`;
  }} else if (Array.isArray(data.recommendations)) {{
    renderRecommendations(data);
  }} else if (Array.isArray(data.top_options)) {{
    renderHunt(data);
  }} else if (data.blocker_type) {{
    renderBlocker(data);
  }} else {{
    rootEl.innerHTML = `<div class="banner">${{MCP_APP.esc(data.message || JSON.stringify(data).slice(0, 300))}}</div>`;
  }}
  MCP_APP.reportSize();
}}

rootEl.addEventListener("click", (ev) => {{
  const btn = ev.target.closest("button[data-act]");
  if (!btn) return;
  const act = btn.dataset.act;
  if (act === "patch") triggerPatch(btn.dataset.zone, btn.dataset.gpu, btn.dataset.mt, btn.dataset.cnt, btn.dataset.model, btn.dataset.hr);
  else if (act === "hunt") triggerHunt(btn.dataset.gpu, btn.dataset.cnt, btn.dataset.model, btn.dataset.geo);
  else if (act === "watch") triggerWatch(btn.dataset.gpu, btn.dataset.cnt, btn.dataset.geo);
  else if (act === "propose") triggerPropose(btn.dataset.zone, btn.dataset.gpu, btn.dataset.cnt, btn.dataset.model);
  else if (act === "open") MCP_APP.openLink(btn.dataset.url).catch((e) => showToast(e.message));
}});

MCP_APP.on("ui/notifications/tool-result", (res) => render(MCP_APP.extractPayload(res)));
MCP_APP.init("capacity-hunter-scorecard");
</script>
</body>
</html>"""


def build_missions_app_html() -> str:
    """Interactive 7-Day Missions, Vertex AI Pivot Advisories & Proposals MCP App."""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Capacity Hunter Missions & Proposals</title>
<style>{_SHARED_CSS}</style>
</head>
<body>
<div class="shell">
  <div class="hdr">
    <div class="title"><span>7-Day Autonomous Hunts & Proposals</span><span id="status-badge" class="badge info">Live</span></div>
    <button id="refresh-btn">Refresh</button>
  </div>
  <div id="root"><div class="empty">Loading active missions...</div></div>
  <div id="toast" class="toast"></div>
</div>
<script>{_SHARED_BRIDGE_JS}
const rootEl = document.getElementById("root");
const statusBadge = document.getElementById("status-badge");
const toastEl = document.getElementById("toast");

function showToast(msg) {{
  toastEl.textContent = msg;
  toastEl.classList.add("show");
  MCP_APP.reportSize();
}}

function stateCls(st) {{
  const s = (st || "").toUpperCase();
  if (s === "MATCH_FOUND" || s === "PROVISIONED" || s === "COMPLETED") return "ok";
  if (s === "ACTIVE" || s === "PROVISIONING" || s === "AWAITING_APPROVAL") return "info";
  if (s === "PAUSED") return "warn";
  return "err";
}}

function renderAiBox(ai, missionId) {{
  if (!ai) return "";
  const pivots = (ai.recommended_pivots || []).slice(0, 2);
  let pHtml = "";
  pivots.forEach((p) => {{
    pHtml += `<div style="margin-top:6px;display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">
      <span>&bull; <strong>${{MCP_APP.esc(p.title || p.gpu_type)}}</strong> ($${{MCP_APP.esc(p.est_hourly_usd)}}/hr) — ${{MCP_APP.esc(p.why || "")}}</span>
      <button data-act="pivot" data-gpu="${{MCP_APP.esc(p.gpu_type)}}" data-cnt="${{MCP_APP.esc(p.gpu_count || 8)}}" data-zone="${{MCP_APP.esc(p.zone || '')}}" data-model="${{MCP_APP.esc(p.consumption_model || 'ANY')}}">Pivot Hunt &rarr;</button>
    </div>`;
  }});
  return `<div class="banner warn" style="margin-top:8px;margin-bottom:0;">
    <strong>AI Advisor (${{MCP_APP.esc(ai.advisor_source || 'Vertex AI')}}) — ${{MCP_APP.esc(ai.root_cause || 'ADVISORY')}}:</strong>
    ${{MCP_APP.esc(ai.diagnosis || ai.headline || '')}}
    ${{pHtml}}
  </div>`;
}}

function render(data) {{
  if (!data || typeof data !== "object") {{
    rootEl.innerHTML = '<div class="empty">No data yet.</div>';
    MCP_APP.reportSize();
    return;
  }}
  if (data.cloud_agent_required) {{
    statusBadge.textContent = "Local Mode";
    rootEl.innerHTML = `<div class="banner warn">${{MCP_APP.esc(data.message)}}</div>`;
    MCP_APP.reportSize();
    return;
  }}
  if (data.error) {{
    rootEl.innerHTML = `<div class="banner err">${{MCP_APP.esc(data.error)}}</div>`;
    MCP_APP.reportSize();
    return;
  }}

  // Single AI analysis result
  if (data.ai_escalation && !Array.isArray(data.missions)) {{
    statusBadge.textContent = "Vertex AI Advisor";
    rootEl.innerHTML = renderAiBox(data.ai_escalation, data.mission_id || "");
    MCP_APP.reportSize();
    return;
  }}

  let html = "";
  const missions = data.missions || [];
  const requests = data.requests || [];

  if (missions.length) {{
    statusBadge.textContent = missions.length + " Mission(s)";
    html += '<div class="section-lbl">Autonomous Background Hunts</div><div class="grid">';
    missions.slice(0, 6).forEach((m) => {{
      const st = (m.status || "ACTIVE").toUpperCase();
      const mid = m.mission_id || "";
      html += `<div class="card">
        <div class="card-top">
          <div>
            <div class="card-title">${{MCP_APP.esc(m.gpu_count)}}x ${{MCP_APP.esc(m.gpu_type)}} (${{MCP_APP.esc(m.geo_constraint || 'GLOBAL')}}) <span class="badge ${{stateCls(st)}}">${{MCP_APP.esc(st)}}</span></div>
            <div class="meta">Mode: ${{MCP_APP.esc(m.action_mode || 'NOTIFY_AND_PROPOSE')}} · Checks: ${{MCP_APP.esc(m.attempt_count || 0)}} · ${{MCP_APP.esc(m.last_summary || '')}}</div>
          </div>
        </div>
        ${{renderAiBox(m.ai_escalation, mid)}}
        <div class="actions">
          ${{st === "ACTIVE" ? `<button class="primary" data-act="run-now" data-id="${{MCP_APP.esc(mid)}}">Check Now</button>` : ""}}
          <button data-act="ai-advise" data-id="${{MCP_APP.esc(mid)}}">Ask AI Advisor</button>
          ${{st === "ACTIVE" ? `<button data-act="pause" data-id="${{MCP_APP.esc(mid)}}">Pause</button>` : ""}}
          ${{st === "PAUSED" ? `<button data-act="resume" data-id="${{MCP_APP.esc(mid)}}">Resume</button>` : ""}}
        </div>
      </div>`;
    }});
    html += '</div>';
  }}

  if (requests.length) {{
    statusBadge.textContent = requests.length + " Proposal(s)";
    html += '<div class="section-lbl">Provisioning Proposals & Resources</div><div class="grid">';
    requests.slice(0, 6).forEach((r) => {{
      const st = (r.status || "AWAITING_APPROVAL").toUpperCase();
      html += `<div class="card">
        <div class="card-top">
          <div>
            <div class="card-title">${{MCP_APP.esc(r.gpu_count)}}x ${{MCP_APP.esc(r.gpu_type)}} in ${{MCP_APP.esc(r.zone)}} <span class="badge ${{stateCls(st)}}">${{MCP_APP.esc(st)}}</span></div>
            <div class="meta"><code>${{MCP_APP.esc(r.machine_type || '')}}</code> · ${{MCP_APP.esc(r.provisioning_model)}} · ID: <code>${{MCP_APP.esc(r.request_id)}}</code></div>
          </div>
          <div class="price">$${{MCP_APP.esc(r.est_hourly_usd ?? '?')}}/hr</div>
        </div>
        <div class="actions">
          <button data-act="review-req" data-id="${{MCP_APP.esc(r.request_id)}}" data-zone="${{MCP_APP.esc(r.zone)}}" data-gpu="${{MCP_APP.esc(r.gpu_type)}}" data-hr="${{MCP_APP.esc(r.est_hourly_usd ?? '?')}}">Review in Chat &rarr;</button>
        </div>
      </div>`;
    }});
    html += '</div>';
  }}

  if (!html) {{
    html = '<div class="empty">No active background hunts or proposals yet. Ask chat to start a $0 7-day hunt!</div>';
  }}
  rootEl.innerHTML = html;
  MCP_APP.reportSize();
}}

async function refreshMissions() {{
  try {{
    const res = await MCP_APP.callTool("list_background_hunts", {{}});
    render(MCP_APP.extractPayload(res));
  }} catch (e) {{
    showToast("Refresh failed: " + e.message);
  }}
}}

document.getElementById("refresh-btn").addEventListener("click", refreshMissions);

rootEl.addEventListener("click", async (ev) => {{
  const btn = ev.target.closest("button[data-act]");
  if (!btn) return;
  const act = btn.dataset.act;
  const id = btn.dataset.id;
  try {{
    if (act === "run-now") {{
      showToast("Running immediate GCP capacity check...");
      await MCP_APP.callTool("run_background_hunt_now", {{ mission_id: id }});
      await refreshMissions();
      showToast("Check complete!");
    }} else if (act === "ai-advise") {{
      showToast("Asking Vertex AI Gemini Advisor for pivot options...");
      const res = await MCP_APP.callTool("analyze_mission_with_ai", {{ mission_id: id, notify_channels: false }});
      render(MCP_APP.extractPayload(res));
      showToast("AI pivot diagnosis ready!");
    }} else if (act === "pause" || act === "resume") {{
      await MCP_APP.callTool("update_background_hunt", {{ mission_id: id, action: act.toUpperCase() }});
      await refreshMissions();
      showToast("Mission " + act + "d.");
    }} else if (act === "pivot") {{
      await MCP_APP.sendMessage(
        "Pivot my Capacity Hunter search to " + btn.dataset.cnt + "x " + btn.dataset.gpu +
        " in " + (btn.dataset.zone || "best available zone") + " (" + btn.dataset.model +
        ") — check live availability and start a $0 7-day watch if needed."
      );
      showToast("Sent pivot request to chat!");
    }} else if (act === "review-req") {{
      await MCP_APP.sendMessage(
        "Show me the details and cost breakdown for provisioning proposal " + id +
        " (" + btn.dataset.gpu + " in " + btn.dataset.zone + ", ~$" + btn.dataset.hr + "/hr) so I can decide whether to approve or decline."
      );
      showToast("Sent proposal review request to chat!");
    }}
  }} catch (e) {{
    showToast("Action failed: " + e.message);
  }}
}});

MCP_APP.on("ui/notifications/tool-result", (res) => render(MCP_APP.extractPayload(res)));
MCP_APP.init("capacity-hunter-missions");
</script>
</body>
</html>"""


MCP_APP_RESOURCES: dict[str, dict[str, Any]] = {
    SCORECARD_APP_URI: {
        "uri": SCORECARD_APP_URI,
        "name": "Capacity Hunter Scorecard",
        "description": "Interactive GPU/TPU/CPU sizing, live zone scoring, full vCPU+RAM cost breakdown, and 1-click Patch My Repo card.",
        "mimeType": MCP_APP_MIME_TYPE,
        "meta": RESOURCE_META,
        "builder": build_scorecard_app_html,
    },
    MISSIONS_APP_URI: {
        "uri": MISSIONS_APP_URI,
        "name": "Capacity Hunter Missions & Proposals",
        "description": "Interactive 7-day autonomous hunts, Vertex AI Gemini pivot advisories, and $0 proposals card.",
        "mimeType": MCP_APP_MIME_TYPE,
        "meta": RESOURCE_META,
        "builder": build_missions_app_html,
    },
}
