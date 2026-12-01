"use strict";

/**
 * 压缩代理：cloudflared(3002) -> 本机 Next 生产服务(3001)。
 *
 * 背景：任务详情接口单个响应约 19MB，Next 的 route handler 不做压缩，
 * 而 Cloudflare 只能在边缘压缩，隧道这一段仍要原样上传 19MB。
 * 这里在回源侧对文本类响应做 gzip，隧道只传约 1MB。
 *
 * 用法：npm run web:compress
 * 隧道 ingress 指向 http://127.0.0.1:3002。
 */

const http = require("node:http");
const { pipeline } = require("node:stream");
const zlib = require("node:zlib");
const { loadWebEnv } = require("./web-env.cjs");

const { env, webPort } = loadWebEnv();
const LISTEN_HOST = "127.0.0.1";
const LISTEN_PORT = Number(env.GBC_COMPRESS_PORT || "3002");
const UPSTREAM_HOST = "127.0.0.1";
const UPSTREAM_PORT = Number(webPort);

const COMPRESSIBLE = /^(application\/(json|javascript|xml|x-ndjson|rsc\+json|x-component)|text\/|image\/svg\+xml)/i;
const SKIP_TYPES = /^(text\/event-stream|application\/(zip|gzip|pdf|octet-stream))/i;

function wantsGzip(header) {
  const qualities = new Map();
  for (const coding of (header || "").toLowerCase().split(",")) {
    const [name, ...parameters] = coding.split(";").map((part) => part.trim());
    if (name !== "gzip" && name !== "*") continue;
    const quality = parameters.length === 0 ? 1 : Number(
      /^q\s*=\s*(0(?:\.\d{0,3})?|1(?:\.0{0,3})?)$/.exec(parameters[0])?.[1] || 0,
    );
    // 显式 gzip 权重优先于通配符。重复声明中只要有 q=0 就尊重禁用。
    qualities.set(name, Math.min(qualities.get(name) ?? 1, quality));
  }
  return (qualities.get("gzip") ?? qualities.get("*") ?? 0) > 0;
}

const server = http.createServer((req, res) => {
  const upstream = http.request(
    { host: UPSTREAM_HOST, port: UPSTREAM_PORT, method: req.method, path: req.url, headers: req.headers },
    (up) => {
      const headers = { ...up.headers };
      const type = headers["content-type"] || "";
      const compressible =
        !headers["content-encoding"] &&
        !SKIP_TYPES.test(type) &&
        COMPRESSIBLE.test(type) &&
        req.method !== "HEAD" &&
        !["204", "304"].includes(String(up.statusCode));

      delete headers["transfer-encoding"];
      if (compressible && !/(^|,)\s*(?:accept-encoding|\*)\s*(,|$)/i.test(headers["vary"] || "")) {
        headers["vary"] = headers["vary"] ? `${headers["vary"]}, Accept-Encoding` : "Accept-Encoding";
      }
      const useGzip = compressible && wantsGzip(req.headers["accept-encoding"]);
      if (useGzip) {
        delete headers["content-length"];
        headers["content-encoding"] = "gzip";
      }
      res.writeHead(up.statusCode || 502, up.statusMessage, headers);
      // 下载提前关闭时，pipeline 会一起销毁上游响应和压缩流。
      if (useGzip) {
        pipeline(up, zlib.createGzip({ level: 6 }), res, () => {});
      } else {
        pipeline(up, res, () => {});
      }
    },
  );

  upstream.on("error", (error) => {
    if (res.destroyed || res.writableEnded) return;
    if (res.headersSent) {
      res.destroy();
      return;
    }
    res.writeHead(502, { "content-type": "application/json" });
    res.end(JSON.stringify({ detail: `upstream unavailable: ${error.code || error.message}` }));
  });

  // 也覆盖上游还没返回响应头、pipeline 尚未建立时的取消。
  res.once("close", () => {
    if (!res.writableFinished) upstream.destroy();
  });
  req.once("aborted", () => upstream.destroy());
  req.pipe(upstream);
});

server.keepAliveTimeout = 65_000;
server.headersTimeout = 66_000;
server.listen(LISTEN_PORT, LISTEN_HOST, () => {
  process.stdout.write(`[web-compress] ${LISTEN_HOST}:${server.address().port} -> ${UPSTREAM_HOST}:${UPSTREAM_PORT}\n`);
});
