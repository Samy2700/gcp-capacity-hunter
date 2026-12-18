"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const { CapacityHunterClient, normalizeBaseUrl } = require("../src/apiClient");
const { syncRemoteMcpConfig, installWorkspaceSkill } = require("../src/mcpInstaller");
const { buildWebviewHtml } = require("../src/webviewHtml");

function makeResp(status, bodyObjOrText, headersObj = {}) {
  const text = typeof bodyObjOrText === "string" ? bodyObjOrText : JSON.stringify(bodyObjOrText);
  const lower = {};
  for (const [k, v] of Object.entries(headersObj)) {
    lower[k.toLowerCase()] = v;
  }
  return {
    status,
    ok: status >= 200 && status < 300,
    headers: {
      get: (name) => lower[String(name).toLowerCase()] || null,
      getSetCookie: () => {
        const sc = lower["set-cookie"];
        if (!sc) return [];
        return Array.isArray(sc) ? sc : [sc];
      },
    },
    text: async () => text,
    json: async () => JSON.parse(text),
  };
}

test("normalizeBaseUrl strips trailing slash and /mcp suffix", () => {
  assert.equal(normalizeBaseUrl("https://gw.example.com/"), "https://gw.example.com");
  assert.equal(normalizeBaseUrl("https://gw.example.com/mcp"), "https://gw.example.com");
  assert.equal(normalizeBaseUrl("https://gw.example.com/mcp/"), "https://gw.example.com");
});

test("CapacityHunterClient passcode login and automatic 401 re-login", async () => {
  const saved = [];
  let meCalls = 0;
  const fakeFetch = async (url, opts) => {
    if (url.endsWith("/login") && opts.method === "GET") {
      return makeResp(200, '<form><input type="hidden" name="csrf_token" value="tok-abc"/></form>');
    }
    if (url.endsWith("/login") && opts.method === "POST") {
      assert.match(opts.body, /csrf_token=tok-abc/);
      assert.match(opts.body, /passcode=secret-code/);
      return makeResp(303, "", { "set-cookie": "gpu_hunter_session=sess-fresh-123; Path=/; HttpOnly" });
    }
    if (url.endsWith("/api/me")) {
      meCalls += 1;
      if (meCalls === 1) {
        assert.equal(opts.headers.Cookie, "gpu_hunter_session=stale-cookie");
        return makeResp(401, { detail: "expired" });
      }
      assert.equal(opts.headers.Cookie, "gpu_hunter_session=sess-fresh-123");
      return makeResp(200, { email: "alice@company.com", role: "ADMIN" });
    }
    throw new Error(`Unexpected URL: ${url}`);
  };

  const client = new CapacityHunterClient(
    {
      baseUrl: "https://gw.example.com/mcp",
      authType: "passcode",
      email: "alice@company.com",
      accessCode: "secret-code",
      sessionCookie: "stale-cookie",
    },
    (cfg) => saved.push(cfg),
    fakeFetch
  );

  const me = await client.request("GET", "/api/me");
  assert.equal(me.role, "ADMIN");
  assert.equal(saved.length, 1);
  assert.equal(saved[0].sessionCookie, "sess-fresh-123");
});

test("CapacityHunterClient OAuth 2.1 PKCE browser login and 401 refresh rotation", async () => {
  const saved = [];
  let tokenRefreshes = 0;
  let govCalls = 0;

  const fakeFetch = async (url, opts) => {
    if (url.endsWith("/oauth/register")) {
      return makeResp(201, { client_id: "cli-ext-99" });
    }
    if (url.endsWith("/oauth/token")) {
      if (opts.body.includes("grant_type=authorization_code")) {
        return makeResp(200, { access_token: "at-1", refresh_token: "rt-1" });
      }
      if (opts.body.includes("grant_type=refresh_token")) {
        tokenRefreshes += 1;
        return makeResp(200, { access_token: "at-2", refresh_token: "rt-2" });
      }
    }
    if (url.endsWith("/api/me")) {
      assert.equal(opts.headers.Authorization, "Bearer at-1");
      return makeResp(200, { email: "sso@company.com", role: "APPROVER" });
    }
    if (url.endsWith("/api/governance/status")) {
      govCalls += 1;
      if (govCalls === 1) {
        return makeResp(401, { detail: "expired" });
      }
      assert.equal(opts.headers.Authorization, "Bearer at-2");
      return makeResp(200, { result: { role: "APPROVER" } });
    }
    throw new Error(`Unexpected URL: ${url}`);
  };

  const client = new CapacityHunterClient(
    { baseUrl: "https://gw.example.com", authType: "oauth_sso" },
    (cfg) => saved.push(cfg),
    fakeFetch
  );

  // Simulate user's browser hitting the local loopback callback with the exact state
  const ssoRes = await client.runOAuthPkceBrowserLogin(async (authUrl) => {
    const parsed = new URL(authUrl);
    const redirectUri = parsed.searchParams.get("redirect_uri");
    const state = parsed.searchParams.get("state");
    assert.ok(parsed.searchParams.get("code_challenge"));
    // Trigger local callback server directly using real Node fetch
    await fetch(`${redirectUri}?code=auth-code-777&state=${encodeURIComponent(state)}`);
  }, 15000);

  assert.equal(ssoRes.me.email, "sso@company.com");
  assert.equal(client.oauthAccessToken, "at-1");

  // Trigger 401 -> automatic refresh_token rotation -> retry 200
  const gov = await client.request("GET", "/api/governance/status");
  assert.equal(gov.result.role, "APPROVER");
  assert.equal(tokenRefreshes, 1);
  assert.equal(client.oauthAccessToken, "at-2");
  assert.equal(client.oauthRefreshToken, "rt-2");
  assert.ok(saved.length >= 2);
});

test("syncRemoteMcpConfig preserves existing servers and installWorkspaceSkill writes SKILL.md", () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "ch-ext-test-"));
  try {
    const mcpFile = path.join(tmpDir, "mcp_config.json");
    fs.writeFileSync(
      mcpFile,
      JSON.stringify({ mcpServers: { existing: { url: "https://other.example.com/mcp" } } }),
      "utf8"
    );

    const res = syncRemoteMcpConfig("https://gw.example.com/", [mcpFile]);
    assert.equal(res.mcpUrl, "https://gw.example.com/mcp");
    const parsed = JSON.parse(fs.readFileSync(mcpFile, "utf8"));
    assert.equal(parsed.mcpServers.existing.url, "https://other.example.com/mcp");
    assert.equal(parsed.mcpServers["capacity-hunter"].url, "https://gw.example.com/mcp");
    assert.equal(parsed.mcpServers["capacity-hunter"].transport, "streamable-http");

    const skillPath = installWorkspaceSkill(tmpDir);
    assert.ok(fs.existsSync(skillPath));
    assert.match(fs.readFileSync(skillPath, "utf8"), /name: capacity-hunter/);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("buildWebviewHtml enforces strict CSP nonce and native VS Code theme variables", () => {
  const html = buildWebviewHtml("testnonce123");
  assert.match(html, /default-src 'none'/);
  assert.match(html, /script-src 'nonce-testnonce123'/);
  assert.match(html, /<script nonce="testnonce123">/);
  assert.match(html, /--vscode-sideBar-background/);
  assert.doesNotMatch(html, /onclick=/i);
});
