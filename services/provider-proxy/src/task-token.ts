import { createHmac, timingSafeEqual } from "node:crypto";
import type { IncomingHttpHeaders } from "node:http";

/**
 * AQA 任务 token（与 Python 侧签发逻辑保持完全一致）：
 *
 *   signing_input = "aqa1." + b64url(payload_json_utf8)
 *   token         = signing_input + "." + b64url(HMAC_SHA256(secret, signing_input))
 *
 * b64url 为不带 "=" 填充的 base64url。签名覆盖的是编码后的 payload 文本本身，
 * 因此两侧 JSON 序列化细节（空格、键顺序）不需要一致。
 */
export const TASK_TOKEN_VERSION = "aqa1";

export type TaskTokenPayload = {
  /** 任务 ID */
  tid: string;
  /** 项目 */
  prj: string;
  /** 工作流 */
  wf: string;
  /** 模型别名（可选），用于 claude-* 默认模型名回退 */
  mdl?: string;
  /** 过期时间（unix 秒） */
  exp: number;
};

export type TaskTokenVerifyResult =
  | { ok: true; payload: TaskTokenPayload }
  | { ok: false; reason: "malformed" | "bad_signature" | "invalid_payload" | "expired" };

export function base64UrlEncode(input: Buffer | string): string {
  return Buffer.from(input).toString("base64url").replace(/=+$/, "");
}

export function signTaskToken(payload: TaskTokenPayload, secret: string): string {
  const signingInput = `${TASK_TOKEN_VERSION}.${base64UrlEncode(Buffer.from(JSON.stringify(payload), "utf8"))}`;
  return `${signingInput}.${computeSignature(signingInput, secret)}`;
}

export function verifyTaskToken(
  token: string,
  secret: string,
  nowSeconds = Math.floor(Date.now() / 1000)
): TaskTokenVerifyResult {
  const parts = token.trim().split(".");
  if (parts.length !== 3 || parts[0] !== TASK_TOKEN_VERSION || !parts[1] || !parts[2]) {
    return { ok: false, reason: "malformed" };
  }
  const [, encodedPayload, signature] = parts as [string, string, string];
  if (!/^[A-Za-z0-9_-]+$/.test(encodedPayload) || !/^[A-Za-z0-9_-]+$/.test(signature)) {
    return { ok: false, reason: "malformed" };
  }

  // 比较 base64url 文本（严格编码），长度不同直接拒绝，长度相同再做常量时间比较。
  const expected = Buffer.from(computeSignature(`${TASK_TOKEN_VERSION}.${encodedPayload}`, secret), "utf8");
  const provided = Buffer.from(signature, "utf8");
  if (expected.length !== provided.length || !timingSafeEqual(expected, provided)) {
    return { ok: false, reason: "bad_signature" };
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(Buffer.from(encodedPayload, "base64url").toString("utf8"));
  } catch {
    return { ok: false, reason: "invalid_payload" };
  }
  const payload = normalizePayload(parsed);
  if (!payload) return { ok: false, reason: "invalid_payload" };
  if (payload.exp < nowSeconds) return { ok: false, reason: "expired" };
  return { ok: true, payload };
}

/** 从 `Authorization: Bearer <t>` 或 `x-api-key: <t>` 中提取 token（优先 Authorization）。 */
export function extractTaskToken(headers: IncomingHttpHeaders): string | undefined {
  const authorization = firstHeader(headers.authorization);
  if (authorization) {
    const match = /^Bearer\s+(.+)$/i.exec(authorization.trim());
    if (match?.[1]?.trim()) return match[1].trim();
  }
  const apiKey = firstHeader(headers["x-api-key"]);
  return apiKey?.trim() || undefined;
}

function firstHeader(value: string | string[] | undefined) {
  return Array.isArray(value) ? value[0] : value;
}

function computeSignature(signingInput: string, secret: string) {
  return base64UrlEncode(createHmac("sha256", secret).update(signingInput, "utf8").digest());
}

function normalizePayload(value: unknown): TaskTokenPayload | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const record = value as Record<string, unknown>;
  const { tid, prj, wf, mdl, exp } = record;
  if (typeof tid !== "string" || !tid.trim()) return undefined;
  if (typeof prj !== "string" || typeof wf !== "string") return undefined;
  if (mdl !== undefined && mdl !== null && typeof mdl !== "string") return undefined;
  if (typeof exp !== "number" || !Number.isFinite(exp) || !Number.isInteger(exp)) return undefined;
  return {
    tid,
    prj,
    wf,
    ...(typeof mdl === "string" && mdl.trim() ? { mdl: mdl.trim() } : {}),
    exp,
  };
}
