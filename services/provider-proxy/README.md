# @aqa/provider-proxy

AQA 的模型 Provider Proxy。沙箱里运行的 Claude Agent SDK / Claude Code 只认识 Anthropic Messages API，
本服务负责：

1. 校验每个任务的 **任务 token**（HMAC，Python 侧签发）；
2. 按 MySQL 的 `model_configs` 表中的 **模型别名** 路由到上游；
3. 对 OpenAI Chat Completions 兼容上游（含公司 **苍穹** 网关的动态签名鉴权）做 **Anthropic ⇄ OpenAI Chat 协议转换**（流式 + 非流式）；
   对原生 Anthropic 上游 **原样透传**；
4. 将每次请求的 Token 用量和可选的脱敏追踪写入 MySQL。

```
Claude Code / Agent SDK ──(Anthropic /v1/messages, model=<别名>, Bearer <任务 token>)──▶ provider-proxy
provider-proxy ──(openai_chat：翻译为 /chat/completions；anthropic_messages：透传 /v1/messages)──▶ 上游模型
```

> [!NOTE]
> 协议转换代码 **原样复制** 自 data-agent，经生产验证：
> - `src/translator/anthropic-chat-translator.ts` ← `data-agent/apps/api/src/modules/agent/provider-proxy/anthropic-chat-translator.ts`
> - `src/translator/protocol-translator.types.ts` ← `data-agent/apps/api/src/modules/agent/provider-proxy/protocol-translator.types.ts`
> - `src/cangqiong-auth.ts` ← `data-agent/apps/api/src/modules/agent/services/cangqiong-openai-auth.ts`（数据回流头改为从配置读取原始值、运行时 Base64 编码）
> - 转发 / 头部白名单 / 背压 / URL 拼接逻辑参照 `data-agent/apps/api/src/modules/agent/services/hermes-provider-proxy.service.ts` 以无框架方式重写（`node:http` + 全局 `fetch`）。
>
> 修改翻译逻辑时请优先同步上游实现。

## 接口

| 方法 | 路径 | 鉴权 | 说明 |
| --- | --- | --- | --- |
| GET | `/ready` | 否 | 检查 Redis 和 MySQL 用量表写入权限，失败返回 503 |
| GET | `/health` | 否 | `{"ok":true}` |
| GET | `/v1/models` | 是 | 已配置的模型别名列表（兼容 Anthropic / OpenAI 格式） |
| POST | `/v1/messages`（也接受 `/messages`、`/api/v1/messages`） | 是 | 主路径；按模型协议翻译或透传 |
| POST | `/v1/messages/count_tokens` | 是 | 本地估算（约 3 字符 ≈ 1 token），不访问上游 |
| POST | `/v1/chat/completions` | 是 | 供非 Claude 客户端使用：透传到 `openai_chat` 上游（别名→upstream_model，注入上游鉴权） |

其余路径一律 404。错误响应统一为 Anthropic 风格：`{"type":"error","error":{"type":"...","message":"..."}}`。

### 模型别名解析

- 请求体 `model` 命中 `models.<别名>` 直接使用；
- Claude Code 的后台调用可能使用自带的默认模型名（如 `claude-3-5-haiku-*`）：**以 `claude` 开头的未知模型** 回退到任务 token 中的 `mdl` 别名；请求未带 `model` 时同样回退；
- 其他未知别名返回 400 `invalid_request_error`。

## 配置

模型、供应商和路由由管理员在平台页面维护，代理按请求从 MySQL 的 `model_configs` 表加载。字段定义见 [config.ts](src/config.ts)。

- 首次运行前准备好平台表。代理与 API 共用 MySQL 和 Redis。达到模型并发上限返回 429，无法获取 Redis 配额返回 503。
- 启动只解析环境变量和默认监听配置，连接池在就绪检查或首次已鉴权的模型请求时建连。未配置模型时，模型清单为空，推理请求返回 503 并提示管理员新增模型。
- 苍穹使用代理内置的固定 AppID，每次请求动态生成 csid，无需 API Key。修改 AppID 后需要重新构建并重启代理。
- OpenAI 兼容和已有的 Anthropic 模型优先使用本模型的 `api_key`，其次读取本模型 `api_key_env` 指定的环境变量。控制台保存的密钥由代理使用与 API 相同的 `AQA_SECRET_KEY` 解密。
- 每个通过鉴权的请求读取主库中最新的模型、供应商和路由。读取或校验失败返回 503，避免继续使用已撤销的密钥。监听端口和任务鉴权使用进程启动配置。

Provider 类型：

| type | 上游协议 | 鉴权 |
| --- | --- | --- |
| `cangqiong` | `openai_chat` | 每次请求生成 csid：`Authorization = base64({"csid","appid"})`（`authorization_prefix: none \| bearer`），并附带 Base64 编码后的 `data_return_headers`，AppID 固定在 `src/cangqiong-auth.ts` |
| `openai` | `openai_chat` | `Authorization: Bearer <密钥>`（`api_key` / `api_key_env` 均可省略以对接无鉴权的本地服务） |
| `anthropic` | `anthropic_messages` | `x-api-key: <密钥>`，`anthropic-version` 默认 `2023-06-01`（入站值优先，可用 `anthropic_version` 覆盖默认），转发入站 `anthropic-*` 头 |

模型字段：`provider`、`protocol`（`openai_chat | anthropic_messages`）、`upstream_url`（完整 URL；`openai_chat` 可直接以 `/chat/completions` 结尾，不会重复拼接）、`upstream_model`、
`enable_thinking`（默认 `false`；`true` 时写入 `chat_template_kwargs.enable_thinking=true`，`false` 时从翻译后的请求体中移除 `chat_template_kwargs`）、
可选 `api_key` / `api_key_env`（仅适用于非苍穹模型）。

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AQA_DATABASE_HOST`、`AQA_DATABASE_PORT`、`AQA_DATABASE_NAME`、`AQA_DATABASE_USERNAME`、`AQA_DATABASE_PASSWORD` | 必填 | 与平台 API 连接同一 MySQL 库，密码使用原文 |
| `AQA_REDIS_HOST`、`AQA_REDIS_PORT` 或 `AQA_REDIS_CLUSTER_NODES` | 二选一 | 单一入口或逗号分隔的 `host:port` 集群节点 |
| `AQA_REDIS_PASSWORD`、`AQA_PREFIX` | 必填 | Redis 密码与环境独立键前缀 |
| `AQA_REDIS_TIMEOUT`、`AQA_MODEL_LIMITS` | `3s`、`{"*":8}` | 连接和命令超时、按模型别名控制的并发数 |
| `AQA_PROXY_DATABASE_URL` | 同上 | 可选，代理账号需能查询 `model_configs` 并插入 `model_requests` |
| `AQA_TASK_TOKEN_SECRET` | — | 任务 token HMAC 密钥（≥ 32 字符） |
| `AQA_SECRET_KEY` | — | 解密 `enc:v1:` 密文 API Key 的主密钥（Base64，32 字节；与平台后端共用）。配置中没有密文时可不设 |
| `LOCAL_OPENAI_API_KEY` / … | — | 具体模型 `api_key_env` 指定的密钥 |
| `AQA_PROXY_HOST` / `AQA_PROXY_PORT` | `proxy.host` / `proxy.port` | 覆盖监听地址 |
| `AQA_PROXY_UPSTREAM_TIMEOUT_MS` | `600000` | 单次上游请求总超时（含整个流式响应） |
| `AQA_PROXY_MAX_BODY_BYTES` | `20971520` | 入站请求体上限（超出返回 413） |
| `AQA_LOG_LEVEL` | `info` | `debug \| info \| warn \| error` |
| `NODE_ENV` | — | `production` 时禁止 `allow_unauthenticated`、禁止回退 example 配置 |

## 本地运行

```bash
# 在仓库根目录按 README 配好 .env 和平台表
docker compose up -d --wait mysql redis
cd services/provider-proxy
npm ci
node --env-file=../../.env --import tsx --watch src/server.ts
npm test
AQA_TEST_REDIS=1 node --env-file=../../.env --import tsx --test test/limits.test.ts
npm run typecheck
```

## 任务 token

格式（与 Python 侧完全一致）：

```
signing_input = "aqa1." + b64url(payload_json_utf8)
token         = signing_input + "." + b64url(HMAC_SHA256(secret, signing_input))
```

`b64url` 为无填充 base64url；payload：`tid`（任务 ID）、`prj`（项目）、`wf`（工作流）、`mdl`（模型别名，可选）、`exp`（unix 秒，`exp < now` 视为过期）。
token 可放在 `Authorization: Bearer <t>` 或 `x-api-key: <t>`。签名比较使用 `timingSafeEqual`。

手工签发（调试用）：

```bash
npm run sign-token -- --tid t-001 --prj demo --wf case_design --mdl glm-5.1 --ttl 3600
# 容器内（无 tsx）：node dist/cli/sign-token.js --tid ... 
```

代码中可用 `signTaskToken(payload, secret)`（`src/task-token.ts`）。

本地开发可设置 `proxy.allow_unauthenticated: true`（仅 `NODE_ENV != production`）：不带 token 或带非 `aqa1.` 格式的占位 token 时按匿名（`task_id="anonymous"`）处理；`aqa1.` token 仍严格校验。

## 让 Claude Code / Agent SDK 使用本代理

在沙箱环境中设置：

```bash
export ANTHROPIC_BASE_URL=http://proxy:8790
export ANTHROPIC_AUTH_TOKEN=<任务 token>          # 以 Authorization: Bearer 发送
export ANTHROPIC_MODEL=glm-5.1                     # 模型别名
# 后台/小模型调用也指向同一别名，避免出现 claude-* 名称（即使出现也会按 token 的 mdl 回退）
export ANTHROPIC_SMALL_FAST_MODEL=glm-5.1
export ANTHROPIC_DEFAULT_HAIKU_MODEL=glm-5.1
export ANTHROPIC_DEFAULT_SONNET_MODEL=glm-5.1
export ANTHROPIC_DEFAULT_OPUS_MODEL=glm-5.1
```

Agent SDK 中同样通过 `env` 传入上述变量（或 `model: "glm-5.1"`）。

## 用量与 trace

代理在响应结束后将每次请求写入平台库的 `model_requests`，以 `request_id` 为主键。API 按项目和模型汇总请求数、输入与输出 Token。匿名请求只参与平台总计。`ai_usage_records` 继续记录智能体会话，两个统计口径独立。

- `status` 为返回给客户端的 HTTP 状态码；`outcome` 为 `completed | failed | cancelled`；失败时带 `error`。
- 翻译流式响应：并行解析上游 OpenAI SSE chunk 的 `usage`（请求自动带 `stream_options.include_usage`）；非流式取 `body.usage`；
  Anthropic 透传解析 `message_start` / `message_delta` 的 usage（另记录 `cache_read_input_tokens` / `cache_creation_input_tokens`）。
- count_tokens、401、404、400（别名错误）不写用量。

默认关闭追踪。启用 `proxy.trace.enabled` 后，`model_requests.trace` 还会包含脱敏的上游 URL（去掉 userinfo/查询参数）、
实际发送的请求体、上游请求头、上游状态码/响应头、响应前 `max_preview_bytes` 字节预览、耗时与结果。
写入前会脱敏以下信息，包括 `Authorization`、`x-api-key`、各类 key/token/secret 字段、苍穹 csid Base64 载荷、`aqa1.` 任务 token、Bearer/sk-/JWT 文本，图片 Base64 数据整体丢弃。

如果写入失败，代理用同一请求 ID 仅重试用量，仍失败时输出错误日志。控制台日志不包含数据库报错原文。旧的 `proxy.usage_log` 和 `proxy.trace.dir` 配置会被忽略。

## 历史用量导入

先将目标库升级至 `0015`，确认连接指向原环境。停止旧代理写入后，在仓库根目录执行以下命令。K8s 环境可在能访问旧 NFS 和目标库的运维机上运行，替换为实际文件路径和环境变量。

```bash
npm --prefix services/provider-proxy ci
npm --prefix services/provider-proxy run build
node --env-file=.env services/provider-proxy/dist/cli/import-usage.js .aqa/usage/usage.jsonl
```

按请求 ID 跳过重复行，导入不会修改源文件。若存在旧追踪，可在命令末尾追加 `.aqa/traces/*-provider.jsonl`。导入追踪需额外的查询与更新权限，只补齐已存在且追踪为空的请求。格式错误时命令报告文件及行号，修复后可重跑。核验请求数和 Token 汇总后再按保留策略处理备份。

## Docker

```bash
docker compose --profile preview up -d --build provider-proxy
```

镜像基于 `node:20-bookworm-slim` 多阶段构建，以 uid `10000` 非 root 运行，兼容 `readOnlyRootFilesystem`，无需挂载数据卷。`HEALTHCHECK` 访问 `/health`。

## 与 data-agent 的行为差异

- 翻译模式（Anthropic 客户端 → OpenAI 上游）下，上游 4xx/5xx 会被包装成 Anthropic 错误结构（保留状态码与上游错误信息），而非原样透传；5xx 也做限时限量读取（data-agent 直接空 body）。
- 流式响应中途失败时向 Anthropic 客户端补发 `event: error`。
- 上游 URL 保留配置中自带的查询参数；入站查询参数（如 Claude Code 的 `?beta=true`）只转发给 Anthropic 透传上游。
- `enable_thinking` 可按模型配置（data-agent 固定为 `true`）。
- 不提供 OpenAI Responses（Codex）翻译与 Hermes 探测类合成响应；`count_tokens` 对所有模型都本地估算。
- 透传响应的上游 `x-request-id` 映射为 `x-aqa-upstream-request-id`；每个响应带 `x-aqa-request-id`。
