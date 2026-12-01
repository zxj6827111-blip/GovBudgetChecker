const { createHash } = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const { PHASE_DEVELOPMENT_SERVER, PHASE_PRODUCTION_BUILD } = require("next/constants");
const { DEFAULT_DIST_DIR, resolveNextDistDir } = require("./next-output.cjs");
const baseTypes = require("./tsconfig.json");

/** @type {import('next').NextConfig} */
const nextConfig = {
  outputFileTracingRoot: __dirname,
  typedRoutes: true,
  // Preserve the request origin through middleware redirects, including IP
  // addresses. Next's URL normalization otherwise rewrites them to localhost.
  skipMiddlewareUrlNormalize: true,
};

module.exports = (phase) => {
  const distDir = resolveNextDistDir(__dirname);
  if (distDir === DEFAULT_DIST_DIR) {
    return { ...nextConfig, distDir };
  }

  // Next 会重写 next-env.d.ts。两个模式用各自的类型入口，避免它们编译对方的路由。
  const configName = `.tsconfig-next-${createHash("sha256").update(distDir).digest("hex").slice(0, 16)}.json`;
  if (phase === PHASE_DEVELOPMENT_SERVER || phase === PHASE_PRODUCTION_BUILD) {
    const configPath = path.join(__dirname, configName);
    const include = baseTypes.include.map((entry) =>
      entry === `${DEFAULT_DIST_DIR}/types/**/*.ts` ? `${distDir}/types/**/*.ts` : entry,
    );
    const config = JSON.stringify({ extends: "./tsconfig.json", include }, null, 2) + "\n";
    if (!fs.existsSync(configPath) || fs.readFileSync(configPath, "utf8") !== config) {
      fs.writeFileSync(configPath, config);
    }
  }
  return { ...nextConfig, distDir, typescript: { tsconfigPath: configName } };
};
