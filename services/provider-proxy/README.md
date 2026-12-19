# @aqa/provider-proxy

AQA v2 的模型 Provider Proxy。沙箱里运行的 Claude Agent SDK / Claude Code 只认识 Anthropic Messages API，
本服务负责：

1. 校验每个任务的 **任务 token**（HMAC，Python 侧签发）；
2. 按 MySQL 的 `model_configs` 表中的 **模型别名** 路由到上游；
3. 对 OpenAI Chat Completions 兼容上游（含公司 **苍穹** 网关的动态签名鉴权）做 **Anthropic ⇄ OpenAI Chat 协议转换**（流式 + 非流式）；
   对原生 Anthropic 上游 **原样透传**；
4. 按任务记录 token **用量 JSONL**，可选写入 **脱敏 trace**。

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

模型配置与 Python 侧共用，schema 见仓库 [`config/models.example.yaml`](../../config/models.example.yaml)（`proxy` / `providers` / `models` / `routes`）。

- 首次运行请先迁移数据库并启动平台 API，等待它将配置导入 `model_configs`。生产代理需要设置 `AQA_DATABASE_URL` 或 `AQA_PROXY_DATABASE_URL`。
- 启动时用 zod 校验，任何错误都会打印明确的字段路径并 **拒绝启动**（未知 provider、协议与 provider 类型不匹配、URL 非法、routes 指向不存在的别名、任务 token 密钥缺失/过短等）。
- 相对路径（`proxy.usage_log`、`proxy.trace.dir`）相对 `AQA_HOME`（未设置时为仓库根目录）解析。
- 密钥有两种配法：① `*_env` 指定环境变量名，**每次请求实时读取**（支持轮换）；② 直接写 `api_key` / `app_id`（推荐由 Web 控制台加密写入 `enc:v1:<base64(nonce12 + ciphertext + tag16)>`，AES-256-GCM，AAD=`aqa-credential`；本地也可写明文）。解密使用环境变量 `AQA_SECRET_KEY`（必须与平台后端同一把，Base64 解码后 32 字节）。
- 密钥解析优先级：模型 `api_key` → 模型 `api_key_env` → provider `api_key`（苍穹为 `app_id`）→ provider `api_key_env`（苍穹为 `app_id_env`）。provider 密钥缺失只在启动时告警，对应模型的请求返回 500。
- 每个通过鉴权的请求读取主库中最新的模型、供应商和路由。读取或校验失败返回 503，避免继续使用已撤销的密钥。监听端口、任务鉴权和日志设置在启动时加载。
- 独立调试代理可设置 `AQA_PROXY_CONFIG_SOURCE=file`，此时只读 YAML，平台控制台修改不会同步到独立代理。

Provider 类型：

| type | 上游协议 | 鉴权 |
| --- | --- | --- |
| `cangqiong` | `openai_chat` | 每次请求生成 csid：`Authorization = base64({"csid","appid"})`（`authorization_prefix: none \| bearer`），并附带 Base64 编码后的 `data_return_headers`；`appid` 来自 `app_id` / `app_id_env`（或模型级 `api_key`） |
| `openai` | `openai_chat` | `Authorization: Bearer <密钥>`（`api_key` / `api_key_env` 均可省略以对接无鉴权的本地服务） |
| `anthropic` | `anthropic_messages` | `x-api-key: <密钥>`，`anthropic-version` 默认 `2023-06-01`（入站值优先，可用 `anthropic_version` 覆盖默认），转发入站 `anthropic-*` 头 |

模型字段：`provider`、`protocol`（`openai_chat | anthropic_messages`）、`upstream_url`（完整 URL；`openai_chat` 可直接以 `/chat/completions` 结尾，不会重复拼接）、`upstream_model`、
`enable_thinking`（默认 `false`；`true` 时写入 `chat_template_kwargs.enable_thinking=true`，`false` 时从翻译后的请求体中移除 `chat_template_kwargs`）、
可选 `api_key` / `api_key_env`（模型独立密钥，优先于 provider 密钥；苍穹模型可作为独立 `app_id`）。

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AQA_DATABASE_URL` | 开发环境为本地 3311 端口的 aqa_platform | 与平台 API 连接同一 MySQL 库 |
| `AQA_PROXY_DATABASE_URL` | 同上 | 可选，代理专用只读账号连接串 |
| `AQA_MODELS_CONFIG` | `<repo>/config/models.yaml` | 仅在独立文件模式下使用 |
| `AQA_HOME` | 仓库根目录 | 相对路径解析基准（容器内为 `/data`） |
| `AQA_TASK_TOKEN_SECRET` | — | 任务 token HMAC 密钥（≥ 32 字符；变量名由 `proxy.task_token_secret_env` 决定） |
| `AQA_SECRET_KEY` | — | 解密 `enc:v1:` 密文 API Key 的主密钥（Base64，32 字节；与平台后端共用）。配置中没有密文时可不设 |
| `CANGQIONG_APP_ID` / `LOCAL_OPENAI_API_KEY` / … | — | 各 provider `*_env` 指定的密钥 |
| `AQA_PROXY_HOST` / `AQA_PROXY_PORT` | `proxy.host` / `proxy.port` | 覆盖监听地址 |
| `AQA_PROXY_UPSTREAM_TIMEOUT_MS` | `600000` | 单次上游请求总超时（含整个流式响应） |
| `AQA_PROXY_MAX_BODY_BYTES` | `20971520` | 入站请求体上限（超出返回 413） |
| `AQA_LOG_LEVEL` | `info` | `debug \| info \| warn \| error` |
| `NODE_ENV` | — | `production` 时禁止 `allow_unauthenticated`、禁止回退 example 配置 |

## 本地运行

```bash
cd services/provider-proxy
npm install
export AQA_TASK_TOKEN_SECRET='please-change-me-to-a-32+-char-secret'
export CANGQIONG_APP_ID='...'          # 按需
npm run dev                            # tsx watch；或 npm run build && npm start
npm test                               # node:test（tsx loader）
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

**用量 JSONL**（`proxy.usage_log`，每个模型请求一行）：

```json
{"ts":"...","request_id":"...","task_id":"t-001","project":"demo","workflow":"case_design",
 "model_alias":"glm-5.1","upstream_model":"GLM-5.1","provider":"cangqiong","endpoint":"messages",
 "stream":true,"status":200,"outcome":"completed","duration_ms":5321,"input_tokens":120,"output_tokens":35}
```

- `status` 为返回给客户端的 HTTP 状态码；`outcome` 为 `completed | failed | cancelled`；失败时带 `error`。
- 翻译流式响应：并行解析上游 OpenAI SSE chunk 的 `usage`（请求自动带 `stream_options.include_usage`）；非流式取 `body.usage`；
  Anthropic 透传解析 `message_start` / `message_delta` 的 usage（另记录 `cache_read_input_tokens` / `cache_creation_input_tokens`）。
- count_tokens、401、404、400（别名错误）不写用量。

**Trace**（`proxy.trace.enabled: true`）：`<trace.dir>/<YYYY-MM-DD>-provider.jsonl`（北京时间日期），每请求一行，包含脱敏的上游 URL（去掉 userinfo/查询参数）、
实际发送的请求体、上游请求头、上游状态码/响应头、响应前 `max_preview_bytes` 字节预览、耗时与结果。
落盘前统一脱敏：`Authorization`、`x-api-key`、各类 key/token/secret 字段、苍穹 csid Base64 载荷、`aqa1.` 任务 token、Bearer/sk-/JWT 文本，图片 Base64 数据整体丢弃。

控制台日志为单行 JSON，不包含密钥。

## Docker

```bash
docker build -t aqa/provider-proxy:dev services/provider-proxy
docker run --rm -p 8790:8790 --read-only \
  -e AQA_DATABASE_URL \
  -v $PWD/.aqa:/data/.aqa \
  -e AQA_TASK_TOKEN_SECRET=... -e AQA_SECRET_KEY=... -e CANGQIONG_APP_ID=... \
  aqa/provider-proxy:dev
```

镜像基于 `node:20-bookworm-slim` 多阶段构建，以 uid `10000` 非 root 运行，兼容 `readOnlyRootFilesystem`（只写挂载的 `/data`）；
默认 `AQA_HOME=/data`，`HEALTHCHECK` 访问 `/health`。

## 与 data-agent 的行为差异

- 翻译模式（Anthropic 客户端 → OpenAI 上游）下，上游 4xx/5xx 会被包装成 Anthropic 错误结构（保留状态码与上游错误信息），而非原样透传；5xx 也做限时限量读取（data-agent 直接空 body）。
- 流式响应中途失败时向 Anthropic 客户端补发 `event: error`。
- 上游 URL 保留配置中自带的查询参数；入站查询参数（如 Claude Code 的 `?beta=true`）只转发给 Anthropic 透传上游。
- `enable_thinking` 可按模型配置（data-agent 固定为 `true`）。
- 不提供 OpenAI Responses（Codex）翻译与 Hermes 探测类合成响应；`count_tokens` 对所有模型都本地估算。
- 透传响应的上游 `x-request-id` 映射为 `x-aqa-upstream-request-id`；每个响应带 `x-aqa-request-id`。
