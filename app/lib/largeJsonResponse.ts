import { NextResponse } from "next/server";
import { wantsGzip } from "./acceptGzip.cjs";

const MIN_GZIP_BYTES = 1024;

/** body 是路由实际要发送的字节或文本，避免为了压缩再解析、序列化一遍 JSON。 */
export function jsonBodyResponse(request: Request, body: string | ArrayBuffer, init: ResponseInit): NextResponse {
  const response = new NextResponse(body, init);
  const headers = response.headers;
  if (!response.body || request.method !== "GET" || !response.ok || response.status === 206 ||
      headers.has("Content-Range") || headers.has("Content-Encoding") ||
      !/^application\/(?:json|[\w.+-]+\+json)(?:\s*;|$)/i.test(headers.get("Content-Type") || "") ||
      /(?:^|,)\s*no-transform\s*(?:,|$)/i.test(headers.get("Cache-Control") || "")) {
    return response;
  }
  const length = typeof body === "string" ? Buffer.byteLength(body) : body.byteLength;
  if (length < MIN_GZIP_BYTES) return response;

  if (!/(?:^|,)\s*(?:accept-encoding|\*)\s*(?:,|$)/i.test(headers.get("Vary") || "")) {
    headers.append("Vary", "Accept-Encoding");
  }
  if (!wantsGzip(request.headers.get("Accept-Encoding"))) return response;

  // 原始长度描述未编码的表示。流式压缩可随客户端下载取消而中止。
  headers.delete("Content-Length");
  headers.set("Content-Encoding", "gzip");
  return new NextResponse(response.body.pipeThrough(new CompressionStream("gzip")), {
    status: response.status, statusText: response.statusText, headers,
  });
}

/** 对原本使用 NextResponse.json 的路由保持相同的 UTF-8 JSON 表示。 */
export function jsonDataResponse(request: Request, data: unknown, init: ResponseInit): NextResponse {
  const headers = new Headers(init.headers);
  if (!headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  return jsonBodyResponse(request, JSON.stringify(data), { ...init, headers });
}
