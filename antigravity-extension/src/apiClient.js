"use strict";

const crypto = require("crypto");
const http = require("http");

function normalizeBaseUrl(rawUrl) {
  let clean = String(rawUrl || "").trim().replace(/\/+$/, "");
  if (clean.endsWith("/mcp")) {
    clean = clean.slice(0, -4);
  }
  return clean;
}

function extractSetCookies(headers) {
  if (!headers) return [];
  if (typeof headers.getSetCookie === "function") {
    return headers.getSetCookie();
  }
  const raw = typeof headers.get === "function" ? headers.get("set-cookie") : headers["set-cookie"];
  if (!raw) return [];
  return Array.isArray(raw) ? raw : [raw];
}

function extractSessionCookie(headers) {
  for (const line of extractSetCookies(headers)) {
    const m = /gpu_hunter_session=([^;\s]+)/i.exec(String(line));
    if (m && m[1]) {
      return m[1].trim();
    }
  }
  return "";
}

function base64Url(buf) {
  return buf.toString("base64").replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

function createPkcePair() {
  const verifier = base64Url(crypto.randomBytes(48));
  const challenge = base64Url(crypto.createHash("sha256").update(verifier).digest());
  return { verifier, challenge };
}

class CapacityHunterClient {
  /**
   * @param {object} config
   * @param {function} [onCredentialsUpdated]
   * @param {function} [fetchImpl]
   */
  constructor(config = {}, onCredentialsUpdated = null, fetchImpl = null) {
    this.baseUrl = normalizeBaseUrl(config.baseUrl || "");
    this.authType = String(config.authType || "passcode").trim().toLowerCase();
    this.email = String(config.email || "").trim().toLowerCase();
    this.accessCode = String(config.accessCode || "").trim();
    this.sessionCookie = String(config.sessionCookie || "").trim();
    this.oauthClientId = String(config.oauthClientId || "").trim();
    this.oauthAccessToken = String(config.oauthAccessToken || "").trim();
    this.oauthRefreshToken = String(config.oauthRefreshToken || "").trim();
    this.onCredentialsUpdated = typeof onCredentialsUpdated === "function" ? onCredentialsUpdated : null;
    this.fetch = fetchImpl || globalThis.fetch;
  }

  get isConnected() {
    return Boolean(this.baseUrl);
  }

  exportConfig() {
    return {
      baseUrl: this.baseUrl,
      authType: this.authType,
      email: this.email,
      accessCode: this.accessCode,
      sessionCookie: this.sessionCookie,
      oauthClientId: this.oauthClientId,
      oauthAccessToken: this.oauthAccessToken,
      oauthRefreshToken: this.oauthRefreshToken,
    };
  }

  async _notifyUpdated() {
    if (this.onCredentialsUpdated) {
      await this.onCredentialsUpdated(this.exportConfig());
    }
  }

  async loginWithPasscode() {
    if (!this.baseUrl || !this.email || !this.accessCode) {
      throw new Error("Gateway URL, email, and access code are required for Passcode sign-in.");
    }
    const getResp = await this.fetch(`${this.baseUrl}/login`, {
      method: "GET",
      headers: { Accept: "text/html" },
      redirect: "manual",
    });
    const html = await getResp.text();
    const csrfMatch = /name="csrf_token"\s+value="([^"]+)"/i.exec(html);
    if (!csrfMatch || !csrfMatch[1]) {
      throw new Error(
        `Could not read CSRF token from ${this.baseUrl}/login (HTTP ${getResp.status}). Verify your Gateway URL.`
      );
    }

    const form = new URLSearchParams({
      csrf_token: csrfMatch[1],
      email: this.email,
      passcode: this.accessCode,
    });
    const postResp = await this.fetch(`${this.baseUrl}/login`, {
      method: "POST",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
        Accept: "text/html,application/json",
      },
      body: form.toString(),
      redirect: "manual",
    });

    const cookie = extractSessionCookie(postResp.headers);
    if (!cookie) {
      const errBody = await postResp.text().catch(() => "");
      if (postResp.status === 401 || /invalid|unauthorized|not authorized/i.test(errBody)) {
        throw new Error(
          `Sign-in rejected (HTTP ${postResp.status}): check your email allowlist and Connector Access Code (or per-user rotated code).`
        );
      }
      throw new Error(`Sign-in did not return a session cookie (HTTP ${postResp.status}).`);
    }

    this.sessionCookie = cookie;
    await this._notifyUpdated();
    return cookie;
  }

  async refreshOAuthToken() {
    if (!this.oauthRefreshToken || !this.oauthClientId) {
      throw new Error("OAuth SSO session expired and no refresh token is stored. Please sign in again.");
    }
    const form = new URLSearchParams({
      grant_type: "refresh_token",
      refresh_token: this.oauthRefreshToken,
      client_id: this.oauthClientId,
    });
    const resp = await this.fetch(`${this.baseUrl}/oauth/token`, {
      method: "POST",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
        Accept: "application/json",
      },
      body: form.toString(),
    });
    if (!resp.ok) {
      const txt = await resp.text().catch(() => "");
      throw new Error(`OAuth token refresh failed (HTTP ${resp.status}): ${txt.slice(0, 200)}`);
    }
    const tokens = await resp.json();
    if (!tokens.access_token) {
      throw new Error("OAuth token refresh did not return an access_token.");
    }
    this.oauthAccessToken = String(tokens.access_token);
    if (tokens.refresh_token) {
      this.oauthRefreshToken = String(tokens.refresh_token);
    }
    await this._notifyUpdated();
    return this.oauthAccessToken;
  }

  async _rawRequest(method, path, jsonBody = null) {
    if (!this.baseUrl) {
      throw new Error("Not connected to Capacity Hunter Cloud Agent.");
    }
    const headers = { Accept: "application/json" };
    let body = undefined;
    if (jsonBody !== null && jsonBody !== undefined) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(jsonBody);
    }
    if (this.authType === "oauth_sso" && this.oauthAccessToken) {
      headers.Authorization = `Bearer ${this.oauthAccessToken}`;
    } else if (this.sessionCookie) {
      headers.Cookie = `gpu_hunter_session=${this.sessionCookie}`;
    }

    const resp = await this.fetch(`${this.baseUrl}${path}`, {
      method,
      headers,
      body,
    });
    const text = await resp.text();
    let payload = {};
    if (text && text.trim()) {
      try {
        payload = JSON.parse(text);
      } catch {
        payload = { raw: text.slice(0, 400) };
      }
    }
    return { status: resp.status, payload };
  }

  async request(method, path, jsonBody = null) {
    if (this.authType === "passcode" && !this.sessionCookie) {
      await this.loginWithPasscode();
    }
    let { status, payload } = await this._rawRequest(method, path, jsonBody);
    if (status === 401) {
      if (this.authType === "oauth_sso" && this.oauthRefreshToken) {
        await this.refreshOAuthToken();
        ({ status, payload } = await this._rawRequest(method, path, jsonBody));
      } else if (this.authType === "passcode" && this.accessCode) {
        await this.loginWithPasscode();
        ({ status, payload } = await this._rawRequest(method, path, jsonBody));
      }
    }
    if (status >= 400) {
      const detail =
        (payload && (payload.detail || payload.error || payload.message)) ||
        `HTTP ${status} from ${path}`;
      throw new Error(String(detail));
    }
    return payload;
  }

  async runOAuthPkceBrowserLogin(openBrowserFn, timeoutMs = 180000) {
    if (!this.baseUrl) {
      throw new Error("Gateway URL is required for Corporate OAuth SSO.");
    }
    let resolveCallback;
    let rejectCallback;
    const callbackPromise = new Promise((resolve, reject) => {
      resolveCallback = resolve;
      rejectCallback = reject;
    });

    const server = http.createServer((req, res) => {
      try {
        const u = new URL(req.url || "/", "http://127.0.0.1");
        const code = u.searchParams.get("code") || "";
        const state = u.searchParams.get("state") || "";
        const err = u.searchParams.get("error") || "";
        const html = err
          ? "<html><body style='font-family:sans-serif;padding:24px'><h2>Capacity Hunter Sign-In Cancelled</h2><p>You can close this window and return to Google Antigravity.</p></body></html>"
          : "<html><body style='font-family:sans-serif;padding:24px'><h2>Capacity Hunter Signed In!</h2><p>You can close this tab and return to Google Antigravity.</p></body></html>";
        res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
        res.end(html);
        resolveCallback({ code, state, error: err });
      } catch (e) {
        rejectCallback(e);
      }
    });

    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    const addr = server.address();
    const redirectUri = `http://127.0.0.1:${addr.port}/callback`;

    const timer = setTimeout(() => {
      rejectCallback(new Error(`OAuth SSO login timed out after ${Math.round(timeoutMs / 1000)}s.`));
    }, timeoutMs);

    try {
      // 1. Dynamic Client Registration (RFC 7591)
      const regResp = await this.fetch(`${this.baseUrl}/oauth/register`, {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({
          client_name: "Capacity Hunter Antigravity Extension",
          redirect_uris: [redirectUri],
          grant_types: ["authorization_code", "refresh_token"],
          response_types: ["code"],
          token_endpoint_auth_method: "none",
        }),
      });
      if (!regResp.ok) {
        throw new Error(`OAuth client registration failed (HTTP ${regResp.status}).`);
      }
      const reg = await regResp.json();
      const clientId = String(reg.client_id || "");
      if (!clientId) {
        throw new Error("OAuth server did not return a client_id.");
      }

      // 2. PKCE Authorization URL
      const { verifier, challenge } = createPkcePair();
      const expectedState = base64Url(crypto.randomBytes(24));
      const authParams = new URLSearchParams({
        response_type: "code",
        client_id: clientId,
        redirect_uri: redirectUri,
        code_challenge: challenge,
        code_challenge_method: "S256",
        state: expectedState,
        scope: "mcp:tools offline_access",
      });
      const authUrl = `${this.baseUrl}/oauth/authorize?${authParams.toString()}`;
      await openBrowserFn(authUrl);

      // 3. Wait for callback
      const cb = await callbackPromise;
      if (cb.error) {
        throw new Error(`OAuth SSO denied: ${cb.error}`);
      }
      if (!cb.code || cb.state !== expectedState) {
        throw new Error("Invalid OAuth state or missing authorization code.");
      }

      // 4. Token Exchange
      const tokResp = await this.fetch(`${this.baseUrl}/oauth/token`, {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded", Accept: "application/json" },
        body: new URLSearchParams({
          grant_type: "authorization_code",
          code: cb.code,
          redirect_uri: redirectUri,
          client_id: clientId,
          code_verifier: verifier,
        }).toString(),
      });
      if (!tokResp.ok) {
        throw new Error(`OAuth token exchange failed (HTTP ${tokResp.status}).`);
      }
      const tokens = await tokResp.json();
      this.authType = "oauth_sso";
      this.oauthClientId = clientId;
      this.oauthAccessToken = String(tokens.access_token || "");
      this.oauthRefreshToken = String(tokens.refresh_token || "");
      this.accessCode = "";
      this.sessionCookie = "";

      const me = await this.request("GET", "/api/me");
      if (me && me.email) {
        this.email = String(me.email).toLowerCase();
      }
      await this._notifyUpdated();
      return { me, config: this.exportConfig() };
    } finally {
      clearTimeout(timer);
      server.close();
    }
  }
}

module.exports = {
  CapacityHunterClient,
  normalizeBaseUrl,
  createPkcePair,
  extractSessionCookie,
};
