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
    const upstream = await fetch(`${apiBase}/api/reports/batch-export`, {
      method: "POST",
      cache: "no-store",
      headers: auth.headers,
      body: JSON.stringify(body),
    });

    if (!upstream.ok) {
      const text = await upstream.text();
      if (text) {
        try {
          const parsed = JSON.parse(text);
          if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
            return NextResponse.json(parsed, { status: upstream.status });
          }
        } catch {
          // 非 JSON 错误文本回退为包装错误响应
        }
      }
      return NextResponse.json(
        { error: "batch export failed", detail: text || upstream.statusText },
        { status: upstream.status },
      );
    }

    const disposition =
      upstream.headers.get("content-disposition") ||
      'attachment; filename="reviewed-reports.zip"';
    const responseHeaders: Record<string, string> = {
      "Content-Type": upstream.headers.get("content-type") || "application/zip",
      "Content-Disposition": disposition,
      "Cache-Control": "no-store",
    };
    const exportedCount = upstream.headers.get("x-exported-count");
    if (exportedCount) {
      responseHeaders["X-Exported-Count"] = exportedCount;
    }

    return new NextResponse(upstream.body ?? (await upstream.blob()), {
      status: 200,
      headers: responseHeaders,
    });
  } catch (error: unknown) {
    return NextResponse.json(
      {
        error: "batch export failed",
        detail: error instanceof Error ? error.message : String(error),
      },
      { status: 502 },
    );
  }
}
