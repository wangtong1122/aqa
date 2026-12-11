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
import {
  baseRawConfig,
  makeToken,
  parseSseOutput,
  startProxy,
  startUpstream,
  writeJson,
} from "./helpers.js";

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

const EXPECTED_OMITTED_HINT =
  "[image omitted in tool result: 当前主模型未开启 supports_vision，请调用 mcp__aqa__inspect_image 查看或比对该图片]";

test("tool_result images: supportsVision=true hoists base64 images to following user message", () => {
  const body = translateAnthropicRequestToOpenAiChat(
    {
      model: "vision-model",
      messages: [
        {
          role: "user",
          content: [
            {
              type: "tool_result",
              tool_use_id: "call_img_only",
              content: [
                { type: "image", source: { type: "base64", media_type: "image/png", data: "iVBORw0KGgo=" } },
              ],
            },
          ],
        },
        {
          role: "user",
          content: [
            {
              type: "tool_result",
              tool_use_id: "call_text_and_img",
              content: [
                { type: "text", text: "截图已保存：login.png" },
                { type: "image", source: { type: "base64", media_type: "image/jpeg", data: "/9j/4AAQ" } },
              ],
            },
            {
              type: "tool_result",
              tool_use_id: "call_url_img",
              is_error: true,
              content: [{ type: "image", source: { type: "url", url: "https://example.com/proto.png" } }],
            },
          ],
        },
      ],
    },
    "vlm-upstream",
    { supportsVision: true }
  );

  const messages = body.messages as Array<Record<string, any>>;
  assert.equal(messages.length, 5);

  // 第一轮：纯图片 tool_result -> tool 文本非空占位 + 紧随 user image_url 消息
  assert.deepEqual(messages[0], {
    role: "tool",
    tool_call_id: "call_img_only",
    content: "[image attached in following user message]",
  });
  assert.deepEqual(messages[1], {
    role: "user",
    content: [
      { type: "text", text: "Tool result image(s):" },
      { type: "image_url", image_url: { url: "data:image/png;base64,iVBORw0KGgo=" } },
    ],
  });

  // 第二轮：多个并行 tool_result 全部先输出 role=tool，再统一跟一条 user 多图消息
  assert.deepEqual(messages[2], {
    role: "tool",
    tool_call_id: "call_text_and_img",
    content: "截图已保存：login.png",
  });
  assert.deepEqual(messages[3], {
    role: "tool",
    tool_call_id: "call_url_img",
    content: "[tool_error] [image attached in following user message]",
  });
  assert.deepEqual(messages[4], {
    role: "user",
    content: [
      { type: "text", text: "Tool result image(s):" },
      { type: "image_url", image_url: { url: "data:image/jpeg;base64,/9j/4AAQ" } },
      { type: "image_url", image_url: { url: "https://example.com/proto.png" } },
    ],
  });
});

test("tool_result images: supportsVision=true merges sibling user text without consecutive user messages", () => {
  const body = translateAnthropicRequestToOpenAiChat(
    {
      model: "vision-model",
      messages: [
        {
          role: "user",
          content: [
            {
              type: "tool_result",
              tool_use_id: "call_1",
              content: [{ type: "image", source: { type: "base64", media_type: "image/png", data: "BBBB" } }],
            },
            { type: "text", text: "请核对弹窗按钮" },
          ],
        },
      ],
    },
    "vlm-upstream",
    { supportsVision: true }
  );

  const messages = body.messages as Array<Record<string, any>>;
  assert.equal(messages.length, 2);
  assert.deepEqual(messages[0], {
    role: "tool",
    tool_call_id: "call_1",
    content: "[image attached in following user message]",
  });
  assert.deepEqual(messages[1], {
    role: "user",
    content: [
      { type: "text", text: "Tool result image(s):" },
      { type: "image_url", image_url: { url: "data:image/png;base64,BBBB" } },
      { type: "text", text: "请核对弹窗按钮" },
    ],
  });
});

test("tool_result images: supportsVision=false or omitted emits inspect_image hint without image_url", () => {
  const req = {
    model: "text-model",
    messages: [
      {
        role: "user",
        content: [
          {
            type: "tool_result",
            tool_use_id: "call_read_png",
            content: [
              { type: "text", text: "Read screenshot.png" },
              { type: "image", source: { type: "base64", media_type: "image/png", data: "iVBORw0KGgo=" } },
            ],
          },
          {
            type: "tool_result",
            tool_use_id: "call_only_img",
            content: [
              { type: "image", source: { type: "base64", media_type: "image/webp", data: "UklGR" } },
            ],
          },
        ],
      },
    ],
  };

  for (const options of [undefined, { supportsVision: false }] as const) {
    const body = translateAnthropicRequestToOpenAiChat(req, "text-upstream", options);
    const messages = body.messages as Array<Record<string, any>>;
    assert.equal(messages.length, 2);
    assert.deepEqual(messages[0], {
      role: "tool",
      tool_call_id: "call_read_png",
      content: `Read screenshot.png\n${EXPECTED_OMITTED_HINT}`,
    });
    assert.deepEqual(messages[1], {
      role: "tool",
      tool_call_id: "call_only_img",
      content: EXPECTED_OMITTED_HINT,
    });
    assert.equal(JSON.stringify(messages).includes("image_url"), false);
  }
});

test("top-level user image blocks always convert to image_url regardless of supportsVision", () => {
  const req = {
    model: "vision-direct",
    messages: [
      {
        role: "user",
        content: [
          { type: "text", text: "解析这张原型图" },
          { type: "image", source: { type: "base64", media_type: "image/png", data: "CCCC" } },
          { type: "image", source: { type: "url", url: "https://example.com/ui.png" } },
        ],
      },
    ],
  };

  for (const options of [undefined, { supportsVision: false }, { supportsVision: true }] as const) {
    const body = translateAnthropicRequestToOpenAiChat(req, "upstream-vlm", options);
    const messages = body.messages as Array<Record<string, any>>;
    assert.equal(messages.length, 1);
    assert.deepEqual(messages[0], {
      role: "user",
      content: [
        { type: "text", text: "解析这张原型图" },
        { type: "image_url", image_url: { url: "data:image/png;base64,CCCC" } },
        { type: "image_url", image_url: { url: "https://example.com/ui.png" } },
      ],
    });
  }
});

test("handleMessages wires model.supports_vision into translator", async () => {
  const upstream = await startUpstream((_req, res) => {
    writeJson(res, {
      id: "chatcmpl-vis",
      choices: [{ index: 0, finish_reason: "stop", message: { role: "assistant", content: "ok" } }],
      usage: { prompt_tokens: 12, completion_tokens: 2 },
    });
  });

  const raw = baseRawConfig(upstream.url) as any;
  raw.models["glm-5.1"].supports_vision = true;
  raw.models["local-model"].supports_vision = false;

  const proxy = await startProxy(raw);
  try {
    const payload = {
      max_tokens: 128,
      stream: false,
      messages: [
        {
          role: "user",
          content: [
            {
              type: "tool_result",
              tool_use_id: "call_ss",
              content: [{ type: "image", source: { type: "base64", media_type: "image/png", data: "DDDD" } }],
            },
          ],
        },
      ],
    };

    // supports_vision: true -> 提取图片并紧跟 user image_url 消息
    const visionResp = await fetch(`${proxy.baseUrl}/v1/messages`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${makeToken({ mdl: "glm-5.1" })}`,
        "content-type": "application/json",
      },
      body: JSON.stringify({ ...payload, model: "glm-5.1" }),
    });
    assert.equal(visionResp.status, 200);

    // supports_vision: false -> 仅发提示文本，不发 image_url
    const textResp = await fetch(`${proxy.baseUrl}/v1/messages`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${makeToken({ mdl: "local-model" })}`,
        "content-type": "application/json",
      },
      body: JSON.stringify({ ...payload, model: "local-model" }),
    });
    assert.equal(textResp.status, 200);

    await proxy.app.idle();
    assert.equal(upstream.requests.length, 2);

    const visionSent = upstream.requests[0]!.body.messages;
    assert.deepEqual(visionSent, [
      { role: "tool", tool_call_id: "call_ss", content: "[image attached in following user message]" },
      {
        role: "user",
        content: [
          { type: "text", text: "Tool result image(s):" },
          { type: "image_url", image_url: { url: "data:image/png;base64,DDDD" } },
        ],
      },
    ]);

    const textSent = upstream.requests[1]!.body.messages;
    assert.deepEqual(textSent, [
      { role: "tool", tool_call_id: "call_ss", content: EXPECTED_OMITTED_HINT },
    ]);
  } finally {
    await proxy.close();
    await upstream.close();
  }
});
