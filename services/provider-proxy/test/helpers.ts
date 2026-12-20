import { mkdtempSync, readFileSync, existsSync, rmSync } from "node:fs";
import { createServer, type IncomingHttpHeaders, type IncomingMessage, type ServerResponse } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { buildLoadedConfig, type Env } from "../src/config.js";
import type { ModelLimiter } from "../src/limits.js";
import { silentLogger } from "../src/logger.js";
import { createProxyApp, createProxyContext, type ProxyApp } from "../src/proxy.js";
import { signTaskToken, type TaskTokenPayload } from "../src/task-token.js";

export const TEST_SECRET = "test-secret-0123456789-abcdefghijklmnopqrstuvwxyz";

// 协议和鉴权用例隔离外部依赖。真实并发配额在 limits.test.ts 中验证。
export const testLimiter: ModelLimiter = {
  ready: async () => {},
  reserve: async () => async () => {},
  close: async () => {},
};

export const TEST_DATA_RETURN_HEADERS = {
  x_systemname: "集中运营平台",
  x_ai_domain: "经营管理领域",
  x_ai_industry: "供应链领域",
  x_ai_scene_name: "智能测试",
  x_source: "business",
  x_category: "universal_domain_multi_round",
};

export function makeToken(overrides: Partial<TaskTokenPayload> = {}, secret = TEST_SECRET) {
  return signTaskToken(
    {
      tid: "task-1",
      prj: "demo",
      wf: "case_design",
      mdl: "glm-5.1",
      exp: Math.floor(Date.now() / 1000) + 3600,
      ...overrides,
    },
    secret
  );
}

export function baseRawConfig(upstreamBase: string, extra: { trace?: boolean } = {}) {
  return {
    proxy: {
      task_token_secret_env: "AQA_TASK_TOKEN_SECRET",
      allow_unauthenticated: false,
      usage_log: "usage/usage.jsonl",
      trace: { enabled: extra.trace ?? false, dir: "traces", max_preview_bytes: 4096 },
    },
    providers: {
      cangqiong: {
        type: "cangqiong",
        authorization_prefix: "none",
        data_return_headers: TEST_DATA_RETURN_HEADERS,
      },
      "local-openai": { type: "openai" },
      "local-anthropic": { type: "anthropic" },
    },
    models: {
      "glm-5.1": {
        provider: "cangqiong",
        protocol: "openai_chat",
        upstream_url: `${upstreamBase}/cq/api/v1/glm-51-ep/v1/chat/completions`,
        upstream_model: "GLM-5.1",
        enable_thinking: true,
      },
      "local-model": {
        provider: "local-openai",
        api_key_env: "TEST_OPENAI_KEY",
        protocol: "openai_chat",
        upstream_url: `${upstreamBase}/oa/v1`,
        upstream_model: "local-upstream-model",
        enable_thinking: false,
      },
      "native-claude": {
        provider: "local-anthropic",
        api_key_env: "TEST_ANTHROPIC_KEY",
        protocol: "anthropic_messages",
        upstream_url: `${upstreamBase}/anthropic/v1`,
        upstream_model: "claude-sonnet-4-5-upstream",
      },
    },
    routes: { default: "glm-5.1" },
  };
}

export type RecordedRequest = {
  method: string;
  url: string;
  headers: IncomingHttpHeaders;
  bodyText: string;
  body: any;
};

export type FakeUpstream = {
  url: string;
  requests: RecordedRequest[];
  close(): Promise<void>;
};

/** 启动本地假上游；handler 负责写响应。 */
export async function startUpstream(
  handler: (req: RecordedRequest, res: ServerResponse, raw: IncomingMessage) => void | Promise<void>
): Promise<FakeUpstream> {
  const requests: RecordedRequest[] = [];
  const server = createServer(async (req, res) => {
    const chunks: Buffer[] = [];
    for await (const chunk of req) chunks.push(chunk as Buffer);
    const bodyText = Buffer.concat(chunks).toString("utf8");
    let body: unknown;
    try {
      body = JSON.parse(bodyText);
    } catch {
      body = undefined;
    }
    const recorded = { method: req.method ?? "", url: req.url ?? "", headers: req.headers, bodyText, body };
    requests.push(recorded);
    await handler(recorded, res, req);
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as AddressInfo;
  return {
    url: `http://127.0.0.1:${port}`,
    requests,
    close: () =>
      new Promise<void>((resolve) => {
        server.closeAllConnections();
        server.close(() => resolve());
      }),
  };
}

export type RunningProxy = {
  baseUrl: string;
  app: ProxyApp;
  home: string;
  usagePath: string;
  traceDir: string;
  close(): Promise<void>;
};

export async function startProxy(
  raw: unknown,
  envExtra: Env = {},
  overrides: { upstreamTimeoutMs?: number; maxBodyBytes?: number; fetchImpl?: typeof fetch; limiter?: ModelLimiter } = {}
): Promise<RunningProxy> {
  // 每个代理实例独占临时目录，避免并行测试读取对方的用量记录和追踪文件。
  const home = mkdtempSync(join(tmpdir(), "aqa-proxy-test-"));
  const env: Env = {
    NODE_ENV: "test",
    AQA_HOME: home,
    AQA_TASK_TOKEN_SECRET: TEST_SECRET,
    TEST_OPENAI_KEY: "sk-test-openai-key-1234567890",
    TEST_ANTHROPIC_KEY: "sk-ant-real-secret-1234567890",
    ...envExtra,
  };
  const loaded = buildLoadedConfig(raw, env);
  const app = createProxyApp(createProxyContext(loaded, env, silentLogger, { limiter: testLimiter, ...overrides }));
  await new Promise<void>((resolve) => app.server.listen(0, "127.0.0.1", resolve));
  const { port } = app.server.address() as AddressInfo;
  return {
    baseUrl: `http://127.0.0.1:${port}`,
    app,
    home,
    usagePath: loaded.usageLogPath,
    traceDir: loaded.trace.dir,
    async close() {
      // 客户端收到响应时，异步追加可能还没结束。等待写入完成再删除临时目录。
      await app.idle();
      await new Promise<void>((resolve) => {
        app.server.closeAllConnections();
        app.server.close(() => resolve());
      });
      rmSync(home, { recursive: true, force: true });
    },
  };
}

export function readJsonl(path: string): any[] {
  if (!existsSync(path)) return [];
  return readFileSync(path, "utf8")
    .split("\n")
    .filter((line) => line.trim())
    .map((line) => JSON.parse(line));
}

export function parseSseOutput(raw: string) {
  return raw
    .split(/\r?\n\r?\n/)
    .map((block) => block.trim())
    .filter(Boolean)
    .map((block) => {
      let event = "message";
      const dataLines: string[] = [];
      for (const line of block.split(/\r?\n/)) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
      }
      return { event, data: JSON.parse(dataLines.join("\n")) as Record<string, any> };
    });
}

export function writeSse(res: ServerResponse, lines: string[], status = 200) {
  res.writeHead(status, { "content-type": "text/event-stream; charset=utf-8", "x-request-id": "up-req-1" });
  res.end(`${lines.join("\n\n")}\n\n`);
}

export function writeJson(res: ServerResponse, body: unknown, status = 200, headers: Record<string, string> = {}) {
  res.writeHead(status, { "content-type": "application/json", ...headers });
  res.end(JSON.stringify(body));
}
