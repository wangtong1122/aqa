import { strict as assert } from "node:assert";
import { join, resolve } from "node:path";
import test from "node:test";
import { buildLoadedConfig, ConfigError, loadConfig, REPO_ROOT, resolveModelAlias } from "../src/config.js";
import { baseRawConfig, TEST_SECRET } from "./helpers.js";

const env = { AQA_TASK_TOKEN_SECRET: TEST_SECRET, NODE_ENV: "test", AQA_HOME: "/tmp/aqa-home" };

test("models.example.yaml from the repo passes validation", () => {
  const loaded = loadConfig(env, resolve(REPO_ROOT, "config", "models.example.yaml"));
  assert.ok(loaded.config.models["glm-5.1"]);
  assert.equal(loaded.config.models["glm-5.1"]!.protocol, "openai_chat");
  assert.equal(loaded.config.models["glm-5.1"]!.supports_vision, false);
  assert.equal(loaded.port, 8790);
  assert.equal(loaded.usageLogPath, "/tmp/aqa-home/.aqa/usage/usage.jsonl");
  assert.equal(loaded.trace.dir, "/tmp/aqa-home/.aqa/traces");
  assert.ok(!loaded.warnings.some((w) => w.includes("CANGQIONG_APP_ID")));
  const cq = loaded.config.providers.cangqiong;
  assert.equal(cq?.type, "cangqiong");
  if (cq?.type === "cangqiong") {
    assert.equal(cq.data_return_headers.x_systemname, "集中运营平台");
  }
});

test("legacy provider credentials are ignored by the proxy", () => {
  const raw = baseRawConfig("http://u");
  Object.assign(raw.providers["local-openai"], { api_key: "old", api_key_env: "OLD_KEY" });
  Object.assign(raw.providers.cangqiong, { app_id: "old", app_id_env: "OLD_APP_ID" });
  const { config, warnings } = buildLoadedConfig(raw, env);
  assert.deepEqual(config.providers["local-openai"], { type: "openai" });
  assert.ok(!("app_id" in config.providers.cangqiong!));
  assert.ok(!warnings.some(w => w.includes("OLD_")));
  assert.ok(warnings.some(w => w.includes("TEST_OPENAI_KEY")));
});

test("missing or short task token secret fails fast", () => {
  const raw = baseRawConfig("http://u");
  assert.throws(() => buildLoadedConfig(raw, { NODE_ENV: "test" }), (e: unknown) => {
    return e instanceof ConfigError && /AQA_TASK_TOKEN_SECRET/.test(e.message);
  });
  assert.throws(() => buildLoadedConfig(raw, { AQA_TASK_TOKEN_SECRET: "short" }), /32/);
});

test("allow_unauthenticated works in dev without secret and is rejected in production", () => {
  const raw = baseRawConfig("http://u");
  raw.proxy.allow_unauthenticated = true;
  const loaded = buildLoadedConfig(raw, { NODE_ENV: "development" });
  assert.equal(loaded.allowUnauthenticated, true);
  assert.equal(loaded.taskTokenSecret, undefined);
  assert.throws(
    () => buildLoadedConfig(raw, { NODE_ENV: "production", AQA_TASK_TOKEN_SECRET: TEST_SECRET }),
    /allow_unauthenticated/
  );
});

test("config validation reports unknown provider, protocol mismatch, bad url and bad route", () => {
  const raw = baseRawConfig("http://u") as any;
  raw.models["bad-provider"] = { provider: "nope", protocol: "openai_chat", upstream_url: "http://x/v1", upstream_model: "m" };
  raw.models["bad-protocol"] = {
    provider: "local-anthropic",
    protocol: "openai_chat",
    upstream_url: "http://x/v1",
    upstream_model: "m",
  };
  assert.throws(
    () => buildLoadedConfig(raw, env),
    (e: unknown) => {
      assert.ok(e instanceof ConfigError);
      assert.match(e.message, /models\.bad-provider\.provider/);
      assert.match(e.message, /models\.bad-protocol\.protocol/);
      return true;
    }
  );

  // 结构错误（交叉引用检查在结构合法之后才执行）
  const structural = baseRawConfig("http://u") as any;
  structural.models["bad-url"] = { provider: "local-openai", protocol: "openai_chat", upstream_url: "ftp://x", upstream_model: "m" };
  structural.models["userinfo-url"] = {
    provider: "local-openai",
    protocol: "openai_chat",
    upstream_url: "http://user:pass@x/v1",
    upstream_model: "m",
  };
  structural.providers.weird = { type: "unknown" };
  structural.providers.cangqiong.authorization_prefix = "basic";
  assert.throws(
    () => buildLoadedConfig(structural, env),
    (e: unknown) => {
      assert.ok(e instanceof ConfigError);
      assert.match(e.message, /models\.bad-url\.upstream_url/);
      assert.match(e.message, /models\.userinfo-url\.upstream_url/);
      assert.match(e.message, /providers\.weird/);
      assert.match(e.message, /providers\.cangqiong\.authorization_prefix/);
      return true;
    }
  );
});

test("route referencing unknown alias fails", () => {
  const raw = baseRawConfig("http://u") as any;
  raw.routes.w9 = "missing-alias";
  assert.throws(() => buildLoadedConfig(raw, env), /routes\.w9/);
});

test("absolute paths are kept, relative resolved against AQA_HOME; env overrides port/host", () => {
  const raw = baseRawConfig("http://u") as any;
  raw.proxy.usage_log = "/var/log/aqa/usage.jsonl";
  const loaded = buildLoadedConfig(raw, { ...env, AQA_PROXY_PORT: "9999", AQA_PROXY_HOST: "127.0.0.1" });
  assert.equal(loaded.usageLogPath, "/var/log/aqa/usage.jsonl");
  assert.equal(loaded.trace.dir, join("/tmp/aqa-home", "traces"));
  assert.equal(loaded.port, 9999);
  assert.equal(loaded.host, "127.0.0.1");
});

test("defaults are applied (enable_thinking=false, supports_vision=false, authorization_prefix=none, anthropic_version)", () => {
  const loaded = buildLoadedConfig(
    {
      providers: {
        cq: { type: "cangqiong" },
        an: { type: "anthropic" },
      },
      models: {
        a: { provider: "cq", protocol: "openai_chat", upstream_url: "http://x/v1/chat/completions", upstream_model: "m" },
        b: { provider: "an", protocol: "anthropic_messages", upstream_url: "https://api.anthropic.com", upstream_model: "c" },
      },
    },
    env
  );
  assert.equal(loaded.config.models.a!.enable_thinking, false);
  assert.equal(loaded.config.models.a!.supports_vision, false);
  assert.equal(loaded.config.models.b!.supports_vision, false);
  assert.equal(loaded.config.proxy.trace.max_preview_bytes, 65536);
  const cq = loaded.config.providers.cq!;
  assert.ok(cq.type === "cangqiong" && cq.authorization_prefix === "none");
  const an = loaded.config.providers.an!;
  assert.ok(an.type === "anthropic" && an.anthropic_version === "2023-06-01");
});

test("supports_vision accepts explicit boolean and rejects non-boolean values", () => {
  const raw = baseRawConfig("http://u") as any;
  raw.models["glm-5.1"].supports_vision = true;
  raw.models["local-model"].supports_vision = false;
  const loaded = buildLoadedConfig(raw, env);
  assert.equal(loaded.config.models["glm-5.1"]!.supports_vision, true);
  assert.equal(loaded.config.models["local-model"]!.supports_vision, false);
  assert.equal(loaded.config.models["native-claude"]!.supports_vision, false);

  const invalid = baseRawConfig("http://u") as any;
  invalid.models["glm-5.1"].supports_vision = "true";
  assert.throws(() => buildLoadedConfig(invalid, env), /models\.glm-5\.1\.supports_vision/);
});

test("resolveModelAlias: direct alias, claude-* fallback via token mdl, unknown -> error", () => {
  const { config } = buildLoadedConfig(baseRawConfig("http://u"), env);

  const direct = resolveModelAlias(config, "local-model", "glm-5.1");
  assert.ok(direct.ok && direct.alias === "local-model" && !direct.viaTokenFallback);

  const fallback = resolveModelAlias(config, "claude-3-5-haiku-20241022", "glm-5.1");
  assert.ok(fallback.ok);
  if (fallback.ok) {
    assert.equal(fallback.alias, "glm-5.1");
    assert.equal(fallback.requested, "claude-3-5-haiku-20241022");
    assert.equal(fallback.viaTokenFallback, true);
  }

  const noMdl = resolveModelAlias(config, "claude-haiku-4-5", undefined);
  assert.equal(noMdl.ok, false);

  const unknown = resolveModelAlias(config, "gpt-4o", "glm-5.1");
  assert.equal(unknown.ok, false);
  if (!unknown.ok) assert.match(unknown.message, /gpt-4o/);

  const missing = resolveModelAlias(config, undefined, "glm-5.1");
  assert.ok(missing.ok && missing.alias === "glm-5.1");

  // token 中的 mdl 本身不存在时不能回退
  assert.equal(resolveModelAlias(config, "claude-opus", "nope").ok, false);
  // 原型链上的键不会被当作别名
  assert.equal(resolveModelAlias(config, "constructor", undefined).ok, false);
});
