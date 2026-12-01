"use strict";

/**
 * 以生产构建启动前端（远程访问用）。
 *
 * - 生产构建目录固定为 app/.next-prod，与 `npm run dev` 使用的 app/.next 互不覆盖，
 *   因此可以边开发边对外服务；
 * - 只监听 127.0.0.1，由 Cloudflare Tunnel 暴露，不经局域网；
 * - 环境变量沿用根目录 .env（与 scripts/next-dev.cjs 同一套前缀规则）。
 *
 * 用法：npm run web:prod
 * 重新构建：GBC_NEXT_DIST_DIR=.next-prod npm --prefix app run build
 */

const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");
const { loadWebEnv } = require("./web-env.cjs");

const projectRoot = path.resolve(__dirname, "..");
const appDir = path.join(projectRoot, "app");
const distDir = ".next-prod";

const { env, webPort } = loadWebEnv();

if (!fs.existsSync(path.join(appDir, distDir, "BUILD_ID"))) {
  process.stderr.write(
    `[web-prod] 找不到生产构建 ${distDir}，先执行：\n` +
      `  GBC_NEXT_DIST_DIR=${distDir} npm --prefix app run build\n`,
  );
  process.exit(1);
}

env.GBC_NEXT_DIST_DIR = distDir;
env.NODE_ENV = "production";

const nextBin = require.resolve("next/dist/bin/next", { paths: [appDir] });
const child = spawn(
  process.execPath,
  [nextBin, "start", "-p", webPort, "-H", "127.0.0.1"],
  { cwd: appDir, env, stdio: "inherit" },
);

child.on("exit", (code) => process.exit(code ?? 0));
for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => child.kill(signal));
}
