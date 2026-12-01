const fs = require("node:fs");
const path = require("node:path");

const DEFAULT_DIST_DIR = ".next";
const SOURCE_FOLDERS = new Set(["app", "lib", "node_modules", "public", "tests"]);

function resolveNextDistDir(appDir, value = process.env.GBC_NEXT_DIST_DIR) {
  const configured = value || DEFAULT_DIST_DIR;
  const dir = path.posix.normalize(configured.replaceAll("\\", "/")).replace(/\/$/, "");
  const parts = dir.split("/");
  const rootName = parts[0].toLowerCase();
  if (
    !dir || dir === "." || parts[0] === ".." || path.posix.isAbsolute(dir) ||
    path.win32.isAbsolute(configured) || SOURCE_FOLDERS.has(rootName) ||
    (dir !== DEFAULT_DIST_DIR && rootName === DEFAULT_DIST_DIR)
  ) {
    throw new Error("GBC_NEXT_DIST_DIR 必须指向 app 下独立的构建输出目录");
  }

  // 清理与 Next 构建共用此校验，避免输出目录指向源码或通过软链接串用开发缓存。
  let target = appDir;
  for (const part of parts) {
    target = path.join(target, part);
    const stats = fs.lstatSync(target, { throwIfNoEntry: false });
    if (stats && !stats.isDirectory()) {
      throw new Error(`Next 构建输出路径必须是实际目录：${dir}`);
    }
  }
  if (
    !/^\.next(?:-[^/]+)?$/.test(dir) && fs.existsSync(target) && fs.readdirSync(target).length &&
    !["BUILD_ID", "types/routes.d.ts", "server/pages-manifest.json", "cache/webpack"].some(
      (marker) => fs.existsSync(path.join(target, marker)),
    )
  ) {
    throw new Error(`Next 构建输出路径已有其他文件：${dir}`);
  }
  return dir;
}

module.exports = { DEFAULT_DIST_DIR, resolveNextDistDir };
