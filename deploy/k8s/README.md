# AQA Kubernetes 首次部署

选好环境后，按顺序准备资源和密钥 → 填写配置和镜像 → 建表并初始化 → 预检 → 发布并验收。

**逐条执行命令，报错或超时就停。禁止整目录执行 `kubectl apply -f .`，数据库和预检都通过后才能发布服务。**

## 选环境

从仓库根目录开始，**只执行一组**。把 `your-…-context` 换成实际上下文名称（用 `kubectl config get-contexts` 查看）。后续命令在同一终端执行，`NS` 是应用命名空间，`SB` 是沙箱命名空间。

**测试环境**

```bash
cd deploy/k8s/test
CTX=your-test-context NS=aqa-test SB=aqa-sandbox-test PULL=lingji-docker PREFIX=test-aqa-
```

**生产环境**

```bash
cd deploy/k8s/prod
CTX=your-prod-context NS=aqa-prod SB=aqa-sandbox-prod PULL=cmic-harbor PREFIX=aqa-
```

核对目录和集群。测试和生产要分开使用数据库、Redis 键前缀、NFS 目录和密钥。

```bash
pwd
kubectl config get-contexts "$CTX"
```

## 1. 准备基础资源和密钥

准备好 [MySQL 8.0 专用空库](reference.md#创建平台库)（默认 `aqa_platform`）和账号、Redis、NFS。集群需支持 NetworkPolicy，应用能访问 Kubernetes API、MySQL、Redis 和模型服务。

| 文件 | 需要修改或确认的内容 |
|---|---|
| `00`、`02` | 核对命名空间、权限和沙箱配额，通常可用默认值 |
| `01-network-policy.yaml` | 把 `192.0.2.10/32` 换成平台 MySQL 地址，`198.51.100.0/28` 换成允许访问的被测网段，核对端口和 DNS |
| `03-storage.yaml` | 两处 `server` 和 `path` 必须指向**同一份 NFS 目录**，用户和组 `10000:10000` 可读写。两个命名空间已有同源 PVC 时跳过此文件 |

```bash
grep -nE '192[.]0[.]2[.]10|198[.]51[.]100[.]0' 01-network-policy.yaml
```

确认上面没有输出后，创建命名空间、网络策略和配额。

```bash
kubectl --context "$CTX" apply -f 00-namespaces-rbac.yaml
kubectl --context "$CTX" -n "$SB" apply -f 01-network-policy.yaml -f 02-quota-limitrange.yaml
```

没有同源 PVC 时，确认已替换两处 `storage.example.com`，再执行这一条。

```bash
kubectl --context "$CTX" apply -f 03-storage.yaml
```

检查两个命名空间的共享盘。

```bash
kubectl --context "$CTX" -n "$NS" get pvc aqa-data-pvc
kubectl --context "$CTX" -n "$SB" get pvc aqa-data-pvc
```

两个 PVC 都应显示 `Bound`。按[密钥清单和创建命令](reference.md#下发凭据)准备镜像拉取凭据 `$PULL`（两个命名空间各一份）和 `aqa-secrets`（仅应用命名空间）。不要直接应用 `examples/` 中的示例。

## 2. 填写配置和镜像

直接修改当前目录的 YAML。终端变量不会替换文件内容。三个镜像使用同一发布版本，填完整地址和固定标签。

| 文件 | 填什么 |
|---|---|
| `04-configmap.yaml` | MySQL 地址、端口、库名、用户名和 Redis 地址。测试填 `AQA_REDIS_CLUSTER_NODES`，生产填 `AQA_REDIS_HOST` 和 `AQA_REDIS_PORT`。把 `AQA_SANDBOX_IMAGE` 改为本次 `aqa-sandbox` 镜像 |
| `aqa-migrate-job.yaml`、`05-preflight-job.yaml`、`07-api.yaml`、`08-worker.yaml` | 四处都填同一个 `aqa-api` 镜像 |
| `10-web.yaml` | 填 `aqa-web` 镜像 |

检查是否还有示例地址或标签。**有输出就先修改对应行**。

```bash
grep -nE 'example[.]com|REPLACE_TAG' 04-*.yaml aqa-migrate-job.yaml 05-*.yaml 07-*.yaml 08-*.yaml 10-*.yaml
```

没有输出后，检查凭据并下发配置。

```bash
kubectl --context "$CTX" -n "$NS" get secret aqa-secrets "$PULL" -o name
kubectl --context "$CTX" -n "$SB" get secret "$PULL" -o name
kubectl --context "$CTX" -n "$NS" apply -f 04-configmap.yaml
kubectl --context "$CTX" -n "$NS" get configmap aqa-config \
  -o 'custom-columns=HOST:.data.AQA_DATABASE_HOST,PORT:.data.AQA_DATABASE_PORT,DB:.data.AQA_DATABASE_NAME,USER:.data.AQA_DATABASE_USERNAME'
```

## 3. 建表并初始化管理员

核对第 2 步输出的 MySQL 地址和库名。**只在 AQA 专用空库建表，禁止操作被测业务库。**

连接平台库，执行 `SELECT DATABASE();` 和 `SHOW TABLES;`。确认库名正确、没有表后，运行一次 `aqa-migrate-job` 建表。若已有表，先核对是否已完成建表，切勿重复执行。

[建表账号](reference.md#创建平台库)需要建表、改表和数据读写权限。若 DBA 已用[离线 SQL](../../docs/database-init.md#1-建表或升级) 建表，跳过下面的 Job，直接核对版本。

```bash
kubectl --context "$CTX" -n "$NS" create -f aqa-migrate-job.yaml
kubectl --context "$CTX" -n "$NS" wait --for=condition=complete job/aqa-migrate-job --timeout=20m
kubectl --context "$CTX" -n "$NS" logs job/aqa-migrate-job
```

Job 应为 `Complete`。若同名 Job 已存在或建表失败，[先查状态和日志](reference.md#建表异常)，不要直接删除重跑。

建表后执行 `SELECT DATABASE(), version_num FROM alembic_version;`，确认库名正确、版本为 `0015`。

按[管理员初始化](../../docs/database-init.md#2-生产或共享环境)在同一 MySQL 连接设置密码哈希并执行 [init_data.sql](../../docs/sql/init_data.sql)，再[核验管理员、配额、清单和模板](../../docs/database-init.md#5-验收)。不要导入 `dev_users.sql`。

## 4. 预检

```bash
kubectl --context "$CTX" -n "$NS" apply --dry-run=server -f 07-api.yaml -f 08-worker.yaml -f 10-web.yaml
JOB=$(kubectl --context "$CTX" -n "$NS" create -f 05-preflight-job.yaml -o name)
echo "$JOB"
kubectl --context "$CTX" -n "$NS" wait --for=condition=complete "$JOB" --timeout=300s
kubectl --context "$CTX" -n "$NS" logs "$JOB"
```

**只有本次预检显示 `condition met` 才能继续。** 失败时根据日志检查密钥、数据库版本、Redis 和共享目录写权限，修复后重新执行本步。

## 5. 发布并验收

按 API → Worker → Web 顺序执行。每组看到 `successfully rolled out` 后再执行下一组。

```bash
kubectl --context "$CTX" -n "$NS" apply -f 07-api.yaml
kubectl --context "$CTX" -n "$NS" rollout status "deployment/${PREFIX}api-deployment" --timeout=600s
```

```bash
kubectl --context "$CTX" -n "$NS" apply -f 08-worker.yaml
kubectl --context "$CTX" -n "$NS" rollout status "deployment/${PREFIX}worker-deployment" --timeout=600s
```

```bash
kubectl --context "$CTX" -n "$NS" apply -f 10-web.yaml
kubectl --context "$CTX" -n "$NS" rollout status "deployment/${PREFIX}web-deployment" --timeout=600s
```

网关将站点根路径转给 Web Service 的 80 端口（测试 `test-aqa-web-deployment`，生产 `aqa-web-deployment`）。网关处理 TLS，允许 110 MiB 请求体，关闭 SSE 缓冲，保留 Range 头并设置长连接超时。

```bash
kubectl --context "$CTX" -n "$NS" get deployment,pods
kubectl --context "$CTX" -n "$NS" logs -l "app=${PREFIX}worker" --prefix --tail=100
```

- [ ] API、Worker、Web 全部就绪（测试各 1 个，生产各 2 个），有一个 Worker 日志显示「已接管定时计划」。
- [ ] 访问站点 `/healthz` 返回 `ok`，`/api/v1/health` 和 `/api/v1/ready` 均返回 `"ok":true`。[网关未就绪时可用端口转发](reference.md#本地验收)。
- [ ] 使用 `admin` 登录平台，在「AI 模型」配置模型。测试模型连通，上传 ZIP，跑一条受控用例，确认进度、截图和报告可查看。

## 沙箱数据库访问

沙箱自动使用平台库连接，只运行可信任务。需要分析被测业务库时，DBA 提供只读账号，项目人员在项目配置中填写连接信息。运维检查 `01-network-policy.yaml` 是否放通目标地址和端口。新任务直接生效，无需重启 Worker。

[常见故障](reference.md#常见故障) · [修改配置后重启](reference.md#修改配置后重启) · [沙箱挂载检查](reference.md#沙箱挂载检查) · [镜像构建](reference.md#镜像构建) · [外部通知接入和签名示例](reference.md#外部通知接入)
