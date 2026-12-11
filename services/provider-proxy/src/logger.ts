/** 结构化单行 JSON 日志。调用方负责不传入密钥；msg/字符串字段仍会做文本级脱敏兜底。 */
import { redactText } from "./redact.js";

export type LogLevel = "debug" | "info" | "warn" | "error";
export type LogFields = Record<string, unknown>;

export type Logger = {
  debug(msg: string, fields?: LogFields): void;
  info(msg: string, fields?: LogFields): void;
  warn(msg: string, fields?: LogFields): void;
  error(msg: string, fields?: LogFields): void;
};

const levelOrder: Record<LogLevel, number> = { debug: 10, info: 20, warn: 30, error: 40 };

export function createLogger(
  options: { level?: LogLevel; write?: (line: string) => void; service?: string } = {}
): Logger {
  const minLevel = levelOrder[options.level ?? "info"] ?? levelOrder.info;
  const write = options.write ?? ((line: string) => process.stdout.write(line));
  const service = options.service ?? "provider-proxy";

  const emit = (level: LogLevel, msg: string, fields?: LogFields) => {
    if (levelOrder[level] < minLevel) return;
    const entry: Record<string, unknown> = { ts: new Date().toISOString(), level, service, msg: redactText(msg) };
    for (const [key, value] of Object.entries(fields ?? {})) {
      if (value === undefined) continue;
      entry[key] = typeof value === "string" ? redactText(value) : value;
    }
    try {
      write(`${JSON.stringify(entry)}\n`);
    } catch {
      // 日志写失败不能影响请求主流程。
    }
  };

  return {
    debug: (msg, fields) => emit("debug", msg, fields),
    info: (msg, fields) => emit("info", msg, fields),
    warn: (msg, fields) => emit("warn", msg, fields),
    error: (msg, fields) => emit("error", msg, fields),
  };
}

export const silentLogger: Logger = {
  debug() {},
  info() {},
  warn() {},
  error() {},
};
