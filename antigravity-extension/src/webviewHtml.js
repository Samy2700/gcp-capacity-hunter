"use strict";

const crypto = require("crypto");

function getNonce() {
  return crypto.randomBytes(16).toString("hex");
}

function buildWebviewHtml(nonce = getNonce()) {
  return `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-${nonce}';" />
  <title>Capacity Hunter</title>
  <style>
    :root {
      --bg: var(--vscode-sideBar-background, #181a1f);
      --fg: var(--vscode-foreground, #e5e7eb);
      --muted: var(--vscode-descriptionForeground, #9ca3af);
      --card: var(--vscode-editorWidget-background, #20232a);
      --border: var(--vscode-panel-border, rgba(128,128,128,0.25));
      --accent: var(--vscode-button-background, #2563eb);
      --accent-fg: var(--vscode-button-foreground, #ffffff);
      --accent-hover: var(--vscode-button-hoverBackground, #1d4ed8);
      --input-bg: var(--vscode-input-background, #111318);
      --input-fg: var(--vscode-input-foreground, #e5e7eb);
      --input-border: var(--vscode-input-border, rgba(128,128,128,0.35));
      --ok: #22c55e;
      --warn: #f59e0b;
      --err: #ef4444;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 10px;
      background: var(--bg);
      color: var(--fg);
      font-family: var(--vscode-font-family, -apple-system, BlinkMacSystemFont, sans-serif);
      font-size: var(--vscode-font-size, 12.5px);
      line-height: 1.45;
    }
    .hdr {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding-bottom: 8px;
      border-bottom: 1px solid var(--border);
      margin-bottom: 10px;
    }
    .hdr-title { font-weight: 700; font-size: 13px; display: flex; align-items: center; gap: 6px; }
    .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); display: inline-block; }
    .dot.ok { background: var(--ok); }
    .badge {
      font-size: 10.5px;
      font-weight: 600;
      padding: 2px 7px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--card);
      color: var(--fg);
      white-space: nowrap;
    }
    .badge.ok { border-color: rgba(34,197,94,0.45); color: #4ade80; }
    .badge.warn { border-color: rgba(245,158,11,0.45); color: #fbbf24; }
    .badge.err { border-color: rgba(239,68,68,0.45); color: #f87171; }
    .tabs {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 4px;
      margin-bottom: 10px;
    }
    .tab {
      border: 1px solid var(--border);
      background: transparent;
      color: var(--muted);
      padding: 6px 4px;
      border-radius: 6px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
      text-align: center;
    }
    .tab.active {
      background: var(--accent);
      color: var(--accent-fg);
      border-color: var(--accent);
    }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px;
      margin-bottom: 8px;
    }
    .card-title { font-weight: 700; font-size: 12.5px; margin-bottom: 4px; display: flex; justify-content: space-between; align-items: center; gap: 6px; }
    .muted { color: var(--muted); font-size: 11.5px; }
    .row { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; margin-top: 6px; }
    .grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; margin-top: 6px; }
    label { display: block; font-size: 11px; color: var(--muted); margin: 6px 0 2px; font-weight: 600; }
    input, select {
      width: 100%;
      padding: 6px 8px;
      border-radius: 5px;
      border: 1px solid var(--input-border);
      background: var(--input-bg);
      color: var(--input-fg);
      font-size: 12px;
      font-family: inherit;
    }
    button {
      padding: 6px 10px;
      border-radius: 5px;
      border: 1px solid var(--border);
      background: var(--card);
      color: var(--fg);
      font-size: 11.5px;
      font-weight: 600;
      cursor: pointer;
    }
    button.primary { background: var(--accent); color: var(--accent-fg); border-color: var(--accent); }
    button.primary:hover { background: var(--accent-hover); }
    button.danger { border-color: rgba(239,68,68,0.5); color: #f87171; }
    button.sm { padding: 3px 7px; font-size: 11px; }
    button:disabled { opacity: 0.55; cursor: default; }
    .banner {
      padding: 8px 10px;
      border-radius: 6px;
      font-size: 11.5px;
      margin-bottom: 8px;
      border: 1px solid var(--border);
      background: var(--card);
    }
    .banner.err { border-color: rgba(239,68,68,0.55); color: #fca5a5; }
    .banner.ok { border-color: rgba(34,197,94,0.45); color: #86efac; }
    .kv { display: flex; justify-content: space-between; font-size: 11.5px; padding: 3px 0; border-bottom: 1px dashed var(--border); gap: 8px; }
    .kv:last-child { border-bottom: none; }
    .ai-box {
      margin-top: 6px;
      padding: 8px;
      border-radius: 6px;
      border: 1px solid rgba(99,102,241,0.45);
      background: rgba(99,102,241,0.08);
      font-size: 11.5px;
    }
    .hidden { display: none !important; }
    .check-row { display: flex; align-items: center; gap: 6px; margin-top: 8px; font-size: 11.5px; }
    .check-row input[type="checkbox"] { width: auto; }
    .mono { font-family: var(--vscode-editor-font-family, monospace); font-size: 11px; word-break: break-all; }
  </style>
</head>
<body>
  <div class="hdr">
    <div class="hdr-title">
      <span id="statusDot" class="dot"></span>
      <span>Capacity Hunter</span>
    </div>
    <div style="display:flex;gap:4px;align-items:center;">
      <span id="roleBadge" class="badge hidden"></span>
      <button id="refreshBtn" class="sm hidden" data-action="refresh" title="Refresh">Refresh</button>
    </div>
  </div>

  <div id="banner" class="banner hidden"></div>

  <!-- DISCONNECTED / CONNECT VIEW -->
  <div id="connectView">
    <div class="card">
      <div class="card-title"><span>Connect to Enterprise Cloud Agent</span></div>
      <div class="muted">Zero Python or gcloud needed locally. Credentials are stored in your encrypted OS Keychain.</div>

      <label for="gatewayUrl">Deployed Gateway / Cloud Run URL</label>
      <input id="gatewayUrl" type="url" placeholder="https://capacity-hunter-gw-xxxx.ew.gateway.dev" />

      <label for="authMode">Authentication Mode</label>
      <select id="authMode">
        <option value="passcode">Connector Access Code (Email + Code)</option>
        <option value="oauth_sso">Corporate SSO (Google / Okta OAuth 2.1)</option>
      </select>

      <div id="passcodeFields">
        <label for="ownerEmail">Authorized Email</label>
        <input id="ownerEmail" type="email" placeholder="you@company.com" />
        <label for="accessCode">Connector Access Code</label>
        <input id="accessCode" type="password" placeholder="Paste access code from deploy.sh" />
      </div>

      <div class="check-row">
        <input id="autoSyncMcp" type="checkbox" checked />
        <span>Auto-configure Remote MCP (<code>/mcp</code>) in Antigravity</span>
      </div>

      <div class="row" style="margin-top:10px;">
        <button id="connectBtn" class="primary" data-action="connect" style="width:100%;">Connect</button>
      </div>
    </div>
  </div>

  <!-- CONNECTED VIEW -->
  <div id="mainView" class="hidden">
    <div class="tabs">
      <button class="tab active" data-tab="missions">Missions</button>
      <button class="tab" data-tab="proposals">Proposals</button>
      <button class="tab" data-tab="hunt">Quick Hunt</button>
      <button class="tab" data-tab="governance">Governance</button>
    </div>

    <!-- TAB 1: MISSIONS -->
    <div id="tab-missions">
      <div class="row" style="justify-content:space-between;margin-top:0;margin-bottom:8px;">
        <span id="missionsSummary" class="muted">Loading missions...</span>
        <button class="sm primary" data-action="toggle-new-mission">+ New 7-Day Hunt</button>
      </div>

      <div id="newMissionCard" class="card hidden">
        <div class="card-title"><span>Launch $0 Background Hunt</span></div>
        <label for="nmGpu">Accelerator / Shape</label>
        <select id="nmGpu">
          <option value="nvidia-h100-80gb">NVIDIA H100 80GB</option>
          <option value="nvidia-h200-141gb">NVIDIA H200 141GB</option>
          <option value="nvidia-b200">NVIDIA B200</option>
          <option value="nvidia-a100-80gb">NVIDIA A100 80GB</option>
          <option value="nvidia-l4">NVIDIA L4</option>
          <option value="tpu-v6e-trillium">Cloud TPU v6e Trillium</option>
          <option value="tpu-v5e">Cloud TPU v5e</option>
          <option value="tpu-v5p">Cloud TPU v5p</option>
          <option value="c4-highmem-96">C4 HighMem 96 (768GB RAM)</option>
        </select>
        <div class="grid2">
          <div>
            <label for="nmCount">Count</label>
            <input id="nmCount" type="number" min="1" max="64" value="8" />
          </div>
          <div>
            <label for="nmGeo">Region</label>
            <select id="nmGeo">
              <option value="EU">EU</option>
              <option value="US">US</option>
              <option value="APAC">APAC</option>
              <option value="GLOBAL">GLOBAL</option>
            </select>
          </div>
        </div>
        <label for="nmProjects">Multi-Project IDs (optional, comma-separated or ALL)</label>
        <input id="nmProjects" type="text" placeholder="Leave blank for default project, or ALL" />
        <div class="row">
          <button class="primary sm" data-action="start-mission">Start 7-Day Watch ($0)</button>
          <button class="sm" data-action="toggle-new-mission">Cancel</button>
        </div>
      </div>

      <div id="missionsList"></div>
    </div>

    <!-- TAB 2: PROPOSALS -->
    <div id="tab-proposals" class="hidden">
      <div id="proposalsSummary" class="muted" style="margin-bottom:8px;">Loading proposals...</div>
      <div id="proposalsList"></div>
    </div>

    <!-- TAB 3: QUICK HUNT -->
    <div id="tab-hunt" class="hidden">
      <div class="card">
        <div class="card-title"><span>Live Capacity & CUD Hunt</span></div>
        <label for="qhGpu">GPU / Cloud TPU / Large CPU</label>
        <select id="qhGpu">
          <option value="tpu-v6e-trillium">Cloud TPU v6e Trillium (32GB HBM/chip)</option>
          <option value="tpu-v5e">Cloud TPU v5e</option>
          <option value="tpu-v5p">Cloud TPU v5p</option>
          <option value="nvidia-h100-80gb">NVIDIA H100 80GB</option>
          <option value="nvidia-h200-141gb">NVIDIA H200 141GB</option>
          <option value="nvidia-b200">NVIDIA B200</option>
          <option value="nvidia-a100-80gb">NVIDIA A100 80GB</option>
          <option value="nvidia-l4">NVIDIA L4</option>
          <option value="c4-highmem-96">C4 HighMem 96 (768GB RAM)</option>
          <option value="m3-ultramem-128">M3 UltraMem 128 (3.9TB RAM)</option>
        </select>
        <div class="grid2">
          <div>
            <label for="qhCount">Count</label>
            <input id="qhCount" type="number" min="1" max="64" value="8" />
          </div>
          <div>
            <label for="qhGeo">Region</label>
            <select id="qhGeo">
              <option value="EU">EU</option>
              <option value="US">US</option>
              <option value="APAC">APAC</option>
              <option value="GLOBAL">GLOBAL</option>
            </select>
          </div>
        </div>
        <label for="qhProjects">Project IDs (optional: proj-a,proj-b or ALL)</label>
        <input id="qhProjects" type="text" placeholder="Default deployed project" />
        <div class="row">
          <button id="runHuntBtn" class="primary" data-action="run-hunt" style="width:100%;">Run Live Hunt</button>
        </div>
      </div>
      <div id="huntResults"></div>
    </div>

    <!-- TAB 4: GOVERNANCE & ALERTS -->
    <div id="tab-governance" class="hidden">
      <div id="govCard" class="card">
        <div class="card-title"><span>Enterprise Governance & FinOps</span></div>
        <div id="govBody" class="muted">Loading governance telemetry...</div>
      </div>

      <div class="card">
        <div class="card-title"><span>Slack / Teams / Google Chat Alerts</span></div>
        <div id="channelsSummary" class="muted" style="margin-bottom:6px;"></div>
        <label for="webhookInput">Incoming Webhook URL (auto-detects Slack, Teams, Google Chat)</label>
        <input id="webhookInput" type="url" placeholder="https://hooks.slack.com/services/... or Teams URL" />
        <div class="row">
          <button class="primary sm" data-action="save-webhook">Connect & Send Test</button>
        </div>
      </div>

      <div class="card">
        <div class="card-title"><span>Antigravity Integration</span></div>
        <div class="row">
          <button class="sm primary" data-action="sync-mcp">Sync Remote MCP</button>
          <button class="sm" data-action="install-skill">Install Workspace Skill</button>
        </div>
        <div class="row">
          <button class="sm" data-action="open-dashboard">Open Full Web Dashboard</button>
          <button class="sm danger" data-action="disconnect">Disconnect</button>
        </div>
      </div>
    </div>
  </div>

  <script nonce="${nonce}">
    (function () {
      const vscode = acquireVsCodeApi();
      const state = {
        connected: false,
        activeTab: "missions",
        me: null,
        governance: null,
        missions: [],
        requests: [],
        huntResult: null,
      };

      function esc(val) {
        return String(val == null ? "" : val)
          .replace(/&/g, "&amp;")
          .replace(/</g, "&lt;")
          .replace(/>/g, "&gt;")
          .replace(/"/g, "&quot;")
          .replace(/'/g, "&#39;");
      }

      function showBanner(msg, kind) {
        const el = document.getElementById("banner");
        if (!msg) {
          el.className = "banner hidden";
          el.textContent = "";
          return;
        }
        el.className = "banner " + (kind || "");
        el.textContent = msg;
      }

      function switchTab(tab) {
        state.activeTab = tab;
        document.querySelectorAll(".tab").forEach((b) => {
          b.classList.toggle("active", b.dataset.tab === tab);
        });
        ["missions", "proposals", "hunt", "governance"].forEach((t) => {
          document.getElementById("tab-" + t).classList.toggle("hidden", t !== tab);
        });
      }

      function renderMissions() {
        const list = document.getElementById("missionsList");
        const sum = document.getElementById("missionsSummary");
        const activeCount = state.missions.filter((m) => m.status === "ACTIVE").length;
        sum.textContent = state.missions.length + " mission(s) · " + activeCount + " active";
        if (!state.missions.length) {
          list.innerHTML = '<div class="card muted">No background hunts yet. Click "+ New 7-Day Hunt" or ask Antigravity Chat.</div>';
          return;
        }
        list.innerHTML = state.missions.map((m) => {
          const st = String(m.status || "ACTIVE");
          const cls = st === "COMPLETED" || st === "MATCH_FOUND" ? "ok" : (st === "FAILED" ? "err" : "warn");
          const ai = m.ai_escalation || null;
          let aiHtml = "";
          if (ai && ai.diagnosis) {
            const pivots = (ai.recommended_pivots || []).slice(0, 2).map((p) =>
              "<li><strong>" + esc(p.title || p.gpu_type) + "</strong> (~$" + esc(p.est_hourly_usd) + "/hr)</li>"
            ).join("");
            aiHtml = '<div class="ai-box"><strong>AI Advisor (' + esc(ai.advisor_source || "vertex_ai") + '):</strong> ' +
              esc(ai.headline || "") + '<div style="margin-top:3px;">' + esc(ai.diagnosis) + '</div>' +
              (pivots ? '<ul style="margin:4px 0 0 16px;padding:0;">' + pivots + '</ul>' : '') + '</div>';
          }
          const isActive = st === "ACTIVE";
          return '<div class="card">' +
            '<div class="card-title"><span>' + esc(m.gpu_count) + 'x ' + esc(m.gpu_type) + ' (' + esc(m.geo_constraint) + ')</span>' +
            '<span class="badge ' + cls + '">' + esc(st) + '</span></div>' +
            '<div class="muted">' + esc(m.last_summary || "Scheduled every 5m") + '</div>' +
            '<div class="muted" style="margin-top:3px;">Checks: ' + esc(m.attempt_count || 0) + ' · Mode: ' + esc(m.action_mode) + '</div>' +
            aiHtml +
            '<div class="row">' +
            (isActive ? '<button class="sm primary" data-action="run-mission" data-id="' + esc(m.mission_id) + '">Run Now</button>' : '') +
            '<button class="sm" data-action="ai-advise" data-id="' + esc(m.mission_id) + '">Ask Vertex AI</button>' +
            (isActive
              ? '<button class="sm" data-action="mission-action" data-verb="PAUSE" data-id="' + esc(m.mission_id) + '">Pause</button>'
              : (st === "PAUSED" ? '<button class="sm" data-action="mission-action" data-verb="RESUME" data-id="' + esc(m.mission_id) + '">Resume</button>' : '')) +
            (st !== "CANCELLED" && st !== "COMPLETED"
              ? '<button class="sm danger" data-action="mission-action" data-verb="CANCEL" data-id="' + esc(m.mission_id) + '">Cancel</button>'
              : '') +
            '</div></div>';
        }).join("");
      }

      function renderProposals() {
        const list = document.getElementById("proposalsList");
        const sum = document.getElementById("proposalsSummary");
        const pending = state.requests.filter((r) => r.status === "AWAITING_APPROVAL").length;
        const live = state.requests.filter((r) => r.status === "PROVISIONED" || r.status === "PROVISIONING").length;
        sum.textContent = pending + " awaiting approval · " + live + " live provisioned";
        if (!state.requests.length) {
          list.innerHTML = '<div class="card muted">No proposals yet. Run a Quick Hunt or ask Antigravity Chat to create a $0 proposal.</div>';
          return;
        }
        list.innerHTML = state.requests.map((r) => {
          const st = String(r.status || "");
          const cls = st === "PROVISIONED" ? "ok" : (st === "FAILED" || st === "DECLINED" ? "err" : "warn");
          return '<div class="card">' +
            '<div class="card-title"><span>' + esc(r.gpu_count) + 'x ' + esc(r.gpu_type) + ' · ' + esc(r.zone) + '</span>' +
            '<span class="badge ' + cls + '">' + esc(st) + '</span></div>' +
            '<div class="muted">' + esc(r.resource_kind || "VM_INSTANCE") + ' · ' + esc(r.machine_type) + ' · $' + esc(Number(r.est_hourly_usd || 0).toFixed(2)) + '/hr</div>' +
            '<div class="mono muted" style="margin-top:2px;">' + esc(r.gcp_resource_name || r.request_id) + '</div>' +
            (r.error ? '<div class="muted" style="color:#f87171;margin-top:3px;">' + esc(r.error) + '</div>' : '') +
            '<div class="row">' +
            (st === "AWAITING_APPROVAL"
              ? '<button class="sm primary" data-action="approve-req" data-id="' + esc(r.request_id) + '">Accept & Launch</button>' +
                '<button class="sm" data-action="decline-req" data-id="' + esc(r.request_id) + '">Decline</button>'
              : '') +
            '<button class="sm danger" data-action="delete-req" data-id="' + esc(r.request_id) + '">' +
              (st === "PROVISIONED" || st === "PROVISIONING" ? "Teardown GCP & Delete" : "Delete") +
            '</button>' +
            '</div></div>';
        }).join("");
      }

      function renderHuntResult() {
        const box = document.getElementById("huntResults");
        if (!state.huntResult) {
          box.innerHTML = "";
          return;
        }
        const opts = state.huntResult.top_options || [];
        const header = '<div class="card"><div class="card-title"><span>Diagnosis</span><span class="badge">' +
          esc(state.huntResult.total_candidates_evaluated || opts.length) + ' evaluated</span></div>' +
          '<div class="muted">' + esc(state.huntResult.diagnosis || "") + '</div></div>';
        const cards = opts.slice(0, 6).map((o) => {
          const cb = o.cost_breakdown || {};
          const cudStr = cb.cud_1yr_hourly_usd ? (" · 1yr $" + cb.cud_1yr_hourly_usd + " / 3yr $" + cb.cud_3yr_hourly_usd) : "";
          const badgeCls = String(o.approval_type || "").startsWith("Self-Service") ? "ok" : "warn";
          return '<div class="card">' +
            '<div class="card-title"><span>' + esc(o.zone) + ' (' + esc(o.project_id || "") + ')</span>' +
            '<span class="badge ' + badgeCls + '">Score ' + esc(o.score) + '</span></div>' +
            '<div class="muted">' + esc(o.vm_count || 1) + 'x ' + esc(o.machine_type) +
              (o.tpu_topology ? ' (' + esc(o.tpu_topology) + ')' : '') +
              ' · ' + esc(o.consumption_path) + '</div>' +
            '<div class="muted">$' + esc(Number(o.est_hourly_usd || 0).toFixed(2)) + '/hr' + esc(cudStr) + '</div>' +
            '<div class="muted">Free Quota OD/Spot: ' + esc(o.quota_od_free) + ' / ' + esc(o.quota_spot_free) +
              (o.tpu_quota_live_checked ? ' · Live Cloud Quotas' : '') +
              (o.is_shared_reservation ? ' · Shared Reservation' : '') + '</div>' +
            '<div class="row">' +
            '<button class="sm primary" data-action="propose-opt" data-zone="' + esc(o.zone) + '" data-gpu="' + esc(o.gpu_type) +
              '" data-count="' + esc(o.total_gpus) + '" data-project="' + esc(o.project_id || "") + '">Propose ($0)</button>' +
            (o.quota_uplift_cli
              ? '<button class="sm" data-action="copy-text" data-copy="' + esc(o.quota_uplift_cli) + '">Copy Quota CLI</button>'
              : '') +
            '</div></div>';
        }).join("");
        box.innerHTML = header + cards;
      }

      function renderGovernance() {
        const body = document.getElementById("govBody");
        const ch = document.getElementById("channelsSummary");
        const g = state.governance;
        if (!g) {
          body.textContent = "Governance telemetry unavailable.";
          return;
        }
        const f = g.org_finops || {};
        const p = g.provisioning_profile || {};
        const v = g.vertex_ai_usage || {};
        body.innerHTML =
          '<div class="kv"><span>Signed-in User</span><strong>' + esc(g.user_email) + '</strong></div>' +
          '<div class="kv"><span>RBAC Role</span><span class="badge ok">' + esc(g.role) + '</span></div>' +
          '<div class="kv"><span>Org Active Burn</span><strong>$' + esc(Number(f.active_hourly_usd || 0).toFixed(2)) + '/hr' +
            (f.org_max_hourly_usd > 0 ? ' / $' + esc(f.org_max_hourly_usd) + '/hr cap' : ' (no cap)') + '</strong></div>' +
          '<div class="kv"><span>4-Eyes Peer Approval</span><strong>' +
            (f.four_eyes_enabled ? 'Required > $' + esc(f.peer_approval_above_usd) + '/hr' : 'Disabled') + '</strong></div>' +
          '<div class="kv"><span>Target Projects</span><span class="mono">' + esc((g.target_projects || []).join(", ")) + '</span></div>' +
          '<div class="kv"><span>No Public IP / Shared VPC</span><strong>' +
            (p.disable_external_ip ? 'VPC-Private' : 'Default') + (p.shared_vpc_subnet ? ' + Shared VPC' : '') + '</strong></div>' +
          '<div class="kv"><span>Vertex AI Self-Cost (' + esc(v.month || "month") + ')</span><strong>' +
            esc(v.escalations_count || 0) + ' calls (~$' + esc(Number(v.est_monthly_cost_usd || 0).toFixed(4)) + ')</strong></div>';

        const nc = g.notification_channels || {};
        const activeCh = ["slack", "teams", "google_chat", "email"].filter((k) => nc[k] && nc[k].configured);
        ch.textContent = activeCh.length ? ("Connected channels: " + activeCh.join(", ")) : "No chat webhook connected yet.";
      }

      function renderAll() {
        document.getElementById("connectView").classList.toggle("hidden", state.connected);
        document.getElementById("mainView").classList.toggle("hidden", !state.connected);
        document.getElementById("refreshBtn").classList.toggle("hidden", !state.connected);
        document.getElementById("statusDot").classList.toggle("ok", state.connected);
        const roleEl = document.getElementById("roleBadge");
        if (state.connected && state.me && state.me.role) {
          roleEl.textContent = state.me.role;
          roleEl.classList.remove("hidden");
        } else {
          roleEl.classList.add("hidden");
        }
        if (state.connected) {
          renderMissions();
          renderProposals();
          renderHuntResult();
          renderGovernance();
        }
      }

      document.getElementById("authMode").addEventListener("change", (e) => {
        const isSso = e.target.value === "oauth_sso";
        document.getElementById("passcodeFields").classList.toggle("hidden", isSso);
        document.getElementById("connectBtn").textContent = isSso ? "Sign in with Corporate SSO (Browser)" : "Connect";
      });

      document.addEventListener("click", (e) => {
        const tabBtn = e.target.closest("[data-tab]");
        if (tabBtn) {
          switchTab(tabBtn.dataset.tab);
          return;
        }
        const btn = e.target.closest("[data-action]");
        if (!btn) return;
        const action = btn.dataset.action;

        if (action === "connect") {
          showBanner("Connecting...", "");
          vscode.postMessage({
            type: "connect",
            gatewayUrl: document.getElementById("gatewayUrl").value.trim(),
            authMode: document.getElementById("authMode").value,
            email: document.getElementById("ownerEmail").value.trim(),
            accessCode: document.getElementById("accessCode").value.trim(),
            autoSyncMcp: document.getElementById("autoSyncMcp").checked,
          });
        } else if (action === "refresh") {
          showBanner("Refreshing...", "");
          vscode.postMessage({ type: "refresh" });
        } else if (action === "toggle-new-mission") {
          document.getElementById("newMissionCard").classList.toggle("hidden");
        } else if (action === "start-mission") {
          const rawP = document.getElementById("nmProjects").value.trim();
          const pids = rawP ? rawP.split(",").map((s) => s.trim()).filter(Boolean) : [];
          showBanner("Starting 7-day background hunt...", "");
          vscode.postMessage({
            type: "startMission",
            payload: {
              gpu_type: document.getElementById("nmGpu").value,
              gpu_count: Number(document.getElementById("nmCount").value || 8),
              geo_constraint: document.getElementById("nmGeo").value,
              action_mode: "NOTIFY_AND_PROPOSE",
              duration_days: 7,
              project_ids: pids,
            },
          });
          document.getElementById("newMissionCard").classList.add("hidden");
        } else if (action === "run-mission") {
          showBanner("Probing GCP live capacity...", "");
          vscode.postMessage({ type: "runMissionNow", missionId: btn.dataset.id });
        } else if (action === "ai-advise") {
          showBanner("Asking Vertex AI Gemini for pivot recommendations...", "");
          vscode.postMessage({ type: "aiAdvise", missionId: btn.dataset.id });
        } else if (action === "mission-action") {
          vscode.postMessage({ type: "missionAction", missionId: btn.dataset.id, verb: btn.dataset.verb });
        } else if (action === "approve-req") {
          vscode.postMessage({ type: "approveRequest", requestId: btn.dataset.id });
        } else if (action === "decline-req") {
          vscode.postMessage({ type: "declineRequest", requestId: btn.dataset.id });
        } else if (action === "delete-req") {
          vscode.postMessage({ type: "deleteRequest", requestId: btn.dataset.id });
        } else if (action === "run-hunt") {
          const rawP = document.getElementById("qhProjects").value.trim();
          const pids = rawP ? rawP.split(",").map((s) => s.trim()).filter(Boolean) : [];
          showBanner("Hunting live GCP capacity & pricing...", "");
          vscode.postMessage({
            type: "quickHunt",
            payload: {
              gpu_type: document.getElementById("qhGpu").value,
              gpu_count: Number(document.getElementById("qhCount").value || 8),
              geo_constraint: document.getElementById("qhGeo").value,
              project_ids: pids,
              allow_fallback: true,
            },
          });
        } else if (action === "propose-opt") {
          vscode.postMessage({
            type: "proposeOption",
            payload: {
              zone: btn.dataset.zone,
              gpu_type: btn.dataset.gpu,
              gpu_count: Number(btn.dataset.count || 1),
              project_id: btn.dataset.project || "",
              provisioning_model: "DWS_FLEX_START",
            },
          });
        } else if (action === "copy-text") {
          vscode.postMessage({ type: "copyText", text: btn.dataset.copy });
        } else if (action === "save-webhook") {
          vscode.postMessage({ type: "saveWebhook", webhookUrl: document.getElementById("webhookInput").value.trim() });
        } else if (action === "sync-mcp") {
          vscode.postMessage({ type: "syncMcp" });
        } else if (action === "install-skill") {
          vscode.postMessage({ type: "installSkill" });
        } else if (action === "open-dashboard") {
          vscode.postMessage({ type: "openDashboard" });
        } else if (action === "disconnect") {
          vscode.postMessage({ type: "disconnect" });
        }
      });

      window.addEventListener("message", (event) => {
        const msg = event.data || {};
        if (msg.type === "state") {
          state.connected = Boolean(msg.connected);
          state.me = msg.me || null;
          state.governance = msg.governance || null;
          state.missions = msg.missions || [];
          state.requests = msg.requests || [];
          if (msg.prefillUrl && !document.getElementById("gatewayUrl").value) {
            document.getElementById("gatewayUrl").value = msg.prefillUrl;
          }
          renderAll();
        } else if (msg.type === "huntResult") {
          state.huntResult = msg.result;
          showBanner("Live hunt complete.", "ok");
          renderHuntResult();
        } else if (msg.type === "banner") {
          showBanner(msg.text || "", msg.kind || "");
        }
      });

      vscode.postMessage({ type: "ready" });
    })();
  </script>
</body>
</html>`;
}

module.exports = { buildWebviewHtml, getNonce };
