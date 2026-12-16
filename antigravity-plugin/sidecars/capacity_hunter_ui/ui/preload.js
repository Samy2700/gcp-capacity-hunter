/* Capacity Hunter Antigravity Sidecar Bridge */
(function () {
  const injected =
    typeof window.__ANTIGRAVITY_SIDECAR_CONFIG__ === "object" &&
    window.__ANTIGRAVITY_SIDECAR_CONFIG__ !== null
      ? window.__ANTIGRAVITY_SIDECAR_CONFIG__
      : null;

  const rawSearch =
    typeof window.__ANTIGRAVITY_SIDECAR_SEARCH__ === "string" &&
    window.__ANTIGRAVITY_SIDECAR_SEARCH__
      ? window.__ANTIGRAVITY_SIDECAR_SEARCH__
      : window.location.search || "";

  const search = rawSearch && !rawSearch.startsWith("?") ? `?${rawSearch}` : rawSearch;
  const params = new URLSearchParams(search);
  const token =
    (injected && typeof injected.token === "string" ? injected.token : null) ??
    params.get("token") ??
    "";
  const conversationId =
    (injected && typeof injected.conversationId === "string" ? injected.conversationId : null) ??
    params.get("conversationId") ??
    null;

  window.addEventListener("message", (event) => {
    const data = event.data;
    if (data && data.type === "theme-change" && data.payload && data.payload.cssVariables) {
      for (const [key, value] of Object.entries(data.payload.cssVariables)) {
        document.documentElement.style.setProperty(key, String(value));
      }
    }
  });

  async function sidecarFetch(url, options = {}) {
    const headers = Object.assign({}, options.headers || {}, {
      "Content-Type": "application/json",
    });
    if (token) {
      headers["X-Sidecar-Token"] = token;
    }
    return fetch(url, Object.assign({}, options, { headers }));
  }

  window.sidecar = {
    conversationId,
    fetch: sidecarFetch,
    agent: {
      async sendMessage(message, targetConversationId) {
        const resp = await sidecarFetch("/_sidecar/send-message", {
          method: "POST",
          body: JSON.stringify({
            conversationId: targetConversationId || conversationId || "",
            message: String(message || ""),
          }),
        });
        if (!resp.ok) {
          const err = await resp.json().catch(() => ({}));
          throw new Error(err.error || `HTTP ${resp.status}`);
        }
        return resp.json().catch(() => ({ ok: true }));
      },
    },
  };

  if (window.parent && window.parent !== window) {
    try {
      window.parent.postMessage({ type: "sidecar-ready" }, "*");
    } catch (_) {}
  }
})();
