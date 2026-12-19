// 来源：data-agent/apps/api/src/modules/agent/provider-proxy/anthropic-chat-translator.ts（原样复制，未修改逻辑）。
// 修改请优先回灌上游实现，保持两边行为一致。

import {
  createProtocolId,
  formatSseFrame,
  IncrementalSseDataReader,
  readUsageNumbers,
  sanitizeToolParameters,
  stringifyUnknownContent,
  type OpenAiChatChunk,
  type SseProtocolTransformer,
} from "./protocol-translator.types.js";

type AnthropicContentBlock = Record<string, unknown>;

type OpenAiChatMessage = {
  role: "system" | "user" | "assistant" | "tool";
  content?: string | Array<Record<string, unknown>> | null;
  reasoning_content?: string;
  tool_calls?: Array<{
    id: string;
    type: "function";
    function: { name: string; arguments: string };
  }>;
  tool_call_id?: string;
};

export type TranslateAnthropicRequestOptions = {
  /** 是否将 tool_result 中的图片块提取并追加为紧随其后的 user image_url 消息（默认 false）。 */
  supportsVision?: boolean;
};

const TOOL_RESULT_IMAGE_ATTACHED_PLACEHOLDER = "[image attached in following user message]";
const TOOL_RESULT_IMAGE_OMITTED_HINT =
  "[image omitted in tool result: 当前主模型未开启 supports_vision，请调用 mcp__aqa__inspect_image 查看或比对该图片]";

/**
 * 将 Anthropic Messages API 请求体转换为 OpenAI Chat Completions 请求体。
 *
 * 用于 Claude Code 复用平台现有苍穹 / OpenAI Chat Completions 模型：
 * - system 数组合并并剥离 cache_control；
 * - user 消息中的 tool_result 拆分为独立的 role="tool" 消息；
 * - supportsVision=true 时，tool_result 中的图片块提取并追加为紧随其后的 role="user" image_url 消息；
 * - supportsVision=false/未传时，tool_result 中的图片块替换为引导调用 mcp__aqa__inspect_image 的提示；
 * - assistant 消息中的 tool_use 转为 OpenAI tool_calls；
 * - 顶层 user 消息中的 base64/url image 始终转为 image_url；
 * - tools[].input_schema 清洗后映射为 OpenAI function tools。
 */
export function translateAnthropicRequestToOpenAiChat(
  rawBody: Record<string, unknown>,
  fallbackModelName?: string,
  options?: TranslateAnthropicRequestOptions
): Record<string, unknown> {
  const supportsVision = options?.supportsVision === true;
  const messages: OpenAiChatMessage[] = [];

  const systemText = extractAnthropicSystemText(rawBody.system);
  if (systemText) {
    messages.push({ role: "system", content: systemText });
  }

  const rawMessages = Array.isArray(rawBody.messages) ? rawBody.messages : [];
  for (const item of rawMessages) {
    if (!item || typeof item !== "object" || Array.isArray(item)) {
      continue;
    }
    const message = item as Record<string, unknown>;
    const role = message.role === "assistant" ? "assistant" : "user";
    if (role === "assistant") {
      messages.push(...convertAnthropicAssistantMessage(message.content));
    } else {
      messages.push(...convertAnthropicUserMessage(message.content, supportsVision));
    }
  }

  const stream = rawBody.stream === true;
  const openAiBody: Record<string, unknown> = {
    model: fallbackModelName?.trim() || (typeof rawBody.model === "string" ? rawBody.model : ""),
    messages,
    stream,
    chat_template_kwargs: {
      enable_thinking: true,
    },
  };

  if (stream) {
    openAiBody.stream_options = { include_usage: true };
  }

  if (typeof rawBody.max_tokens === "number" && Number.isFinite(rawBody.max_tokens)) {
    openAiBody.max_tokens = Math.max(1, Math.round(rawBody.max_tokens));
  }
  if (typeof rawBody.temperature === "number" && Number.isFinite(rawBody.temperature)) {
    openAiBody.temperature = rawBody.temperature;
  }
  if (typeof rawBody.top_p === "number" && Number.isFinite(rawBody.top_p)) {
    openAiBody.top_p = rawBody.top_p;
  }
  if (Array.isArray(rawBody.stop_sequences)) {
    const stops = rawBody.stop_sequences.filter(
      (entry): entry is string => typeof entry === "string" && entry.length > 0
    );
    if (stops.length) {
      openAiBody.stop = stops;
    }
  }

  const tools = convertAnthropicTools(rawBody.tools);
  if (tools.length) {
    openAiBody.tools = tools;
    const toolChoice = convertAnthropicToolChoice(rawBody.tool_choice);
    if (toolChoice !== undefined) {
      openAiBody.tool_choice = toolChoice;
    }
  }

  return openAiBody;
}

/** 将非流式 OpenAI Chat Completions 响应转换为 Anthropic Messages JSON 响应。 */
export function translateOpenAiChatResponseToAnthropicJson(
  chatBody: Record<string, unknown>,
  requestedModel: string
): Record<string, unknown> {
  const choices = Array.isArray(chatBody.choices) ? chatBody.choices : [];
  const firstChoice =
    choices[0] && typeof choices[0] === "object"
      ? (choices[0] as Record<string, unknown>)
      : {};
  const message =
    firstChoice.message && typeof firstChoice.message === "object"
      ? (firstChoice.message as Record<string, unknown>)
      : {};

  const contentBlocks: AnthropicContentBlock[] = [];
  const reasoning = readOptionalNonEmptyString(
    message.reasoning_content ?? message.reasoning
  );
  if (reasoning) {
    contentBlocks.push({ type: "thinking", thinking: reasoning });
  }

  const text = readOptionalNonEmptyString(message.content);
  if (text) {
    contentBlocks.push({ type: "text", text });
  }

  const toolCalls = Array.isArray(message.tool_calls) ? message.tool_calls : [];
  for (const rawToolCall of toolCalls) {
    if (!rawToolCall || typeof rawToolCall !== "object") continue;
    const tc = rawToolCall as Record<string, unknown>;
    const fn =
      tc.function && typeof tc.function === "object"
        ? (tc.function as Record<string, unknown>)
        : {};
    const name = typeof fn.name === "string" ? fn.name : "unknown_tool";
    const id = typeof tc.id === "string" && tc.id ? tc.id : createProtocolId("toolu");
    contentBlocks.push({
      type: "tool_use",
      id,
      name,
      input: safeParseJsonObject(fn.arguments),
    });
  }

  const usage = readUsageNumbers(chatBody.usage as OpenAiChatChunk["usage"]);
  const stopReason = mapOpenAiFinishReasonToAnthropic(
    typeof firstChoice.finish_reason === "string" ? firstChoice.finish_reason : undefined,
    toolCalls.length > 0
  );

  return {
    id: typeof chatBody.id === "string" && chatBody.id ? chatBody.id : createProtocolId("msg"),
    type: "message",
    role: "assistant",
    model: requestedModel,
    content: contentBlocks,
    stop_reason: stopReason,
    stop_sequence: null,
    usage: {
      input_tokens: usage?.inputTokens ?? 0,
      output_tokens: usage?.outputTokens ?? 0,
    },
  };
}

/**
 * 创建流式转换器：把上游 OpenAI Chat Completions SSE 实时译为 Anthropic Messages SSE。
 */
export function createOpenAiChatSseToAnthropicSseTransform(
  requestedModel: string
): SseProtocolTransformer {
  const reader = new IncrementalSseDataReader();
  const messageId = createProtocolId("msg");

  let started = false;
  let finished = false;
  let completionObserved = false;
  let nextBlockIndex = 0;
  let activeBlock: { kind: "thinking" | "text" | "tool_use"; index: number } | undefined;
  let emittedToolUse = false;
  let finishReason: string | undefined;
  let inputTokens = 0;
  let outputTokens = 0;

  // 按 OpenAI tool_call index 跟踪已开启的 Anthropic tool_use 块。
  // 上游工具序号只在工具调用中计数。下游的思考、文本和工具共用块序号，需要分别保存两种索引。
  const toolStates = new Map<
    number,
    {
      blockIndex: number;
      id: string;
      name: string;
      started: boolean;
      hasArgsDelta: boolean;
      pendingArgs: string;
    }
  >();

  const ensureMessageStarted = (out: string[]) => {
    if (started) return;
    started = true;
    out.push(
      formatSseFrame("message_start", {
        type: "message_start",
        message: {
          id: messageId,
          type: "message",
          role: "assistant",
          model: requestedModel,
          content: [],
          stop_reason: null,
          stop_sequence: null,
          usage: {
            input_tokens: inputTokens,
            output_tokens: 0,
          },
        },
      })
    );
  };

  const closeActiveBlock = (out: string[]) => {
    if (!activeBlock) return;
    if (activeBlock.kind === "tool_use") {
      for (const state of toolStates.values()) {
        if (state.blockIndex === activeBlock.index && state.started && !state.hasArgsDelta) {
          // 某些工具无参数；补发 "{}" 防止严格客户端反序列化为空串失败。
          out.push(
            formatSseFrame("content_block_delta", {
              type: "content_block_delta",
              index: state.blockIndex,
              delta: { type: "input_json_delta", partial_json: "{}" },
            })
          );
          state.hasArgsDelta = true;
        }
      }
    }
    out.push(
      formatSseFrame("content_block_stop", {
        type: "content_block_stop",
        index: activeBlock.index,
      })
    );
    activeBlock = undefined;
  };

  const openSimpleBlock = (kind: "thinking" | "text", out: string[]) => {
    if (activeBlock?.kind === kind) {
      return activeBlock.index;
    }
    closeActiveBlock(out);
    const index = nextBlockIndex++;
    activeBlock = { kind, index };
    out.push(
      formatSseFrame("content_block_start", {
        type: "content_block_start",
        index,
        content_block:
          kind === "thinking"
            ? { type: "thinking", thinking: "" }
            : { type: "text", text: "" },
      })
    );
    return index;
  };

  const handleChunk = (chunk: OpenAiChatChunk, out: string[]) => {
    // 最后一帧可能只有用量且 choices 为空，必须先读取用量再判断是否有内容可转换。
    const usage = readUsageNumbers(chunk.usage);
    if (usage) {
      inputTokens = usage.inputTokens;
      outputTokens = usage.outputTokens;
    }

    const choice = chunk.choices?.[0];
    if (!choice) {
      return;
    }

    ensureMessageStarted(out);
    const delta = choice.delta;

    if (delta) {
      const reasoningDelta = readOptionalNonEmptyString(
        delta.reasoning_content ?? delta.reasoning
      );
      if (reasoningDelta) {
        const index = openSimpleBlock("thinking", out);
        out.push(
          formatSseFrame("content_block_delta", {
            type: "content_block_delta",
            index,
            delta: { type: "thinking_delta", thinking: reasoningDelta },
          })
        );
      }

      if (typeof delta.content === "string" && delta.content.length > 0) {
        const index = openSimpleBlock("text", out);
        out.push(
          formatSseFrame("content_block_delta", {
            type: "content_block_delta",
            index,
            delta: { type: "text_delta", text: delta.content },
          })
        );
      }

      if (Array.isArray(delta.tool_calls)) {
        for (const tc of delta.tool_calls) {
          const tcIndex = typeof tc.index === "number" ? tc.index : 0;
          let state = toolStates.get(tcIndex);
          if (!state) {
            state = {
              blockIndex: -1,
              id: tc.id || createProtocolId("toolu"),
              name: "",
              started: false,
              hasArgsDelta: false,
              pendingArgs: "",
            };
            toolStates.set(tcIndex, state);
          }
          if (tc.id) state.id = tc.id;
          if (tc.function?.name) state.name += state.started ? "" : tc.function.name;
          if (typeof tc.function?.arguments === "string" && tc.function.arguments.length > 0) {
            if (state.started) {
              if (activeBlock?.kind !== "tool_use" || activeBlock.index !== state.blockIndex) {
                // 若多个工具交错输出参数，只针对当前已开启块发增量，避免非法嵌套。
              }
              out.push(
                formatSseFrame("content_block_delta", {
                  type: "content_block_delta",
                  index: state.blockIndex,
                  delta: {
                    type: "input_json_delta",
                    partial_json: tc.function.arguments,
                  },
                })
              );
              state.hasArgsDelta = true;
            } else {
              // 参数片段可能早于工具名到达。先保留原始 JSON 片段，等发出内容块起始事件后再按原序补发。
              state.pendingArgs += tc.function.arguments;
            }
          }

          if (!state.started && state.name) {
            closeActiveBlock(out);
            state.blockIndex = nextBlockIndex++;
            state.started = true;
            emittedToolUse = true;
            activeBlock = { kind: "tool_use", index: state.blockIndex };
            out.push(
              formatSseFrame("content_block_start", {
                type: "content_block_start",
                index: state.blockIndex,
                content_block: {
                  type: "tool_use",
                  id: state.id,
                  name: state.name,
                  input: {},
                },
              })
            );
            if (state.pendingArgs) {
              out.push(
                formatSseFrame("content_block_delta", {
                  type: "content_block_delta",
                  index: state.blockIndex,
                  delta: {
                    type: "input_json_delta",
                    partial_json: state.pendingArgs,
                  },
                })
              );
              state.hasArgsDelta = true;
              state.pendingArgs = "";
            }
          }
        }
      }
    }

    // finish_reason 表示模型已经结束生成，后面可能还有用量帧，暂不关闭下游消息。
    if (typeof choice.finish_reason === "string" && choice.finish_reason.trim()) {
      finishReason = choice.finish_reason.trim();
      completionObserved = true;
    }
  };

  const finalize = (out: string[]) => {
    // 上游的 [DONE] 和读取器结束都会触发收尾，下游只能收到一次 message_stop。
    if (finished) return;
    finished = true;
    ensureMessageStarted(out);

    // 刷出所有尚未开启但已积攒名称/参数的工具块。
    for (const state of toolStates.values()) {
      if (!state.started && (state.name || state.pendingArgs)) {
        closeActiveBlock(out);
        state.blockIndex = nextBlockIndex++;
        state.started = true;
        emittedToolUse = true;
        activeBlock = { kind: "tool_use", index: state.blockIndex };
        out.push(
          formatSseFrame("content_block_start", {
            type: "content_block_start",
            index: state.blockIndex,
            content_block: {
              type: "tool_use",
              id: state.id,
              name: state.name || "unknown_tool",
              input: {},
            },
          })
        );
        if (state.pendingArgs) {
          out.push(
            formatSseFrame("content_block_delta", {
              type: "content_block_delta",
              index: state.blockIndex,
              delta: { type: "input_json_delta", partial_json: state.pendingArgs },
            })
          );
          state.hasArgsDelta = true;
        }
      }
    }

    closeActiveBlock(out);

    out.push(
      formatSseFrame("message_delta", {
        type: "message_delta",
        delta: {
          stop_reason: mapOpenAiFinishReasonToAnthropic(finishReason, emittedToolUse),
          stop_sequence: null,
        },
        usage: {
          input_tokens: inputTokens,
          output_tokens: outputTokens,
        },
      })
    );
    out.push(formatSseFrame("message_stop", { type: "message_stop" }));
  };

  const consumeEvents = (events: string[], out: string[]) => {
    for (const data of events) {
      if (!data) continue;
      if (data === "[DONE]") {
        completionObserved = true;
        finalize(out);
        return;
      }
      try {
        const parsed = JSON.parse(data) as OpenAiChatChunk;
        handleChunk(parsed, out);
      } catch {
        // 跳过非 JSON 心跳或供应商自定义注释块。
      }
    }
  };

  return {
    push(rawText: string) {
      const out: string[] = [];
      consumeEvents(reader.push(rawText), out);
      return out;
    },
    finish() {
      const out: string[] = [];
      consumeEvents(reader.flush(), out);
      finalize(out);
      return out;
    },
    observedCompletion() {
      return completionObserved;
    },
  };
}

function extractAnthropicSystemText(system: unknown): string | undefined {
  if (typeof system === "string") {
    return system.trim() || undefined;
  }
  if (!Array.isArray(system)) {
    return undefined;
  }
  const parts = system
    .map((block) => {
      if (typeof block === "string") return block;
      if (block && typeof block === "object") {
        const text = (block as Record<string, unknown>).text;
        return typeof text === "string" ? text : "";
      }
      return "";
    })
    .filter(Boolean);
  return parts.length ? parts.join("\n\n") : undefined;
}

function convertAnthropicUserMessage(
  content: unknown,
  supportsVision: boolean
): OpenAiChatMessage[] {
  if (typeof content === "string") {
    return [{ role: "user", content }];
  }
  if (!Array.isArray(content)) {
    return [{ role: "user", content: stringifyUnknownContent(content) }];
  }

  const toolMessages: OpenAiChatMessage[] = [];
  const toolResultImageParts: Array<Record<string, unknown>> = [];
  const userParts: Array<Record<string, unknown>> = [];

  for (const rawBlock of content) {
    if (!rawBlock || typeof rawBlock !== "object") continue;
    const block = rawBlock as AnthropicContentBlock;
    if (block.type === "tool_result") {
      const toolCallId = typeof block.tool_use_id === "string" ? block.tool_use_id : "";
      const { text: resultText, images } = formatAnthropicToolResultContent(
        block.content,
        block.is_error === true,
        supportsVision
      );
      toolMessages.push({
        role: "tool",
        tool_call_id: toolCallId,
        content: resultText,
      });
      if (images.length > 0) {
        toolResultImageParts.push(...images);
      }
      continue;
    }
    if (block.type === "text" && typeof block.text === "string") {
      userParts.push({ type: "text", text: block.text });
      continue;
    }
    if (block.type === "image" && block.source && typeof block.source === "object") {
      const imagePart = convertAnthropicImageBlock(block.source as Record<string, unknown>);
      if (imagePart) {
        userParts.push(imagePart);
      }
    }
  }

  // 先按 tool_call_id 逐条回应工具调用，再把工具返回的图片放到后续用户消息的正文之前。
  const result: OpenAiChatMessage[] = [...toolMessages];
  if (toolResultImageParts.length > 0) {
    result.push({
      role: "user",
      content: [
        { type: "text", text: "Tool result image(s):" },
        ...toolResultImageParts,
        ...userParts,
      ],
    });
  } else if (userParts.length > 0) {
    const onlyText = userParts.every((part) => part.type === "text");
    result.push({
      role: "user",
      content: onlyText
        ? userParts.map((part) => String(part.text ?? "")).join("\n")
        : userParts,
    });
  }
  return result;
}

function convertAnthropicAssistantMessage(content: unknown): OpenAiChatMessage[] {
  if (typeof content === "string") {
    return [{ role: "assistant", content }];
  }
  if (!Array.isArray(content)) {
    return [{ role: "assistant", content: stringifyUnknownContent(content) }];
  }

  const thinkingParts: string[] = [];
  const textParts: string[] = [];
  const toolCalls: NonNullable<OpenAiChatMessage["tool_calls"]> = [];

  for (const rawBlock of content) {
    if (!rawBlock || typeof rawBlock !== "object") continue;
    const block = rawBlock as AnthropicContentBlock;
    if (block.type === "thinking" && typeof block.thinking === "string" && block.thinking.trim()) {
      thinkingParts.push(block.thinking);
    } else if (block.type === "text" && typeof block.text === "string") {
      textParts.push(block.text);
    } else if (block.type === "tool_use") {
      const id =
        typeof block.id === "string" && block.id ? block.id : createProtocolId("toolu");
      const name = typeof block.name === "string" ? block.name : "unknown_tool";
      const args =
        typeof block.input === "string"
          ? block.input
          : JSON.stringify(block.input ?? {});
      toolCalls.push({
        id,
        type: "function",
        function: { name, arguments: args },
      });
    }
  }

  const message: OpenAiChatMessage = {
    role: "assistant",
    content: textParts.length ? textParts.join("") : "",
  };
  if (thinkingParts.length) {
    message.reasoning_content = thinkingParts.join("\n");
  }
  if (toolCalls.length) {
    message.tool_calls = toolCalls;
  }
  return [message];
}

function formatAnthropicToolResultContent(
  content: unknown,
  isError: boolean,
  supportsVision: boolean
): { text: string; images: Array<Record<string, unknown>> } {
  let body = "";
  const images: Array<Record<string, unknown>> = [];

  if (typeof content === "string") {
    body = content;
  } else if (Array.isArray(content)) {
    const textParts: string[] = [];
    for (const item of content) {
      if (typeof item === "string") {
        textParts.push(item);
        continue;
      }
      if (item && typeof item === "object") {
        const obj = item as Record<string, unknown>;
        if (obj.type === "text" && typeof obj.text === "string") {
          textParts.push(obj.text);
          continue;
        }
        if (obj.type === "image") {
          if (supportsVision) {
            if (obj.source && typeof obj.source === "object" && !Array.isArray(obj.source)) {
              const imagePart = convertAnthropicImageBlock(obj.source as Record<string, unknown>);
              if (imagePart) {
                images.push(imagePart);
                continue;
              }
            }
            textParts.push("[image omitted in tool result]");
          } else {
            textParts.push(TOOL_RESULT_IMAGE_OMITTED_HINT);
          }
          continue;
        }
      }
      textParts.push(stringifyUnknownContent(item));
    }
    body = textParts.join("\n");
    if (images.length > 0 && !body.trim()) {
      body = TOOL_RESULT_IMAGE_ATTACHED_PLACEHOLDER;
    }
  } else {
    body = stringifyUnknownContent(content);
  }

  return {
    text: isError ? `[tool_error] ${body}` : body,
    images,
  };
}

function convertAnthropicImageBlock(source: Record<string, unknown>) {
  if (
    source.type === "base64" &&
    typeof source.media_type === "string" &&
    typeof source.data === "string"
  ) {
    return {
      type: "image_url",
      image_url: {
        url: `data:${source.media_type};base64,${source.data}`,
      },
    };
  }
  if (source.type === "url" && typeof source.url === "string") {
    return {
      type: "image_url",
      image_url: { url: source.url },
    };
  }
  return undefined;
}

function convertAnthropicTools(tools: unknown) {
  if (!Array.isArray(tools)) {
    return [];
  }
  const converted: Array<Record<string, unknown>> = [];
  for (const item of tools) {
    if (!item || typeof item !== "object") continue;
    const tool = item as Record<string, unknown>;
    const name = typeof tool.name === "string" ? tool.name.trim() : "";
    if (!name) continue;
    converted.push({
      type: "function",
      function: {
        name,
        ...(typeof tool.description === "string" ? { description: tool.description } : {}),
        parameters: sanitizeToolParameters(tool.input_schema),
      },
    });
  }
  return converted;
}

function convertAnthropicToolChoice(toolChoice: unknown): unknown {
  if (!toolChoice || typeof toolChoice !== "object") {
    return undefined;
  }
  const choice = toolChoice as Record<string, unknown>;
  switch (choice.type) {
    case "auto":
      return "auto";
    case "any":
      return "required";
    case "none":
      return "none";
    case "tool":
      return typeof choice.name === "string" && choice.name
        ? { type: "function", function: { name: choice.name } }
        : undefined;
    default:
      return undefined;
  }
}

function mapOpenAiFinishReasonToAnthropic(
  finishReason: string | undefined,
  emittedToolUse: boolean
): string {
  switch (finishReason) {
    case "tool_calls":
    case "function_call":
      return "tool_use";
    case "length":
      return "max_tokens";
    case "stop":
    case "content_filter":
      return emittedToolUse ? "tool_use" : "end_turn";
    default:
      return emittedToolUse ? "tool_use" : "end_turn";
  }
}

function readOptionalNonEmptyString(value: unknown): string | undefined {
  return typeof value === "string" && value.length > 0 ? value : undefined;
}

function safeParseJsonObject(raw: unknown): Record<string, unknown> {
  if (raw && typeof raw === "object" && !Array.isArray(raw)) {
    return raw as Record<string, unknown>;
  }
  if (typeof raw !== "string" || !raw.trim()) {
    return {};
  }
  try {
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      return parsed as Record<string, unknown>;
    }
    return { value: parsed };
  } catch {
    return { raw };
  }
}
