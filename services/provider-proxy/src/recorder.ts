import type { Pool } from "mysql2/promise";
import type { Logger } from "./logger.js";
import { cleanLogValue, redactData } from "./redact.js";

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

export interface RequestRecorder {
  ready(): Promise<void>;
  record(usage: UsageRecord, trace?: unknown): Promise<void>;
}

/** 响应已结束。用相同的请求 ID 重试一次，避免超大的追踪数据影响用量入库。 */
export async function saveRequest(recorder: RequestRecorder, logger: Logger, usage: UsageRecord, trace?: TraceRecord) {
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      await recorder.record(usage, attempt === 0 && trace ? redactData(trace) : undefined);
      return;
    } catch (error) {
      // 首次写入已提交但确认超时时，重试可能遇到相同的主键。
      const code = (error as { code?: string })?.code;
      if (code === "ER_DUP_ENTRY") return;
      const fields = { request_id: usage.request_id, code };
      if (attempt === 0) logger.warn("模型请求写入失败，仅重试用量", fields);
      else logger.error("模型用量写入失败", fields);
    }
  }
}

const INSERT = `INSERT INTO model_requests (
  request_id, project_id, task_id, workflow, model_alias, provider, upstream_model,
  endpoint, stream, status, outcome, duration_ms, input_tokens, output_tokens,
  cache_read_input_tokens, cache_creation_input_tokens, error, trace, created_at
)`;

export function mysqlRecorder(pool: Pool): RequestRecorder {
  return {
    async ready() {
      // 校验表结构与 INSERT 权限，探针不产生任何用量记录。
      await pool.query({
        sql: `${INSERT} SELECT '', '', '', '', '', '', '', '', 0, 0, '', 0, 0, 0, NULL, NULL, NULL, NULL, UTC_TIMESTAMP() WHERE FALSE`,
        timeout: 3000,
      });
    },
    async record(r, trace) {
      const values = [
        r.request_id, r.project, r.task_id, r.workflow, r.model_alias, r.provider, r.upstream_model,
        r.endpoint, r.stream, r.status, r.outcome, r.duration_ms, r.input_tokens, r.output_tokens,
        r.cache_read_input_tokens ?? null, r.cache_creation_input_tokens ?? null,
        r.error ? cleanLogValue(r.error).slice(0, 2000) : null, trace == null ? null : JSON.stringify(trace),
        new Date(r.ts).toISOString().slice(0, 23).replace("T", " "),
      ];
      await pool.execute({
        sql: `${INSERT} VALUES (${values.map(() => "?").join(",")})`,
        values,
        timeout: 5000,
      });
    },
  };
}
