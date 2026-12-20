import { strict as assert } from "node:assert";
import { createCipheriv, randomBytes } from "node:crypto";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { databaseLoader } from "../src/database.js";
import { createLogger } from "../src/logger.js";
import { createProxyApp, createProxyContext } from "../src/proxy.js";
import { decryptSecretValue } from "../src/secret.js";
import { signTaskToken } from "../src/task-token.js";
import { buildForwardHeaders } from "../src/upstream.js";
import { TEST_SECRET, testLimiter } from "./helpers.js";

function encryptLikePython(plain: string, keyB64: string): string {
  const key = Buffer.from(keyB64, "base64");
  const nonce = randomBytes(12);
  const cipher = createCipheriv("aes-256-gcm", key, nonce);
  cipher.setAAD(Buffer.from("aqa-credential", "utf8"));
  const ct = Buffer.concat([cipher.update(plain, "utf8"), cipher.final()]);
  const tag = cipher.getAuthTag();
  return `enc:v1:${Buffer.concat([nonce, ct, tag]).toString("base64")}`;
}

test("decryptSecretValue decrypts Python enc:v1 AES-256-GCM ciphertext and passes plaintext through", () => {
  const keyB64 = randomBytes(32).toString("base64");
  const enc = encryptLikePython("sk-live-secret-9988", keyB64);
  assert.equal(decryptSecretValue(enc, { AQA_SECRET_KEY: keyB64 }), "sk-live-secret-9988");
  assert.equal(decryptSecretValue("sk-plain-dev", {}), "sk-plain-dev");
  assert.throws(() => decryptSecretValue(enc, {}), /AQA_SECRET_KEY/);
});

test("model keys are isolated and Cangqiong always uses its fixed AppID", () => {
  const keyB64 = randomBytes(32).toString("base64");
  const env = { AQA_SECRET_KEY: keyB64, FALLBACK_KEY: "sk-env-fallback" };

  // OpenAI：模型加密 api_key 优先于模型环境变量
  const openaiHeaders = buildForwardHeaders(
    {},
    {
      provider: { type: "openai" },
      model: {
        provider: "local-openai",
        protocol: "openai_chat",
        upstream_url: "https://api.example.com/v1/chat/completions",
        upstream_model: "qwen-max",
        enable_thinking: false,
        api_key: encryptLikePython("sk-model-own-key", keyB64),
        api_key_env: "FALLBACK_KEY",
      },
      upstreamUrl: "https://api.example.com/v1/chat/completions",
      env,
      hasBody: true,
    }
  );
  assert.equal(openaiHeaders.get("authorization"), "Bearer sk-model-own-key");

  // Anthropic：使用模型独立环境变量
  const anthHeaders = buildForwardHeaders(
    {},
    {
      provider: { type: "anthropic", anthropic_version: "2023-06-01" },
      model: {
        provider: "local-anthropic",
        api_key_env: "FALLBACK_KEY",
        protocol: "anthropic_messages",
        upstream_url: "https://api.anthropic.com/v1/messages",
        upstream_model: "claude-sonnet-4-5",
        enable_thinking: false,
      },
      upstreamUrl: "https://api.anthropic.com/v1/messages",
      env,
      hasBody: true,
    }
  );
  assert.equal(anthHeaders.get("x-api-key"), "sk-env-fallback");
  assert.equal(anthHeaders.get("anthropic-version"), "2023-06-01");

  // Cangqiong：即使旧模型带有无效密钥也不会读取它
  const cqHeaders = buildForwardHeaders(
    {},
    {
      provider: {
        type: "cangqiong",
        authorization_prefix: "none",
        data_return_headers: {},
      },
      model: {
        provider: "cangqiong",
        api_key: "enc:v1:ignored",
        api_key_env: "UNSET",
        protocol: "openai_chat",
        upstream_url: "http://10.0.0.1:9050/v1/chat/completions",
        upstream_model: "GLM-5.1",
        enable_thinking: true,
      },
      upstreamUrl: "http://10.0.0.1:9050/v1/chat/completions",
      env,
      hasBody: true,
    }
  );
  const payload = JSON.parse(Buffer.from(cqHeaders.get("authorization")!, "base64").toString());
  assert.equal(payload.appid, "nlzxglfx");
  assert.ok(payload.csid.startsWith(payload.appid));
  assert.equal(cqHeaders.has("x-api-key"), false);
});

test("empty database starts and picks up the first encrypted model without a restart", async () => {
  const dir = mkdtempSync(join(tmpdir(), "aqa-hotreload-"));
  const keyB64 = randomBytes(32).toString("base64");
  const encKey = encryptLikePython("sk-reloaded-777", keyB64);

  const env = { AQA_TASK_TOKEN_SECRET: TEST_SECRET, AQA_SECRET_KEY: keyB64, AQA_HOME: dir, NODE_ENV: "test" };
  let stored: string | undefined;
  const load = databaseLoader(env, async () => stored);
  const loaded = await load();
  const seenAuth: string[] = [];
  const fakeFetch: typeof fetch = async (_input, init) => {
    const hdrs = new Headers(init?.headers);
    seenAuth.push(hdrs.get("authorization") || "");
    return new Response(
      JSON.stringify({
        id: "chatcmpl-1",
        choices: [{ index: 0, message: { role: "assistant", content: "OK" }, finish_reason: "stop" }],
        usage: { prompt_tokens: 5, completion_tokens: 2 },
      }),
      { status: 200, headers: { "content-type": "application/json" } }
    );
  };

  const ctx = createProxyContext(loaded, env, createLogger({ level: "error" }), { fetchImpl: fakeFetch, limiter: testLimiter });
  ctx.loadModels = load;
  const app = createProxyApp(ctx);
  await new Promise<void>((r) => app.server.listen(0, "127.0.0.1", r));
  const addr = app.server.address();
  const port = typeof addr === "object" && addr ? addr.port : 0;
  const tok = signTaskToken(
    { tid: "t1", prj: "p1", wf: "ping", mdl: "m2", exp: Math.floor(Date.now() / 1000) + 3600 },
    TEST_SECRET
  );

  try {
    const call = () => fetch(`http://127.0.0.1:${port}/v1/messages`, {
      method: "POST",
      headers: { "content-type": "application/json", authorization: `Bearer ${tok}` },
      body: JSON.stringify({ model: "m2", max_tokens: 16, messages: [{ role: "user", content: "hi" }] }),
    });
    const empty = await call();
    assert.equal(empty.status, 503);
    assert.match(await empty.text(), /尚未配置模型/);
    assert.deepEqual(seenAuth, []);
    stored = JSON.stringify({
      providers: { p: { type: "openai" } },
      models: { m2: { provider: "p", protocol: "openai_chat", upstream_model: "deepseek-v3",
        upstream_url: "http://mock.upstream/v1/chat/completions", api_key: encKey } },
    });
    const resp = await call();
    assert.equal(resp.status, 200);
    assert.deepEqual(seenAuth, ["Bearer sk-reloaded-777"]);
  } finally {
    app.server.close();
    await app.idle();
    rmSync(dir, { recursive: true, force: true });
  }
});
