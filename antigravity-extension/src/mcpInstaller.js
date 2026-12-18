"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");
const { normalizeBaseUrl } = require("./apiClient");

const WORKSPACE_SKILL_MD = `---
name: capacity-hunter
description: >-
  Enterprise GCP GPU, Cloud TPU (v5e/v5p/v6e Trillium), and Large CPU/Memory capacity advisor,
  7-day autonomous hunter with Vertex AI Gemini pivot escalations, live Cloud Quotas, 1yr/3yr CUD
  pricing, and 4-role RBAC/4-eyes governance.
---

# Capacity Hunter Playbook (Google Antigravity)

Use the connected \`capacity-hunter\` Remote MCP server (\`/mcp\`) whenever the user asks about:
- Sizing an LLM / ML / SAP / analytics workload on Google Cloud (\`recommend_gpu_architecture\`)
- Hunting live GPU, Cloud TPU (\`tpu-v6e-trillium\`, \`tpu-v5e\`, \`tpu-v5p\`), or Large CPU/RAM capacity across one or multiple projects (\`hunt_gpu_capacity\`, pass \`project_ids=["ALL"]\` for multi-project probing)
- Diagnosing \`ZONE_RESOURCE_POOL_EXHAUSTED\` vs. \`QUOTA=0\` blockers (\`diagnose_capacity_blockers\`) or checking GCP Calendar Mode future reservation windows (\`check_future_capacity\`)
- Launching or inspecting 7-day autonomous background hunts (\`start_background_hunt\`, \`list_background_hunts\`, \`analyze_mission_with_ai\`)
- Checking enterprise governance, RBAC role, org hourly burn cap, 4-eyes peer approval rules, and Vertex AI self-cost (\`get_enterprise_governance_status\`)
- Creating \`$0\` proposals (\`propose_gpu_provisioning\` — supports \`VM_INSTANCE\`, \`RESERVATION\`, \`TPU_QUEUED_RESOURCE\`, \`GKE_NODE_POOL\`, \`FUTURE_RESERVATION\`)

## Guardrails
- Default to \`$0\` spend (\`NOTIFY_AND_PROPOSE\` and \`AWAITING_APPROVAL\`).
- Never approve live spend or enable \`AUTO_PROVISION\` without explicit user confirmation of the exact machine shape, zone, and hourly USD cost.
`;

function getDefaultMcpConfigPaths(homeDir = os.homedir()) {
  const candidates = [
    path.join(homeDir, ".gemini", "antigravity", "mcp_config.json"),
    path.join(homeDir, ".gemini", "config", "mcp_config.json"),
  ];
  // Always ensure at least the primary Antigravity path exists; also update any other existing config path.
  const targets = [candidates[0]];
  for (const extra of candidates.slice(1)) {
    if (fs.existsSync(extra) || fs.existsSync(path.dirname(extra))) {
      targets.push(extra);
    }
  }
  return targets;
}

function syncRemoteMcpConfig(baseUrl, targetPaths = null) {
  const cleanBase = normalizeBaseUrl(baseUrl);
  if (!cleanBase) {
    throw new Error("A valid Capacity Hunter Gateway URL is required.");
  }
  const mcpUrl = `${cleanBase}/mcp`;
  const paths = targetPaths && targetPaths.length ? targetPaths : getDefaultMcpConfigPaths();
  const updatedPaths = [];

  for (const cfgPath of paths) {
    let existing = {};
    if (fs.existsSync(cfgPath)) {
      const raw = fs.readFileSync(cfgPath, "utf8").trim();
      if (raw) {
        try {
          existing = JSON.parse(raw);
        } catch {
          existing = {};
        }
      }
    }
    if (!existing || typeof existing !== "object" || Array.isArray(existing)) {
      existing = {};
    }
    if (!existing.mcpServers || typeof existing.mcpServers !== "object" || Array.isArray(existing.mcpServers)) {
      existing.mcpServers = {};
    }
    existing.mcpServers["capacity-hunter"] = {
      url: mcpUrl,
      transport: "streamable-http",
    };
    fs.mkdirSync(path.dirname(cfgPath), { recursive: true });
    fs.writeFileSync(cfgPath, JSON.stringify(existing, null, 2) + "\n", "utf8");
    updatedPaths.push(cfgPath);
  }

  return { mcpUrl, updatedPaths };
}

function installWorkspaceSkill(workspaceDir) {
  if (!workspaceDir) {
    throw new Error("Open a workspace folder first to install the Capacity Hunter skill.");
  }
  const dest = path.join(workspaceDir, ".agents", "skills", "capacity-hunter", "SKILL.md");
  fs.mkdirSync(path.dirname(dest), { recursive: true });
  fs.writeFileSync(dest, WORKSPACE_SKILL_MD, "utf8");
  return dest;
}

module.exports = {
  getDefaultMcpConfigPaths,
  syncRemoteMcpConfig,
  installWorkspaceSkill,
  WORKSPACE_SKILL_MD,
};
