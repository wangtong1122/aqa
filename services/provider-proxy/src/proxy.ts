import { reserveModel } from "./limits.js";
import { randomUUID } from "node:crypto";
import { existsSync, statSync } from "node:fs";
import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import { resolve } from "node:path";
import {
  ConfigError,
  loadConfig,
  REPO_ROOT,
  resolveModelAlias,
  type Env,
  type LoadedConfig,
  type ResolvedModel,
} from "./config.js";
import type { Logger } from "./logger.js";
import { TraceWriter, UsageRecorder, type RequestOutcome } from "./recorder.js";
import { cleanLogValue, sanitizeUrl } from "./redact.js";
import { extractTaskToken, TASK_TOKEN_VERSION, verifyTaskToken } from "./task-token.js";
import {
  createOpenAiChatSseToAnthropicSseTransform,
  translateAnthropicRequestToOpenAiChat,
  translateOpenAiChatResponseToAnthropicJson,
} from "./translator/anthropic-chat-translator.js";
import { estimateInputTokens, formatSseFrame } from "./translator/protocol-translator.types.js";
import {
  applyResponseHeaders,
  buildForwardHeaders,
  buildUpstreamUrl,
  describeProxyError,
  headersToRecord,
  ProviderAuthError,
} from "./upstream.js";
import { UsageObserver } from "./usage.js";

export const DEFAULT_UPSTREAM_TIMEOUT_MS = 600_000;
export const DEFAULT_MAX_BODY_BYTES = 20 * 1024 * 1024;
const MAX_ERROR_BODY_BYTES = 16 * 1024;
const ERROR_READ_DEADLINE_MS = 2_000;

export type ProxyContext = {
  loaded: LoadedConfig;
  loadModels?: () => Promise<LoadedConfig>;
  /** 热重载检测：记录上次加载的配置文件路径与 mtimeMs（<inline> 时不启用）。 */
  configPath?: string;
  configMtimeMs?: number;
  env: Env;
  logger: Logger;
  usage: UsageRecorder;
  trace: TraceWriter;
  /** 单次上游请求（含流式响应全程）的总超时 */
  upstreamTimeoutMs: number;
  maxBodyBytes: number;
  fetchImpl: typeof fetch;
};

export type ProxyApp = {
  server: Server;
  handler: (req: IncomingMessage, res: ServerResponse) => void;
  /** 等待所有进行中的请求处理以及 usage/trace 写入完成（优雅退出 / 测试使用）。 */
  idle(): Promise<void>;
};

export function createProxyContext(
  loaded: LoadedConfig,
  env: Env,
  logger: Logger,
  overrides: Partial<Pick<ProxyContext, "upstreamTimeoutMs" | "maxBodyBytes" | "fetchImpl">> = {}
): ProxyContext {
  let configPath: string | undefined;
  let configMtimeMs: number | undefined;
  if (loaded.source && loaded.source !== "<inline>" && existsSync(loaded.source)) {
    configPath = loaded.source;
    try {
      configMtimeMs = statSync(configPath).mtimeMs;
    } catch {
      configMtimeMs = undefined;
    }
  }
  return {
    loaded,
    configPath,
    configMtimeMs,
    env,
    logger,
    usage: new UsageRecorder(loaded.usageLogPath, logger),
    trace: new TraceWriter(loaded.trace, logger),
    upstreamTimeoutMs:
      overrides.upstreamTimeoutMs ??
      readPositiveIntEnv(env, "AQA_PROXY_UPSTREAM_TIMEOUT_MS", DEFAULT_UPSTREAM_TIMEOUT_MS),
    maxBodyBytes:
      overrides.maxBodyBytes ?? readPositiveIntEnv(env, "AQA_PROXY_MAX_BODY_BYTES", DEFAULT_MAX_BODY_BYTES),
    fetchImpl: overrides.fetchImpl ?? ((...args) => globalThis.fetch(...args)),
  };
}

function readPositiveIntEnv(env: Env, name: string, fallback: number) {
  const raw = env[name]?.trim();
  if (!raw) return fallback;
  const value = Number(raw);
  if (!Number.isInteger(value) || value <= 0) {
    throw new ConfigError(`环境变量 ${name} 必须是正整数：${raw}`);
  }
  return value;
}

export function createProxyApp(ctx: ProxyContext): ProxyApp {
  const inflight = new Set<Promise<void>>();
  const handler = (req: IncomingMessage, res: ServerResponse) => {
    const task = handleRequest(ctx, req, res)
      .catch((error) => {
        ctx.logger.error("未处理的请求异常", { error: describeProxyError(error) });
        if (!res.headersSent) {
          sendError(res, 500, "Internal proxy error");
        } else if (!res.writableEnded) {
          res.end();
        }
      })
      .finally(() => inflight.delete(task));
    inflight.add(task);
  };
  const server = createServer(handler);
  return {
    server,
    handler,
    async idle() {
      while (inflight.size) {
        await Promise.allSettled([...inflight]);
      }
      await Promise.all([ctx.usage.flush(), ctx.trace.flush()]);
    },
  };
}

// ---------------------------------------------------------------------------
// 路由
// ---------------------------------------------------------------------------

type RouteName = "models" | "messages" | "count_tokens" | "chat_completions";

const routePatterns: Array<{ method: string; pattern: RegExp; route: RouteName }> = [
  { method: "GET", pattern: /^(?:(?:api\/)?v1\/)?models$/, route: "models" },
  { method: "POST", pattern: /^(?:(?:api\/)?v1\/)?messages\/count_tokens$/, route: "count_tokens" },
  { method: "POST", pattern: /^(?:(?:api\/)?v1\/)?messages$/, route: "messages" },
  { method: "POST", pattern: /^(?:(?:api\/)?v1\/)?chat\/completions$/, route: "chat_completions" },
];

type Identity = {
  taskId: string;
  project: string;
  workflow: string;
  modelAlias?: string;
  anonymous: boolean;
};

type RequestContext = {
  requestId: string;
  req: IncomingMessage;
  res: ServerResponse;
  url: URL;
  identity: Identity;
};

async function handleRequest(ctx: ProxyContext, req: IncomingMessage, res: ServerResponse) {
  const requestId = randomUUID();
  res.setHeader("x-aqa-request-id", requestId);
  // 客户端断开后的写入错误由 close 监听处理，这里避免未捕获 error 事件导致进程退出。
  res.on("error", () => undefined);

  const method = (req.method ?? "GET").toUpperCase();
  const url = new URL(req.url ?? "/", "http://provider-proxy.local");
  const path = url.pathname.replace(/\/{2,}/g, "/").replace(/^\/+|\/+$/g, "").toLowerCase();

  if (path === "health" && (method === "GET" || method === "HEAD")) {
    sendJson(res, 200, { ok: true });
    return;
  }

  const route = routePatterns.find((entry) => entry.method === method && entry.pattern.test(path))?.route;
  if (!route) {
    drainRequest(req);
    sendError(res, 404, `Not found: ${method} /${cleanLogValue(path).slice(0, 200)}`);
    return;
  }

  maybeHotReloadConfig(ctx);

  const auth = authenticate(ctx, req);
  if (!auth.ok) {
    drainRequest(req);
    ctx.logger.warn("任务 token 校验失败", { request_id: requestId, route, reason: auth.reason });
    sendError(res, 401, auth.message);
    return;
  }
  if (ctx.loadModels) {
    try {
      // 每个请求独享本次读取的快照，其他请求加载的新配置不会改变进行中的转发。
      ctx = { ...ctx, loaded: await ctx.loadModels() };
    } catch {
      drainRequest(req);
      ctx.logger.error("无法读取或校验平台模型配置", { request_id: requestId });
      sendError(res, 503, "Model configuration unavailable");
      return;
    }
  }
  const rc: RequestContext = { requestId, req, res, url, identity: auth.identity };

  switch (route) {
    case "models":
      sendModelList(ctx, res);
      return;
    case "count_tokens": {
      const body = await readJsonBody(ctx, rc);
      if (!body) return;
      sendJson(res, 200, { input_tokens: estimateInputTokens(body) });
      return;
    }
    case "messages": {
      const body = await readJsonBody(ctx, rc);
      if (!body) return;
      await handleMessages(ctx, rc, body);
      return;
    }
    case "chat_completions": {
      const body = await readJsonBody(ctx, rc);
      if (!body) return;
      await handleChatCompletions(ctx, rc, body);
      return;
    }
  }
}

function maybeHotReloadConfig(ctx: ProxyContext): void {
  if (!ctx.configPath) return;
  let targetPath = ctx.configPath;
  // 若启动时回退到了 models.example.yaml，而 Web 控制台随后生成了 config/models.yaml，自动切换过去
  if (targetPath.endsWith("models.example.yaml") && !ctx.env.AQA_MODELS_CONFIG?.trim()) {
    const primary = resolve(REPO_ROOT, "config", "models.yaml");
    if (existsSync(primary)) {
      targetPath = primary;
    }
  }
  let mtime: number;
  try {
    mtime = statSync(targetPath).mtimeMs;
  } catch {
    return;
  }
  if (targetPath === ctx.configPath && mtime === ctx.configMtimeMs) return;
  try {
    const refreshed = loadConfig(ctx.env, targetPath);
    ctx.loaded = refreshed;
    ctx.configPath = targetPath;
    ctx.configMtimeMs = mtime;
    ctx.logger.info("检测到模型配置变更，已自动热重载", {
      config: targetPath,
      models: Object.keys(refreshed.config.models),
    });
  } catch (error) {
    ctx.logger.warn("模型配置热重载校验失败，继续使用上一份有效配置", {
      config: targetPath,
      error: error instanceof Error ? error.message : String(error),
    });
  }
}

function authenticate(
  ctx: ProxyContext,
  req: IncomingMessage
): { ok: true; identity: Identity } | { ok: false; reason: string; message: string } {
  const { taskTokenSecret, allowUnauthenticated } = ctx.loaded;
  const anonymous: Identity = { taskId: "anonymous", project: "", workflow: "", anonymous: true };
  const token = extractTaskToken(req.headers);

  if (!token) {
    return allowUnauthenticated
      ? { ok: true, identity: anonymous }
      : { ok: false, reason: "missing", message: "Missing task token (Authorization: Bearer <token> or x-api-key)" };
  }
  // 本地开发（allow_unauthenticated）时，非 aqa1 格式的占位 token（如 ANTHROPIC_AUTH_TOKEN=dev）按匿名处理；
  // aqa1 token 仍严格校验，避免误用过期/伪造 token 而不自知。
  if (allowUnauthenticated && (!token.startsWith(`${TASK_TOKEN_VERSION}.`) || !taskTokenSecret)) {
    return { ok: true, identity: anonymous };
  }
  if (!taskTokenSecret) {
    return { ok: false, reason: "no_secret", message: "Task token verification is not configured" };
  }
  const result = verifyTaskToken(token, taskTokenSecret);
  if (!result.ok) {
    return {
      ok: false,
      reason: result.reason,
      message: result.reason === "expired" ? "Task token expired" : "Invalid task token",
    };
  }
  return {
    ok: true,
    identity: {
      taskId: result.payload.tid,
      project: result.payload.prj,
      workflow: result.payload.wf,
      modelAlias: result.payload.mdl,
      anonymous: false,
    },
  };
}

function sendModelList(ctx: ProxyContext, res: ServerResponse) {
  // 同时兼容 Anthropic（type/display_name）与 OpenAI（object/owned_by）两种模型列表格式。
  const data = Object.entries(ctx.loaded.config.models).map(([alias, model]) => ({
    type: "model",
    object: "model",
    id: alias,
    display_name: alias,
    owned_by: model.provider,
    created_at: "1970-01-01T00:00:00Z",
  }));
  sendJson(res, 200, {
    object: "list",
    data,
    has_more: false,
    first_id: data[0]?.id ?? null,
    last_id: data.at(-1)?.id ?? null,
  });
}

// ---------------------------------------------------------------------------
// /v1/messages 与 /v1/chat/completions
// ---------------------------------------------------------------------------

type ForwardParams = {
  rc: RequestContext;
  resolved: ResolvedModel;
  endpoint: "messages" | "chat_completions";
  mode: "anthropic-to-openai-chat" | "passthrough";
  upstreamPath: string;
  extraQuery?: URLSearchParams;
  outboundBody: Record<string, unknown>;
  /** 回写给客户端的 model 名（翻译模式下与入站一致） */
  requestedModel: string;
  stream: boolean;
  clientFormat: "anthropic" | "openai";
  usageFormat: "anthropic" | "openai";
};

async function handleMessages(ctx: ProxyContext, rc: RequestContext, body: Record<string, unknown>) {
  const resolution = resolveModelAlias(ctx.loaded.config, body.model, rc.identity.modelAlias);
  if (!resolution.ok) {
    sendError(rc.res, 400, resolution.message);
    return;
  }
  const stream = body.stream === true;
  const requestedModel = resolution.requested;

  if (resolution.model.protocol === "openai_chat") {
    const translated = translateAnthropicRequestToOpenAiChat(body, resolution.model.upstream_model, {
      supportsVision: resolution.model.supports_vision,
    });
    applyThinkingSetting(translated, resolution.model.enable_thinking, true);
    await forward(ctx, {
      rc,
      resolved: resolution,
      endpoint: "messages",
      mode: "anthropic-to-openai-chat",
      upstreamPath: "v1/chat/completions",
      outboundBody: translated,
      requestedModel,
      stream,
      clientFormat: "anthropic",
      usageFormat: "openai",
    });
    return;
  }

  // 原生 Anthropic 上游：只替换 model，其余字段原样透传；入站查询参数（如 ?beta=true）一并转发。
  await forward(ctx, {
    rc,
    resolved: resolution,
    endpoint: "messages",
    mode: "passthrough",
    upstreamPath: "v1/messages",
    extraQuery: rc.url.searchParams,
    outboundBody: { ...body, model: resolution.model.upstream_model },
    requestedModel,
    stream,
    clientFormat: "anthropic",
    usageFormat: "anthropic",
  });
}

async function handleChatCompletions(ctx: ProxyContext, rc: RequestContext, body: Record<string, unknown>) {
  const resolution = resolveModelAlias(ctx.loaded.config, body.model, rc.identity.modelAlias);
  if (!resolution.ok) {
    sendError(rc.res, 400, resolution.message);
    return;
  }
  if (resolution.model.protocol !== "openai_chat") {
    sendError(
      rc.res,
      400,
      `模型 "${resolution.alias}" 使用 anthropic_messages 协议，请改用 /v1/messages`
    );
    return;
  }
  const outbound: Record<string, unknown> = { ...body, model: resolution.model.upstream_model };
  applyThinkingSetting(outbound, resolution.model.enable_thinking, false);
  await forward(ctx, {
    rc,
    resolved: resolution,
    endpoint: "chat_completions",
    mode: "passthrough",
    upstreamPath: "v1/chat/completions",
    outboundBody: outbound,
    requestedModel: resolution.requested,
    stream: body.stream === true,
    clientFormat: "openai",
    usageFormat: "openai",
  });
}

/**
 * enable_thinking=true：写入 chat_template_kwargs.enable_thinking=true（保留其它 kwargs）；
 * enable_thinking=false：翻译请求移除 chat_template_kwargs（复制来的翻译器总会加上），
 * 透传请求保持客户端原样。
 */
export function applyThinkingSetting(body: Record<string, unknown>, enableThinking: boolean, translated: boolean) {
  if (enableThinking) {
    const existing =
      body.chat_template_kwargs && typeof body.chat_template_kwargs === "object" && !Array.isArray(body.chat_template_kwargs)
        ? (body.chat_template_kwargs as Record<string, unknown>)
        : {};
    body.chat_template_kwargs = { ...existing, enable_thinking: true };
  } else if (translated) {
    delete body.chat_template_kwargs;
  }
  return body;
}

type ForwardState = {
  outcome: RequestOutcome;
  error?: string;
  upstreamStatus?: number;
  upstreamHeaders?: Record<string, string>;
  previewChunks: Buffer[];
  previewBytes: number;
  maxPreviewBytes: number;
  bodyBytes: number;
  completionObserved: boolean;
  sseStarted: boolean;
  usage?: UsageObserver;
};

type AbortReason = "timeout" | "client_closed";

async function forward(ctx: ProxyContext, p: ForwardParams) {
  const { rc, resolved } = p;
  const { res } = rc;
  const startedAt = Date.now();
  const upstreamUrl = buildUpstreamUrl(resolved.model.upstream_url, p.upstreamPath, p.extraQuery);
  const bodyText = JSON.stringify(p.outboundBody);
  const state: ForwardState = {
    outcome: "failed",
    previewChunks: [],
    previewBytes: 0,
    maxPreviewBytes: ctx.trace.maxPreviewBytes,
    bodyBytes: 0,
    completionObserved: false,
    sseStarted: false,
  };

  const abortController = new AbortController();
  let abortReason: AbortReason | undefined;
  const abort = (reason: AbortReason) => {
    if (abortController.signal.aborted) return;
    abortReason = reason;
    abortController.abort(
      new DOMException(reason === "timeout" ? "provider request timed out" : "client closed connection", "AbortError")
    );
  };
  // 客户端断开时同步取消上游请求，避免模型连接继续占用资源。
  const onClose = () => {
    if (!res.writableEnded) abort("client_closed");
  };
  res.once("close", onClose);
  const timer = setTimeout(() => abort("timeout"), ctx.upstreamTimeoutMs);
  let forwardHeaders: Headers | undefined;
  let release: (()=>Promise<void>) | null = null;

  try {
    try {
      release = await reserveModel(ctx.env, resolved.alias, ctx.upstreamTimeoutMs);
    } catch {
      state.error = "Model quota service unavailable";
      sendError(res, 503, state.error);
      return;
    }
    if (!release) {
      state.error = "Model concurrency limit reached";
      res.setHeader("Retry-After","2");
      sendError(res, 429, state.error);
      return;
    }
    forwardHeaders = buildForwardHeaders(rc.req.headers, {
      provider: resolved.provider,
      providerName: resolved.providerName,
      model: resolved.model,
      upstreamUrl,
      env: ctx.env,
      hasBody: true,
    });

    if (res.destroyed) abort("client_closed");
    const upstream = await ctx.fetchImpl(upstreamUrl, {
      method: "POST",
      headers: forwardHeaders,
      body: bodyText,
      signal: abortController.signal,
      // 不自动跟随重定向：upstream_url 必须直接指向最终模型端点。
      redirect: "manual",
    });
    state.upstreamStatus = upstream.status;
    state.upstreamHeaders = headersToRecord(upstream.headers);
    const isSse = (upstream.headers.get("content-type") ?? "").toLowerCase().includes("text/event-stream");

    if (upstream.ok) {
      state.usage = new UsageObserver(p.usageFormat, isSse);
      if (p.mode === "anthropic-to-openai-chat") {
        await pipeTranslatedResponse(upstream, res, state, abortController.signal, p.requestedModel, isSse);
      } else {
        await pipePassthroughResponse(upstream, res, state, abortController.signal, isSse);
      }
      state.outcome = "completed";
    } else {
      await handleUpstreamError(upstream, p, state, abortController.signal);
      state.outcome = "failed";
    }
  } catch (error) {
    if (error instanceof ProviderAuthError) {
      state.error = error.message;
      sendError(res, 500, error.message);
    } else if (abortReason === "client_closed") {
      // 客户端在收到完成信号后才关闭尾流，业务结果已完整，按 completed 记录。
      state.outcome = state.completionObserved || state.usage?.completionObserved ? "completed" : "cancelled";
      state.error = state.outcome === "cancelled" ? "client closed connection" : undefined;
    } else {
      state.outcome = "failed";
      state.error =
        abortReason === "timeout"
          ? `upstream timed out after ${ctx.upstreamTimeoutMs}ms`
          : describeProxyError(error);
      const clientMessage =
        abortReason === "timeout"
          ? `Upstream model request timed out (request_id=${rc.requestId})`
          : `Upstream model request failed (request_id=${rc.requestId})`;
      if (!res.headersSent) {
        sendError(res, abortReason === "timeout" ? 504 : 502, clientMessage);
      } else if (!res.writableEnded && !res.destroyed) {
        // 流已开始：对 Anthropic 客户端补发标准 error 事件，再结束响应。
        if (state.sseStarted && p.clientFormat === "anthropic") {
          res.write(formatSseFrame("error", { type: "error", error: { type: "api_error", message: clientMessage } }));
        }
        res.end();
      }
    }
  } finally {
    clearTimeout(timer);
    res.off("close", onClose);
    if (release) await release();
    finalizeForward(ctx, p, state, {
      startedAt,
      upstreamUrl,
      bodyText,
      forwardHeaders,
    });
  }
}

/**
 * 消费上游 OpenAI Chat Completions 响应（SSE 或 JSON），实时翻译为 Anthropic Messages 写回客户端。
 * 逻辑对应 data-agent pipeTranslatedResponse：逐块读取、背压等待 drain、断连即停止。
 */
async function pipeTranslatedResponse(
  upstream: Response,
  res: ServerResponse,
  state: ForwardState,
  signal: AbortSignal,
  requestedModel: string,
  isSse: boolean
) {
  const upstreamRequestId = upstream.headers.get("x-request-id");

  if (!isSse) {
    const raw = Buffer.from(await upstream.arrayBuffer());
    capturePreview(state, raw);
    let parsed: Record<string, unknown> = {};
    try {
      const candidate = JSON.parse(raw.toString("utf8"));
      if (candidate && typeof candidate === "object" && !Array.isArray(candidate)) {
        parsed = candidate as Record<string, unknown>;
      }
    } catch {
      // 非 JSON 降级返回最小对象，避免序列化崩溃（同 data-agent）。
    }
    state.usage?.observeJson(parsed);
    state.completionObserved = true;
    const translated = translateOpenAiChatResponseToAnthropicJson(parsed, requestedModel);
    res.statusCode = upstream.status;
    res.setHeader("content-type", "application/json; charset=utf-8");
    if (upstreamRequestId) res.setHeader("x-aqa-upstream-request-id", upstreamRequestId);
    res.end(JSON.stringify(translated));
    return;
  }

  res.statusCode = upstream.status;
  res.setHeader("content-type", "text/event-stream; charset=utf-8");
  res.setHeader("cache-control", "no-cache");
  res.setHeader("connection", "keep-alive");
  if (upstreamRequestId) res.setHeader("x-aqa-upstream-request-id", upstreamRequestId);

  const transformer = createOpenAiChatSseToAnthropicSseTransform(requestedModel);
  const writeFrames = async (frames: string[]) => {
    for (const frame of frames) {
      if (!frame) continue;
      state.sseStarted = true;
      await writeWithBackpressure(res, frame, signal);
    }
  };

  if (!upstream.body) {
    await writeFrames(transformer.finish());
    res.end();
    return;
  }

  const reader = upstream.body.getReader();
  const decoder = new TextDecoder();
  let finished = false;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      const chunk = Buffer.from(value);
      capturePreview(state, chunk);
      const text = decoder.decode(chunk, { stream: true });
      // 旁路解析上游 usage（与翻译器并行消费同一段原始文本）。
      state.usage?.push(text);
      await writeFrames(transformer.push(text));
      if (transformer.observedCompletion()) state.completionObserved = true;
    }
    const trailing = decoder.decode();
    if (trailing) {
      state.usage?.push(trailing);
      await writeFrames(transformer.push(trailing));
    }
    state.usage?.finish();
    await writeFrames(transformer.finish());
    if (transformer.observedCompletion()) state.completionObserved = true;
    finished = true;
  } finally {
    if (!finished) void reader.cancel().catch(() => undefined);
    else reader.releaseLock();
  }
  if (!res.destroyed && !res.writableEnded) res.end();
}

/** 原样转发上游响应字节（Anthropic 原生 / OpenAI Chat 透传），旁路解析 usage。 */
async function pipePassthroughResponse(
  upstream: Response,
  res: ServerResponse,
  state: ForwardState,
  signal: AbortSignal,
  isSse: boolean
) {
  applyResponseHeaders(upstream, res);
  if (!upstream.body) {
    res.end();
    return;
  }
  const reader = upstream.body.getReader();
  const decoder = new TextDecoder();
  let finished = false;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      const chunk = Buffer.from(value);
      capturePreview(state, chunk);
      state.usage?.push(decoder.decode(chunk, { stream: true }));
      if (isSse) state.sseStarted = true;
      await writeWithBackpressure(res, chunk, signal);
    }
    state.usage?.push(decoder.decode());
    state.usage?.finish();
    finished = true;
  } finally {
    if (!finished) void reader.cancel().catch(() => undefined);
    else reader.releaseLock();
  }
  if (!res.destroyed && !res.writableEnded) res.end();
}

/**
 * 上游非 2xx：限时（2s）限量（16KB）读取错误正文，避免异常网关不发 EOF 拖住会话。
 * - 翻译模式（客户端是 Anthropic 协议）：包装为 Anthropic 错误结构，保留上游状态码与错误信息；
 * - 透传模式：原样转发状态码、安全响应头与（截断的）错误正文；
 * - 3xx：不跟随重定向，返回 502。
 */
async function handleUpstreamError(
  upstream: Response,
  p: ForwardParams,
  state: ForwardState,
  signal: AbortSignal
) {
  const { res } = p.rc;
  const errorBody = await readBoundedBody(upstream, signal);
  capturePreview(state, errorBody);
  const detail = extractUpstreamErrorMessage(errorBody);
  state.error = `upstream HTTP ${upstream.status}${detail ? `: ${detail}` : ""}`;

  if (upstream.status >= 300 && upstream.status < 400) {
    sendError(res, 502, `Upstream returned redirect HTTP ${upstream.status}; check upstream_url (redirects are not followed)`);
    return;
  }
  if (p.mode === "anthropic-to-openai-chat") {
    sendError(res, upstream.status, `Upstream HTTP ${upstream.status}${detail ? `: ${detail}` : ""}`);
    return;
  }
  applyResponseHeaders(upstream, res);
  res.end(errorBody.byteLength ? errorBody : undefined);
}

async function readBoundedBody(upstream: Response, signal: AbortSignal): Promise<Buffer> {
  if (!upstream.body) return Buffer.alloc(0);
  const reader = upstream.body.getReader();
  const chunks: Buffer[] = [];
  let total = 0;
  let reachedEof = false;
  const deadline = Date.now() + ERROR_READ_DEADLINE_MS;
  try {
    while (!signal.aborted && total < MAX_ERROR_BODY_BYTES) {
      const remaining = deadline - Date.now();
      if (remaining <= 0) break;
      let timeoutHandle: ReturnType<typeof setTimeout> | undefined;
      const result = await Promise.race([
        reader.read(),
        new Promise<{ timedOut: true }>((resolve) => {
          timeoutHandle = setTimeout(() => resolve({ timedOut: true }), remaining);
        }),
      ]);
      if (timeoutHandle) clearTimeout(timeoutHandle);
      if ("timedOut" in result) break;
      if (result.done) {
        reachedEof = true;
        break;
      }
      const chunk = Buffer.from(result.value);
      const bounded = chunk.subarray(0, Math.min(chunk.byteLength, MAX_ERROR_BODY_BYTES - total));
      chunks.push(bounded);
      total += bounded.byteLength;
    }
  } catch {
    // 错误体读取失败不覆盖真实 HTTP 状态。
  } finally {
    if (!reachedEof) void reader.cancel().catch(() => undefined);
  }
  return Buffer.concat(chunks);
}

function extractUpstreamErrorMessage(body: Buffer): string {
  const text = body.toString("utf8").trim();
  if (!text) return "";
  try {
    const parsed = JSON.parse(text) as Record<string, unknown>;
    const error = parsed.error;
    if (error && typeof error === "object" && typeof (error as Record<string, unknown>).message === "string") {
      return truncate((error as Record<string, string>).message);
    }
    if (typeof error === "string") return truncate(error);
    if (typeof parsed.message === "string") return truncate(parsed.message);
    if (typeof parsed.msg === "string") return truncate(parsed.msg);
  } catch {
    // 非 JSON 错误体按文本处理。
  }
  return truncate(text);
}

function truncate(value: string, max = 2000) {
  const clean = cleanLogValue(value);
  return clean.length > max ? `${clean.slice(0, max)}…` : clean;
}

function capturePreview(state: ForwardState, chunk: Buffer) {
  state.bodyBytes += chunk.byteLength;
  if (state.maxPreviewBytes > 0 && state.previewBytes < state.maxPreviewBytes) {
    const slice = chunk.subarray(0, state.maxPreviewBytes - state.previewBytes);
    state.previewChunks.push(slice);
    state.previewBytes += slice.byteLength;
  }
}

function finalizeForward(
  ctx: ProxyContext,
  p: ForwardParams,
  state: ForwardState,
  meta: { startedAt: number; upstreamUrl: string; bodyText: string; forwardHeaders?: Headers }
) {
  const { rc, resolved } = p;
  const durationMs = Date.now() - meta.startedAt;
  const usage = state.usage?.numbers ?? { inputTokens: 0, outputTokens: 0 };
  const status = rc.res.statusCode;
  const ts = new Date().toISOString();

  ctx.usage.record({
    ts,
    request_id: rc.requestId,
    task_id: rc.identity.taskId,
    project: rc.identity.project,
    workflow: rc.identity.workflow,
    model_alias: resolved.alias,
    upstream_model: resolved.model.upstream_model,
    provider: resolved.providerName,
    endpoint: p.endpoint,
    stream: p.stream,
    status,
    outcome: state.outcome,
    duration_ms: durationMs,
    input_tokens: usage.inputTokens,
    output_tokens: usage.outputTokens,
    ...(usage.cacheReadInputTokens !== undefined ? { cache_read_input_tokens: usage.cacheReadInputTokens } : {}),
    ...(usage.cacheCreationInputTokens !== undefined
      ? { cache_creation_input_tokens: usage.cacheCreationInputTokens }
      : {}),
    ...(state.error ? { error: cleanLogValue(state.error).slice(0, 2000) } : {}),
  });

  if (ctx.trace.enabled) {
    let requestBody: unknown = meta.bodyText;
    try {
      requestBody = JSON.parse(meta.bodyText);
    } catch {
      // 保留原文本
    }
    ctx.trace.write({
      ts,
      request_id: rc.requestId,
      task_id: rc.identity.taskId,
      project: rc.identity.project,
      workflow: rc.identity.workflow,
      model_alias: resolved.alias,
      provider: resolved.providerName,
      upstream_model: resolved.model.upstream_model,
      endpoint: p.endpoint,
      upstream_url: sanitizeUrl(meta.upstreamUrl),
      upstream_headers: meta.forwardHeaders ? headersToRecord(meta.forwardHeaders) : {},
      request_body: requestBody,
      ...(state.upstreamStatus !== undefined
        ? {
            response: {
              status: state.upstreamStatus,
              headers: state.upstreamHeaders ?? {},
              preview: normalizePreview(Buffer.concat(state.previewChunks).toString("utf8")),
              body_bytes: state.bodyBytes,
              truncated: state.bodyBytes > state.previewBytes,
            },
          }
        : {}),
      duration_ms: durationMs,
      outcome: state.outcome,
      ...(state.error ? { error: state.error } : {}),
    });
  }

  const log = state.outcome === "failed" ? ctx.logger.warn : ctx.logger.info;
  log("model request finished", {
    request_id: rc.requestId,
    task_id: rc.identity.taskId,
    project: rc.identity.project,
    workflow: rc.identity.workflow,
    model_alias: resolved.alias,
    provider: resolved.providerName,
    upstream_model: resolved.model.upstream_model,
    endpoint: p.endpoint,
    mode: p.mode,
    stream: p.stream,
    status,
    upstream_status: state.upstreamStatus,
    outcome: state.outcome,
    duration_ms: durationMs,
    input_tokens: usage.inputTokens,
    output_tokens: usage.outputTokens,
    upstream_url: sanitizeUrl(meta.upstreamUrl),
    error: state.error ? cleanLogValue(state.error).slice(0, 1000) : undefined,
  });
}

function normalizePreview(text: string): unknown {
  const trimmed = text.trim();
  if (!trimmed) return "";
  if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
    try {
      return JSON.parse(trimmed);
    } catch {
      return trimmed;
    }
  }
  return trimmed;
}

// ---------------------------------------------------------------------------
// HTTP 工具
// ---------------------------------------------------------------------------

class HttpError extends Error {
  constructor(readonly status: number, message: string) {
    super(message);
  }
}

async function readJsonBody(ctx: ProxyContext, rc: RequestContext): Promise<Record<string, unknown> | undefined> {
  let raw: Buffer;
  try {
    raw = await readRequestBody(rc.req, ctx.maxBodyBytes);
  } catch (error) {
    if (error instanceof HttpError) {
      if (error.status === 413) rc.res.setHeader("connection", "close");
      sendError(rc.res, error.status, error.message);
    } else {
      // 客户端在上传过程中断开：无需响应。
      if (!rc.res.headersSent && !rc.res.destroyed) sendError(rc.res, 400, "Failed to read request body");
    }
    return undefined;
  }
  try {
    const parsed = JSON.parse(raw.toString("utf8"));
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      sendError(rc.res, 400, "Request body must be a JSON object");
      return undefined;
    }
    return parsed as Record<string, unknown>;
  } catch {
    sendError(rc.res, 400, "Request body is not valid JSON");
    return undefined;
  }
}

function readRequestBody(req: IncomingMessage, limit: number): Promise<Buffer> {
  return new Promise((resolve, reject) => {
    const declared = Number(req.headers["content-length"]);
    if (Number.isFinite(declared) && declared > limit) {
      req.resume();
      reject(new HttpError(413, `Request body too large (limit ${limit} bytes)`));
      return;
    }
    const chunks: Buffer[] = [];
    let total = 0;
    let settled = false;
    const finish = (error?: Error) => {
      if (settled) return;
      settled = true;
      req.off("data", onData);
      req.off("end", onEnd);
      req.off("error", onError);
      req.off("close", onCloseEarly);
      if (error) reject(error);
      else resolve(Buffer.concat(chunks));
    };
    const onData = (chunk: Buffer) => {
      total += chunk.byteLength;
      if (total > limit) {
        req.resume();
        finish(new HttpError(413, `Request body too large (limit ${limit} bytes)`));
        return;
      }
      chunks.push(chunk);
    };
    const onEnd = () => finish();
    const onError = (error: Error) => finish(error);
    const onCloseEarly = () => {
      if (!req.complete) finish(new Error("request aborted"));
    };
    req.on("data", onData);
    req.on("end", onEnd);
    req.on("error", onError);
    req.on("close", onCloseEarly);
  });
}

function drainRequest(req: IncomingMessage) {
  if (!req.complete) req.resume();
}

async function writeWithBackpressure(res: ServerResponse, chunk: string | Buffer, signal: AbortSignal) {
  if (signal.aborted) throw signal.reason ?? new DOMException("request aborted", "AbortError");
  if (res.destroyed) throw new DOMException("client closed connection", "AbortError");
  if (res.write(chunk)) return;
  // 等待客户端消费已缓冲数据；断连时 close 监听会触发 abort，避免继续读取上游并在内存积压。
  await new Promise<void>((resolve, reject) => {
    const cleanup = () => {
      res.off("drain", onDrain);
      signal.removeEventListener("abort", onAbort);
    };
    const onDrain = () => {
      cleanup();
      resolve();
    };
    const onAbort = () => {
      cleanup();
      reject(signal.reason ?? new DOMException("request aborted", "AbortError"));
    };
    res.once("drain", onDrain);
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

const errorTypes: Record<number, string> = {
  400: "invalid_request_error",
  401: "authentication_error",
  403: "permission_error",
  404: "not_found_error",
  413: "request_too_large",
  429: "rate_limit_error",
  529: "overloaded_error",
};

/** Anthropic 风格错误：{ type: "error", error: { type, message } }。 */
export function anthropicErrorBody(status: number, message: string) {
  const type = errorTypes[status] ?? (status >= 500 ? "api_error" : "invalid_request_error");
  return { type: "error", error: { type, message } };
}

function sendError(res: ServerResponse, status: number, message: string) {
  sendJson(res, status, anthropicErrorBody(status, message));
}

function sendJson(res: ServerResponse, status: number, body: unknown) {
  if (res.writableEnded || res.destroyed) return;
  if (res.headersSent) {
    res.end();
    return;
  }
  const payload = JSON.stringify(body);
  res.statusCode = status;
  res.setHeader("content-type", "application/json; charset=utf-8");
  res.setHeader("content-length", Buffer.byteLength(payload));
  res.end(payload);
}
