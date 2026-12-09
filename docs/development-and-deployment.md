# AQA 开发者指南、扩展手册、生产部署与排障 FAQ

> 本文档面向平台研发、插件贡献者与运维/SRE 工程师，提供 Monorepo 日常开发测试工作流、5 大核心扩展点开发模板（Runner / Auth Strategy / Oracle Assertion / External Adapter / Testing Skill）、Docker/K8s/Helm/Temporal/可观测性生产部署方案，以及高频问题排障手册。  
> 返回首页：[README.md](../README.md) · 相关参考：[架构与引擎设计](./architecture.md) · [CLI 手册](./cli-guide.md)

---

## 目录

- [1. Monorepo 开发、构建与测试指南](#1-monorepo-开发构建与测试指南)
- [2. 平台五大核心扩展开发手册](#2-平台五大核心扩展开发手册)
  - [2.1 扩展新执行器（Runner）](#21-扩展新执行器runner)
  - [2.2 扩展新鉴权策略（Auth Strategy）](#22-扩展新鉴权策略auth-strategy)
  - [2.3 扩展新 Oracle 断言类型（Oracle Assertion）](#23-扩展新-oracle-断言类型oracle-assertion)
  - [2.4 扩展新外部 CI/工具适配器（External Adapter）](#24-扩展新外部-ci工具适配器external-adapter)
  - [2.5 扩展新测试技能包（Testing Skill）](#25-扩展新测试技能包testing-skill)
- [3. 多环境部署手册（Docker / Kubernetes / Helm / Temporal / Observability）](#3-多环境部署手册docker--kubernetes--helm--temporal--observability)
- [4. 常见排障 FAQ（Troubleshooting）](#4-常见排障-faqtroubleshooting)

---

## 1. Monorepo 开发、构建与测试指南

AQA 采用 **pnpm 9.15 Workspaces + Turborepo 2.4 + TypeScript 5.8 + Vitest 3.0** 管理全部 53 个包（`qaq/` 为工作目录）：

### 1.1 高频研发命令

```bash
cd /Users/sunset/Work/projects/aiagent/data-agent/qaq

# 1. 全量增量构建全部 53 个 Workspace（带 Turborepo 依赖拓扑缓存）
pnpm build

# 2. 全量 TypeScript / Vue 类型检查（含 apps/console-web 的 vue-tsc）
pnpm typecheck

# 3. 运行全量单元测试与集成测试（Vitest）
pnpm test

# 4. 跳过缓存强制执行全量测试（发布前验证推荐）
pnpm turbo run test --force

# 5. 仅构建或测试单个包（极大加速局部迭代）
pnpm --filter @aqa/engine-oracle build
pnpm --filter @aqa/engine-oracle test
pnpm --filter @aqa/console-web typecheck && pnpm --filter @aqa/console-web build
```

### 1.2 数据库 Schema 变更工作流

Prisma Schema 位于 `packages/database/prisma/schema.prisma`：

```bash
# 修改 schema.prisma 后，重新生成 Prisma Client 并推送至 :5438
pnpm db:generate
pnpm db:push

# 重建依赖 @aqa/database 的下游服务
pnpm --filter @aqa/database build
pnpm --filter @aqa/platform-api build
```

### 1.3 工程规范要点

- **显式依赖注入（NestJS）**：`apps/platform-api` 中所有 Controller/Service 构造参数均显式标注 `@Inject(ServiceClass)`，确保在 `tsc` 与 `tsx`/`esbuild` 环境下 DI 100% 稳定。
- **零外部业务耦合**：严禁在 `qaq/` 内引入宿主或任何被测项目的源码模块。
- **高可读性注释规范**：所有导出类、接口、算法函数与关键工程不变量（如 SHA-256 防篡改、只读 SQL 护栏、IPO-G、`ddmin`）须配备清晰 JSDoc 与行内“WHY”说明。

---

## 2. 平台五大核心扩展开发手册

### 2.1 扩展新执行器（Runner）

1. 在 `qaq/runners/` 下新建 Workspace（如 `runners/grpc-runner/`），依赖 `@aqa/runner-sdk` 与 `@aqa/dsl-compiler`。
2. 实现 `RunnerAdapter` 接口（定义于 `packages/runner-sdk/src/types.ts`）：

```ts
import type { CompiledStep } from '@aqa/dsl-compiler';
import {
  interpolateTemplate,
  matchActionPattern,
  type ExecutionContext,
  type RunnerAdapter,
  type StepExecutionResult,
} from '@aqa/runner-sdk';

export class GrpcRunner implements RunnerAdapter {
  public readonly name = 'grpc-runner';
  public readonly kind = 'custom' as const;
  public readonly supportedActions = ['service.grpc', 'api.grpc'] as const;

  canHandle(action: string): boolean {
    return this.supportedActions.some((pat) => matchActionPattern(pat, action));
  }

  async executeStep(step: CompiledStep, context: ExecutionContext): Promise<StepExecutionResult> {
    const startedAt = new Date();
    const startMs = Date.now();
    const params = interpolateTemplate(step.params ?? {}, context.variables);
    // ...执行 gRPC 调用并收集证据...
    return {
      stepId: step.id,
      action: step.action,
      runner: this.name,
      verdict: 'PASSED',
      startedAt: startedAt.toISOString(),
      finishedAt: new Date().toISOString(),
      durationMs: Date.now() - startMs,
      output: { ok: true, endpoint: params.endpoint },
    };
  }
}
```

3. 在 `runners/suite/src/index.ts` 的 `createDefaultRunnerRegistry()` 中注册（**注意**：含特定前缀的专用 Runner 如 `api.grpc` 须注册在通配符 `api.*` 之前）。
4. 编写 `src/index.test.ts` 并运行 `pnpm --filter @aqa/runners build && pnpm --filter @aqa/runners test`。

---

### 2.2 扩展新鉴权策略（Auth Strategy）

1. 在 `packages/shared-types/src/target-profile.ts` 中新增 Zod Schema（如 `OidcClientCredentialsAuthStrategySchema`），并加入 `AuthStrategySchema` 判别联合（`z.discriminatedUnion('type', [...])`）。
2. 在 `runners/api-runner/src/index.ts` 的 `authenticateActor()` 分支中实现令牌交换与 `ActorSession`（`headers` / `cookies`）构造逻辑。
3. 在 `packages/shared-types` 与 `runners/api-runner` 中补充单元测试，并在目标 `profiles/<target>.yaml` 的 `actors[].authStrategy` 直接声明使用。

---

### 2.3 扩展新 Oracle 断言类型（Oracle Assertion）

1. 在 `engines/oracle/src/index.ts` 中实现纯函数校验器（务必遵循诚实原则：所需操作数或证据缺失时返回 `{ inconclusive: true }` 而非静默通过！）。
2. 在 `TestOracleEngine.evaluateSingleAssertion()` 的 `switch (assertion.type)` 中添加对应 `case`：

```ts
case 'regex_match': {
  const pattern = typeof expected === 'string' ? new RegExp(expected) : null;
  if (!pattern || typeof actual !== 'string') {
    return makeDetail('INCONCLUSIVE', 'regex_match requires string actual and regex expected');
  }
  const ok = pattern.test(actual);
  return makeDetail(
    ok ? 'PASSED' : 'FAILED',
    ok ? `Matched pattern /${expected}/` : `Value '${actual}' did not match /${expected}/`
  );
}
```

3. 因为 `frozenExpectationHash` 已将 `assertion.type`、`target`、`expected`、`config` 全部纳入规范化哈希，新增断言类型自动享有 SHA-256 防篡改保护。

---

### 2.4 扩展新外部 CI/工具适配器（External Adapter）

1. 在 `qaq/adapters/<tool-name>/` 新建 Workspace（参考 `adapters/github/` 或 `adapters/gitlab/`）。
2. 暴露标准化转换方法：
   - **入站**：将 PR/MR Diff、Commit SHA、Webhook Payload 转换为 `POST /api/v1/projects/:id/test-runs`（`mode: CHANGE_IMPACT`）调用。
   - **出站**：将 `ReleaseDecision`（`ALLOW | WARN | BLOCK`）与 14 维覆盖摘要渲染为目标平台的 Check Run / MR Comment / 门禁退出码。
3. 运行 `pnpm --filter @aqa/adapter-<tool-name> build && pnpm --filter @aqa/adapter-<tool-name> test`。

---

### 2.5 扩展新测试技能包（Testing Skill）

AQA 的技能注册表（`packages/agent-sdk/src/skills.ts`）自动加载 `qaq/skills/` 下的技能目录。新建技能只需创建 3 个文件：

```text
qaq/skills/<skill-id>/
├── manifest.json             # id / name / version / description / applicableRoles / strategies / oracleLayers / checklist / tags
├── SKILL.md                  # 面向 Agent 的步骤方法论、红线约束与反模式说明
└── templates/
    └── sample-case.yaml      # 可直接编译的标准 Unified Test DSL 模板
```

创建完成后无需重启数据库，调用 `GET /api/v1/system/agents` 即可看到新技能自动加载并出现在控制台「多智能体与模型路由」抽屉中。

---

## 3. 多环境部署手册（Docker / Kubernetes / Helm / Temporal / Observability）

### 3.1 本地 Docker Compose（开发与单机部署）

配置位于 [infrastructure/docker/docker-compose.yml](../infrastructure/docker/docker-compose.yml)：

```bash
cd /Users/sunset/Work/projects/aiagent/data-agent/qaq
pnpm infra:up                # 拉起 aqa-postgres (pgvector/pgvector:pg16, :5438) 与 aqa-redis (redis:7.4-alpine, :6388)
pnpm db:generate && pnpm db:push
pnpm build
pnpm platform:start          # 以 setsid 后台守护启动 platform-api (:4800) 和 console-web (:4801)
pnpm platform:status
```

### 3.2 Kubernetes + gVisor + NetworkPolicy 安全沙箱部署

清单位于 `qaq/infrastructure/kubernetes/`：
- `namespace.yaml`：创建独立命名空间 `aqa-platform`
- `resource-quota.yaml`：限制命名空间 CPU / 内存 / Pod 上限
- `network-policy.yaml`：部署 `aqa-runner-egress-isolation`（拒绝全部 Ingress，Egress 仅放行 DNS 53、AQA 内部 `4800/5432/6379` 与打标 `aqa.io/target-sut=true` 的测试环境命名空间）
- `aqa-run-template.yaml`：启用 `runtimeClassName: gvisor`、`runAsNonRoot: true`（UID `10001`）、`readOnlyRootFilesystem: true`、`capabilities.drop: [ALL]`、`automountServiceAccountToken: false`

```bash
kubectl apply -f infrastructure/kubernetes/namespace.yaml
kubectl apply -f infrastructure/kubernetes/resource-quota.yaml
kubectl apply -f infrastructure/kubernetes/network-policy.yaml
# 校验安全沙箱 Pod 模板
kubectl apply --dry-run=client -f infrastructure/kubernetes/aqa-run-template.yaml
```

> **前提**：目标 K8s 节点需已安装 `runsc` 并注册 `RuntimeClass` 名称为 `gvisor`。

### 3.3 Helm Chart 一键集群部署

Chart 位于 `qaq/infrastructure/helm/`（默认配置见 [values.yaml](../infrastructure/helm/values.yaml)）：

```bash
helm upgrade --install aqa-platform ./infrastructure/helm \
  --namespace aqa-platform --create-namespace \
  --set platformApi.replicaCount=2 \
  --set workflowWorker.replicaCount=2 \
  --set workflowWorker.runtimeClassName=gvisor \
  --set modelGateway.provider=auto \
  --set modelGateway.fallbackToLocal=true
```

### 3.4 Temporal 持久化工作流集群（可选高可用编排）

配置位于 [infrastructure/temporal/docker-compose.temporal.yml](../infrastructure/temporal/docker-compose.temporal.yml)（复用本地 `:5438` PostgreSQL，端口隔离至 `:7238` gRPC 与 `:8238` Web UI）：

```bash
docker compose -f infrastructure/temporal/docker-compose.temporal.yml up -d
# 访问 Temporal Web UI：http://127.0.0.1:8238
```

### 3.5 OpenTelemetry + Prometheus + Grafana 可观测性接入

配置位于 `qaq/infrastructure/observability/`：
- `otel-collector.yaml`：接收 OTLP gRPC (`:4317`) / HTTP (`:4318`)，批处理并导出 Prometheus 指标端点 (`:8889`，命名空间 `aqa`)。
- `prometheus.yaml`：每 `15s` 抓取 `aqa-otel-collector:8889` 与 `127.0.0.1:4800/api/v1/health`。
- `grafana-dashboard.json`：预置仪表盘 JSON，可直接导入 Grafana 监控执行吞吐、Oracle 裁决分布、P0 拦截率与模型 Token 消耗。

---

## 4. 常见排障 FAQ（Troubleshooting）

| 问题现象 | 常见原因 | 解决方案 |
| :--- | :--- | :--- |
| **`pnpm platform:start` 报端口冲突或 `:4800`/`:4801` 无法响应** | 宿主机残留旧进程或自定义环境变量覆盖端口 | 运行 `pnpm platform:status` 和 `lsof -nP -iTCP:4800,4801,5438,6388 -sTCP:LISTEN` 检查占用；执行 `pnpm platform:restart` 并查看 `bash scripts/platform-ctl.sh logs all 100`。 |
| **启动时报 `Cannot find module '@prisma/client'` 或数据表不存在** | 尚未生成 Prisma Client 或未推送 27 表 Schema | 确保 `aqa-postgres:5438` 已启动（`pnpm infra:up`），再执行 `pnpm db:generate && pnpm db:push`。 |
| **Playwright 报 `Executable doesn't exist`（Chromium 缺失）** | 本机未下载 Playwright 浏览器二进制或缓存目录不可写 | 运行 `pnpm --filter @aqa/browser-runner exec playwright install chromium`；K8s 沙箱确认 `/tmp/pw-cache` 已挂载 `emptyDir`。 |
| **数据库断言抛出 `ReadOnlySqlViolationError`** | SQL 中包含写关键字（如 `UPDATE`/`DELETE`/`SET`）、多语句分号 `;`、`FOR UPDATE` 行锁、`SELECT ... INTO` 或注释绕过 | 改写为纯只读单条 `SELECT` / `WITH ... SELECT` / `SHOW` / `EXPLAIN` 语句；若需对比变化请使用 `database.snapshot` 的只读快照比对能力。 |
| **离开终端后 `:4800` 或 `:4801` 进程消失** | 使用了 `pnpm dev:api &` 或 `nohup ... &` 启动而非独立会话守护 | 始终使用 `pnpm platform:start`（底层采用 Node `spawn({ detached: true })` `setsid` 启动），并用 `pnpm platform:status` 核验 PID。 |
| **用例断言被判 `INCONCLUSIVE` 而非 `PASSED`** | 断言引用的 `${var.path}` 变量在前置步骤中未产出、路径拼写有误、数值非有限数，或用例未定义任何冻结断言 | 查看执行详情中的 `oracleSummaryJson.assertionResults[].message` 确认缺失的变量名；核对前置步骤 `saveAs` 与实际响应体 JSON 结构。 |
| **用例编译报 `FrozenExpectationViolationError`** | 编译后有逻辑尝试修改/删除 `assertions`、`requirements` 或 `rules` | 这是平台防篡改核心保护机制。修改预期请通过 `PUT /api/v1/test-cases/:caseId` 或重新编辑 DSL YAML 后重新编译生成新版本与新哈希。 |
| **未配置任何大模型 API Key 能否运行完整测试？** | 担心离线/内网无 LLM Key 导致报错 | **完全可以**。在 `.env` 中保持 `AQA_MODEL_PROVIDER=mock`（或留空 Key），`ModelGateway` 自动路由至 `LocalHeuristicProvider`，六大引擎、11 大执行器、8 层 Oracle 与控制台 100% 确定性运行。 |
