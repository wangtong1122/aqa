import { strict as assert } from "node:assert";
import test from "node:test";
import { databaseLoader, databaseOptions } from "../src/database.js";
import { createLogger, silentLogger } from "../src/logger.js";
import { saveRequest } from "../src/recorder.js";
import { createProxyApp, createProxyContext } from "../src/proxy.js";
import { baseRawConfig, makeToken, TEST_SECRET, testLimiter, testRecorder } from "./helpers.js";

test("proxy reads platform MySQL URLs and accepts a separate proxy account", () => {
  const env = { AQA_DATABASE_URL: "mysql+pymysql://user:p%40ss%2Fword@db:3311/app?charset=utf8mb4" };
  const options = databaseOptions(env);
  assert.equal(options.host, "db");
  assert.equal(options.port, 3311);
  assert.equal(options.password, "p@ss/word");
  assert.equal(options.database, "app");
  assert.equal(databaseOptions({ ...env, AQA_PROXY_DATABASE_URL: "mysql://reader@db/app" }).user, "reader");
  assert.throws(() => databaseOptions({ NODE_ENV: "production" }), /AQA_DATABASE_HOST/);
});

test("split database settings use the raw password and take priority over a retired URL", () => {
  const env = {
    AQA_DATABASE_HOST: "mysql", AQA_DATABASE_PORT: "3306", AQA_DATABASE_USERNAME: "aqa",
    AQA_DATABASE_NAME: "platform", AQA_DATABASE_PASSWORD: "x@%2F/:# ",
    AQA_DATABASE_URL: "mysql://retired@old/db",
  };
  const db = databaseOptions(env);
  assert.equal(db.host, "mysql");
  assert.equal(db.port, 3306);
  assert.equal(db.user, "aqa");
  assert.equal(db.database, "platform");
  assert.equal(db.password, env.AQA_DATABASE_PASSWORD);
  assert.throws(() => databaseOptions({ ...env, AQA_DATABASE_PASSWORD: "" }), /PASSWORD/);
  assert.throws(() => databaseOptions({ ...env, AQA_DATABASE_PORT: "65536" }), /PORT/);
});

test("authenticated requests see the latest database snapshot and never fall back to stale models", async () => {
  const env = { AQA_TASK_TOKEN_SECRET: TEST_SECRET };
  const raw = baseRawConfig("https://example.com");
  let stored: string | undefined = JSON.stringify(raw);
  let reads = 0;
  const load = databaseLoader(env, async () => {
    reads++;
    return stored;
  });
  const ctx = createProxyContext(await load(), env, silentLogger, testRecorder, { limiter: testLimiter });
  ctx.loadModels = load;
  const app = createProxyApp(ctx);
  await new Promise<void>((resolve) => app.server.listen(0, "127.0.0.1", resolve));
  try {
    const addr = app.server.address();
    assert.ok(addr && typeof addr !== "string");
    const url = `http://127.0.0.1:${addr.port}/v1/models`;
    const headers = { Authorization: `Bearer ${makeToken()}` };
    assert.equal((await fetch(url)).status, 401);
    assert.equal(reads, 1);
    stored = JSON.stringify({ ...raw, models: { replacement: raw.models["local-model"] }, routes: {} });
    const list = await (await fetch(url, { headers })).json() as { data: { id: string }[] };
    assert.deepEqual(list.data.map((m) => m.id), ["replacement"]);
    stored = JSON.stringify({ ...raw, models: {}, routes: {} });
    assert.deepEqual((await load()).config.models, {});
    stored = undefined;
    assert.deepEqual((await load()).config.models, {});
    for (stored of ["", "invalid", "{}"]) {
      assert.equal((await fetch(url, { headers })).status, 503);
    }
    stored = JSON.stringify(raw);
    assert.equal((await fetch(url, { headers })).status, 200);
  } finally {
    app.server.close();
    await app.idle();
  }
});

test("failed trace insert retries usage with the same id and never logs SQL or credentials", async () => {
  const logs: string[] = [];
  const logger = createLogger({ write: (line) => logs.push(line) });
  const calls: { id: string; trace: unknown }[] = [];
  const usage = {
    ts: new Date().toISOString(), request_id: "req-1", task_id: "task", project: "demo",
    workflow: "test", model_alias: "model", upstream_model: "test", provider: "provider",
    endpoint: "messages", stream: false, status: 200, outcome: "completed" as const,
    duration_ms: 8, input_tokens: 300, output_tokens: 12,
  };
  await saveRequest({
    ...testRecorder,
    async record(row, trace) {
      calls.push({ id: row.request_id, trace });
      const code = trace ? "ETIMEDOUT" : "ER_DUP_ENTRY";
      throw Object.assign(new Error("private SQL data"), { code });
    },
  }, logger, usage, { ...usage, upstream_url: "https://example.com", upstream_headers: {}, request_body: { password: "hidden" } });
  assert.equal(calls.length, 2);
  assert.equal(calls[0].id, calls[1].id);
  assert.ok(calls[0].trace && !JSON.stringify(calls[0].trace).includes("hidden"));
  assert.equal(calls[1].trace, undefined);
  assert.equal(logs.length, 1);
  assert.ok(!logs[0].includes("private SQL data"));
});
