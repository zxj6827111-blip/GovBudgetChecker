import assert from "node:assert/strict";
import path from "node:path";
import createJiti from "jiti";
import { NextRequest } from "next/server";

const stubPath = path.resolve(__dirname, "./bffTestHeadersStub.ts");

const jiti = createJiti(__filename, {
  alias: {
    "server-only": stubPath,
    "next/headers": stubPath,
    "@/lib": path.resolve(__dirname, "../lib"),
    "@/components": path.resolve(__dirname, "../app/components"),
  },
});

const { mockCookieState } = jiti(stubPath) as {
  mockCookieState: { token: string };
};

const downloadRoute = jiti(
  path.resolve(__dirname, "../app/api/reports/download/route.ts"),
) as { GET: (req: NextRequest) => Promise<Response> };

const batchExportRoute = jiti(
  path.resolve(__dirname, "../app/api/reports/batch-export/route.ts"),
) as { POST: (req: NextRequest) => Promise<Response> };

const batchPreviewRoute = jiti(
  path.resolve(__dirname, "../app/api/reports/batch-export/preview/route.ts"),
) as { POST: (req: NextRequest) => Promise<Response> };

const materialVersionsRoute = jiti(
  path.resolve(__dirname, "../app/api/reports/material-versions/download/route.ts"),
) as { GET: (req: NextRequest) => Promise<Response> };

async function runTests() {
  const originalFetch = globalThis.fetch;

  try {
    // 1. Unauthenticated -> 401 for both BFF routes
    mockCookieState.token = "";
    const unauthDl = await downloadRoute.GET(
      new NextRequest("http://localhost:3000/api/reports/download?job_id=job-1&format=zip"),
    );
    assert.equal(unauthDl.status, 401);

    const unauthBatch = await batchExportRoute.POST(
      new NextRequest("http://localhost:3000/api/reports/batch-export", {
        method: "POST",
        body: JSON.stringify({ scope_type: "all" }),
      }),
    );
    assert.equal(unauthBatch.status, 401);

    // Authenticated requests below
    mockCookieState.token = "valid-session-token";
    let upstreamBatchCalls = 0;

    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.endsWith("/api/auth/me")) {
        return new Response(JSON.stringify({ user: { username: "tester", is_admin: true } }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.includes("/api/reports/download")) {
        const parsed = new URL(url);
        const jid = parsed.searchParams.get("job_id");
        if (jid === "missing-job") {
          return new Response(JSON.stringify({ detail: "source pdf not found" }), {
            status: 404,
            headers: { "Content-Type": "application/json" },
          });
        }
        return new Response(new Uint8Array([0x50, 0x4b, 0x03, 0x04, 0x01]), {
          status: 200,
          headers: {
            "Content-Type": "application/zip",
            "Content-Disposition": `attachment; filename="${jid}.zip"; filename*=UTF-8''${encodeURIComponent(`${jid}.zip`)}`,
          },
        });
      }
      if (url.endsWith("/api/reports/batch-export")) {
        upstreamBatchCalls += 1;
        const bodyText = typeof init?.body === "string" ? init.body : "";
        const payload = JSON.parse(bodyText || "{}") as Record<string, unknown>;
        if (payload.kind === "empty") {
          return new Response(
            JSON.stringify({
              error: "no_completed_reports",
              detail: "当前所选范围及筛选条件下暂无已完成人工复核的可导出材料",
            }),
            { status: 404, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response(new Uint8Array([0x50, 0x4b, 0x03, 0x04, 0x02]), {
          status: 200,
          headers: {
            "Content-Type": "application/zip",
            "Content-Disposition": "attachment; filename*=UTF-8''%E6%89%B9%E9%87%8F%E5%AF%BC%E5%87%BA.zip",
            "X-Exported-Count": "3",
          },
        });
      }
      if (url.endsWith("/api/reports/batch-export/preview")) {
        const bodyText = typeof init?.body === "string" ? init.body : "";
        const payload = JSON.parse(bodyText || "{}") as Record<string, unknown>;
        if (payload.org_id === "forbidden") {
          return new Response(JSON.stringify({ detail: "organization access denied" }), {
            status: 403,
            headers: { "Content-Type": "application/json" },
          });
        }
        return new Response(
          JSON.stringify({
            ok: true,
            total_completed: 2,
            excluded_uncompleted: 1,
            org_count: 2,
            available_years: [2026],
            completed_years: [2026],
            items: [],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/reports/material-versions/download")) {
        const parsed = new URL(url);
        if (parsed.searchParams.get("slot_id") === "empty-slot") {
          return new Response(JSON.stringify({ error: "no_completed_reports" }), {
            status: 404,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (parsed.searchParams.get("slot_id") === "failed-slot") {
          return Response.json({
            error: "material_versions_export_failed",
            detail: "已复核材料的报告生成失败，请稍后重试。",
          }, { status: 500 });
        }
        if (parsed.searchParams.get("slot_id") === "partial-slot") {
          return new Response(new Uint8Array([0x50, 0x4b, 0x03, 0x04, 0x05]), {
            headers: { "Content-Type": "application/zip", "X-Exported-Count": "1", "X-Failed-Versions": "V2_20250310" },
          });
        }
        return new Response(new Uint8Array([0x50, 0x4b, 0x03, 0x04, 0x05]), {
          status: 200,
          headers: {
            "Content-Type": "application/zip",
            "Content-Disposition": "attachment; filename*=UTF-8''%E5%8E%86%E6%AC%A1%E7%89%88%E6%9C%AC.zip",
            "X-Exported-Count": "2",
          },
        });
      }
      throw new Error(`Unexpected fetch URL: ${url}`);
    }) as typeof fetch;

    // 2. download/route.ts: missing, whitespace, traversal job_ids -> 400
    for (const url of [
      "http://localhost:3000/api/reports/download?format=zip",
      "http://localhost:3000/api/reports/download?job_id=%20%20%20&format=zip",
      "http://localhost:3000/api/reports/download?job_id=..%2Foutside_secret&format=zip",
      "http://localhost:3000/api/reports/download?job_id=..%5Coutside_secret&format=zip",
      "http://localhost:3000/api/reports/download?job_id=%2Fetc%2Fpasswd&format=zip",
      "http://localhost:3000/api/reports/download?job_id=.hidden&format=zip",
      "http://localhost:3000/api/reports/download?job_id=a%2Fb&format=zip",
    ]) {
      const res = await downloadRoute.GET(new NextRequest(url));
      assert.equal(res.status, 400, `Expected 400 for ${url}, got ${res.status}`);
    }

    // 3. download/route.ts: valid trimmed job_id streams zip + headers
    const okDl = await downloadRoute.GET(
      new NextRequest("http://localhost:3000/api/reports/download?job_id=%20job-ok-1%20&format=zip"),
    );
    assert.equal(okDl.status, 200);
    assert.equal(okDl.headers.get("content-type"), "application/zip");
    assert.ok((okDl.headers.get("content-disposition") ?? "").includes("job-ok-1.zip"));
    const okDlBytes = new Uint8Array(await okDl.arrayBuffer());
    assert.equal(okDlBytes[0], 0x50);
    assert.equal(okDlBytes[1], 0x4b);

    // 4. download/route.ts: 404 JSON passthrough
    const notFoundDl = await downloadRoute.GET(
      new NextRequest("http://localhost:3000/api/reports/download?job_id=missing-job&format=zip"),
    );
    assert.equal(notFoundDl.status, 404);
    assert.deepEqual(await notFoundDl.json(), { detail: "source pdf not found" });

    // 5. batch-export/route.ts: malformed JSON & non-object JSON -> 400 without upstream call
    upstreamBatchCalls = 0;
    const badJsonRes = await batchExportRoute.POST(
      new NextRequest("http://localhost:3000/api/reports/batch-export", {
        method: "POST",
        body: "{bad-json",
      }),
    );
    assert.equal(badJsonRes.status, 400);
    assert.equal(upstreamBatchCalls, 0);

    const arrayJsonRes = await batchExportRoute.POST(
      new NextRequest("http://localhost:3000/api/reports/batch-export", {
        method: "POST",
        body: "[1, 2, 3]",
      }),
    );
    assert.equal(arrayJsonRes.status, 400);
    assert.equal(upstreamBatchCalls, 0);

    // 6. batch-export/route.ts: empty body allowed -> defaults to {} and streams zip
    const emptyBodyRes = await batchExportRoute.POST(
      new NextRequest("http://localhost:3000/api/reports/batch-export", {
        method: "POST",
        body: "",
      }),
    );
    assert.equal(emptyBodyRes.status, 200);
    assert.equal(emptyBodyRes.headers.get("content-type"), "application/zip");
    assert.ok((emptyBodyRes.headers.get("content-disposition") ?? "").includes("UTF-8''"));
    assert.equal(upstreamBatchCalls, 1);

    // 7. batch-export/route.ts: 404 JSON passthrough
    const emptyBatchRes = await batchExportRoute.POST(
      new NextRequest("http://localhost:3000/api/reports/batch-export", {
        method: "POST",
        body: JSON.stringify({ kind: "empty" }),
      }),
    );
    assert.equal(emptyBatchRes.status, 404);
    const emptyBatchJson = (await emptyBatchRes.json()) as { error?: string };
    assert.equal(emptyBatchJson.error, "no_completed_reports");
    assert.equal(emptyBodyRes.headers.get("x-exported-count"), "3");

    // 8. download/route.ts: version_tag validation & passthrough
    const badTagRes = await downloadRoute.GET(
      new NextRequest("http://localhost:3000/api/reports/download?job_id=job-1&format=zip&version_tag=../bad"),
    );
    assert.equal(badTagRes.status, 400);
    const okTagRes = await downloadRoute.GET(
      new NextRequest("http://localhost:3000/api/reports/download?job_id=job-1&format=zip&version_tag=V1_20250310"),
    );
    assert.equal(okTagRes.status, 200);

    // 9. batch-export/preview/route.ts
    mockCookieState.token = "";
    const unauthPrev = await batchPreviewRoute.POST(
      new NextRequest("http://localhost:3000/api/reports/batch-export/preview", {
        method: "POST",
        body: JSON.stringify({}),
      }),
    );
    assert.equal(unauthPrev.status, 401);

    mockCookieState.token = "valid-session-token";
    const badPrev = await batchPreviewRoute.POST(
      new NextRequest("http://localhost:3000/api/reports/batch-export/preview", {
        method: "POST",
        body: "{bad",
      }),
    );
    assert.equal(badPrev.status, 400);

    const forbiddenPrev = await batchPreviewRoute.POST(
      new NextRequest("http://localhost:3000/api/reports/batch-export/preview", {
        method: "POST",
        body: JSON.stringify({ org_id: "forbidden" }),
      }),
    );
    assert.equal(forbiddenPrev.status, 403);

    const okPrev = await batchPreviewRoute.POST(
      new NextRequest("http://localhost:3000/api/reports/batch-export/preview", {
        method: "POST",
        body: JSON.stringify({ scope_type: "all" }),
      }),
    );
    assert.equal(okPrev.status, 200);
    assert.equal(((await okPrev.json()) as { total_completed?: number }).total_completed, 2);

    // 10. material-versions/download/route.ts
    mockCookieState.token = "";
    const unauthMv = await materialVersionsRoute.GET(
      new NextRequest("http://localhost:3000/api/reports/material-versions/download?slot_id=slot-1"),
    );
    assert.equal(unauthMv.status, 401);

    mockCookieState.token = "valid-session-token";
    const badMv = await materialVersionsRoute.GET(
      new NextRequest("http://localhost:3000/api/reports/material-versions/download?slot_id=../bad"),
    );
    assert.equal(badMv.status, 400);

    const emptyMv = await materialVersionsRoute.GET(
      new NextRequest("http://localhost:3000/api/reports/material-versions/download?slot_id=empty-slot"),
    );
    assert.equal(emptyMv.status, 404);
    assert.equal((await emptyMv.json()).error, "no_completed_reports");

    const failedMv = await materialVersionsRoute.GET(
      new NextRequest("http://localhost:3000/api/reports/material-versions/download?slot_id=failed-slot"),
    );
    assert.equal(failedMv.status, 500);
    assert.deepEqual(await failedMv.json(), {
      error: "material_versions_export_failed",
      detail: "已复核材料的报告生成失败，请稍后重试。",
    });

    const okMv = await materialVersionsRoute.GET(
      new NextRequest("http://localhost:3000/api/reports/material-versions/download?slot_id=slot-1"),
    );
    assert.equal(okMv.status, 200);
    assert.equal(okMv.headers.get("content-type"), "application/zip");
    assert.equal(okMv.headers.get("x-exported-count"), "2");
    const partialMv = await materialVersionsRoute.GET(
      new NextRequest("http://localhost:3000/api/reports/material-versions/download?slot_id=partial-slot"),
    );
    assert.equal(partialMv.status, 200);
    assert.equal(partialMv.headers.get("x-exported-count"), "1");
    assert.equal(partialMv.headers.get("x-failed-versions"), "V2_20250310");
    assert.equal((await partialMv.arrayBuffer()).byteLength, 5);
  } finally {
    globalThis.fetch = originalFetch;
  }
}

void runTests()
  .then(() => {
    console.log("reportBffRoutes.test.ts passed");
  })
  .catch((error) => {
    console.error(error);
    process.exitCode = 1;
  });
