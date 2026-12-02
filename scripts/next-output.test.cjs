const assert = require("node:assert/strict");
const { spawn, spawnSync } = require("node:child_process");
const { once } = require("node:events");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { test } = require("node:test");
const { gunzipSync } = require("node:zlib");

function createFixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "gbc-next-output-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const workspace = path.join(__dirname, "..");
  const write = (file, contents) => {
    const target = path.join(root, file);
    fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.writeFileSync(target, contents);
  };
  for (const file of [
    "app/lib/acceptGzip.cjs", "app/next-output.cjs", "app/next.config.js", "app/tsconfig.json",
    "scripts/next-build.cjs", "scripts/web-prod.cjs", "scripts/web-compress.cjs", "scripts/web-env.cjs",
  ]) {
    write(file, fs.readFileSync(path.join(workspace, file)));
  }
  write("app/node_modules/next/dist/bin/next.js",
    "console.log(JSON.stringify({ args: process.argv.slice(2), port: process.env.GBC_WEB_PORT }));\n");
  write("app/node_modules/next/constants.js",
    'module.exports = { PHASE_PRODUCTION_BUILD: "build", PHASE_DEVELOPMENT_SERVER: "dev" };\n');
  write("app/node_modules/@next/env/index.js", "exports.loadEnvConfig = () => {};\n");
  return { root, write };
}

function runNode(root, args, env) {
  const result = spawnSync(process.execPath, args, {
    cwd: root, env: { ...process.env, GBC_NEXT_DIST_DIR: "", GBC_WEB_PORT: "", GBC_SKIP_NEXT_CACHE_CLEAR: "", ...env },
    encoding: "utf8",
  });
  assert.equal(result.status, 0, result.stderr);
  return result.stdout;
}

async function startProxy(t, root, env) {
  const proxy = spawn(process.execPath, ["scripts/web-compress.cjs"], {
    cwd: root, env: { ...process.env, GBC_WEB_PORT: "", GBC_COMPRESS_PORT: "", ...env },
    stdio: ["ignore", "pipe", "inherit"],
  });
  t.after(async () => {
    if (proxy.exitCode === null && proxy.signalCode === null) {
      proxy.kill();
      await once(proxy, "exit");
    }
  });
  const [ready] = await once(proxy.stdout, "data", { signal: AbortSignal.timeout(5000) });
  const [, port] = /127\.0\.0\.1:(\d+) ->/.exec(ready.toString());
  return port;
}

test("每个 Next 类型配置只引用自己输出目录的路由", (t) => {
  const { root } = createFixture(t);
  const createConfig = (distDir) => JSON.parse(runNode(root, [
    "-p", "JSON.stringify(require('./app/next.config.js')('build'))",
  ], { GBC_NEXT_DIST_DIR: distDir }));
  const development = createConfig(".next");
  const production = createConfig(".next-prod");
  const custom = createConfig("custom-build");
  const readTypes = (filename) => JSON.parse(fs.readFileSync(path.join(root, "app", filename), "utf8"));
  const base = readTypes("tsconfig.json");
  assert.equal(development.typescript, undefined);
  assert.ok(base.exclude.includes("next-env.d.ts"));
  assert.deepEqual(base.include.filter((entry) => entry.endsWith("/types/**/*.ts")), [".next/types/**/*.ts"]);
  assert.notEqual(production.typescript.tsconfigPath, custom.typescript.tsconfigPath);
  for (const config of [production, custom]) {
    const generated = readTypes(config.typescript.tsconfigPath);
    assert.equal(generated.extends, "./tsconfig.json");
    assert.deepEqual(generated.include.filter((entry) => entry.endsWith("/types/**/*.ts")), [
      `${config.distDir}/types/**/*.ts`,
    ]);
  }
});

test("生产构建只清除所选输出目录", (t) => {
  const { root, write } = createFixture(t);
  write("app/.next/development-sentinel", "development");
  write("app/.next-prod/BUILD_ID", "old build");
  const output = runNode(root, ["scripts/next-build.cjs"], { GBC_NEXT_DIST_DIR: ".next-prod" });
  assert.match(output, /cleared app\/\.next-prod cache/);
  assert.equal(fs.readFileSync(path.join(root, "app/.next/development-sentinel"), "utf8"), "development");
  assert.ok(!fs.existsSync(path.join(root, "app/.next-prod/BUILD_ID")));
});

test("生产启动优先使用进程端口，然后读取根环境文件", (t) => {
  const { root, write } = createFixture(t);
  write("app/.next-prod/BUILD_ID", "existing build");
  write(".env", 'GBC_WEB_PORT="4312"\n');
  for (const [env, expected] of [[{}, "4312"], [{ GBC_WEB_PORT: "4313" }, "4313"]]) {
    const result = JSON.parse(runNode(root, ["scripts/web-prod.cjs"], env));
    assert.equal(result.port, expected);
    assert.deepEqual(result.args, ["start", "-p", expected, "-H", "127.0.0.1"]);
  }
});

test("压缩代理沿用生产端口配置并尊重 gzip 权重", async (t) => {
  const { root, write } = createFixture(t);
  const upstreams = [];
  t.after(() => Promise.all(upstreams.map((server) => new Promise((resolve) => server.close(resolve)))));
  for (const body of ["root env", "process env"]) {
    const server = http.createServer((_req, res) => {
      res.writeHead(200, { "Content-Type": "text/plain", "Content-Length": body.length, Vary: "Accept-Language" });
      res.end(body);
    });
    upstreams.push(server);
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
  }
  write(".env", `GBC_WEB_PORT="${upstreams[0].address().port}"\nGBC_COMPRESS_PORT='0'\n`);

  for (const [index, override] of ["", String(upstreams[1].address().port)].entries()) {
    await t.test(override ? "进程环境覆盖根 .env" : "从根 .env 选取端口", async (subtest) => {
      const port = await startProxy(subtest, root, { GBC_WEB_PORT: override });
      for (const [header, compressed] of [
        [undefined, false], ["br", false], ["gzip", true], ["br, GZIP ; Q=0.4", true],
        ["gzip;q=0", false], ["gzip;q=0.000, *;q=1", false], ["*;q=0", false], ["*;q=0.5", true],
      ]) {
        const options = { agent: false, headers: header ? { "Accept-Encoding": header } : {} };
        const { headers, buf } = await new Promise((resolve, reject) => {
          http.get(`http://127.0.0.1:${port}/`, options, async (res) => {
            try {
              const chunks = [];
              for await (const chunk of res) chunks.push(chunk);
              assert.equal(res.statusCode, 200);
              resolve({ headers: res.headers, buf: Buffer.concat(chunks) });
            } catch (error) {
              reject(error);
            }
          }).on("error", reject);
        });
        assert.equal(headers["content-encoding"], compressed ? "gzip" : undefined, header);
        assert.equal(headers.vary, "Accept-Language, Accept-Encoding");
        assert.equal((compressed ? gunzipSync(buf) : buf).toString(), ["root env", "process env"][index]);
      }
    });
  }
});

test("客户端下载中断后释放上游连接", async (t) => {
  const { root, write } = createFixture(t);
  const upstream = http.createServer();
  t.after(() => {
    upstream.closeAllConnections();
    return new Promise((resolve) => upstream.close(resolve));
  });
  upstream.listen(0, "127.0.0.1");
  await once(upstream, "listening");
  write(".env", `GBC_WEB_PORT=${upstream.address().port}\nGBC_COMPRESS_PORT=0\n`);
  const port = await startProxy(t, root);

  for (const [name, encoding] of [["等待上游响应", null], ["原文传输", "identity"], ["gzip 传输", "gzip"]]) {
    await t.test(name, async (subtest) => {
      const signal = AbortSignal.timeout(3000);
      const requestOnUpstream = once(upstream, "request", { signal });
      const client = http.get(`http://127.0.0.1:${port}/`, {
        agent: false,
        headers: { "Accept-Encoding": encoding || "identity" },
      });
      client.on("error", () => {});
      subtest.after(() => client.destroy());
      const [, res] = await requestOnUpstream;
      const released = once(res, "close", { signal });
      if (encoding) {
        const responseOnClient = once(client, "response", { signal });
        res.writeHead(200, { "Content-Type": "text/plain" });
        res.write("partial download\n");
        const [download] = await responseOnClient;
        assert.equal(download.headers["content-encoding"], encoding === "gzip" ? "gzip" : undefined);
      }
      client.destroy();
      await released;
      assert.equal(res.writableFinished, false);
      assert.equal(res.socket.destroyed, true);
    });
  }
});
