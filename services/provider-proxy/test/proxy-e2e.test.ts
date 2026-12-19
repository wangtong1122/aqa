import { strict as assert } from "node:assert";
import { readdirSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";
import {
  baseRawConfig,
  makeToken,
  parseSseOutput,
  readJsonl,
  startProxy,
  startUpstream,
  TEST_DATA_RETURN_HEADERS,
  writeJson,
  writeSse,
  type FakeUpstream,
  type RunningProxy,
} from "./helpers.js";

async function withProxy(
  upstreamHandler: Parameters<typeof startUpstream>[0],
  fn: (ctx: { upstream: FakeUpstream; proxy: RunningProxy }) => Promise<void>,
  options: { trace?: boolean; env?: Record<string, string>; timeoutMs?: number } = {}
) {
  const upstream = await startUpstream(upstreamHandler);
  const proxy = await startProxy(baseRawConfig(upstream.url, { trace: options.trace }), options.env, {
    upstreamTimeoutMs: options.timeoutMs,
  });
  try {
    await fn({ upstream, proxy });
  } finally {
    await proxy.close();
    await upstream.close();
  }
}

function post(proxy: RunningProxy, path: string, body: unknown, headers: Record<string, string> = {}) {
  return fetch(`${proxy.baseUrl}${path}`, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      authorization: `Bearer ${makeToken()}`,
      ...headers,
    },
    body: JSON.stringify(body),
  });
}

const toolRequest = {
  model: "glm-5.1",
  max_tokens: 1024,
  system: "你是测试工程师",
  messages: [{ role: "user", content: "列出目录" }],
  tools: [{ name: "Bash", input_schema: { type: "object", properties: { command: { type: "string" } } } }],
};

test("GET /health needs no auth; unknown paths 404 with anthropic-style error", async () => {
  await withProxy(
    (_req, res) => writeJson(res, {}),
    async ({ proxy }) => {
      const health = await fetch(`${proxy.baseUrl}/health`);
      assert.equal(health.status, 200);
      assert.deepEqual(await health.json(), { ok: true });

      const missing = await fetch(`${proxy.baseUrl}/v1/responses`, { method: "POST", body: "{}" });
      assert.equal(missing.status, 404);
      const body = (await missing.json()) as any;
      assert.equal(body.type, "error");
      assert.equal(body.error.type, "not_found_error");
    }
  );
});

test("GET /v1/models lists configured aliases (auth required)", async () => {
  await withProxy(
    (_req, res) => writeJson(res, {}),
    async ({ proxy }) => {
      const unauth = await fetch(`${proxy.baseUrl}/v1/models`);
      assert.equal(unauth.status, 401);
      const res = await fetch(`${proxy.baseUrl}/v1/models`, { headers: { "x-api-key": makeToken() } });
      assert.equal(res.status, 200);
      const body = (await res.json()) as any;
      assert.deepEqual(
        body.data.map((m: any) => m.id),
        ["glm-5.1", "local-model", "native-claude"]
      );
    }
  );
});

test("(1) openai_chat non-stream tool-call response -> Anthropic JSON with tool_use", async () => {
  await withProxy(
    (_req, res) =>
      writeJson(
        res,
        {
          id: "chatcmpl-x",
          choices: [
            {
              index: 0,
              finish_reason: "tool_calls",
              message: {
                role: "assistant",
                content: "执行命令",
                tool_calls: [{ id: "call_1", type: "function", function: { name: "Bash", arguments: '{"command":"ls"}' } }],
              },
            },
          ],
          usage: { prompt_tokens: 50, completion_tokens: 12, total_tokens: 62 },
        },
        200,
        { "x-request-id": "up-1", "set-cookie": "a=b" }
      ),
    async ({ upstream, proxy }) => {
      const res = await post(proxy, "/v1/messages", { ...toolRequest, model: "local-model" });
      assert.equal(res.status, 200);
      assert.equal(res.headers.get("x-aqa-upstream-request-id"), "up-1");
      assert.equal(res.headers.get("set-cookie"), null);
      const body = (await res.json()) as any;
      assert.equal(body.type, "message");
      assert.equal(body.model, "local-model");
      assert.equal(body.stop_reason, "tool_use");
      assert.deepEqual(body.content[1], { type: "tool_use", id: "call_1", name: "Bash", input: { command: "ls" } });
      assert.deepEqual(body.usage, { input_tokens: 50, output_tokens: 12 });

      // 上游请求：URL 拼接、模型替换、openai Bearer 鉴权、enable_thinking=false 去掉 chat_template_kwargs
      const sent = upstream.requests[0]!;
      assert.equal(sent.url, "/oa/v1/chat/completions");
      assert.equal(sent.body.model, "local-upstream-model");
      assert.equal(sent.body.stream, false);
      assert.equal("chat_template_kwargs" in sent.body, false);
      assert.equal(sent.headers.authorization, "Bearer sk-test-openai-key-1234567890");
      assert.equal(sent.body.messages[0].role, "system");

      await proxy.app.idle();
      const usage = readJsonl(proxy.usagePath);
      assert.equal(usage.length, 1);
      assert.equal(usage[0].model_alias, "local-model");
      assert.equal(usage[0].upstream_model, "local-upstream-model");
      assert.equal(usage[0].provider, "local-openai");
      assert.equal(usage[0].stream, false);
      assert.equal(usage[0].input_tokens, 50);
      assert.equal(usage[0].output_tokens, 12);
      assert.equal(usage[0].task_id, "task-1");
      assert.equal(usage[0].project, "demo");
      assert.equal(usage[0].workflow, "case_design");
      assert.equal(usage[0].status, 200);
      assert.equal(usage[0].outcome, "completed");
    }
  );
});

test("(2)+(3) cangqiong streaming text + tool_call + usage -> Anthropic SSE; auth headers; usage line", async () => {
  await withProxy(
    (_req, res) =>
      writeSse(res, [
        'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"reasoning_content":"先查台账"},"finish_reason":null}]}',
        'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"content":"我来执行查询。"},"finish_reason":null}]}',
        'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"Bash","arguments":"{\\"command\\":"}}]},"finish_reason":null}]}',
        'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"ls /opt/data\\"}"}}]},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":120,"completion_tokens":35,"total_tokens":155}}',
        "data: [DONE]",
      ]),
    async ({ upstream, proxy }) => {
      const inboundToken = makeToken({ tid: "task-stream" });
      const res = await fetch(`${proxy.baseUrl}/v1/messages?beta=true`, {
        method: "POST",
        headers: {
          "content-type": "application/json",
          authorization: `Bearer ${inboundToken}`,
          "x-api-key": inboundToken,
          cookie: "session=secret",
          "anthropic-version": "2023-06-01",
          "anthropic-beta": "interleaved-thinking-2025-05-14",
        },
        body: JSON.stringify({ ...toolRequest, stream: true }),
      });
      assert.equal(res.status, 200);
      assert.match(res.headers.get("content-type") ?? "", /text\/event-stream/);
      const events = parseSseOutput(await res.text());
      assert.equal(events[0]?.event, "message_start");
      assert.equal(events[0]?.data.message.model, "glm-5.1");
      assert.ok(events.some((e) => e.data.delta?.type === "thinking_delta" && e.data.delta.thinking === "先查台账"));
      assert.ok(events.some((e) => e.data.delta?.type === "text_delta" && e.data.delta.text === "我来执行查询。"));
      const toolStart = events.find((e) => e.event === "content_block_start" && e.data.content_block.type === "tool_use");
      assert.equal(toolStart?.data.content_block.name, "Bash");
      const json = events
        .filter((e) => e.data.delta?.type === "input_json_delta" && e.data.index === toolStart?.data.index)
        .map((e) => e.data.delta.partial_json)
        .join("");
      assert.deepEqual(JSON.parse(json), { command: "ls /opt/data" });
      const messageDelta = events.find((e) => e.event === "message_delta");
      assert.equal(messageDelta?.data.delta.stop_reason, "tool_use");
      assert.deepEqual(messageDelta?.data.usage, { input_tokens: 120, output_tokens: 35 });
      assert.equal(events.at(-1)?.event, "message_stop");
      // 每个 content_block_start 都有对应 stop
      const starts = events.filter((e) => e.event === "content_block_start").map((e) => e.data.index);
      const stops = events.filter((e) => e.event === "content_block_stop").map((e) => e.data.index);
      assert.deepEqual(starts, stops);

      // (3) 苍穹鉴权：动态 Base64 csid Authorization + Base64 数据回流头；入站凭据绝不转发
      const sent = upstream.requests[0]!;
      assert.equal(sent.url, "/cq/api/v1/glm-51-ep/v1/chat/completions"); // 不追加 ?beta=true
      const authHeader = String(sent.headers.authorization);
      assert.ok(!authHeader.includes(inboundToken));
      assert.ok(!authHeader.startsWith("Bearer "));
      const authPayload = JSON.parse(Buffer.from(authHeader, "base64").toString("utf8"));
      assert.equal(authPayload.appid, "nlzxglfx");
      assert.match(authPayload.csid, /^nlzxglfx\d{14}[a-f0-9]{32}$/);
      for (const [key, raw] of Object.entries(TEST_DATA_RETURN_HEADERS)) {
        assert.equal(sent.headers[key], Buffer.from(raw, "utf8").toString("base64"), key);
      }
      assert.equal(sent.headers["x-api-key"], undefined);
      assert.equal(sent.headers.cookie, undefined);
      assert.equal(sent.headers["anthropic-beta"], undefined);
      assert.equal(sent.body.model, "GLM-5.1");
      assert.equal(sent.body.stream, true);
      assert.deepEqual(sent.body.stream_options, { include_usage: true });
      assert.deepEqual(sent.body.chat_template_kwargs, { enable_thinking: true });

      await proxy.app.idle();
      const usage = readJsonl(proxy.usagePath);
      assert.equal(usage.length, 1);
      assert.equal(usage[0].task_id, "task-stream");
      assert.equal(usage[0].provider, "cangqiong");
      assert.equal(usage[0].stream, true);
      assert.equal(usage[0].input_tokens, 120);
      assert.equal(usage[0].output_tokens, 35);
      assert.equal(usage[0].outcome, "completed");
      assert.equal(typeof usage[0].duration_ms, "number");
    }
  );
});

test("(4) anthropic passthrough: model replaced, x-api-key injected, anthropic-* forwarded, usage parsed from SSE", async () => {
  await withProxy(
    (_req, res) =>
      writeSse(res, [
        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","model":"claude-sonnet-4-5-upstream","content":[],"usage":{"input_tokens":42,"output_tokens":1,"cache_read_input_tokens":5}}}',
        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}',
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}',
        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":9}}',
        'event: message_stop\ndata: {"type":"message_stop"}',
      ]),
    async ({ upstream, proxy }) => {
      const res = await post(
        proxy,
        "/v1/messages?beta=true",
        { model: "native-claude", max_tokens: 100, stream: true, messages: [{ role: "user", content: "hi" }] },
        { "anthropic-version": "2023-06-01", "anthropic-beta": "interleaved-thinking-2025-05-14" }
      );
      assert.equal(res.status, 200);
      assert.equal(res.headers.get("x-aqa-upstream-request-id"), "up-req-1");
      const text = await res.text();
      assert.ok(text.includes('"model":"claude-sonnet-4-5-upstream"'));
      assert.equal(parseSseOutput(text).at(-1)?.event, "message_stop");

      const sent = upstream.requests[0]!;
      assert.equal(sent.url, "/anthropic/v1/messages?beta=true");
      assert.equal(sent.headers["x-api-key"], "sk-ant-real-secret-1234567890");
      assert.equal(sent.headers.authorization, undefined);
      assert.equal(sent.headers["anthropic-version"], "2023-06-01");
      assert.equal(sent.headers["anthropic-beta"], "interleaved-thinking-2025-05-14");
      assert.equal(sent.body.model, "claude-sonnet-4-5-upstream");
      assert.equal("chat_template_kwargs" in sent.body, false);

      await proxy.app.idle();
      const usage = readJsonl(proxy.usagePath);
      assert.equal(usage[0].input_tokens, 42);
      assert.equal(usage[0].output_tokens, 9);
      assert.equal(usage[0].cache_read_input_tokens, 5);
      assert.equal(usage[0].provider, "local-anthropic");
    }
  );
});

test("anthropic passthrough non-stream JSON and default anthropic-version", async () => {
  await withProxy(
    (_req, res) =>
      writeJson(res, { id: "msg_native", type: "message", content: [], usage: { input_tokens: 3, output_tokens: 4 } }),
    async ({ upstream, proxy }) => {
      const res = await post(proxy, "/v1/messages", {
        model: "native-claude",
        max_tokens: 10,
        messages: [{ role: "user", content: "hi" }],
      });
      assert.equal(res.status, 200);
      assert.equal(((await res.json()) as any).id, "msg_native");
      assert.equal(upstream.requests[0]!.headers["anthropic-version"], "2023-06-01");
      await proxy.app.idle();
      const usage = readJsonl(proxy.usagePath);
      assert.equal(usage[0].input_tokens, 3);
      assert.equal(usage[0].output_tokens, 4);
    }
  );
});

test("(5) 401 on missing / bad / expired / tampered token; upstream never called", async () => {
  await withProxy(
    (_req, res) => writeJson(res, {}),
    async ({ upstream, proxy }) => {
      const body = { ...toolRequest };
      const cases: Array<Record<string, string>> = [
        {},
        { authorization: "Bearer not-a-token" },
        { "x-api-key": makeToken({}, "another-secret-another-secret-another-secret") },
        { authorization: `Bearer ${makeToken({ exp: Math.floor(Date.now() / 1000) - 10 })}` },
        { authorization: `Bearer ${makeToken().slice(0, -2)}xx` },
      ];
      for (const headers of cases) {
        const res = await fetch(`${proxy.baseUrl}/v1/messages`, {
          method: "POST",
          headers: { "content-type": "application/json", ...headers },
          body: JSON.stringify(body),
        });
        assert.equal(res.status, 401, JSON.stringify(headers));
        const json = (await res.json()) as any;
        assert.equal(json.type, "error");
        assert.equal(json.error.type, "authentication_error");
      }
      const expired = await fetch(`${proxy.baseUrl}/v1/messages`, {
        method: "POST",
        headers: { authorization: `Bearer ${makeToken({ exp: 1 })}` },
        body: "{}",
      });
      assert.match(((await expired.json()) as any).error.message, /expired/);
      assert.equal(upstream.requests.length, 0);
    }
  );
});

test("(6) count_tokens answered locally without upstream call", async () => {
  await withProxy(
    (_req, res) => writeJson(res, {}, 500),
    async ({ upstream, proxy }) => {
      for (const path of ["/v1/messages/count_tokens", "/messages/count_tokens", "/api/v1/messages/count_tokens"]) {
        const res = await post(proxy, path, { model: "glm-5.1", messages: [{ role: "user", content: "测试估算 token 数量" }] });
        assert.equal(res.status, 200, path);
        const json = (await res.json()) as any;
        assert.ok(typeof json.input_tokens === "number" && json.input_tokens > 0);
      }
      assert.equal(upstream.requests.length, 0);
    }
  );
});

test("claude-* model names fall back to the token's mdl alias; unknown alias -> 400", async () => {
  await withProxy(
    (_req, res) =>
      writeJson(res, { choices: [{ index: 0, message: { role: "assistant", content: "ok" }, finish_reason: "stop" }] }),
    async ({ upstream, proxy }) => {
      const res = await post(proxy, "/messages", {
        model: "claude-3-5-haiku-20241022",
        max_tokens: 10,
        messages: [{ role: "user", content: "hi" }],
      });
      assert.equal(res.status, 200);
      const json = (await res.json()) as any;
      assert.equal(json.model, "claude-3-5-haiku-20241022");
      assert.deepEqual(json.content, [{ type: "text", text: "ok" }]);
      assert.equal(upstream.requests[0]!.body.model, "GLM-5.1");

      const noMdl = await post(
        proxy,
        "/v1/messages",
        { model: "claude-3-5-haiku-20241022", messages: [] },
        { authorization: `Bearer ${makeToken({ mdl: undefined })}` }
      );
      assert.equal(noMdl.status, 400);
      const unknown = await post(proxy, "/v1/messages", { model: "gpt-4o", messages: [] });
      assert.equal(unknown.status, 400);
      const err = (await unknown.json()) as any;
      assert.equal(err.error.type, "invalid_request_error");
      assert.match(err.error.message, /gpt-4o/);
      assert.equal(upstream.requests.length, 1);
    }
  );
});

test("upstream 4xx in translated mode is wrapped into an Anthropic error with upstream message", async () => {
  await withProxy(
    (_req, res) =>
      writeJson(res, { error: { message: "Missing reasoning_content field", type: "invalid_request_error" } }, 400),
    async ({ proxy }) => {
      const res = await post(proxy, "/v1/messages", { ...toolRequest, stream: true });
      assert.equal(res.status, 400);
      const json = (await res.json()) as any;
      assert.equal(json.type, "error");
      assert.equal(json.error.type, "invalid_request_error");
      assert.match(json.error.message, /Missing reasoning_content field/);
      await proxy.app.idle();
      const usage = readJsonl(proxy.usagePath);
      assert.equal(usage[0].outcome, "failed");
      assert.equal(usage[0].status, 400);
      assert.match(usage[0].error, /upstream HTTP 400/);
    }
  );
});

test("upstream unreachable -> 502 anthropic error; usage records failure", async () => {
  const proxy = await startProxy(baseRawConfig("http://127.0.0.1:1"));
  try {
    const res = await post(proxy, "/v1/messages", toolRequest);
    assert.equal(res.status, 502);
    const json = (await res.json()) as any;
    assert.equal(json.error.type, "api_error");
    await proxy.app.idle();
    const usage = readJsonl(proxy.usagePath);
    assert.equal(usage[0].outcome, "failed");
    assert.ok(usage[0].error);
  } finally {
    await proxy.close();
  }
});

test("upstream timeout -> 504", async () => {
  await withProxy(
    async (_req, res) => {
      await new Promise((resolve) => setTimeout(resolve, 500));
      if (!res.destroyed) writeJson(res, {});
    },
    async ({ proxy }) => {
      const res = await post(proxy, "/v1/messages", toolRequest);
      assert.equal(res.status, 504);
    },
    { timeoutMs: 100 }
  );
});

test("client abort mid-stream cancels the upstream request and records cancelled usage", async () => {
  let upstreamClosed: () => void;
  const upstreamClosedPromise = new Promise<void>((resolve) => (upstreamClosed = resolve));
  await withProxy(
    (_req, res, raw) => {
      res.writeHead(200, { "content-type": "text/event-stream" });
      res.write('data: {"id":"c","choices":[{"index":0,"delta":{"content":"partial"},"finish_reason":null}]}\n\n');
      const interval = setInterval(() => {
        res.write('data: {"id":"c","choices":[{"index":0,"delta":{"content":"."},"finish_reason":null}]}\n\n');
      }, 20);
      raw.socket.on("close", () => {
        clearInterval(interval);
        upstreamClosed();
      });
    },
    async ({ proxy }) => {
      const controller = new AbortController();
      const res = await post(proxy, "/v1/messages", { ...toolRequest, stream: true }, {});
      const reader = res.body!.getReader();
      const first = await reader.read();
      assert.ok(new TextDecoder().decode(first.value).includes("message_start"));
      await reader.cancel();
      controller.abort();
      await upstreamClosedPromise; // 上游连接被 Proxy 取消
      await proxy.app.idle();
      const usage = readJsonl(proxy.usagePath);
      assert.equal(usage[0].outcome, "cancelled");
    }
  );
});

test("POST /v1/chat/completions passthrough with alias mapping, thinking injection and usage", async () => {
  await withProxy(
    (_req, res) =>
      writeSse(res, [
        'data: {"id":"c","choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":null}]}',
        'data: {"id":"c","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":8,"completion_tokens":2}}',
        "data: [DONE]",
      ]),
    async ({ upstream, proxy }) => {
      const res = await post(proxy, "/v1/chat/completions", {
        model: "glm-5.1",
        stream: true,
        messages: [{ role: "user", content: "hi" }],
      });
      assert.equal(res.status, 200);
      const text = await res.text();
      assert.ok(text.includes("[DONE]"));
      const sent = upstream.requests[0]!;
      assert.equal(sent.body.model, "GLM-5.1");
      assert.deepEqual(sent.body.chat_template_kwargs, { enable_thinking: true });
      assert.ok(sent.headers.x_systemname);
      await proxy.app.idle();
      const usage = readJsonl(proxy.usagePath);
      assert.equal(usage[0].endpoint, "chat_completions");
      assert.equal(usage[0].input_tokens, 8);
      assert.equal(usage[0].output_tokens, 2);

      const wrongProtocol = await post(proxy, "/v1/chat/completions", { model: "native-claude", messages: [] });
      assert.equal(wrongProtocol.status, 400);
    }
  );
});

test("body size limit -> 413; invalid JSON -> 400", async () => {
  const upstream = await startUpstream((_req, res) => writeJson(res, {}));
  const proxy = await startProxy(baseRawConfig(upstream.url), {}, { maxBodyBytes: 1024 });
  try {
    const big = await post(proxy, "/v1/messages", { model: "glm-5.1", messages: [{ role: "user", content: "x".repeat(4096) }] });
    assert.equal(big.status, 413);
    assert.equal(((await big.json()) as any).error.type, "request_too_large");
    const bad = await fetch(`${proxy.baseUrl}/v1/messages`, {
      method: "POST",
      headers: { authorization: `Bearer ${makeToken()}` },
      body: "{not json",
    });
    assert.equal(bad.status, 400);
    assert.equal(upstream.requests.length, 0);
  } finally {
    await proxy.close();
    await upstream.close();
  }
});

test("trace: redacted JSONL per day with sanitized URL, no secrets and no base64 image data", async () => {
  await withProxy(
    (_req, res) =>
      writeJson(res, { choices: [{ index: 0, message: { role: "assistant", content: "ok" }, finish_reason: "stop" }] }),
    async ({ proxy }) => {
      const token = makeToken();
      const res = await post(
        proxy,
        "/v1/messages",
        {
          model: "glm-5.1",
          max_tokens: 10,
          messages: [
            {
              role: "user",
              content: [
                { type: "text", text: "看图" },
                { type: "image", source: { type: "base64", media_type: "image/png", data: "iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB" } },
              ],
            },
          ],
        },
        { authorization: `Bearer ${token}` }
      );
      assert.equal(res.status, 200);
      await proxy.app.idle();
      const files = readdirSync(proxy.traceDir);
      assert.equal(files.length, 1);
      assert.match(files[0]!, /^\d{4}-\d{2}-\d{2}-provider\.jsonl$/);
      const raw = readJsonl(join(proxy.traceDir, files[0]!));
      assert.equal(raw.length, 1);
      const text = JSON.stringify(raw[0]);
      assert.ok(!text.includes("iVBORw0KGgo"), "image data must be dropped");
      assert.ok(!text.includes(token), "task token must not appear");
      assert.ok(!text.includes("eyJjc2lkIj"), "csid authorization must be redacted");
      assert.equal(raw[0].upstream_headers.authorization, "[REDACTED]");
      assert.equal(raw[0].upstream_url, `${new URL(proxy.baseUrl).protocol}//${new URL(raw[0].upstream_url).host}/cq/api/v1/glm-51-ep/v1/chat/completions`);
      assert.equal(raw[0].response.status, 200);
      assert.equal(raw[0].request_body.model, "GLM-5.1");
      assert.equal(raw[0].outcome, "completed");
    },
    { trace: true }
  );
});

test("a broken upstream error body preserves status and releases the read deadline", async (t) => {
  const proxy = await startProxy(baseRawConfig("http://127.0.0.1:1"), {}, {
    fetchImpl: async () => new Response(new ReadableStream({
      pull(controller) { controller.error(new Error("stream interrupted")); },
    }), { status: 429 }),
  });
  try {
    const scheduled = t.mock.method(globalThis, "setTimeout");
    const cleared = t.mock.method(globalThis, "clearTimeout");
    const res = await post(proxy, "/v1/messages", toolRequest);
    assert.equal(res.status, 429);
    await res.text();
    await proxy.app.idle();
    const deadline = scheduled.mock.calls.find(({ arguments: [, ms] }) => ms && ms > 1_900 && ms <= 2_000);
    assert.ok(deadline);
    assert.ok(cleared.mock.calls.some(call => call.arguments[0] === deadline.result));
  } finally {
    await proxy.close();
  }
});
