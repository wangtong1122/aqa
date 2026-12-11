import { strict as assert } from "node:assert";
import { createHmac } from "node:crypto";
import test from "node:test";
import { extractTaskToken, signTaskToken, verifyTaskToken } from "../src/task-token.js";
import { TEST_SECRET } from "./helpers.js";

const now = 1_800_000_000;
const payload = { tid: "t-1", prj: "demo", wf: "case_design", mdl: "glm-5.1", exp: now + 60 };

test("signTaskToken/verifyTaskToken roundtrip", () => {
  const token = signTaskToken(payload, TEST_SECRET);
  assert.match(token, /^aqa1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/);
  assert.ok(!token.includes("="));
  const result = verifyTaskToken(token, TEST_SECRET, now);
  assert.deepEqual(result, { ok: true, payload });
});

test("token format matches the shared spec (independent reference implementation)", () => {
  // 模拟 Python 侧：json.dumps 默认带空格，签名覆盖编码后的文本，因此仍能通过校验。
  const json = '{"tid": "t-py", "prj": "p", "wf": "w", "exp": 1800000060}';
  const b64 = (buf: Buffer) => buf.toString("base64").replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  const signingInput = `aqa1.${b64(Buffer.from(json, "utf8"))}`;
  const token = `${signingInput}.${b64(createHmac("sha256", TEST_SECRET).update(signingInput).digest())}`;
  const result = verifyTaskToken(token, TEST_SECRET, now);
  assert.equal(result.ok, true);
  if (result.ok) {
    assert.equal(result.payload.tid, "t-py");
    assert.equal(result.payload.mdl, undefined);
  }
  // 反向：Node 签发的 token 的签名也符合参考实现。
  const nodeToken = signTaskToken(payload, TEST_SECRET);
  const [v, p, s] = nodeToken.split(".");
  assert.equal(s, b64(createHmac("sha256", TEST_SECRET).update(`${v}.${p}`).digest()));
});

test("verifyTaskToken rejects expired tokens (exp < now) but accepts exp == now", () => {
  assert.deepEqual(verifyTaskToken(signTaskToken({ ...payload, exp: now - 1 }, TEST_SECRET), TEST_SECRET, now), {
    ok: false,
    reason: "expired",
  });
  assert.equal(verifyTaskToken(signTaskToken({ ...payload, exp: now }, TEST_SECRET), TEST_SECRET, now).ok, true);
});

test("verifyTaskToken rejects tampered payload / signature / wrong secret", () => {
  const token = signTaskToken(payload, TEST_SECRET);
  const [v, p, s] = token.split(".") as [string, string, string];
  const forgedPayload = Buffer.from(JSON.stringify({ ...payload, tid: "other" })).toString("base64url");
  assert.deepEqual(verifyTaskToken(`${v}.${forgedPayload}.${s}`, TEST_SECRET, now), {
    ok: false,
    reason: "bad_signature",
  });
  const flipped = s.slice(0, -1) + (s.endsWith("A") ? "B" : "A");
  assert.equal(verifyTaskToken(`${v}.${p}.${flipped}`, TEST_SECRET, now).ok, false);
  assert.equal(verifyTaskToken(token, `${TEST_SECRET}-x`, now).ok, false);
  assert.deepEqual(verifyTaskToken(`${v}.${p}.${s}=`, TEST_SECRET, now), { ok: false, reason: "malformed" });
});

test("verifyTaskToken rejects malformed tokens and invalid payloads", () => {
  for (const bad of ["", "abc", "aqa2.x.y", "aqa1..x", "aqa1.x", "aqa1.a.b.c"]) {
    assert.equal(verifyTaskToken(bad, TEST_SECRET, now).ok, false, bad);
  }
  // 签名正确但 payload 缺字段
  const noTid = signTaskToken({ ...payload, tid: "" }, TEST_SECRET);
  assert.deepEqual(verifyTaskToken(noTid, TEST_SECRET, now), { ok: false, reason: "invalid_payload" });
  const floatExp = signTaskToken({ ...payload, exp: now + 0.5 }, TEST_SECRET);
  assert.deepEqual(verifyTaskToken(floatExp, TEST_SECRET, now), { ok: false, reason: "invalid_payload" });
});

test("extractTaskToken reads Authorization Bearer first, then x-api-key", () => {
  assert.equal(extractTaskToken({ authorization: "Bearer abc" }), "abc");
  assert.equal(extractTaskToken({ authorization: "bearer   abc  " }), "abc");
  assert.equal(extractTaskToken({ "x-api-key": "k1" }), "k1");
  assert.equal(extractTaskToken({ authorization: "Bearer a", "x-api-key": "k1" }), "a");
  assert.equal(extractTaskToken({ authorization: "Basic xyz", "x-api-key": "k1" }), "k1");
  assert.equal(extractTaskToken({}), undefined);
});
