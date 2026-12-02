import { jsonBodyResponse } from "@/lib/largeJsonResponse";
import { NextRequest, NextResponse } from "next/server";
import { apiBase } from "@/lib/apiBase";
import { fetchWithTimeout } from "@/lib/fetchWithTimeout";
import { backendAuthHeadersWithSession } from "@/lib/backendAuthServer";
import { requireBackendAuthHeaders } from "@/lib/routeAuth";

export const dynamic = "force-dynamic";

export async function GET(
  request: NextRequest,
  { params }: { params: Promise<{ job_id: string }> }
) {
  const auth = await requireBackendAuthHeaders();
  if (!auth.ok) {
    return auth.response;
  }

  if (request.nextUrl.searchParams.get("view") === "summary" && process.env.GBC_REVIEW_DETAIL_VIEW === "full") {
    // 运行时回退无需重构建页面。受权工作台收到显式回退标识后执行旧读取。
    return NextResponse.json({ review_view: "legacy", reason: "summary_disabled" }, {
      headers: { "Cache-Control": "private, no-store" },
    });
  }

  const jobId = encodeURIComponent((await params).job_id);
  try {
    const url = new URL(`${apiBase}/api/jobs/${jobId}`);
    for (const name of ["analysis_revision", "review_session_id", "view", "expected_revision", "issue_id", "cursor", "check_id"]) {
      const value = request.nextUrl.searchParams.get(name);
      if (value) url.searchParams.set(name, value);
    }
    const res = await fetchWithTimeout(url.toString(), {
      cache: "no-store",
      headers: auth.headers,
    });
    const body = await res.arrayBuffer();
    return jsonBodyResponse(request, body, {
      status: res.status,
      headers: {
        "Content-Type": res.headers.get("content-type") ?? "application/json",
        "Cache-Control": "private, no-store",
        ...(res.headers.has("Server-Timing") ? { "Server-Timing": res.headers.get("Server-Timing")! } : {}),
      },
    });
  } catch (error) {
    console.error("Failed to fetch job detail:", error);
    return NextResponse.json(
      { detail: "backend service unavailable" },
      { status: error instanceof Error && error.name === "AbortError" ? 504 : 502 },
    );
  }
}

export async function DELETE(
  _request: NextRequest,
  { params }: { params: Promise<{ job_id: string }> }
) {
  const jobId = encodeURIComponent((await params).job_id);
  try {
    const res = await fetchWithTimeout(`${apiBase}/api/jobs/${jobId}`, {
      method: "DELETE",
      headers: await backendAuthHeadersWithSession({ "Content-Type": "application/json" }),
    });
    const text = await res.text();
    let data: any;
    try {
      data = JSON.parse(text);
    } catch {
      data = { raw: text };
    }
    return NextResponse.json(data, { status: res.status });
  } catch (error) {
    console.error("Failed to delete job:", error);
    return NextResponse.json(
      { error: "Internal server error" },
      { status: 500 }
    );
  }
}
