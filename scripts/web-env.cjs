"use strict";

const fs = require("node:fs");
const path = require("node:path");

const ENV_KEY_PREFIXES = [
  "GOVBUDGET_", "BACKEND_", "DATABASE_", "AI_EXTRACTOR_", "LOCAL_DATA_",
  "LOCAL_UPLOADS_", "USER_SESSION_", "READY_", "MAX_UPLOAD_", "GBC_",
];

function loadWebEnv() {
  const env = { ...process.env };
  let content = "";
  try {
    content = fs.readFileSync(path.join(__dirname, "..", ".env"), "utf8");
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }

  for (const line of content.split(/\r?\n/)) {
    const match = line.trim().match(/^([A-Za-z_][A-Za-z0-9_]*)=(.*)$/);
    if (!match) continue;
    const [, key, rawValue] = match;
    if (ENV_KEY_PREFIXES.some((prefix) => key.startsWith(prefix)) && !env[key]) {
      env[key] = rawValue.trim().replace(/^["']|["']$/g, "");
    }
  }
  return { env, webPort: env.GBC_WEB_PORT || "3001" };
}

module.exports = { loadWebEnv };
