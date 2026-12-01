import { NextRequest, NextResponse } from "next/server";

import { apiBase } from "@/lib/apiBase";
import { requireBackendAuthHeaders } from "@/lib/routeAuth";

export async function POST(request: NextRequest) {
  const auth = await requireBackendAuthHeaders({
    "Content-Type": "application/json",
  });
  if (!auth.ok) {
    return auth.response;
  }

  try {
    const rawBody = await request.text();
    let body: unknown = {};
    if (rawBody.trim() !== "") {
      try {
        body = JSON.parse(rawBody);
      } catch {
        return NextResponse.json(
          { error: "invalid_json", detail: "请求体不是有效的 JSON 格式" },
          { status: 400 },
        );
      }
      if (!body || typeof body !== "object" || Array.isArray(body)) {
        return NextResponse.json(
          { error: "invalid_json", detail: "请求体必须是 JSON 对象" },
          { status: 400 },
        );
      }
    }

    const upstream = await fetch(`${apiBase}/api/reports/batch-export/preview`, {
      method: "POST",
      cache: "no-store",
      headers: auth.headers,
      body: JSON.stringify(body),
    });

    const text = await upstream.text();
    if (text) {
      try {
        const parsed = JSON.parse(text);
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
          return NextResponse.json(parsed, {
            status: upstream.status,
            headers: { "Cache-Control": "no-store" },
          });
        }
      } catch {
        // 非 JSON 响应回退包装
      }
    }

    return NextResponse.json(
      { error: "batch export preview failed", detail: text || upstream.statusText },
      { status: upstream.ok ? 502 : upstream.status },
    );
  } catch (error: unknown) {
    return NextResponse.json(
      {
        error: "batch export preview failed",
        detail: error instanceof Error ? error.message : String(error),
      },
      { status: 502 },
    );
  }
}
