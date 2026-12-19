import {
  IncrementalSseDataReader,
  readUsageNumbers,
  type OpenAiChatChunk,
} from "./translator/protocol-translator.types.js";

export type UsageNumbers = {
  inputTokens: number;
  outputTokens: number;
  cacheReadInputTokens?: number;
  cacheCreationInputTokens?: number;
};

/** JSON 响应用于解析 usage 的最大缓冲；超出后放弃解析（只影响用量统计，不影响转发）。 */
const MAX_JSON_USAGE_BUFFER = 8 * 1024 * 1024;

/**
 * 旁路解析上游响应中的 token 用量与完成信号，不改变转发内容。
 *
 * - openai：SSE chunk / JSON body 的 `usage`（readUsageNumbers），finish_reason 或 [DONE] 视为完成；
 * - anthropic：message_start.message.usage / message_delta.usage（SSE）或 JSON body.usage，message_stop 视为完成。
 */
export class UsageObserver {
  private readonly reader = new IncrementalSseDataReader();
  private jsonBuffer = "";
  private jsonOverflow = false;
  private usage: UsageNumbers = { inputTokens: 0, outputTokens: 0 };
  private completed = false;

  constructor(
    private readonly format: "openai" | "anthropic",
    private readonly sse: boolean
  ) {}

  get numbers(): UsageNumbers {
    return this.usage;
  }

  get completionObserved() {
    return this.completed;
  }

  push(text: string) {
    if (!text) return;
    if (this.sse) {
      this.consume(this.reader.push(text));
      return;
    }
    if (this.jsonOverflow) return;
    this.jsonBuffer += text;
    if (this.jsonBuffer.length > MAX_JSON_USAGE_BUFFER) {
      this.jsonOverflow = true;
      this.jsonBuffer = "";
    }
  }

  finish() {
    if (this.sse) {
      this.consume(this.reader.flush());
      return;
    }
    if (this.jsonOverflow || !this.jsonBuffer.trim()) return;
    try {
      this.observeJson(JSON.parse(this.jsonBuffer));
    } catch {
      // 非 JSON 响应忽略。
    }
    this.jsonBuffer = "";
  }

  /** 直接观察已解析的非流式 JSON 响应体。 */
  observeJson(body: unknown) {
    if (!body || typeof body !== "object") return;
    const record = body as Record<string, unknown>;
    if (this.format === "openai") {
      const usage = readUsageNumbers(record.usage as OpenAiChatChunk["usage"]);
      if (usage) this.usage = { inputTokens: usage.inputTokens, outputTokens: usage.outputTokens };
    } else {
      this.applyAnthropicUsage(record.usage, true);
    }
    this.completed = true;
  }

  private consume(events: string[]) {
    for (const data of events) {
      if (!data) continue;
      if (data === "[DONE]") {
        this.completed = true;
        continue;
      }
      let parsed: Record<string, unknown>;
      try {
        const candidate = JSON.parse(data);
        if (!candidate || typeof candidate !== "object") continue;
        parsed = candidate as Record<string, unknown>;
      } catch {
        continue;
      }
      if (this.format === "openai") {
        // 用量是本次响应的累计值，重复出现时更新快照，逐帧相加会多计。
        const usage = readUsageNumbers(parsed.usage as OpenAiChatChunk["usage"]);
        if (usage) this.usage = { inputTokens: usage.inputTokens, outputTokens: usage.outputTokens };
        const choices = Array.isArray(parsed.choices) ? parsed.choices : [];
        if (
          choices.some(
            (choice) =>
              choice &&
              typeof choice === "object" &&
              typeof (choice as { finish_reason?: unknown }).finish_reason === "string" &&
              ((choice as { finish_reason: string }).finish_reason.trim().length > 0)
          )
        ) {
          this.completed = true;
        }
      } else {
        switch (parsed.type) {
          case "message_start": {
            const message = parsed.message as Record<string, unknown> | undefined;
            this.applyAnthropicUsage(message?.usage, true);
            break;
          }
          case "message_delta":
            this.applyAnthropicUsage(parsed.usage, false);
            break;
          case "message_stop":
            this.completed = true;
            break;
        }
      }
    }
  }

  private applyAnthropicUsage(raw: unknown, replace: boolean) {
    if (!raw || typeof raw !== "object") return;
    const usage = raw as Record<string, unknown>;
    const num = (key: string) => (typeof usage[key] === "number" ? (usage[key] as number) : undefined);
    // 起始消息建立基准，后续增量只更新实际携带的字段，保留先前收到的缓存统计。
    const next: UsageNumbers = replace ? { inputTokens: 0, outputTokens: 0 } : { ...this.usage };
    const input = num("input_tokens");
    const output = num("output_tokens");
    const cacheRead = num("cache_read_input_tokens");
    const cacheCreation = num("cache_creation_input_tokens");
    // message_delta 中的 input_tokens 为 0 时不覆盖 message_start 的值。
    if (input !== undefined && (replace || input > 0)) next.inputTokens = input;
    if (output !== undefined) next.outputTokens = output;
    if (cacheRead !== undefined) next.cacheReadInputTokens = cacheRead;
    if (cacheCreation !== undefined) next.cacheCreationInputTokens = cacheCreation;
    this.usage = next;
  }
}
