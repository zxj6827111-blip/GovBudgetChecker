import { NextRequest, NextResponse } from "next/server";

import { apiBase } from "@/lib/apiBase";
import { requireBackendAuthHeaders } from "@/lib/routeAuth";

export async function GET(req: NextRequest) {
  const auth = await requireBackendAuthHeaders();
  if (!auth.ok) {
    return auth.response;
  }

  const slotId = (req.nextUrl.searchParams.get("slot_id") ?? "").trim();
  if (!slotId) {
    return NextResponse.json({ error: "slot_id is required" }, { status: 400 });
  }
  if (
    slotId.includes("/") ||
    slotId.includes("\\") ||
    slotId.includes("..") ||
    slotId.includes("\0") ||
    slotId.startsWith(".")
  ) {
    return NextResponse.json({ error: "invalid slot_id" }, { status: 400 });
  }

  try {
    const params = new URLSearchParams({ slot_id: slotId });
    const upstream = await fetch(
      `${apiBase}/api/reports/material-versions/download?${params.toString()}`,
      {
        cache: "no-store",
        headers: auth.headers,
      },
    );

    if (!upstream.ok) {
      const text = await upstream.text();
      if (text) {
        try {
          const parsed = JSON.parse(text);
          if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
            return NextResponse.json(parsed, { status: upstream.status });
          }
        } catch {
          // 非 JSON 错误文本回退包装
        }
      }
      return NextResponse.json(
        { error: "material versions not available", detail: text || upstream.statusText },
        { status: upstream.status },
      );
    }

    const safeFallbackId = slotId.replace(/["\r\n\x00-\x1f\x7f\\;]+/g, "") || "material";
    const disposition =
      upstream.headers.get("content-disposition") ||
      `attachment; filename="${safeFallbackId}-versions.zip"`;
    const responseHeaders: Record<string, string> = {
      "Content-Type": upstream.headers.get("content-type") || "application/zip",
      "Content-Disposition": disposition,
      "Cache-Control": "no-store",
    };
    for (const name of ["X-Exported-Count", "X-Failed-Versions"]) {
      const value = upstream.headers.get(name);
      if (value) responseHeaders[name] = value;
    }

    return new NextResponse(upstream.body ?? (await upstream.blob()), {
      status: 200,
      headers: responseHeaders,
    });
  } catch (error: unknown) {
    return NextResponse.json(
      {
        error: "material versions download failed",
        detail: error instanceof Error ? error.message : String(error),
      },
      { status: 502 },
    );
  }
}
