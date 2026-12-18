"use strict";

const vscode = require("vscode");
const { CapacityHunterClient, normalizeBaseUrl } = require("./apiClient");
const { syncRemoteMcpConfig, installWorkspaceSkill } = require("./mcpInstaller");
const { buildWebviewHtml } = require("./webviewHtml");

const SECRET_KEY = "capacityHunter.credentials.v2";

class CapacityHunterViewProvider {
  constructor(context, statusBarItem) {
    this.context = context;
    this.statusBarItem = statusBarItem;
    this.view = null;
    this.client = null;
    this.cachedMe = null;
  }

  async loadStoredClient() {
    const raw = await this.context.secrets.get(SECRET_KEY);
    if (!raw) {
      this.client = null;
      return null;
    }
    try {
      const cfg = JSON.parse(raw);
      if (!cfg || !cfg.baseUrl) {
        this.client = null;
        return null;
      }
      this.client = new CapacityHunterClient(cfg, async (updatedCfg) => {
        await this.context.secrets.store(SECRET_KEY, JSON.stringify(updatedCfg));
      });
      return this.client;
    } catch {
      this.client = null;
      return null;
    }
  }

  async saveClientConfig(cfg) {
    await this.context.secrets.store(SECRET_KEY, JSON.stringify(cfg));
    await vscode.workspace.getConfiguration("capacityHunter").update("gatewayUrl", cfg.baseUrl, vscode.ConfigurationTarget.Global);
    this.client = new CapacityHunterClient(cfg, async (updatedCfg) => {
      await this.context.secrets.store(SECRET_KEY, JSON.stringify(updatedCfg));
    });
  }

  async clearCredentials() {
    await this.context.secrets.delete(SECRET_KEY);
    this.client = null;
    this.cachedMe = null;
    this.updateStatusBar(false);
    this.postMessage({ type: "state", connected: false, prefillUrl: this.getConfiguredUrl() });
    this.postMessage({ type: "banner", text: "Disconnected and cleared local Keychain credentials.", kind: "ok" });
  }

  getConfiguredUrl() {
    return String(vscode.workspace.getConfiguration("capacityHunter").get("gatewayUrl") || "").trim();
  }

  updateStatusBar(connected, role = "", unread = 0) {
    if (!connected) {
      this.statusBarItem.text = "$(radio-tower) Capacity Hunter";
      this.statusBarItem.tooltip = "Capacity Hunter: Not connected (click to open Side Panel)";
    } else {
      const badge = unread > 0 ? ` (${unread} alert${unread === 1 ? "" : "s"})` : (role ? ` (${role})` : "");
      this.statusBarItem.text = `$(radio-tower) Capacity Hunter${badge}`;
      this.statusBarItem.tooltip = `Connected to ${this.client ? this.client.baseUrl : ""}`;
    }
    this.statusBarItem.show();
  }

  postMessage(msg) {
    if (this.view) {
      this.view.webview.postMessage(msg);
    }
  }

  resolveWebviewView(webviewView) {
    this.view = webviewView;
    webviewView.webview.options = { enableScripts: true };
    webviewView.webview.html = buildWebviewHtml();

    webviewView.webview.onDidReceiveMessage(async (msg) => {
      try {
        await this.handleMessage(msg);
      } catch (err) {
        const text = err && err.message ? err.message : String(err);
        this.postMessage({ type: "banner", text, kind: "err" });
      }
    });
  }

  async refreshAll(quiet = false) {
    const client = this.client || (await this.loadStoredClient());
    if (!client || !client.isConnected) {
      this.updateStatusBar(false);
      this.postMessage({ type: "state", connected: false, prefillUrl: this.getConfiguredUrl() });
      return;
    }
    try {
      const [me, missionsRes, reqsRes, govRes] = await Promise.all([
        client.request("GET", "/api/me"),
        client.request("GET", "/api/missions"),
        client.request("GET", "/api/requests"),
        client.request("GET", "/api/governance/status").catch(() => ({ result: null })),
      ]);
      this.cachedMe = me;
      const missions = (missionsRes && missionsRes.missions) || [];
      const requests = (reqsRes && reqsRes.requests) || [];
      const governance = (govRes && govRes.result) || null;
      const unread = Number((missionsRes && missionsRes.unread_alerts_count) || 0);
      this.updateStatusBar(true, me && me.role, unread);
      this.postMessage({
        type: "state",
        connected: true,
        me,
        governance,
        missions,
        requests,
      });
      if (!quiet) {
        this.postMessage({ type: "banner", text: "", kind: "" });
      }
    } catch (err) {
      const text = err && err.message ? err.message : String(err);
      this.postMessage({ type: "banner", text: `Sync failed: ${text}`, kind: "err" });
    }
  }

  async connectInteractive(params) {
    const baseUrl = normalizeBaseUrl(params.gatewayUrl || "");
    if (!baseUrl || !baseUrl.startsWith("https://")) {
      throw new Error("Enter your deployed HTTPS Gateway URL (https://...).");
    }
    const authMode = String(params.authMode || "passcode").toLowerCase();
    const client = new CapacityHunterClient({
      baseUrl,
      authType: authMode,
      email: params.email || "",
      accessCode: params.accessCode || "",
    });

    let me;
    if (authMode === "oauth_sso") {
      const sso = await client.runOAuthPkceBrowserLogin(async (authUrl) => {
        await vscode.env.openExternal(vscode.Uri.parse(authUrl));
      });
      me = sso.me;
    } else {
      await client.loginWithPasscode();
      me = await client.request("GET", "/api/me");
    }

    await this.saveClientConfig(client.exportConfig());

    let mcpNote = "";
    if (params.autoSyncMcp !== false) {
      try {
        const res = syncRemoteMcpConfig(baseUrl);
        mcpNote = ` Remote MCP registered (${res.mcpUrl}).`;
      } catch (e) {
        mcpNote = ` (MCP sync warning: ${e.message})`;
      }
    }

    await this.refreshAll(true);
    this.postMessage({
      type: "banner",
      text: `Connected as ${(me && me.email) || client.email}.${mcpNote}`,
      kind: "ok",
    });
  }

  async handleMessage(msg) {
    switch (msg.type) {
      case "ready":
      case "refresh":
        await this.refreshAll(msg.type === "ready");
        break;
      case "connect":
        await this.connectInteractive(msg);
        break;
      case "disconnect":
        await this.clearCredentials();
        break;
      case "startMission": {
        await this.client.request("POST", "/api/missions", msg.payload);
        await this.refreshAll(true);
        this.postMessage({ type: "banner", text: "7-day background hunt started ($0 spend).", kind: "ok" });
        break;
      }
      case "runMissionNow": {
        await this.client.request("POST", `/api/missions/${encodeURIComponent(msg.missionId)}/run-now`, {});
        await this.refreshAll(true);
        this.postMessage({ type: "banner", text: "Immediate capacity probe finished.", kind: "ok" });
        break;
      }
      case "aiAdvise": {
        await this.client.request("POST", `/api/missions/${encodeURIComponent(msg.missionId)}/ai-advise`, {
          notify_channels: false,
        });
        await this.refreshAll(true);
        this.postMessage({ type: "banner", text: "Vertex AI Gemini pivot analysis updated.", kind: "ok" });
        break;
      }
      case "missionAction": {
        await this.client.request("POST", `/api/missions/${encodeURIComponent(msg.missionId)}/action`, {
          action: msg.verb,
        });
        await this.refreshAll(true);
        this.postMessage({ type: "banner", text: `Mission updated (${msg.verb}).`, kind: "ok" });
        break;
      }
      case "approveRequest": {
        const confirm = await vscode.window.showWarningMessage(
          "Approve this provisioning proposal? If Live Provisioning is enabled on your server, this starts billable GCP compute.",
          { modal: true },
          "Approve & Launch"
        );
        if (confirm !== "Approve & Launch") return;
        const res = await this.client.request("POST", `/api/requests/${encodeURIComponent(msg.requestId)}/approve`, {});
        const inner = (res && res.result) || res;
        if (inner && inner.approved === false && inner.error) {
          this.postMessage({ type: "banner", text: inner.error, kind: "err" });
        } else {
          this.postMessage({ type: "banner", text: "Proposal approved.", kind: "ok" });
        }
        await this.refreshAll(true);
        break;
      }
      case "declineRequest": {
        await this.client.request("POST", `/api/requests/${encodeURIComponent(msg.requestId)}/decline`, {});
        await this.refreshAll(true);
        this.postMessage({ type: "banner", text: "Proposal declined ($0 spent).", kind: "ok" });
        break;
      }
      case "deleteRequest": {
        const confirm = await vscode.window.showWarningMessage(
          "Delete this request? Any live provisioned VM/TPU/Reservation will be torn down in GCP to stop billing.",
          { modal: true },
          "Confirm Delete / Teardown"
        );
        if (confirm !== "Confirm Delete / Teardown") return;
        await this.client.request("DELETE", `/api/requests/${encodeURIComponent(msg.requestId)}`);
        await this.refreshAll(true);
        this.postMessage({ type: "banner", text: "Request deleted / torn down.", kind: "ok" });
        break;
      }
      case "quickHunt": {
        const res = await this.client.request("POST", "/api/hunt", msg.payload);
        this.postMessage({ type: "huntResult", result: (res && res.result) || res });
        break;
      }
      case "proposeOption": {
        await this.client.request("POST", "/api/proposals", msg.payload);
        await this.refreshAll(true);
        this.postMessage({ type: "banner", text: "$0 proposal created! Check the Proposals tab.", kind: "ok" });
        break;
      }
      case "copyText": {
        await vscode.env.clipboard.writeText(String(msg.text || ""));
        this.postMessage({ type: "banner", text: "Copied command to clipboard.", kind: "ok" });
        break;
      }
      case "saveWebhook": {
        await this.client.request("POST", "/api/notifications/google-chat", {
          webhook_url: msg.webhookUrl || "",
          channel: "auto",
          send_test: true,
        });
        await this.refreshAll(true);
        this.postMessage({ type: "banner", text: "Webhook updated and test card dispatched.", kind: "ok" });
        break;
      }
      case "syncMcp": {
        const url = (this.client && this.client.baseUrl) || this.getConfiguredUrl();
        const res = syncRemoteMcpConfig(url);
        this.postMessage({
          type: "banner",
          text: `Synced Remote MCP (${res.mcpUrl}) into ${res.updatedPaths.join(", ")}. Reload MCP Servers in Antigravity Chat.`,
          kind: "ok",
        });
        break;
      }
      case "installSkill": {
        const folders = vscode.workspace.workspaceFolders;
        const root = folders && folders.length ? folders[0].uri.fsPath : "";
        const dest = installWorkspaceSkill(root);
        this.postMessage({ type: "banner", text: `Installed Capacity Hunter skill at ${dest}`, kind: "ok" });
        break;
      }
      case "openDashboard": {
        const url = (this.client && this.client.baseUrl) || this.getConfiguredUrl();
        if (!url) throw new Error("Connect to your deployed Gateway URL first.");
        await vscode.env.openExternal(vscode.Uri.parse(url));
        break;
      }
      default:
        break;
    }
  }
}

function activate(context) {
  const statusBarItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
  statusBarItem.command = "capacityHunter.panel.focus";
  context.subscriptions.push(statusBarItem);

  const provider = new CapacityHunterViewProvider(context, statusBarItem);
  context.subscriptions.push(
    vscode.window.registerWebviewViewProvider("capacityHunter.panel", provider, {
      webviewOptions: { retainContextWhenHidden: true },
    })
  );

  context.subscriptions.push(
    vscode.commands.registerCommand("capacityHunter.connect", async () => {
      await vscode.commands.executeCommand("capacityHunter.panel.focus");
    }),
    vscode.commands.registerCommand("capacityHunter.connectSso", async () => {
      const url = await vscode.window.showInputBox({
        prompt: "Enter deployed Capacity Hunter Gateway URL",
        value: provider.getConfiguredUrl(),
        placeHolder: "https://capacity-hunter-gw-xxxx.ew.gateway.dev",
      });
      if (!url) return;
      try {
        await provider.connectInteractive({ gatewayUrl: url, authMode: "oauth_sso", autoSyncMcp: true });
        vscode.window.showInformationMessage("Capacity Hunter connected via Corporate SSO & Remote MCP synced!");
      } catch (err) {
        vscode.window.showErrorMessage(`Capacity Hunter SSO failed: ${err.message}`);
      }
    }),
    vscode.commands.registerCommand("capacityHunter.syncMcp", async () => {
      const url = (provider.client && provider.client.baseUrl) || provider.getConfiguredUrl();
      if (!url) {
        vscode.window.showWarningMessage("Connect Capacity Hunter first so we know your Gateway URL.");
        return;
      }
      const res = syncRemoteMcpConfig(url);
      vscode.window.showInformationMessage(`Synced Remote MCP (${res.mcpUrl}) into Antigravity config.`);
    }),
    vscode.commands.registerCommand("capacityHunter.installSkill", async () => {
      const folders = vscode.workspace.workspaceFolders;
      if (!folders || !folders.length) {
        vscode.window.showWarningMessage("Open a workspace folder first.");
        return;
      }
      const dest = installWorkspaceSkill(folders[0].uri.fsPath);
      vscode.window.showInformationMessage(`Installed Capacity Hunter skill -> ${dest}`);
    }),
    vscode.commands.registerCommand("capacityHunter.openDashboard", async () => {
      const url = (provider.client && provider.client.baseUrl) || provider.getConfiguredUrl();
      if (!url) {
        vscode.window.showWarningMessage("Connect Capacity Hunter first.");
        return;
      }
      await vscode.env.openExternal(vscode.Uri.parse(url));
    }),
    vscode.commands.registerCommand("capacityHunter.refresh", async () => {
      await provider.refreshAll(false);
    }),
    vscode.commands.registerCommand("capacityHunter.disconnect", async () => {
      await provider.clearCredentials();
    })
  );

  // Silently check existing Keychain credentials on startup to update status bar
  provider.loadStoredClient().then((c) => {
    provider.updateStatusBar(Boolean(c && c.isConnected));
  });
}

function deactivate() {}

module.exports = { activate, deactivate, CapacityHunterViewProvider };
