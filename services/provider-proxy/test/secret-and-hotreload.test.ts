import { strict as assert } from "node:assert";
import { createCipheriv, randomBytes } from "node:crypto";
import { mkdtempSync, rmSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { loadConfig } from "../src/config.js";
import { createLogger } from "../src/logger.js";
import { createProxyApp, createProxyContext } from "../src/proxy.js";
import { decryptSecretValue } from "../src/secret.js";
import { signTaskToken } from "../src/task-token.js";
import { buildForwardHeaders } from "../src/upstream.js";
import { TEST_SECRET } from "./helpers.js";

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

test("buildForwardHeaders resolves model api_key > provider api_key > env for openai, anthropic and cangqiong", () => {
  const keyB64 = randomBytes(32).toString("base64");
  const env = { AQA_SECRET_KEY: keyB64, FALLBACK_KEY: "sk-env-fallback" };

  // OpenAI：模型独立加密 api_key 优先于 provider 环境变量
  const openaiHeaders = buildForwardHeaders(
    {},
    {
      providerName: "local-openai",
      provider: { type: "openai", api_key_env: "FALLBACK_KEY" },
      model: {
        provider: "local-openai",
        protocol: "openai_chat",
        upstream_url: "https://api.example.com/v1/chat/completions",
        upstream_model: "qwen-max",
        enable_thinking: false,
        api_key: encryptLikePython("sk-model-own-key", keyB64),
      },
      upstreamUrl: "https://api.example.com/v1/chat/completions",
      env,
      hasBody: true,
    }
  );
  assert.equal(openaiHeaders.get("authorization"), "Bearer sk-model-own-key");

  // Anthropic：无 api_key_env 时直接用 provider.api_key
  const anthHeaders = buildForwardHeaders(
    {},
    {
      providerName: "local-anthropic",
      provider: { type: "anthropic", api_key: encryptLikePython("sk-ant-provider", keyB64), anthropic_version: "2023-06-01" },
      model: {
        provider: "local-anthropic",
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
  assert.equal(anthHeaders.get("x-api-key"), "sk-ant-provider");
  assert.equal(anthHeaders.get("anthropic-version"), "2023-06-01");

  // Cangqiong：直接从 provider.app_id 密文解密并签名
  const cqHeaders = buildForwardHeaders(
    {},
    {
      providerName: "cangqiong",
      provider: {
        type: "cangqiong",
        app_id: encryptLikePython("cq-app-secret-01", keyB64),
        authorization_prefix: "none",
        data_return_headers: {},
      },
      model: {
        provider: "cangqiong",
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
  assert.ok(cqHeaders.get("csid")?.includes("cq-app-secret-01") || Boolean(cqHeaders.get("authorization")));
});

test("proxy hot-reloads models.yaml when a new model with encrypted api_key is saved", async () => {
  const dir = mkdtempSync(join(tmpdir(), "aqa-hotreload-"));
  const cfgPath = join(dir, "models.yaml");
  const keyB64 = randomBytes(32).toString("base64");
  const encKey = encryptLikePython("sk-reloaded-777", keyB64);

  writeFileSync(
    cfgPath,
    `
providers:
  local-openai:
    type: openai
models:
  m1:
    provider: local-openai
    protocol: openai_chat
    upstream_url: http://mock.upstream/v1/chat/completions
    upstream_model: m1-real
`,
    "utf8"
  );

  const env = { AQA_TASK_TOKEN_SECRET: TEST_SECRET, AQA_SECRET_KEY: keyB64, AQA_HOME: dir, NODE_ENV: "test" };
  const loaded = loadConfig(env, cfgPath);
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

  const app = createProxyApp(createProxyContext(loaded, env, createLogger({ level: "error" }), { fetchImpl: fakeFetch }));
  await new Promise<void>((r) => app.server.listen(0, "127.0.0.1", r));
  const addr = app.server.address();
  const port = typeof addr === "object" && addr ? addr.port : 0;
  const tok = signTaskToken(
    { tid: "t1", prj: "p1", wf: "ping", mdl: "m2", exp: Math.floor(Date.now() / 1000) + 3600 },
    TEST_SECRET
  );

  try {
    // 写入新模型 m2 并推进 mtime（确保跨文件系统粒度可感知）
    writeFileSync(
      cfgPath,
      `
providers:
  local-openai:
    type: openai
models:
  m1:
    provider: local-openai
    protocol: openai_chat
    upstream_url: http://mock.upstream/v1/chat/completions
    upstream_model: m1-real
  m2:
    provider: local-openai
    protocol: openai_chat
    upstream_url: http://mock.upstream/v1/chat/completions
    upstream_model: deepseek-v3
    api_key: "${encKey}"
`,
      "utf8"
    );
    const future = new Date(Date.now() + 5000);
    utimesSync(cfgPath, future, future);

    const resp = await fetch(`http://127.0.0.1:${port}/v1/messages`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        "anthropic-version": "2023-06-01",
        authorization: `Bearer ${tok}`,
      },
      body: JSON.stringify({ model: "m2", max_tokens: 16, messages: [{ role: "user", content: "hi" }] }),
    });
    assert.equal(resp.status, 200);
    assert.deepEqual(seenAuth, ["Bearer sk-reloaded-777"]);
  } finally {
    app.server.close();
    await app.idle();
    rmSync(dir, { recursive: true, force: true });
  }
});
