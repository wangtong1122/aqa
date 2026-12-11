// 来源：data-agent/apps/api/src/modules/agent/provider-proxy/protocol-translator.types.ts（原样复制，未修改逻辑）。
// 修改请优先回灌上游实现，保持两边行为一致。

import { randomUUID } from "node:crypto";

export type InboundProviderProtocol =
  | "openaiChat"
  | "anthropicMessages"
  | "openaiResponses";

export type OpenAiChatStreamDeltaToolCall = {
  index?: number;
  id?: string;
  type?: string;
  function?: {
    name?: string;
    arguments?: string;
  };
};

export type OpenAiChatChunk = {
  id?: string;
  model?: string;
  choices?: Array<{
    index?: number;
    delta?: {
      role?: string;
      content?: string | null;
      reasoning_content?: string | null;
      reasoning?: string | null;
      tool_calls?: OpenAiChatStreamDeltaToolCall[];
    };
    finish_reason?: string | null;
  }>;
  usage?: {
    prompt_tokens?: number;
    completion_tokens?: number;
    total_tokens?: number;
    input_tokens?: number;
    output_tokens?: number;
  };
};

export type SseProtocolTransformer = {
  /** 输入一段上游 OpenAI Chat SSE 原始文本，输出零到多段转换后的目标 SSE 帧。 */
  push(rawText: string): string[];
  /** 上游流结束时刷出所有未闭合块与收尾事件。 */
  finish(): string[];
  /** 是否观察到上游模型完成信号（finish_reason 或 [DONE]）。 */
  observedCompletion(): boolean;
};

/** 增量拆分标准 SSE 事件块，兼容跨 chunk 拆分的事件和数据行。 */
export class IncrementalSseDataReader {
  private buffer = "";

  push(text: string): string[] {
    this.buffer += text;
    return this.drain(false);
  }

  flush(): string[] {
    return this.drain(true);
  }

  private drain(flushTail: boolean): string[] {
    const events: string[] = [];
    while (true) {
      const boundary = /\r?\n\r?\n/.exec(this.buffer);
      if (!boundary) {
        break;
      }
      const block = this.buffer.slice(0, boundary.index);
      this.buffer = this.buffer.slice(boundary.index + boundary[0].length);
      const data = extractSseData(block);
      if (data !== undefined) {
        events.push(data);
      }
    }

    if (flushTail && this.buffer.trim()) {
      const data = extractSseData(this.buffer);
      this.buffer = "";
      if (data !== undefined) {
        events.push(data);
      }
    }
    return events;
  }
}

function extractSseData(eventBlock: string): string | undefined {
  const dataLines = eventBlock
    .split(/\r?\n/)
    .filter((line) => line.startsWith("data:"))
    .map((line) => line.slice("data:".length).replace(/^ /, ""));
  if (!dataLines.length) {
    return undefined;
  }
  return dataLines.join("\n").trim();
}

/** 清洗工具 JSON Schema，移除部分国产/OpenAI 兼容网关拒绝的元字段。 */
export function sanitizeToolParameters(schema: unknown): Record<string, unknown> {
  if (!schema || typeof schema !== "object" || Array.isArray(schema)) {
    return { type: "object", properties: {} };
  }
  return stripUnsupportedSchemaKeys(schema) as Record<string, unknown>;
}

function stripUnsupportedSchemaKeys(value: unknown): unknown {
  if (Array.isArray(value)) {
    return value.map((item) => stripUnsupportedSchemaKeys(item));
  }
  if (!value || typeof value !== "object") {
    return value;
  }
  const source = value as Record<string, unknown>;
  const cleaned: Record<string, unknown> = {};
  for (const [key, item] of Object.entries(source)) {
    if (key === "$schema" || key === "additional_properties" || key === "$id") {
      continue;
    }
    cleaned[key] = stripUnsupportedSchemaKeys(item);
  }
  return cleaned;
}

/** 生成协议对象 ID（用于 message/response/item/tool call）。 */
export function createProtocolId(prefix: string) {
  return `${prefix}_${randomUUID().replace(/-/g, "").slice(0, 24)}`;
}

/** 读取任意文本内容（兼容字符串、文本块数组与结构化对象）。 */
export function stringifyUnknownContent(value: unknown): string {
  if (typeof value === "string") {
    return value;
  }
  if (Array.isArray(value)) {
    return value
      .map((item) => {
        if (typeof item === "string") return item;
        if (item && typeof item === "object") {
          const obj = item as Record<string, unknown>;
          if (typeof obj.text === "string") return obj.text;
          if (typeof obj.content === "string") return obj.content;
        }
        return JSON.stringify(item);
      })
      .join("\n");
  }
  if (value === undefined || value === null) {
    return "";
  }
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

/** 粗略估算输入 token 数量，用于苍穹网关缺失的 /v1/messages/count_tokens 合成响应。 */
export function estimateInputTokens(payload: unknown): number {
  let serialized = "";
  try {
    serialized = typeof payload === "string" ? payload : JSON.stringify(payload ?? {});
  } catch {
    serialized = "";
  }
  if (!serialized) {
    return 1;
  }
  // 混合中英文文本按约 3 字符 ≈ 1 token 保守估算，避免触发上下文窗口误判。
  return Math.max(1, Math.ceil(serialized.length / 3));
}

export function formatSseFrame(eventName: string, payload: unknown): string {
  return `event: ${eventName}\ndata: ${JSON.stringify(payload)}\n\n`;
}

export function readUsageNumbers(usage: OpenAiChatChunk["usage"]) {
  if (!usage) {
    return undefined;
  }
  const inputTokens =
    typeof usage.prompt_tokens === "number"
      ? usage.prompt_tokens
      : typeof usage.input_tokens === "number"
        ? usage.input_tokens
        : 0;
  const outputTokens =
    typeof usage.completion_tokens === "number"
      ? usage.completion_tokens
      : typeof usage.output_tokens === "number"
        ? usage.output_tokens
        : 0;
  const totalTokens =
    typeof usage.total_tokens === "number"
      ? Math.max(usage.total_tokens, inputTokens + outputTokens)
      : inputTokens + outputTokens;
  return { inputTokens, outputTokens, totalTokens };
}
