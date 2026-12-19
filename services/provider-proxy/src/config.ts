import { existsSync, readFileSync } from "node:fs";
import { dirname, isAbsolute, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { parse as parseYaml } from "yaml";
import { z } from "zod";

/** 服务根目录（services/provider-proxy）；src/ 与 dist/ 下的本文件都位于其下一层。 */
export const SERVICE_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
/** 仓库根目录（aqa-v2）。容器内该推导无意义，应显式设置 AQA_MODELS_CONFIG / AQA_HOME。 */
export const REPO_ROOT = resolve(SERVICE_ROOT, "..", "..");

export class ConfigError extends Error {
  override name = "ConfigError";
}

const envNameSchema = z
  .string()
  .regex(/^[A-Za-z_][A-Za-z0-9_]*$/, "必须是合法的环境变量名");

const optionalEnvNameSchema = z.preprocess(
  (v) => (typeof v === "string" && !v.trim() ? undefined : v),
  envNameSchema.optional()
);

const optionalSecretSchema = z.preprocess(
  (v) => (typeof v === "string" && !v.trim() ? undefined : v),
  z.string().min(1).optional()
);

const headerNameSchema = z
  .string()
  .regex(/^[A-Za-z0-9!#$%&'*+.^_`|~-]+$/, "必须是合法的 HTTP 头名称");

const traceSchema = z.object({
  enabled: z.boolean().default(false),
  dir: z.string().min(1).default(".aqa/traces"),
  max_preview_bytes: z.number().int().min(0).max(16 * 1024 * 1024).default(65536),
});

const proxySchema = z.object({
  host: z.string().min(1).default("0.0.0.0"),
  port: z.number().int().min(1).max(65535).default(8790),
  task_token_secret_env: envNameSchema.default("AQA_TASK_TOKEN_SECRET"),
  allow_unauthenticated: z.boolean().default(false),
  usage_log: z.string().min(1).default(".aqa/usage/usage.jsonl"),
  // zod 4 中 default 不会再解析默认值，嵌套默认值需要 prefault。
  trace: traceSchema.prefault({}),
});

const cangqiongProviderSchema = z.object({
  type: z.literal("cangqiong"),
  app_id_env: optionalEnvNameSchema,
  /** 可选：直接配置（推荐经 Web 控制台加密成 enc:v1:...），优先级高于 app_id_env。 */
  app_id: optionalSecretSchema,
  authorization_prefix: z.enum(["none", "bearer"]).default("none"),
  /** 数据回流头原始业务值；发送前由 Proxy 做 UTF-8 Base64 编码。 */
  data_return_headers: z
    .record(headerNameSchema, z.union([z.string(), z.number(), z.boolean()]).transform(String))
    .default({}),
});

const openaiProviderSchema = z.object({
  type: z.literal("openai"),
  /** 可选：环境变量名；本机无鉴权服务或已配置 api_key 时可省略。 */
  api_key_env: optionalEnvNameSchema,
  /** 可选：平台级 API Key（支持 enc:v1:... 密文或本地明文），优先级高于 api_key_env。 */
  api_key: optionalSecretSchema,
});

const anthropicProviderSchema = z.object({
  type: z.literal("anthropic"),
  api_key_env: optionalEnvNameSchema,
  /** 可选：平台级 API Key（支持 enc:v1:... 密文或本地明文），优先级高于 api_key_env。 */
  api_key: optionalSecretSchema,
  anthropic_version: z.string().min(1).default("2023-06-01"),
});

const providerSchema = z.discriminatedUnion("type", [
  cangqiongProviderSchema,
  openaiProviderSchema,
  anthropicProviderSchema,
]);

const httpUrlSchema = z.string().refine((value) => {
  try {
    const url = new URL(value);
    return (url.protocol === "http:" || url.protocol === "https:") && !url.username && !url.password;
  } catch {
    return false;
  }
}, "必须是不含用户名/密码的 http(s) 完整 URL");

const modelSchema = z.object({
  provider: z.string().min(1),
  protocol: z.enum(["openai_chat", "anthropic_messages"]),
  upstream_url: httpUrlSchema,
  upstream_model: z.string().min(1),
  /** true：注入 chat_template_kwargs.enable_thinking=true；false：移除 chat_template_kwargs。 */
  enable_thinking: z.boolean().default(false),
  /** true：原生支持多模态识图，将 tool_result 中的图片提取并追加为紧随其后的 user image_url 消息；false：输出引导调用 inspect_image 的文本提示。 */
  supports_vision: z.boolean().default(false),
  /** 可选：模型独立 API Key（支持 enc:v1:... 密文或明文；苍穹平台模型可作为独立 app_id），优先于 provider 密钥。 */
  api_key: optionalSecretSchema,
  /** 可选：模型独立密钥对应的环境变量名。 */
  api_key_env: optionalEnvNameSchema,
});

export const modelsConfigSchema = z
  .object({
    proxy: proxySchema.prefault({}),
    providers: z.record(z.string().min(1), providerSchema),
    models: z.record(z.string().min(1), modelSchema),
    routes: z.record(z.string().min(1), z.string().min(1)).default({}),
  })
  .superRefine((config, ctx) => {
    for (const [alias, model] of Object.entries(config.models)) {
      const provider = config.providers[model.provider];
      if (!provider) {
        ctx.addIssue({
          code: "custom",
          path: ["models", alias, "provider"],
          message: `引用了不存在的 provider "${model.provider}"`,
        });
        continue;
      }
      const expected = provider.type === "anthropic" ? "anthropic_messages" : "openai_chat";
      if (model.protocol !== expected) {
        ctx.addIssue({
          code: "custom",
          path: ["models", alias, "protocol"],
          message: `provider 类型 ${provider.type} 只支持 protocol=${expected}`,
        });
      }
    }
    for (const [route, alias] of Object.entries(config.routes)) {
      if (!config.models[alias]) {
        ctx.addIssue({
          code: "custom",
          path: ["routes", route],
          message: `引用了不存在的模型别名 "${alias}"`,
        });
      }
    }
  });

export type ModelsConfig = z.infer<typeof modelsConfigSchema>;
export type ProviderConfig = z.infer<typeof providerSchema>;
export type ParsedModelConfig = z.infer<typeof modelSchema>;
export type ModelConfig = Omit<ParsedModelConfig, "supports_vision"> & {
  supports_vision?: boolean;
};

/** 运行期配置：校验后的配置 + 解析后的路径与密钥。 */
export type LoadedConfig = {
  /** 配置来源（主库、文件路径或 "<inline>"）。 */
  source: string;
  config: ModelsConfig;
  /** 相对路径的解析基准（AQA_HOME 或仓库根目录）。 */
  home: string;
  host: string;
  port: number;
  usageLogPath: string;
  trace: { enabled: boolean; dir: string; maxPreviewBytes: number };
  /** 任务 token 的 HMAC 密钥；仅在 allowUnauthenticated 时允许缺失。 */
  taskTokenSecret?: string;
  allowUnauthenticated: boolean;
  /** 启动时发现的非致命问题（例如 provider 密钥环境变量缺失），由调用方打印。 */
  warnings: string[];
};

export type Env = Record<string, string | undefined>;

/**
 * 解析配置文件路径：
 * 1. AQA_MODELS_CONFIG（相对路径按 cwd 解析，不存在直接报错）；
 * 2. <repo>/config/models.yaml；
 * 3. 非生产环境回退 <repo>/config/models.example.yaml。
 */
export function resolveConfigPath(env: Env = process.env): string {
  const explicit = env.AQA_MODELS_CONFIG?.trim();
  if (explicit) {
    const path = resolve(explicit);
    if (!existsSync(path)) {
      throw new ConfigError(`AQA_MODELS_CONFIG 指向的配置文件不存在：${path}`);
    }
    return path;
  }
  const primary = resolve(REPO_ROOT, "config", "models.yaml");
  if (existsSync(primary)) return primary;
  const example = resolve(REPO_ROOT, "config", "models.example.yaml");
  if (env.NODE_ENV !== "production" && existsSync(example)) return example;
  throw new ConfigError(
    `找不到模型配置：${primary}（可通过 AQA_MODELS_CONFIG 指定；生产环境不会回退到 models.example.yaml）`
  );
}

/** 从磁盘读取、解析并校验配置。 */
export function loadConfig(env: Env = process.env, path = resolveConfigPath(env)): LoadedConfig {
  let raw: unknown;
  try {
    raw = parseYaml(readFileSync(path, "utf8"));
  } catch (error) {
    throw new ConfigError(
      `读取/解析配置文件失败 ${path}：${error instanceof Error ? error.message : String(error)}`
    );
  }
  return buildLoadedConfig(raw, env, path);
}

/** 校验原始配置对象（YAML 解析结果）并解析路径和密钥；测试可直接传入对象。 */
export function buildLoadedConfig(raw: unknown, env: Env = process.env, source = "<inline>"): LoadedConfig {
  const parsed = modelsConfigSchema.safeParse(raw);
  if (!parsed.success) {
    const details = parsed.error.issues
      .map((issue) => `  - ${issue.path.join(".") || "<root>"}: ${issue.message}`)
      .join("\n");
    throw new ConfigError(`模型配置校验失败（${source}）：\n${details}`);
  }
  const config = parsed.data;
  // 管理员可删除最后一个模型，数据库模式仍应能列出空清单并接收后续新增。
  if (source !== "mysql:model_configs" && Object.keys(config.models).length === 0) {
    throw new ConfigError("至少需要配置一个模型别名");
  }
  const production = env.NODE_ENV === "production";
  const warnings: string[] = [];

  if (config.proxy.allow_unauthenticated && production) {
    throw new ConfigError("proxy.allow_unauthenticated=true 不允许在 NODE_ENV=production 下使用");
  }
  const allowUnauthenticated = config.proxy.allow_unauthenticated && !production;

  const secretEnv = config.proxy.task_token_secret_env;
  const secret = env[secretEnv];
  let taskTokenSecret: string | undefined;
  if (secret && secret.length >= 32) {
    taskTokenSecret = secret;
  } else if (allowUnauthenticated) {
    warnings.push(
      `任务 token 密钥 ${secretEnv} 未设置或不足 32 字符；allow_unauthenticated=true，仅允许匿名访问`
    );
  } else {
    throw new ConfigError(
      secret
        ? `环境变量 ${secretEnv}（任务 token 密钥）长度必须 >= 32 字符`
        : `缺少环境变量 ${secretEnv}（任务 token 密钥，必须 >= 32 字符）`
    );
  }

  // provider 密钥按请求实时读取（支持轮换）；已配置直填密钥或全部模型都自带独立密钥时不告警。
  for (const [name, provider] of Object.entries(config.providers)) {
    const hasInlineProviderSecret =
      (provider.type === "cangqiong" && Boolean(provider.app_id)) ||
      ((provider.type === "openai" || provider.type === "anthropic") && Boolean(provider.api_key));
    if (hasInlineProviderSecret) continue;
    const missing = providerSecretEnvNames(provider).filter((key) => !env[key]?.trim());
    if (!missing.length) continue;
    const affectedAliases = Object.entries(config.models)
      .filter(([, model]) => model.provider === name && !model.api_key && !(model.api_key_env && env[model.api_key_env]?.trim()))
      .map(([alias]) => alias);
    const totalRefs = Object.values(config.models).filter((m) => m.provider === name).length;
    if (totalRefs > 0 && affectedAliases.length === 0) continue;
    warnings.push(
      `provider "${name}" 缺少环境变量 ${missing.join(", ")}` +
        (affectedAliases.length ? `；以下模型请求将失败：${affectedAliases.join(", ")}` : "（当前无模型引用）")
    );
  }

  const home = resolve(env.AQA_HOME?.trim() || REPO_ROOT);
  const resolvePath = (value: string) => (isAbsolute(value) ? value : resolve(home, value));

  const port = env.AQA_PROXY_PORT ? Number(env.AQA_PROXY_PORT) : config.proxy.port;
  if (!Number.isInteger(port) || port < 0 || port > 65535) {
    throw new ConfigError(`AQA_PROXY_PORT 非法：${env.AQA_PROXY_PORT}`);
  }

  return {
    source,
    config,
    home,
    host: env.AQA_PROXY_HOST?.trim() || config.proxy.host,
    port,
    usageLogPath: resolvePath(config.proxy.usage_log),
    trace: {
      enabled: config.proxy.trace.enabled,
      dir: resolvePath(config.proxy.trace.dir),
      maxPreviewBytes: config.proxy.trace.max_preview_bytes,
    },
    taskTokenSecret,
    allowUnauthenticated,
    warnings,
  };
}

/** provider 依赖的密钥环境变量名列表。 */
export function providerSecretEnvNames(provider: ProviderConfig): string[] {
  switch (provider.type) {
    case "cangqiong":
      return provider.app_id_env ? [provider.app_id_env] : [];
    case "openai":
      return provider.api_key_env ? [provider.api_key_env] : [];
    case "anthropic":
      return provider.api_key_env ? [provider.api_key_env] : [];
  }
}

export type ResolvedModel = {
  alias: string;
  model: ParsedModelConfig;
  providerName: string;
  provider: ProviderConfig;
};

export type ModelResolution =
  | ({ ok: true; requested: string; viaTokenFallback: boolean } & ResolvedModel)
  | { ok: false; message: string };

/**
 * 解析请求体中的 model 别名。
 *
 * - 命中 models.<别名> 直接使用；
 * - Claude Code 后台调用可能带自带默认模型名（如 claude-3-5-haiku-*）：以 "claude" 开头的未知模型
 *   回退到任务 token 中的 mdl 别名；
 * - 请求未带 model 时同样回退 mdl；其余情况返回错误（调用方返回 400）。
 */
export function resolveModelAlias(
  config: ModelsConfig,
  requested: unknown,
  tokenModelAlias?: string
): ModelResolution {
  const name = typeof requested === "string" ? requested.trim() : "";
  const lookup = (alias: string): ResolvedModel | undefined => {
    const model = Object.prototype.hasOwnProperty.call(config.models, alias)
      ? config.models[alias]
      : undefined;
    if (!model) return undefined;
    const provider = config.providers[model.provider];
    if (!provider) return undefined;
    return { alias, model, providerName: model.provider, provider };
  };

  if (name) {
    const direct = lookup(name);
    if (direct) return { ok: true, requested: name, viaTokenFallback: false, ...direct };
  }

  const canFallback = !name || name.toLowerCase().startsWith("claude");
  if (canFallback && tokenModelAlias) {
    const fallback = lookup(tokenModelAlias);
    if (fallback) return { ok: true, requested: name || tokenModelAlias, viaTokenFallback: true, ...fallback };
  }

  const known = Object.keys(config.models).join(", ");
  return {
    ok: false,
    message: name
      ? `未知模型别名 "${name}"；可用别名：${known}`
      : `请求缺少 model 字段且任务 token 未携带可用的 mdl；可用别名：${known}`,
  };
}
