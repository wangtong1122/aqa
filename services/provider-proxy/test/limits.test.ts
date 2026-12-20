import { strict as assert } from "node:assert";
import { test } from "node:test";
import { createModelLimiter } from "../src/limits.js";
import { baseRawConfig, makeToken, startProxy, testLimiter } from "./helpers.js";

const env = {
  AQA_REDIS_HOST: "127.0.0.1", AQA_REDIS_PORT: "6379", AQA_REDIS_PASSWORD: "secret",
  AQA_REDIS_TIMEOUT: "3s", AQA_PREFIX: "unit",
};

test("Redis is mandatory and cluster nodes replace the standalone endpoint", () => {
  assert.throws(() => createModelLimiter({}), /AQA_REDIS_PASSWORD/);
  assert.throws(() => createModelLimiter({ ...env, AQA_REDIS_PORT: "" }), /port/);
  assert.throws(() => createModelLimiter({ ...env, AQA_MODEL_LIMITS: '{"*":0}' }), /AQA_MODEL_LIMITS/);
  const cluster = {
    ...env, AQA_REDIS_CLUSTER_NODES: "redis:7001,redis:7002,redis:7003",
    AQA_REDIS_HOST: undefined, AQA_REDIS_PORT: undefined,
  };
  assert.doesNotThrow(() => createModelLimiter(cluster));
  assert.throws(() => createModelLimiter({ ...cluster, AQA_REDIS_HOST: "redis" }), /同时配置/);
  assert.throws(() => createModelLimiter({ ...cluster, AQA_REDIS_CLUSTER_NODES: "redis" }), /host:port/);
});

test("Redis failure makes the proxy unready and blocks upstream requests", async () => {
  const unavailable = async () => { throw new Error("Redis offline"); };
  let requests = 0;
  const proxy = await startProxy(baseRawConfig("http://127.0.0.1:1"), {}, {
    limiter: { ...testLimiter, ready: unavailable, reserve: unavailable },
    fetchImpl: async () => { requests++; return new Response(); },
  });
  try {
    assert.equal((await fetch(proxy.baseUrl + "/health")).status, 200);
    assert.equal((await fetch(proxy.baseUrl + "/ready")).status, 503);
    const response = await fetch(proxy.baseUrl + "/v1/messages", {
      method: "POST", headers: { authorization: "Bearer " + makeToken(), "content-type": "application/json" },
      body: JSON.stringify({ model: "glm-5.1", messages: [{ role: "user", content: "hi" }], max_tokens: 4 }),
    });
    assert.equal(response.status, 503);
    assert.equal(requests, 0);
  } finally {
    await proxy.close();
  }
});

test("two proxy replicas share quotas and release slots", { skip: !process.env.AQA_TEST_REDIS }, async () => {
  const config = { ...process.env, AQA_PREFIX: "aqa_test_" + process.pid, AQA_MODEL_LIMITS: '{"*":1}' };
  const first = createModelLimiter(config);
  const second = createModelLimiter(config);
  try {
    await Promise.all([first.ready(), second.ready()]);
    const a = await first.reserve("A", 2000);
    assert.ok(a);
    assert.equal(await second.reserve("A", 2000), null);
    const b = await second.reserve("B", 2000);
    assert.ok(b);
    await a();
    await b();
    const c = await second.reserve("A", 2000);
    assert.ok(c);
    await c();
  } finally {
    await Promise.all([first.close(), second.close()]);
  }
});
