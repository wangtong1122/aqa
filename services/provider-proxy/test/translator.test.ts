// 翻译器单元测试：断言部分移植自 data-agent/apps/api/test/provider-proxy-protocol-translation.test.ts
// （原测试经 HermesProviderProxyService 间接调用翻译器，这里直接调用翻译函数）。
import { strict as assert } from "node:assert";
import test from "node:test";
import { applyThinkingSetting } from "../src/proxy.js";
import {
  createOpenAiChatSseToAnthropicSseTransform,
  translateAnthropicRequestToOpenAiChat,
  translateOpenAiChatResponseToAnthropicJson,
} from "../src/translator/anthropic-chat-translator.js";
import { estimateInputTokens } from "../src/translator/protocol-translator.types.js";
import { buildUpstreamUrl } from "../src/upstream.js";
import { parseSseOutput } from "./helpers.js";

const claudeCodeRequest = {
  model: "claude-sonnet-4-5",
  max_tokens: 4096,
  stream: true,
  system: [{ type: "text", text: "你是财务助手", cache_control: { type: "ephemeral" } }],
  messages: [
    {
      role: "user",
      content: [
        { type: "tool_result", tool_use_id: "call_prev", content: "ok" },
        { type: "text", text: "看看目录" },
        { type: "image", source: { type: "base64", media_type: "image/png", data: "AAAA" } },
      ],
    },
  ],
  tools: [
    {
      name: "Bash",
      description: "Run bash command",
      input_schema: {
        $schema: "http://json-schema.org/draft-07/schema#",
        type: "object",
        properties: { command: { type: "string" } },
        required: ["command"],
      },
    },
  ],
  tool_choice: { type: "auto" },
};

test("translateAnthropicRequestToOpenAiChat maps system/tool_result/image/tools (ported)", () => {
  const body = translateAnthropicRequestToOpenAiChat(claudeCodeRequest, "GLM-5.1");
  assert.equal(body.model, "GLM-5.1");
  assert.deepEqual(body.chat_template_kwargs, { enable_thinking: true });
  assert.deepEqual(body.stream_options, { include_usage: true });
  assert.equal(body.max_tokens, 4096);
  assert.equal(body.tool_choice, "auto");
  const messages = body.messages as Array<Record<string, any>>;
  assert.equal(messages[0]?.role, "system");
  assert.equal(messages[0]?.content, "你是财务助手");
  assert.equal(messages[1]?.role, "tool");
  assert.equal(messages[1]?.tool_call_id, "call_prev");
  assert.equal(messages[2]?.role, "user");
  assert.deepEqual(messages[2]?.content, [
    { type: "text", text: "看看目录" },
    { type: "image_url", image_url: { url: "data:image/png;base64,AAAA" } },
  ]);
  const tools = body.tools as Array<{ function: { name: string; parameters: Record<string, unknown> } }>;
  assert.equal(tools[0]?.function.name, "Bash");
  assert.equal("$schema" in tools[0]!.function.parameters, false);
});

test("Anthropic assistant thinking blocks become reasoning_content (ported)", () => {
  const body = translateAnthropicRequestToOpenAiChat(
    {
      model: "deepseek-v4-flash",
      stream: false,
      messages: [
        { role: "user", content: "查项目投入" },
        {
          role: "assistant",
          content: [
            { type: "thinking", thinking: "先读 SKILL.md" },
            { type: "tool_use", id: "call_00_a", name: "Read", input: { file_path: "/opt/skills/SKILL.md" } },
          ],
        },
        { role: "user", content: [{ type: "tool_result", tool_use_id: "call_00_a", content: "ok" }] },
      ],
    },
    "deepseek"
  );
  const msgs = body.messages as Array<Record<string, any>>;
  assert.equal(msgs[1]?.role, "assistant");
  assert.equal(msgs[1]?.content, "");
  assert.equal(msgs[1]?.reasoning_content, "先读 SKILL.md");
  assert.equal(msgs[1]?.tool_calls[0]?.id, "call_00_a");
  assert.equal(msgs[1]?.tool_calls[0]?.function.arguments, JSON.stringify({ file_path: "/opt/skills/SKILL.md" }));
  assert.equal(msgs[2]?.role, "tool");
  assert.equal("stream_options" in body, false);
});

test("applyThinkingSetting: false strips chat_template_kwargs from translated body; true merges", () => {
  const translated = translateAnthropicRequestToOpenAiChat(claudeCodeRequest, "m");
  assert.ok("chat_template_kwargs" in translated);
  applyThinkingSetting(translated, false, true);
  assert.equal("chat_template_kwargs" in translated, false);

  const passthrough: Record<string, unknown> = { chat_template_kwargs: { foo: 1 } };
  applyThinkingSetting(passthrough, false, false);
  assert.deepEqual(passthrough.chat_template_kwargs, { foo: 1 });
  applyThinkingSetting(passthrough, true, false);
  assert.deepEqual(passthrough.chat_template_kwargs, { foo: 1, enable_thinking: true });
});

test("translateOpenAiChatResponseToAnthropicJson maps tool calls, reasoning and usage", () => {
  const result = translateOpenAiChatResponseToAnthropicJson(
    {
      id: "chatcmpl-1",
      choices: [
        {
          index: 0,
          finish_reason: "tool_calls",
          message: {
            role: "assistant",
            reasoning_content: "想一想",
            content: "我来查",
            tool_calls: [{ id: "call_1", type: "function", function: { name: "Bash", arguments: '{"command":"ls"}' } }],
          },
        },
      ],
      usage: { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15 },
    },
    "glm-5.1"
  );
  assert.equal(result.model, "glm-5.1");
  assert.equal(result.stop_reason, "tool_use");
  assert.deepEqual(result.usage, { input_tokens: 10, output_tokens: 5 });
  assert.deepEqual(result.content, [
    { type: "thinking", thinking: "想一想" },
    { type: "text", text: "我来查" },
    { type: "tool_use", id: "call_1", name: "Bash", input: { command: "ls" } },
  ]);
});

test("SSE transformer handles chunks split at arbitrary boundaries and emits a valid sequence", () => {
  const upstream = [
    'data: {"id":"c","choices":[{"index":0,"delta":{"content":"你好"},"finish_reason":null}]}',
    'data: {"id":"c","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_9","type":"function","function":{"name":"Read","arguments":""}}]},"finish_reason":null}]}',
    'data: {"id":"c","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}',
    'data: {"id":"c","choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3}}',
    "data: [DONE]",
  ].join("\n\n") + "\n\n";
  const transformer = createOpenAiChatSseToAnthropicSseTransform("glm-5.1");
  const frames: string[] = [];
  for (let i = 0; i < upstream.length; i += 7) frames.push(...transformer.push(upstream.slice(i, i + 7)));
  frames.push(...transformer.finish());
  const events = parseSseOutput(frames.join(""));
  assert.deepEqual(
    events.map((e) => e.event),
    [
      "message_start",
      "content_block_start",
      "content_block_delta",
      "content_block_stop",
      "content_block_start",
      "content_block_delta",
      "content_block_stop",
      "message_delta",
      "message_stop",
    ]
  );
  // 无参数工具补发 "{}"
  assert.equal(events[5]?.data.delta.partial_json, "{}");
  assert.deepEqual(events[7]?.data.usage, { input_tokens: 7, output_tokens: 3 });
  assert.equal(events[7]?.data.delta.stop_reason, "tool_use");
  assert.equal(transformer.observedCompletion(), true);
});

test("buildUpstreamUrl overlap logic (ported from data-agent)", () => {
  // 苍穹 URL 已以 /chat/completions 结尾：不重复拼接
  assert.equal(
    buildUpstreamUrl("http://cangqiong.example/group/api/v1/glm-51-ep/v1/chat/completions", "v1/chat/completions"),
    "http://cangqiong.example/group/api/v1/glm-51-ep/v1/chat/completions"
  );
  // base 以 /v3 结尾：不重复 /v1
  assert.equal(
    buildUpstreamUrl("https://ark.example/api/coding/v3", "v1/chat/completions"),
    "https://ark.example/api/coding/v3/chat/completions"
  );
  assert.equal(buildUpstreamUrl("https://anthropic.example/v1", "v1/messages"), "https://anthropic.example/v1/messages");
  assert.equal(buildUpstreamUrl("https://api.anthropic.com", "v1/messages"), "https://api.anthropic.com/v1/messages");
  assert.equal(buildUpstreamUrl("https://api.anthropic.com/v1/messages", "v1/messages"), "https://api.anthropic.com/v1/messages");
  // 保留配置自带查询参数并追加入站查询
  assert.equal(
    buildUpstreamUrl("https://x.example/v1?api-version=1", "v1/messages", new URLSearchParams("beta=true")),
    "https://x.example/v1/messages?api-version=1&beta=true"
  );
});

test("estimateInputTokens returns a positive estimate", () => {
  assert.ok(estimateInputTokens({ messages: [{ role: "user", content: "测试估算 token 数量" }] }) > 0);
  assert.equal(estimateInputTokens(undefined), Math.ceil("{}".length / 3));
});
