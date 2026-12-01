import assert from "node:assert/strict";
import { gunzipSync } from "node:zlib";
import { jsonBodyResponse, jsonDataResponse } from "../lib/largeJsonResponse";

const payload = { text: "财政".repeat(600) };
const raw = JSON.stringify(payload);
const init = { headers: { "Content-Type": "application/json", Vary: "Origin" } };

function request(encoding: string) {
  return new Request("http://localhost/api/jobs/test", { headers: { "Accept-Encoding": encoding } });
}

async function checkCompressedJson() {
  const response = jsonDataResponse(request("gzip"), payload, init);
  assert.equal(response.headers.get("Content-Encoding"), "gzip");
  assert.equal(response.headers.get("Vary"), "Origin, Accept-Encoding");
  assert.deepEqual(gunzipSync(Buffer.from(await response.arrayBuffer())), Buffer.from(raw));
}

async function checkBinaryBodyAndNegotiation() {
  const bytes = new TextEncoder().encode(raw);
  const options = { headers: { ...init.headers, "Content-Length": String(bytes.byteLength) } };
  const compressed = jsonBodyResponse(request("gzip"), bytes.buffer, options);
  assert.equal(compressed.headers.get("Content-Length"), null);
  assert.deepEqual(gunzipSync(Buffer.from(await compressed.arrayBuffer())), Buffer.from(bytes));
  const identity = jsonBodyResponse(request("gzip;q=0, *;q=1"), bytes.buffer, options);
  assert.equal(identity.headers.get("Content-Encoding"), null);
  assert.equal(identity.headers.get("Content-Length"), String(bytes.byteLength));
  assert.equal(identity.headers.get("Vary"), "Origin, Accept-Encoding");
  assert.equal(await identity.text(), raw);
}

async function checkUnchangedResponses() {
  for (const [body, options] of [
    ["{}", init],
    [raw, { headers: { "Content-Type": "application/pdf" } }],
    [raw, { headers: { "Content-Type": "text/event-stream" } }],
    [raw, { ...init, status: 206 }],
    [raw, { headers: { ...init.headers, "Cache-Control": "private, no-transform" } }],
  ] as const) {
    const response = jsonBodyResponse(request("gzip"), body, options);
    assert.equal(response.headers.get("Content-Encoding"), null);
    assert.equal(await response.text(), body);
  }
}

async function run() {
  await checkCompressedJson();
  await checkBinaryBodyAndNegotiation();
  await checkUnchangedResponses();
  console.log("largeJsonResponse.test.ts passed");
}

run().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
