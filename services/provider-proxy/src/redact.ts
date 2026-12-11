/**
 * trace / 日志脱敏工具（参考 data-agent common/security/sensitive-data.ts 的精简版）。
 *
 * - 按字段名识别凭据（authorization、x-api-key、api_key、token、secret、password、cookie、csid 等）；
 * - 文本中嵌入的 Bearer token、sk-* key、JWT、aqa1 任务 token、苍穹 csid Base64 载荷替换为掩码；
 * - 图片 data URL 与 Anthropic base64 图片源的原始数据整体丢弃。
 */

const MASK = "[REDACTED]";

const sensitiveKeyPattern =
  /(?:(^|[_.-])(authorization|proxy-authorization|cookie|set-cookie|x-api-key|api[_-]?key|apikey|token|access[_-]?token|refresh[_-]?token|auth[_-]?token|id[_-]?token|secret|client[_-]?secret|password|passwd|credential|credentials|csid|private[_-]?key)($|[_.-]))|(?:[a-z0-9](Token|Secret|Password|ApiKey|PrivateKey|Cookie|Credential)$)/i;

const bearerPattern = /\b(Bearer\s+)([A-Za-z0-9._~+/=-]{8,})/gi;
const bareJwtPattern = /\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b/g;
const skApiKeyPattern = /\bsk-[A-Za-z0-9_-]{16,}\b/g;
const taskTokenPattern = /\baqa1\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}/g;
// `{"csid"` 的标准 Base64 前缀为 eyJjc2lkIj：苍穹 Authorization 载荷即使以裸 Base64 出现也要掩码。
const csidPayloadPattern = /eyJjc2lkIj[A-Za-z0-9+/=]*/g;
const inlineImageDataUrlPattern = /^data:(image\/[A-Za-z0-9.+-]+);base64,/i;

export function redactText(value: string): string {
  return value
    .replace(bearerPattern, `$1${MASK}`)
    .replace(taskTokenPattern, MASK)
    .replace(csidPayloadPattern, MASK)
    .replace(bareJwtPattern, MASK)
    .replace(skApiKeyPattern, MASK);
}

export function redactData(value: unknown, key = "", seen = new WeakSet<object>()): unknown {
  if (typeof value === "string") {
    const image = inlineImageDataUrlPattern.exec(value);
    if (image) return `[image data omitted: ${image[1]}, ${value.length} chars]`;
    if (key && sensitiveKeyPattern.test(key)) return value ? MASK : value;
    return redactText(value);
  }
  if (Array.isArray(value)) {
    return value.map((item) => redactData(item, key, seen));
  }
  if (!value || typeof value !== "object") {
    return value;
  }
  if (seen.has(value)) return "[Circular]";
  seen.add(value);

  const record = value as Record<string, unknown>;
  const result: Record<string, unknown> = {};
  // Anthropic 图片源：{ type: "base64", media_type, data } —— 丢弃原始字节。
  const isBase64Source = record.type === "base64" && typeof record.data === "string";
  for (const [childKey, childValue] of Object.entries(record)) {
    if (isBase64Source && childKey === "data") {
      result[childKey] = `[base64 data omitted: ${(childValue as string).length} chars]`;
      continue;
    }
    result[childKey] = redactData(childValue, childKey, seen);
  }
  return result;
}

/** 上游 URL 脱敏：去掉 userinfo、查询参数与 fragment。 */
export function sanitizeUrl(value: string): string {
  try {
    const url = new URL(value);
    url.username = "";
    url.password = "";
    url.search = "";
    url.hash = "";
    return url.toString();
  } catch {
    return "invalid-url";
  }
}

/** 清理进入单行日志的动态字段，避免控制字符伪造日志边界。 */
export function cleanLogValue(value: string | null | undefined): string {
  const normalized = value
    ?.replace(/[\u0000-\u001f\u007f]+/g, " ")
    .replace(/\s{2,}/g, " ")
    .trim();
  return normalized ? redactText(normalized) : "";
}
