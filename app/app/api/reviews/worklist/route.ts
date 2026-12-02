import { jsonBodyResponse } from "@/lib/largeJsonResponse";
import { NextRequest, NextResponse } from "next/server";
import { apiBase } from "@/lib/apiBase";
import { fetchWithTimeout } from "@/lib/fetchWithTimeout";
import { requireBackendAuthHeaders } from "@/lib/routeAuth";

export const dynamic = "force-dynamic";

/** 清单失败必须显示不可用，不能把数据库异常伪装成零待办。 */
export async function GET(request: NextRequest): Promise<NextResponse> {
  const auth = await requireBackendAuthHeaders();
  if (!auth.ok) return auth.response;
  const upstreamUrl = new URL(`${apiBase}/api/reviews/worklist`);
  request.nextUrl.searchParams.forEach((value, key) => {
    upstreamUrl.searchParams.set(key, value);
  });
  try {
    const response = await fetchWithTimeout(upstreamUrl.toString(), {
      cache: "no-store", headers: auth.headers,
    });
    return jsonBodyResponse(request, await response.text(), {
      status: response.status,
      headers: { "Content-Type": response.headers.get("content-type") ?? "application/json" },
    });
  } catch {
    return NextResponse.json({ detail: "review service unavailable" }, { status: 502 });
  }
}
