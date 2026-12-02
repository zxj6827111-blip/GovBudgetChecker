import { jsonBodyResponse } from "@/lib/largeJsonResponse";
import { NextResponse } from "next/server";
import { apiBase } from "@/lib/apiBase";
import { fetchWithTimeout } from "@/lib/fetchWithTimeout";
import { requireBackendAuthHeaders } from "@/lib/routeAuth";

export const dynamic = "force-dynamic";

export async function GET(request: Request): Promise<NextResponse> {
  const auth = await requireBackendAuthHeaders();
  if (!auth.ok) return auth.response;
  try {
    const search = new URL(request.url).search;
    const response = await fetchWithTimeout(`${apiBase}/api/reviews/finding-groups${search}`, {
      cache: "no-store",
      headers: auth.headers,
    });
    return jsonBodyResponse(request, await response.text(), {
      status: response.status,
      headers: { "Content-Type": response.headers.get("content-type") ?? "application/json" },
    });
  } catch {
    return NextResponse.json({ detail: "review service unavailable" }, { status: 502 });
  }
}
