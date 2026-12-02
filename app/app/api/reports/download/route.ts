import { NextRequest, NextResponse } from "next/server";
import { apiBase } from "@/lib/apiBase";
import { requireBackendAuthHeaders } from "@/lib/routeAuth";

export async function GET(req: NextRequest) {
  const auth = await requireBackendAuthHeaders();
  if (!auth.ok) {
    return auth.response;
  }

  const rawJobId = req.nextUrl.searchParams.get("job_id");
  const jobId = rawJobId?.trim() ?? "";
  const format = req.nextUrl.searchParams.get("format");
  if (!jobId) {
    return NextResponse.json({ error: "job_id is required" }, { status: 400 });
  }
  if (
    jobId.includes("/") ||
    jobId.includes("\\") ||
    jobId.includes("..") ||
    jobId.includes("\0") ||
    jobId.startsWith(".")
  ) {
    return NextResponse.json({ error: "invalid job_id" }, { status: 400 });
  }

  try {
    const params = new URLSearchParams({
      job_id: jobId,
    });
    if (format) {
      params.set("format", format);
    }
    const revision = req.nextUrl.searchParams.get("analysis_revision");
    if (revision !== null) params.set("analysis_revision", revision);
    const sessionId = req.nextUrl.searchParams.get("review_session_id");
    if (sessionId !== null) params.set("review_session_id", sessionId);
    if (req.nextUrl.searchParams.has("version_tag")) {
      const versionTag = (req.nextUrl.searchParams.get("version_tag") ?? "").trim();
      if (!/^[A-Za-z0-9_-]{1,32}$/.test(versionTag)) {
        return NextResponse.json({ error: "invalid version_tag" }, { status: 400 });
      }
      params.set("version_tag", versionTag);
    }
    const upstream = await fetch(
      `${apiBase}/api/reports/download?${params.toString()}`,
      {
        cache: "no-store",
        headers: auth.headers,
      }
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
          // 非 JSON 错误文本回退为包装错误响应
        }
      }
      return NextResponse.json(
        { error: "report not available", detail: text || upstream.statusText },
        { status: upstream.status }
      );
    }

    const isZip = format === "zip" || format === "bundle";
    const fallbackExt = isZip
      ? "zip"
      : format === "clean_pdf"
        ? "pdf"
        : (format || "pdf");
    const fallbackContentType = isZip
      ? "application/zip"
      : format === "xlsx"
        ? "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        : "application/pdf";
    const safeFallbackId = jobId.replace(/["\r\n\x00-\x1f\x7f\\;]+/g, "") || "report";
    const disposition =
      upstream.headers.get("content-disposition") ||
      `attachment; filename="${safeFallbackId}.${fallbackExt}"`;
    return new NextResponse(upstream.body ?? (await upstream.blob()), {
      status: 200,
      headers: {
        "Content-Type": upstream.headers.get("content-type") || fallbackContentType,
        "Content-Disposition": disposition,
        "Cache-Control": "no-store",
      },
    });
  } catch (e: any) {
    return NextResponse.json(
      { error: "download failed", detail: e?.message || String(e) },
      { status: 502 }
    );
  }
}
