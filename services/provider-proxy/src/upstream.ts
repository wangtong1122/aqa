import type { IncomingHttpHeaders, ServerResponse } from "node:http";
import { buildCangqiongOpenAIHeaders } from "./cangqiong-auth.js";
import type { Env, ModelConfig, ProviderConfig } from "./config.js";
import { decryptSecretValue, SecretDecryptError } from "./secret.js";

export class ProviderAuthError extends Error {
  override name = "ProviderAuthError";
}

/**
 * 合并上游 URL 与目标协议路径（逻辑来自 data-agent buildUpstreamUrl）：
 * - base 已以同一路径结尾（或都以 /chat/completions 结尾）时不重复拼接；
 * - base 以 /vN 结尾且路径以 /v1/ 开头时去掉重复版本段（如 .../api/coding/v3 + v1/chat/completions）。
 *
 * 差异：保留配置 URL 自带的查询参数（data-agent 用入站查询覆盖），extraQuery 仅追加。
 */
export function buildUpstreamUrl(baseUrl: string, requestPath: string, extraQuery?: URLSearchParams) {
  const url = new URL(baseUrl);
  const basePath = url.pathname.replace(/\/+$/, "");
  const cleanRequestPath = requestPath.replace(/^\/+/, "");

  if (!cleanRequestPath) {
    url.pathname = basePath || "/";
  } else {
    const requestPathSuffix = `/${cleanRequestPath}`;
    const lowerBasePath = basePath.toLowerCase();
    const lowerSuffix = requestPathSuffix.toLowerCase();
    const chatCompletionsOverlap =
      lowerSuffix.endsWith("/chat/completions") && lowerBasePath.endsWith("/chat/completions");
    const versionPrefixedOverlap = lowerSuffix.startsWith("/v1/") && /\/v\d+$/.test(lowerBasePath);
    if (lowerBasePath.endsWith(lowerSuffix) || chatCompletionsOverlap) {
      url.pathname = basePath;
    } else if (versionPrefixedOverlap) {
      url.pathname = `${basePath}${requestPathSuffix.slice(3)}`;
    } else {
      url.pathname = `${basePath}${requestPathSuffix}`;
    }
  }

  if (extraQuery) {
    for (const [key, value] of extraQuery) {
      url.searchParams.append(key, value);
    }
  }
  url.hash = "";
  return url.toString();
}

/**
 * 构造上游请求头：入站头只按允许列表复制（accept、content-type，Anthropic 上游额外允许 anthropic-*），
 * 绝不转发入站 Authorization / x-api-key / Cookie；再按 provider 类型注入上游鉴权。
 */
export function buildForwardHeaders(
  inbound: IncomingHttpHeaders,
  options: {
    provider: ProviderConfig;
    providerName: string;
    model: ModelConfig;
    upstreamUrl: string;
    env: Env;
    hasBody: boolean;
  }
): Headers {
  const { provider, model, env } = options;
  const anthropicUpstream = model.protocol === "anthropic_messages";
  const headers = new Headers();

  for (const [key, value] of Object.entries(inbound)) {
    const lowerKey = key.toLowerCase();
    const allowed =
      lowerKey === "accept" ||
      lowerKey === "content-type" ||
      (anthropicUpstream && lowerKey.startsWith("anthropic-"));
    if (!allowed || value === undefined) continue;
    headers.set(lowerKey, Array.isArray(value) ? value.join(", ") : value);
  }

  // 请求体总是由 Proxy 重新序列化为 JSON。
  if (options.hasBody) {
    headers.set("content-type", "application/json");
  }
  // 避免上游返回压缩内容后，fetch 自动解压与透传响应头不一致。
  headers.set("accept-encoding", "identity");

  const resolveDirectSecret = (raw: string | undefined): string | undefined => {
    if (!raw?.trim()) return undefined;
    try {
      const val = decryptSecretValue(raw, env).trim();
      return val || undefined;
    } catch (error) {
      if (error instanceof SecretDecryptError) {
        throw new ProviderAuthError(error.message);
      }
      throw error;
    }
  };

  const resolveCredential = (
    inlineModelVal: string | undefined,
    modelEnvName: string | undefined,
    inlineProviderVal: string | undefined,
    providerEnvName: string | undefined,
    purpose: string,
    required: boolean
  ): string | undefined => {
    const fromModelInline = resolveDirectSecret(inlineModelVal);
    if (fromModelInline) return fromModelInline;
    if (modelEnvName) {
      const v = env[modelEnvName]?.trim();
      if (v) return v;
      throw new ProviderAuthError(`模型 "${model.upstream_model}" 缺少环境变量 ${modelEnvName}（${purpose}）`);
    }
    const fromProviderInline = resolveDirectSecret(inlineProviderVal);
    if (fromProviderInline) return fromProviderInline;
    if (providerEnvName) {
      const v = env[providerEnvName]?.trim();
      if (v) return v;
      throw new ProviderAuthError(`provider "${options.providerName}" 缺少环境变量 ${providerEnvName}（${purpose}）`);
    }
    if (required) {
      throw new ProviderAuthError(
        `provider "${options.providerName}" 与模型 "${model.upstream_model}" 均未配置 ${purpose}`
      );
    }
    return undefined;
  };

  switch (provider.type) {
    case "cangqiong": {
      const appId = resolveCredential(
        model.api_key,
        model.api_key_env,
        provider.app_id,
        provider.app_id_env,
        "苍穹 app_id",
        true
      )!;
      const { headers: gatewayHeaders } = buildCangqiongOpenAIHeaders(
        {
          appId,
          authorizationPrefix: provider.authorization_prefix,
          dataReturnHeaders: provider.data_return_headers,
        },
        options.upstreamUrl
      );
      for (const [key, value] of Object.entries(gatewayHeaders)) {
        headers.set(key, value);
      }
      break;
    }
    case "openai": {
      const apiKey = resolveCredential(
        model.api_key,
        model.api_key_env,
        provider.api_key,
        provider.api_key_env,
        "API key",
        false
      );
      if (apiKey) {
        headers.set("authorization", `Bearer ${apiKey}`);
      }
      break;
    }
    case "anthropic": {
      const apiKey = resolveCredential(
        model.api_key,
        model.api_key_env,
        provider.api_key,
        provider.api_key_env,
        "API key",
        true
      )!;
      headers.set("x-api-key", apiKey);
      if (!headers.has("anthropic-version")) {
        headers.set("anthropic-version", provider.anthropic_version);
      }
      break;
    }
  }
  return headers;
}

// 连接控制、Cookie、跳转与 CORS 响应头由 Proxy 自己决定，不透传上游值。
const skippedResponseHeaders = new Set([
  "connection",
  "content-encoding",
  "content-length",
  "keep-alive",
  "location",
  "refresh",
  "set-cookie",
  "set-cookie2",
  "transfer-encoding",
  "upgrade",
  "x-request-id",
]);

/** 写入上游状态码与安全响应头；上游 x-request-id 映射为 x-aqa-upstream-request-id。 */
export function applyResponseHeaders(upstream: Response, res: ServerResponse, statusOverride?: number) {
  res.statusCode = statusOverride ?? upstream.status;
  upstream.headers.forEach((value, key) => {
    const lowerKey = key.toLowerCase();
    if (
      skippedResponseHeaders.has(lowerKey) ||
      lowerKey.startsWith("x-aqa-") ||
      lowerKey.startsWith("access-control-")
    ) {
      return;
    }
    res.setHeader(key, value);
  });
  const upstreamRequestId = upstream.headers.get("x-request-id");
  if (upstreamRequestId) res.setHeader("x-aqa-upstream-request-id", upstreamRequestId);
}

export function headersToRecord(headers: Headers): Record<string, string> {
  return Object.fromEntries(headers.entries());
}

/** 将 fetch/网络异常及其底层 cause 整理为单行诊断文本（来自 data-agent describeProxyError）。 */
export function describeProxyError(error: unknown) {
  if (!(error instanceof Error)) {
    return "provider proxy failed";
  }
  const cause = (error as Error & { cause?: unknown }).cause;
  const causeMessage = describeErrorCause(cause);
  return causeMessage ? `${error.message}; cause=${causeMessage}` : error.message;
}

function describeErrorCause(cause: unknown) {
  if (!cause || typeof cause !== "object") {
    return "";
  }
  const record = cause as Record<string, unknown>;
  return ["name", "code", "errno", "syscall", "address", "port", "message"]
    .map((key) => {
      const value = record[key];
      return typeof value === "string" || typeof value === "number" ? `${key}=${value}` : undefined;
    })
    .filter(Boolean)
    .join(" ");
}
