import { strict as assert } from "node:assert";
import test from "node:test";
import { databaseLoader, databaseOptions } from "../src/database.js";
import { silentLogger } from "../src/logger.js";
import { createProxyApp, createProxyContext } from "../src/proxy.js";
import { baseRawConfig, makeToken, TEST_SECRET } from "./helpers.js";

test("proxy reads platform MySQL URLs and accepts a separate read-only account", () => {
  const env = { AQA_DATABASE_URL: "mysql+pymysql://user:p%40ss%2Fword@db:3311/app?charset=utf8mb4" };
  const options = databaseOptions(env);
  assert.equal(options.host, "db");
  assert.equal(options.port, 3311);
  assert.equal(options.password, "p@ss/word");
  assert.equal(options.database, "app");
  assert.equal(databaseOptions({ ...env, AQA_PROXY_DATABASE_URL: "mysql://reader@db/app" }).user, "reader");
  assert.throws(() => databaseOptions({ NODE_ENV: "production" }), /AQA_DATABASE_URL/);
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
  const ctx = createProxyContext(await load(), env, silentLogger);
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
