import { appendFile, mkdir } from "node:fs/promises";
import { dirname, join } from "node:path";
import type { Logger } from "./logger.js";
import { redactData } from "./redact.js";

/**
 * 串行追加 JSONL 的写入器：同一进程内保证行顺序，写失败只告警不抛出。
 * flush() 供优雅退出和测试等待所有挂起写入完成。
 */
export class JsonlAppender {
  private chain: Promise<void> = Promise.resolve();
  private readonly createdDirs = new Set<string>();

  constructor(private readonly logger: Logger, private readonly label: string) {}

  append(filePath: string, record: unknown) {
    const line = `${JSON.stringify(record)}\n`;
    // 同一写入器按入队顺序追加整行。单次写入失败在链内处理，避免后续记录也被跳过。
    this.chain = this.chain.then(async () => {
      try {
        const dir = dirname(filePath);
        if (!this.createdDirs.has(dir)) {
          await mkdir(dir, { recursive: true });
          this.createdDirs.add(dir);
        }
        await appendFile(filePath, line, "utf8");
      } catch (error) {
        this.logger.warn(`${this.label} 写入失败`, {
          error: error instanceof Error ? error.message : String(error),
        });
      }
    });
  }

  flush(): Promise<void> {
    return this.chain;
  }
}

/** 按任务记录的用量行（usage JSONL）。 */
export type UsageRecord = {
  ts: string;
  request_id: string;
  task_id: string;
  project: string;
  workflow: string;
  model_alias: string;
  upstream_model: string;
  provider: string;
  endpoint: string;
  stream: boolean;
  /** 返回给客户端的 HTTP 状态码 */
  status: number;
  /** completed | failed | cancelled */
  outcome: RequestOutcome;
  duration_ms: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_input_tokens?: number;
  cache_creation_input_tokens?: number;
  error?: string;
};

export type RequestOutcome = "completed" | "failed" | "cancelled";

export class UsageRecorder {
  private readonly appender: JsonlAppender;

  constructor(private readonly filePath: string, logger: Logger) {
    this.appender = new JsonlAppender(logger, "usage 日志");
  }

  record(entry: UsageRecord) {
    this.appender.append(this.filePath, entry);
  }

  flush() {
    return this.appender.flush();
  }
}

export type TraceRecord = {
  ts: string;
  request_id: string;
  task_id: string;
  project: string;
  workflow: string;
  model_alias: string;
  provider: string;
  upstream_model: string;
  endpoint: string;
  upstream_url: string;
  upstream_headers: Record<string, string>;
  request_body: unknown;
  response?: {
    status: number;
    headers: Record<string, string>;
    preview?: unknown;
    body_bytes: number;
    truncated: boolean;
  };
  duration_ms: number;
  outcome: RequestOutcome;
  error?: string;
};

/**
 * 请求 trace 写入器：<dir>/<YYYY-MM-DD>-provider.jsonl（日期按北京时间）。
 * 落盘前统一脱敏（Authorization / x-api-key / token / csid / 图片 Base64 等）。
 */
export class TraceWriter {
  private readonly appender: JsonlAppender;

  constructor(
    private readonly options: { enabled: boolean; dir: string; maxPreviewBytes: number },
    logger: Logger
  ) {
    this.appender = new JsonlAppender(logger, "trace");
  }

  get enabled() {
    return this.options.enabled;
  }

  get maxPreviewBytes() {
    return this.options.enabled ? this.options.maxPreviewBytes : 0;
  }

  write(entry: TraceRecord) {
    if (!this.options.enabled) return;
    const file = join(this.options.dir, `${formatChinaDate(new Date())}-provider.jsonl`);
    this.appender.append(file, redactData(entry));
  }

  flush() {
    return this.appender.flush();
  }
}

export function formatChinaDate(date: Date) {
  const china = new Date(date.getTime() + 8 * 60 * 60 * 1000);
  return china.toISOString().slice(0, 10);
}
