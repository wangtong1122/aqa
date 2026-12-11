/**
 * 与 Python 端 src/aqa/secrets.py 完全互通的 AES-256-GCM 密文解密器。
 * 密文格式：enc:v1:<base64(nonce12 + ciphertext + tag16)>，AAD = "aqa-credential"。
 */
import { createDecipheriv } from "node:crypto";

export const ENC_PREFIX = "enc:v1:";
const AAD = Buffer.from("aqa-credential", "utf8");

export class SecretDecryptError extends Error {
  override name = "SecretDecryptError";
}

export function decryptSecretValue(value: string, env: Record<string, string | undefined>): string {
  const trimmed = value.trim();
  if (!trimmed.startsWith(ENC_PREFIX)) {
    return trimmed;
  }
  const rawKey = env.AQA_SECRET_KEY?.trim();
  if (!rawKey) {
    throw new SecretDecryptError("模型配置使用了加密 API Key（enc:v1:），但服务未设置环境变量 AQA_SECRET_KEY");
  }
  const key = Buffer.from(rawKey, "base64");
  if (key.length !== 32) {
    throw new SecretDecryptError("环境变量 AQA_SECRET_KEY 解码后必须是 32 字节");
  }
  const blob = Buffer.from(trimmed.slice(ENC_PREFIX.length), "base64");
  if (blob.length < 12 + 16) {
    throw new SecretDecryptError("加密 API Key 格式损坏");
  }
  const nonce = blob.subarray(0, 12);
  const authTag = blob.subarray(blob.length - 16);
  const ciphertext = blob.subarray(12, blob.length - 16);
  try {
    const decipher = createDecipheriv("aes-256-gcm", key, nonce);
    decipher.setAAD(AAD);
    decipher.setAuthTag(authTag);
    return Buffer.concat([decipher.update(ciphertext), decipher.final()]).toString("utf8");
  } catch (error) {
    throw new SecretDecryptError(
      `解密 API Key 失败（请确认 Provider Proxy 与平台后端使用同一个 AQA_SECRET_KEY）：${
        error instanceof Error ? error.message : String(error)
      }`
    );
  }
}
