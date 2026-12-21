# 内置模型代理

FastAPI 在 `/proxy` 下提供[模型接口](../src/aqa/provider_proxy/proxy.py)。沙箱和 Agent SDK 保留原有 HTTP 调用方式。模型代理与平台 API 共用进程、数据库连接池和 Redis 客户端，随 API 一起扩缩容。

## 接入与升级

1. 将平台库迁移到 `0015` 或更新版本，确认 API 账号可读取 `model_configs` 并读写 `model_requests`。将模型引用的环境变量及原有的 `AQA_SECRET_KEY`、`AQA_TASK_TOKEN_SECRET` 提供给 API。
2. 将调用方的 `AQA_PROXY_URL` 改为 API 基地址加 `/proxy`。本地默认 `http://127.0.0.1:4810/proxy`，Kubernetes 使用 `http://aqa-api.<控制面命名空间>.svc:4810/proxy`。SDK 的 `ANTHROPIC_BASE_URL` 使用同一地址，末尾不加 `/v1`。Docker 沙箱使用宿主机网关访问 API，确保网关可达 API 监听地址。
3. 先启动 API，检查 `/proxy/ready` 和控制台「AI 模型」中的连通性，再更新 Worker 和 Scheduler。旧任务仍使用启动时下发的地址，等这些任务结束后再撤下独立代理。旧的 `AQA_PROXY_HOST`、`AQA_PROXY_PORT`、`AQA_PROXY_DATABASE_URL` 不再使用。Web 网关只转发 `/api/`，模型接口供内部调用。

## 接口

下列路径相对于 `AQA_PROXY_URL`。除探针外，调用方须提供 `Authorization: Bearer <任务令牌>` 或 `x-api-key: <任务令牌>`。使用 [sign_task_token](../src/aqa/secrets.py) 或 `uv run aqa secret sign-token --tid t1 --prj demo --wf case_design --mdl example --ttl 600` 签发短期调试令牌。

| 方法 | 相对路径 | 行为 |
|---|---|---|
| GET / HEAD | `/health`、`/ready` | 存活检查，以及任务密钥长度、Redis 和用量表写入权限检查 |
| GET | `/v1/models` | 列出模型别名，兼容 OpenAI 与 Anthropic 客户端 |
| POST | `/v1/messages` | 原生 Anthropic 透传，OpenAI Chat 和苍穹模型使用 [JSON 转换](../src/aqa/provider_proxy/translate.py)和 [SSE 转换](../src/aqa/provider_proxy/stream.py) |
| POST | `/v1/messages/count_tokens` | 每 3 个字符估算 1 个输入 Token，不调用模型 |
| POST | `/v1/chat/completions` | 只转发到 OpenAI Chat 兼容上游 |

模型路径也支持省略 `/v1` 或改用 `/api/v1`。控制台管理接口仍是平台根路径下的 `/api/v1/models`。已配置别名优先，缺少模型名或未知的 `claude*` 名称可回退到任务令牌的 `mdl`。其他未知别名返回 400。每次鉴权后从主库读取最新配置，读取或校验失败返回 503。首次配置前列表为空，推理请求返回 503。

## 转发与用量

- [上游鉴权](../src/aqa/provider_proxy/upstream.py)按模型读取加密的 `api_key`，其次使用 `api_key_env`。Anthropic 使用 `x-api-key` 和 `anthropic-version`，OpenAI 使用 Bearer，未配置凭据时可接入免鉴权模型。苍穹使用固定 AppID、北京时间和随机 ID 生成 csid，支持 `authorization_prefix` 及 Base64 编码的 `data_return_headers`。上游不接收任务令牌和客户端 Cookie，代理不跟随重定向。
- `enable_thinking` 控制 OpenAI 的 `chat_template_kwargs.enable_thinking`。启用 `supports_vision` 时工具返回的图片会随用户消息发送，关闭时提示调用 `inspect_image`。
- `AQA_MODEL_LIMITS` 默认为 `{"*":8}`，支持按别名覆盖。请求持有 Redis 配额直至响应结束或断连。达到上限返回 429，Redis 不可用返回 503。单次转发默认超时 `AQA_PROXY_UPSTREAM_TIMEOUT_MS=600000`，请求体上限 `AQA_PROXY_MAX_BODY_BYTES=20971520`。
- 每个响应携带 `x-aqa-request-id`。转发完成后在 `model_requests` 记录状态、耗时、Token 和结果（`completed`、`failed`、`cancelled`）。流已开始时 HTTP 状态可能仍为 200，排查中断应查看 `outcome`。鉴权、模型列表、本地估算和别名校验不计入用量。
- 默认关闭追踪。模型配置中启用 `proxy.trace.enabled` 后保存脱敏的上游请求与响应预览，`max_preview_bytes` 默认 65536。正文可能包含业务内容，请按需启用。写入失败时使用同一请求 ID 重试一次，只保留用量。

## 历史用量导入

仅旧版 JSONL 日志需要导入。确认连接指向原环境并停止旧代理写入后执行以下命令。若没有追踪文件，省略最后一个参数。

```bash
uv run aqa db import-usage .aqa/usage/usage.jsonl .aqa/traces/*-provider.jsonl
```

按请求 ID 跳过重复用量，只补齐已存在且追踪为空的记录。导入追踪需要 UPDATE 权限。命令不修改源文件，错误会报告文件名和行号，修复后可重跑。
