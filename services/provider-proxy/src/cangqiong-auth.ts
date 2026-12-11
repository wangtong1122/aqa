// 来源：data-agent/apps/api/src/modules/agent/services/cangqiong-openai-auth.ts
// 差异：数据回流头不再引用固定常量 cangqiongDataReturnHeaders，而是由 models.yaml
// providers.<name>.data_return_headers 提供原始业务值，在此处按 UTF-8 做标准 Base64 编码
// （编码方式同 data-agent/apps/api/src/config/cangqiong-data-return.ts）。
import { randomUUID } from "node:crypto";

export type CangqiongOpenAISettings = {
  appId: string;
  authorizationPrefix: "bearer" | "none";
  /** 数据回流头原始值（未编码），例如 { x_systemname: "集中运营平台" }。 */
  dataReturnHeaders?: Record<string, string>;
};

/**
 * 构造苍穹 OpenAI 网关要求的请求鉴权头。
 *
 * 每次调用都会使用 appId、北京时间戳和随机请求 ID 生成 csid，再将
 * `{ csid, appid }` 序列化为 JSON 并进行 Base64 编码。默认以 Bearer
 * 形式写入 Authorization；当 authorizationPrefix 为 `none` 时仅发送
 * Base64 内容。同时注入（Base64 编码后的）苍穹数据回流头和最终生成的 Authorization。
 *
 * uuidFactory 和 nowFactory 用于在测试中注入固定值，确保 csid 与鉴权头
 * 可以稳定断言；upstreamUrl 会传给 csid 构造函数，保留网关签名协议扩展点。
 */
export function buildCangqiongOpenAIHeaders(
  settings: CangqiongOpenAISettings,
  upstreamUrl: string,
  uuidFactory = () => randomUUID().replace(/-/g, ""),
  nowFactory = () => new Date()
) {
  // appId 是 csid 与授权载荷的共同身份字段，先去除配置两端的空白。
  const appId = settings.appId.trim();
  // csid 对每次上游请求唯一，避免复用请求标识导致网关拒绝鉴权。
  const csid = buildCangqiongCsid(appId, upstreamUrl, uuidFactory(), nowFactory());
  // 网关协议要求将紧凑 JSON 的 UTF-8 字节编码为标准 Base64。
  const authorizationPayload = Buffer.from(
    JSON.stringify({ csid, appid: appId }),
    "utf8"
  ).toString("base64");
  // 兼容要求裸 Base64 的部署；未显式配置时使用标准 Bearer 前缀。
  const authorization =
    settings.authorizationPrefix === "none"
      ? authorizationPayload
      : `Bearer ${authorizationPayload}`;

  return {
    csid,
    headers: {
      // 数据回流头：协议要求 Value 是原始业务值 UTF-8 字节的标准 Base64，不能直接发送中文原文。
      ...encodeCangqiongDataReturnHeaders(settings.dataReturnHeaders ?? {}),
      // Authorization 最后写入，确保使用本次动态签名。
      Authorization: authorization,
    } as Record<string, string>,
  };
}

/** 将数据回流头原始值逐个编码为 UTF-8 标准 Base64。 */
export function encodeCangqiongDataReturnHeaders(raw: Record<string, string>) {
  const encoded: Record<string, string> = {};
  for (const [key, value] of Object.entries(raw)) {
    encoded[key] = encodeHeaderValue(value);
  }
  return encoded;
}

export function buildCangqiongCsid(
  appId: string,
  _upstreamUrl: string,
  uuid: string,
  timestamp = new Date()
) {
  const requestId = uuid.replace(/[^a-zA-Z0-9]/g, "").slice(0, 32).padEnd(32, "0");
  return `${appId}${formatChinaTimestamp(timestamp)}${requestId}`;
}

function encodeHeaderValue(value: string) {
  return Buffer.from(value, "utf8").toString("base64");
}

function formatChinaTimestamp(timestamp: Date) {
  const chinaTime = new Date(timestamp.getTime() + 8 * 60 * 60 * 1000);
  const year = chinaTime.getUTCFullYear();
  const month = pad2(chinaTime.getUTCMonth() + 1);
  const day = pad2(chinaTime.getUTCDate());
  const hour = pad2(chinaTime.getUTCHours());
  const minute = pad2(chinaTime.getUTCMinutes());
  const second = pad2(chinaTime.getUTCSeconds());
  return `${year}${month}${day}${hour}${minute}${second}`;
}

function pad2(value: number) {
  return String(value).padStart(2, "0");
}
