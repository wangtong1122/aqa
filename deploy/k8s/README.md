# AQA Kubernetes 手动部署与回滚

运维从下表选择**一个环境**，直接修改该目录下的 YAML，按下文顺序逐份执行 kubectl。无需生成清单或安装 Helm。不要直接对目录执行 `kubectl apply -f .`，先完成数据库迁移，再创建 05 预检 Job。只有预检成功后才能发布应用。

**首次部署**请先读[数据库初始化或升级](#数据库初始化或升级)。运维在 AQA 专用空库执行 `aqa-migrate-job` 建表，再执行 `init_data.sql` 初始化管理员和默认数据。接入被测业务库只需配置[只读账号](#沙箱数据库访问)。

| 清单目录 | 控制面 | 沙箱 | 拉取凭据 | Web Service |
|---|---|---|---|---|
| [test](test/) | `aqa-test` | `aqa-sandbox-test` | `lingji-docker` | `test-aqa-web-deployment` |
| [prod](prod/) | `aqa-prod` | `aqa-sandbox-prod` | `cmic-harbor` | `aqa-web-deployment` |

测试环境每个常驻服务 1 副本。生产环境的 API、Worker、Provider Proxy、Web 各 2 副本，每个滚动更新的服务预留 1 个额外副本的资源。Scheduler 单副本，采用 Recreate。各环境使用独立数据库、Redis 键前缀、共享目录和密钥，避免两套调度器操作同一队列。

## 1. 准备镜像和环境参数

由构建流水线推送下表的四个镜像。运维拿到完整镜像地址后，在 YAML 里直接填写。镜像已就绪时无需在运维机运行构建命令。

| 镜像 | 构建入口 | 用途与入口 |
|---|---|---|
| `aqa-web` | `deploy/Dockerfile.web` | Web 服务 80 → Nginx 8080，`/healthz` |
| `aqa-api` | `deploy/Dockerfile.api` | API 服务 `aqa-api:4810`，Worker、Scheduler、迁移和预检 Job 复用 |
| `aqa-provider-proxy` | `services/provider-proxy/Dockerfile` | 内部模型代理 `aqa-provider-proxy:8790`，存活 `/health`、就绪 `/ready` |
| `aqa-sandbox` | `sandbox/Dockerfile` | Worker 每次执行创建临时 Secret 与 Job，无常驻服务 |

| 文件 | 上线前需核对的值 |
|---|---|
| `00-namespaces-rbac.yaml`、`02-quota-limitrange.yaml` | 两个命名空间、跨空间 ServiceAccount 绑定、沙箱配额和默认限制 |
| `01-network-policy.yaml` | 将 `192.0.2.10/32` 替换为平台 MySQL 地址，`198.51.100.0/28` 替换为获准测试网段，分别核对 TCP 端口。保持默认拒绝。使用 NodeLocal DNS 或集群内数据库时按实际 DNS、命名空间及 Pod 标签调整规则 |
| `03-storage.yaml` | 两个 PV 的 `storage.example.com` 和导出路径。两份 PV 必须指向同一份环境专用 NFS 目录。若已有同源 PVC，跳过整个文件 |
| `04-configmap.yaml` | 替换 MySQL、Redis 示例地址，核对库名和用户名。`AQA_SANDBOX_IMAGE` 填本次沙箱镜像，核对沙箱空间、PVC、代理地址及 `AQA_K8S_PULL_SECRET` |
| `aqa-migrate-job.yaml`、`05-preflight-job.yaml`、`06` 到 `10` | 替换所有 `registry.example.com/team/...` 及 `REPLACE_TAG`，使四个镜像使用同一固定版本。迁移、预检、API、Worker、Scheduler 共用同一个 API 镜像。检查每份 `imagePullSecrets` |
| `10-web.yaml` | 默认 ClusterIP。若要求 NodePort，只将 Web Service 改为 NodePort，并在 `spec.ports[0]` 写入分配的 `nodePort`。不要直接暴露代理和数据库 |

集群 CNI 须支持 NetworkPolicy。控制面能访问 Kubernetes API、MySQL、Redis 和模型服务。沙箱需要访问AQA 平台库及任务获准访问的被测业务库。控制面使用 Redis Cluster 时，种子节点和拓扑返回地址都要可达。所有相关节点支持 NFS，UID/GID 10000 对共享目录有读写权限。静态 PV 使用 RWX、50Gi、Retain，实际配额由存储端管理。两个空间各有一个 `aqa-data-pvc`，分别申请两块独立动态盘会导致任务找不到源码和证据。

以下命令在选定环境的清单目录执行。先进入目录，再设置实际集群上下文。下列两组参数**只选择一组**，从仓库根目录开始。独立交付时直接进入对应环境目录。

测试环境

```bash
cd deploy/k8s/test
export CTX=your-test-context NS=aqa-test SB=aqa-sandbox-test PULL=lingji-docker
export PREFIX=test-aqa- SUFFIX=-deployment
```

生产环境

```bash
cd deploy/k8s/prod
export CTX=your-prod-context NS=aqa-prod SB=aqa-sandbox-prod PULL=cmic-harbor
export PREFIX=aqa- SUFFIX=-deployment
```

核对上下文和目录。环境变量只供终端命令使用，kubectl 不会替换 YAML 里的内容。下方 grep 应无输出。可选用 kubeconform 校验结构。

```bash
pwd
kubectl config get-contexts "$CTX"
grep -nE 'example[.]com|REPLACE_TAG|192[.]0[.]2[.]1[01]|198[.]51[.]100[.]0' ./*.yaml
kubeconform -strict -summary ./*.yaml
```

## 2. 首次安装基础资源

以下命令由具备对应权限的管理员执行。每步成功后再继续。已有环境升级时只处理审核过的变更。

```bash
kubectl --context "$CTX" apply -f 00-namespaces-rbac.yaml
kubectl --context "$CTX" -n "$SB" apply -f 01-network-policy.yaml
kubectl --context "$CTX" -n "$SB" apply -f 02-quota-limitrange.yaml
# 已有同源 PVC 时跳过下一条
kubectl --context "$CTX" apply -f 03-storage.yaml
kubectl --context "$CTX" -n "$NS" get pvc aqa-data-pvc
kubectl --context "$CTX" -n "$SB" get pvc aqa-data-pvc
```

确认两个 PVC 都是 `Bound`。API、Worker 和 Scheduler 使用 `aqa-orchestrator` 管理沙箱 Job 和临时 Secret，沙箱将进度写入项目任务事件表。Web、代理、预检及沙箱 Pod 不挂载服务账号令牌。

### 配置 MySQL 和 Redis

两个环境都连接已有的 MySQL 和 Redis 服务。将实际地址写入 `04-configmap.yaml`，密码在下一步单独下发。**先应用 ConfigMap，再执行迁移和预检**。已有环境升级时请先按第 4 节排空任务并备份上版配置。

| 配置项 | 测试 | 生产 |
|---|---|---|
| MySQL | `AQA_DATABASE_HOST`、`AQA_DATABASE_PORT`、`AQA_DATABASE_NAME`、`AQA_DATABASE_USERNAME` | 同名字段，指向独立生产库 |
| Redis | `AQA_REDIS_CLUSTER_NODES`，逗号分隔的 `host:port`，示例端口 7001、7002、7003 | `AQA_REDIS_HOST` 和 `AQA_REDIS_PORT`，示例端口 31000 |
| 键前缀 `AQA_PREFIX` | `aqa_test` | `aqa_prod` |

Redis 两种连接方式互斥。默认 `AQA_REDIS_TIMEOUT=3s`。代理按模型别名跨副本共享额度，`AQA_MODEL_LIMITS` 默认 `{"*":8}`，可设置为 `{"*":8,"model-a":4}`。沙箱 Job 使用一次性 Secret 接收平台库连接配置，无需放通 Redis 端口。

```bash
kubectl --context "$CTX" -n "$NS" apply --dry-run=server -f 04-configmap.yaml
kubectl --context "$CTX" -n "$NS" apply -f 04-configmap.yaml
```

### 下发凭据

参考 `examples/aqa-secrets.example.yaml` 的字段，由密钥管理系统向控制面下发 `aqa-secrets`。不要直接应用示例。下方为使用仓库外受限文件首次创建的命令。若已下发则跳过。仓库凭据在两个空间各一份，Web 独立凭据仅在控制面创建。变更仓库凭据名称时，同步修改 `imagePullSecrets` 和 `AQA_K8S_PULL_SECRET`。

```bash
kubectl --context "$CTX" -n "$NS" create secret generic "$PULL" --type=kubernetes.io/dockerconfigjson --from-file=.dockerconfigjson=/secure/aqa/registry.json
kubectl --context "$CTX" -n "$SB" create secret generic "$PULL" --type=kubernetes.io/dockerconfigjson --from-file=.dockerconfigjson=/secure/aqa/registry.json
kubectl --context "$CTX" -n "$NS" create secret generic aqa-secrets --from-env-file=/secure/aqa/platform.env
kubectl --context "$CTX" -n "$NS" get secret aqa-secrets -o name
```

`platform.env` 每行 `KEY=VALUE`，不用 shell 引号。已有 Secret 由原管理渠道更新。这些值不能放进镜像、ConfigMap、版本目录或工单日志。

| 必填键 | 取值 |
|---|---|
| `AQA_DATABASE_PASSWORD` | MySQL 平台账号原始密码，保留特殊字符，不做 URL 编码 |
| `AQA_REDIS_PASSWORD` | Redis 原始密码，集群所有节点使用同一凭据 |
| `AQA_SECRET_KEY` | 32 字节主密钥的 Base64 值，新环境可用 `openssl rand -base64 32`。存量环境沿用原值，随数据库备份单独保管 |
| `AQA_TASK_TOKEN_SECRET`、`AQA_JWT_SECRET` | 分别独立执行 `openssl rand -hex 32`，每项至少 32 字符 |

升级时移除旧的 `AQA_DATABASE_URL` 和 `AQA_REDIS_URL`，保留上版 Secret 备份供回滚使用。可选 `AQA_PROXY_DATABASE_URL` 指向同一平台库。代理账号需要 `model_configs` 的 SELECT 和 `model_requests` 的 INSERT 权限。模型表可为空，管理员登录后在「AI 模型」配置模型和路由。供应商环境变量按模型引用单独注入。沙箱任务需要数据库和部分任务密钥，仅运行受信任的测试任务。

### 数据库初始化或升级

**已有空库时，建表只需运行一次 `aqa-migrate-job`。** Job 不创建 MySQL 数据库，也不创建登录账号。测试环境使用 `aqa-test`，生产环境使用 `aqa-prod`。两套环境即使库名相同，也必须指向各自的数据库。

| 当前状态 | 运维操作 |
|---|---|
| 首次部署，数据库尚不存在 | 准备 AQA 专用空库和可用账号 → 迁移建表 → 初始化基础数据 → 核验 → 05 预检 |
| 已有空库 | 跳过建库，从迁移建表开始 |
| 已有表，版本低于 `0015` | 按第 4 节停发、排空并备份 → 迁移到目标版本 → 核验 → 05 预检。无需重放基础数据 |
| 已是 `0015` | 可跳过迁移。若刚建完表还未初始化，先完成基础数据初始化 |
| 已有业务表但查不到迁移版本，或版本高于镜像要求 | 停止发布，由 DBA 核对目标库、迁移历史和镜像版本，不要按空库处理 |

#### 首次建库与连接检查

有建库权限的运维人员在 AQA 专用 MySQL 8.0 实例上执行。两份清单默认库名均为 `aqa_platform`，若调整了 `AQA_DATABASE_NAME`，下面的 SQL 和连接命令也要同步替换。仅在库不存在时执行建库语句。

```sql
CREATE DATABASE aqa_platform
  DEFAULT CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;
```

使用 InnoDB，建议 `max_allowed_packet=64M`。连接目标库后核对实例、库名和当前账号，再确认库内是否已有表。

```sql
USE aqa_platform;
SELECT @@hostname AS db_host, @@port AS db_port, DATABASE() AS db_name, CURRENT_USER() AS db_user;
SHOW TABLES;
```

若为空库，直接进行连接检查。已有 `alembic_version` 表时，执行 `SELECT version_num FROM alembic_version;`，按上表选择升级步骤。

运维确认已按上文应用 `04-configmap.yaml`、下发 `aqa-secrets` 和镜像拉取凭据。沿用第 1 节选定的目录、`CTX` 和 `NS`，核对下列输出与 DBA 确认的连接信息一致。命令不输出密码。

```bash
kubectl --context "$CTX" -n "$NS" get configmap aqa-config \
  -o 'custom-columns=HOST:.data.AQA_DATABASE_HOST,PORT:.data.AQA_DATABASE_PORT,DB:.data.AQA_DATABASE_NAME,USER:.data.AQA_DATABASE_USERNAME'
kubectl --context "$CTX" -n "$NS" get secret aqa-secrets "$PULL" -o name
```

**迁移 Job 和离线 SQL 二选一。** 使用 Job 成功建表后，不要再执行 `init.sql` 或增量 DDL，直接进入[迁移后核验与基础数据](#迁移后核验与基础数据)。

#### 方式一 · 手动创建迁移 Job（推荐）

[测试清单](test/aqa-migrate-job.yaml)和[生产清单](prod/aqa-migrate-job.yaml)中的 `aqa-migrate-job` 均运行在 AQA 控制面，只迁移 AQA 平台库。使用与本次 API 相同的镜像，执行 `alembic upgrade head`，当前目标版本为 `0015`。空库建表，已有库执行待应用的迁移，已达目标则不重复执行。

Job 从 `aqa-config` 逐项读取 MySQL 地址、端口、库名和用户名，从 `aqa-secrets` 只读取 `AQA_DATABASE_PASSWORD`，无需 Redis、NFS、模型或沙箱权限。确认连接指向正确的环境和数据库，迁移账号需要相应的 DDL 和数据读写权限。若应用账号无 DDL 权限，单独下发包含同名键的迁移 Secret，修改迁移清单中的 `secretKeyRef.name`，用户名不同时将 `AQA_DATABASE_USERNAME` 指到迁移账号。运行账号与迁移账号必须指向同一库。

先确认上次任务的状态。若还在执行，等待其结束。若失败，先检查日志和实际库结构。只有确认上次任务已结束、日志已留存且可以重跑时，才删除旧 Job。首次部署或旧 Job 已自动清理时跳过删除。

```bash
kubectl --context "$CTX" -n "$NS" get job aqa-migrate-job --ignore-not-found
```

仅在已确认可清理旧 Job 时执行下列命令。

```bash
kubectl --context "$CTX" -n "$NS" delete job aqa-migrate-job --ignore-not-found --wait=true
```

在选定环境目录逐条执行。固定名称可阻止同一命名空间内重复创建同名 Job。

```bash
kubectl --context "$CTX" -n "$NS" create --dry-run=server -f aqa-migrate-job.yaml
kubectl --context "$CTX" -n "$NS" create -f aqa-migrate-job.yaml
kubectl --context "$CTX" -n "$NS" wait --for=condition=complete job/aqa-migrate-job --timeout=20m
kubectl --context "$CTX" -n "$NS" logs job/aqa-migrate-job
```

**确认 Job 为 Complete 且库版本与镜像一致，才能进入下一步。** 任务最长 900 秒，结束一小时后自动清理。失败或超时立即停止发布，用 `kubectl --context "$CTX" -n "$NS" describe job aqa-migrate-job` 查看事件。MySQL DDL 可能已部分提交，Job 不自动重试。DBA 核对实际结构和修订号、完成修复或恢复备份后，再决定是否重跑。

#### 方式二 · DBA 离线执行 SQL

如环境只允许 DBA 变更表结构，跳过迁移 Job。开发或构建机在对应版本仓库根目录导出 SQL 交 DBA 审核。下列命令按库状态选择一条，增量起点按实际版本调整。已达目标时跳过。

```bash
# 空库
uv run --locked aqa db sql 0015 > init.sql
# 已有库从 0014 升级
uv run --locked aqa db sql 0014:0015 > upgrade-from-0014.sql
```

#### 迁移后核验与基础数据

两种迁移方式完成后，均需在目标库执行以下查询，确认库名正确且版本为 `0015`。若结果不符，停止发布。

```sql
SELECT DATABASE() AS db_name, version_num FROM alembic_version;
```

**旧库升级至 0015** 后，模型代理直接写入 `model_requests`，无需挂载共享盘。若要保留历史统计，在旧代理停止写入后，从同一环境的 NFS 目录读取 `.aqa/usage/usage.jsonl`，按[历史用量导入说明](../../services/provider-proxy/README.md#历史用量导入)执行。新代理的 `/ready` 会检查写入权限。

**新库首次初始化**使用 [init_data.sql](../../docs/sql/init_data.sql)。该脚本创建缺失的 `admin` 账号，并补齐默认评审清单、报告模板和全局配额。已有管理员的密码不会重置。共享测试环境和生产环境均不要导入 `dev_users.sql`。

1. 在可信终端的仓库根目录生成管理员密码哈希。使用独立强密码，交互输入两次。运维机没有源码或 uv 时，可由构建人员在可信终端执行这一步。仅通过安全渠道传递完整哈希，不要把密码或哈希写入 YAML、工单或仓库。

```bash
uv run --locked python - <<'PY'
from getpass import getpass
from aqa.db.auth_hash import hash_password

password = getpass("新管理员密码 ")
if not password or password == "Admin@123456" or password.startswith("REPLACE_"):
    raise SystemExit("请使用独立的管理员密码")
if password != getpass("再次输入密码 "):
    raise SystemExit("两次输入不一致")
print(hash_password(password))
PY
```

2. 运维在另一个终端从仓库根目录启动 MySQL 客户端，将 `HOST`、`3306` 和 `USER` 换成实际值。下方 `SOURCE` 路径相对于客户端的启动目录，也可改为交付文件的绝对路径。

```bash
MYSQL_HISTFILE=/dev/null mysql -h HOST -P 3306 -u USER -p --default-character-set=utf8mb4 aqa_platform
```

3. 在**同一个 MySQL 会话**中核对库名，将单引号中的占位文字替换为完整的 `$argon2id$...` 哈希，再执行脚本。使用数据库 GUI 时，在同一连接中执行 SET 和脚本全文。若报错，停止执行，回滚未提交事务并关闭连接，修复后再重试。

```sql
SELECT DATABASE();
SET @aqa_admin_hash = '替换为完整的 Argon2id 哈希';
SOURCE docs/sql/init_data.sql
```

#### 首次发布验收

```sql
SELECT username, role, is_active FROM users WHERE username = 'admin';
SELECT scope, capacity FROM resource_quotas WHERE scope = 'global';
SELECT name, JSON_LENGTH(items) AS item_count FROM review_checklists
WHERE project_id IS NULL AND is_default = 1;
SELECT name, CHAR_LENGTH(template_md) AS template_length FROM report_templates
WHERE project_id IS NULL AND is_default = 1;
```

新库应有一个启用的 `admin` 管理员、一条默认容量为 4 的全局配额、一份含 6 项的默认评审清单和一份内容非空的默认报告模板。确认后回到环境清单目录执行第 3 节预检。服务上线后再实际登录验证权限，API 就绪检查无法确认管理员是否已创建。

**存量升级**保留原账号和业务配置，不例行执行 `init_data.sql`。旧项目缺基线时按[数据库初始化说明](../../docs/database-init.md)核查，再按需执行 [backfill_baselines.sql](../../docs/sql/backfill_baselines.sql)。

### 沙箱数据库访问

| 数据库 | 运维和项目人员的操作 |
|---|---|
| AQA 平台库 `aqa_platform` | 首次部署按上文建表并初始化。Worker 复用 `aqa-config` 和 `aqa-secrets` 中的连接配置，向任务下发平台库连接。新增项目无需新建库、视图、账号或 K8s Secret。 |
| 被测系统业务库 | 需要数据库分析时，DBA 只需提供已有的只读账号。项目人员在 AQA 项目配置里填写地址、端口、库名、用户名和密码。保存后新任务直接使用，无需重启 Worker。 |

**禁止将迁移 Job、建库或初始化 SQL 指向被测业务库。** 被测库保持原有结构和数据。账号只需对分析所需的表有 `SELECT` 权限。智能体可见的表和数据受该账号权限限制。多个项目使用同一个业务库账号时，连接权限范围相同。

接入时确认沙箱到目标库的网络和端口已放通，按需调整 `01-network-policy.yaml`。运行一次需要数据库分析的任务，核对上下文中的表结构、只读查询结果和任务报告。若缺少表，先核对目标库名和账号能查询的表。

沙箱内 AQA 的 ORM 会话按项目过滤读写，默认报告模板和评审清单可跨项目只读。**平台库账号由各项目共用，直接使用该账号连接 MySQL 会绕过应用层过滤。** 沙箱还需平台解密和签名密钥，仅运行受信任的代码。

本地 Docker 使用上传的源码包时无需额外配置。若挂载本机仓库，在 `AQA_SANDBOX_REPOS` 中按项目列出允许的仓库绝对路径。

#### 挂载与验收

沿用同一环境的共享 NFS 和两个同源 PVC。Worker 在派发前创建目录，沙箱不挂载 PVC 根目录。常规任务只挂载下列子目录，盲测任务省略项目输入和源码。上传源码包时需保持快照目录完整，缺失时任务会失败。

| 沙箱挂载点 | 权限 | 范围 |
|---|---|---|
| `/data/storage/<项目ID>` | 只读 | 项目文件、需求附件及历史输入，包含项目内其他版本 |
| `/data/storage/_sources/<快照ID>` | 只读 | 当前版本和任务关联用例涉及的版本，逐个快照挂载 |
| `/data/workspace/<项目ID>/tasks/<任务ID>` | 读写 | 会话、索引缓存、运行证据及探索截图。全自动子任务共用父任务目录 |
| `/opt/aqa/skills` | 只读 | 公共技能 |

启动两个不同项目的任务，检查下方输出中的 `subPath` 和 `readOnly`。同一项目两个并发任务的写目录也应不同。任务完成后在控制台检查进度、报告和截图下载，同时核验旧批次的证据链接。新产物保存在任务目录，备份和清理策略需覆盖该目录。

```bash
kubectl --context "$CTX" -n "$SB" get pods -l app.kubernetes.io/name=aqa-sandbox-worker \
  -o custom-columns='POD:.metadata.name,SUBPATH:.spec.containers[0].volumeMounts[*].subPath,RO:.spec.containers[0].volumeMounts[*].readOnly'
```

沙箱不接收 Redis 凭据，直接读取挂载的源码索引。API 在 Redis 等待超时后按 MySQL 游标补读进度，默认等待约 650 毫秒。

## 3. 手动发布与验收

### 预检

在对应环境目录执行。确认服务端校验无误后创建 Job。每次使用 `generateName` 获得独立任务名，记录本次输出以便查日志。

```bash
kubectl --context "$CTX" -n "$NS" apply --dry-run=server -f 06-provider-proxy.yaml -f 07-api.yaml -f 08-worker.yaml -f 09-scheduler.yaml -f 10-web.yaml
kubectl --context "$CTX" -n "$NS" create --dry-run=server -f 05-preflight-job.yaml
JOB=$(kubectl --context "$CTX" -n "$NS" create -f 05-preflight-job.yaml -o name)
echo "$JOB"
kubectl --context "$CTX" -n "$NS" wait --for=condition=complete --timeout=300s "$JOB"
kubectl --context "$CTX" -n "$NS" logs "$JOB"
```

**只有预检成功才能继续。** Job 检查 Secret 必填项、数据库版本、Redis 事件读写、索引缓存、Lua 限流权限和目录写权限，并补齐缺失技能。失败或超时先检查事件与日志，修复后重新创建 Job。预检 Job 完成一小时后自动清理。

### 依次更新服务

以下每组命令确认 rollout 成功后再进行下一组。Worker 和 Scheduler 无 HTTP 入口，上线后还需核对任务领取和调度日志。

```bash
kubectl --context "$CTX" -n "$NS" apply -f 06-provider-proxy.yaml
kubectl --context "$CTX" -n "$NS" rollout status "deployment/${PREFIX}provider-proxy${SUFFIX}" --timeout=600s

kubectl --context "$CTX" -n "$NS" apply -f 07-api.yaml
kubectl --context "$CTX" -n "$NS" rollout status "deployment/${PREFIX}api${SUFFIX}" --timeout=600s

kubectl --context "$CTX" -n "$NS" apply -f 08-worker.yaml
kubectl --context "$CTX" -n "$NS" rollout status "deployment/${PREFIX}worker${SUFFIX}" --timeout=600s

kubectl --context "$CTX" -n "$NS" apply -f 09-scheduler.yaml
kubectl --context "$CTX" -n "$NS" rollout status "deployment/${PREFIX}scheduler${SUFFIX}" --timeout=600s

kubectl --context "$CTX" -n "$NS" apply -f 10-web.yaml
kubectl --context "$CTX" -n "$NS" rollout status "deployment/${PREFIX}web${SUFFIX}" --timeout=600s
```

### 核验

核对五个工作负载的镜像版本、可用副本和沙箱镜像。网关将站点根路径转发到 Web Service 的 80 端口，TLS 在网关终止。放行 110 MiB 请求体，关闭 SSE 缓冲，保留 Range 头并配置长连接超时。Web 保留 `/api/` 前缀转发给 API，页面刷新回退到 index.html。

```bash
kubectl --context "$CTX" -n "$NS" get deployment,svc,pods -o wide
kubectl --context "$CTX" -n "$NS" get configmap aqa-config -o jsonpath='{.data.AQA_SANDBOX_IMAGE}'
kubectl --context "$CTX" -n "$NS" port-forward "service/${PREFIX}web${SUFFIX}" 18080:80
```

在另一终端验证三个接口。网关就绪后再将地址换成站点根地址验证一遍。

```bash
curl -fsS http://127.0.0.1:18080/healthz
curl -fsS http://127.0.0.1:18080/api/v1/health
curl -fsS http://127.0.0.1:18080/api/v1/ready
```

Web 返回 `ok`，API 的两个 JSON 响应均应包含 `"ok":true`。浏览器刷新 `/projects`，登录、测模型连通、上传测试 ZIP、跑一条受控用例。观察沙箱 Job 和实时进度。确认任务结束后仍能读取截图、录像、源码和报告，临时 Secret 已清理。沙箱 Job 默认完成后保留 120 秒。

## 4. 日常发布、回滚与故障处理

- **升级**　暂停计划与新任务，排空旧队列和沙箱，备份 MySQL、NFS、密钥及上版实际应用的 YAML。涉及不兼容迁移时先停旧进程。旧消息队列迁移须先核对 `task_outbox` 中的 sending、sent、dead。按第 2 节选择迁移 Job 或离线 SQL，核验完成后执行第 3 节。已定制技能需单独对比发布。
- **仅变更配置**　更新 ConfigMap 或 Secret 后，对引用它的 Deployment 逐一执行 `kubectl --context "$CTX" -n "$NS" rollout restart deployment/<名称>` 并等待就绪。只改沙箱镜像时也要重启 API、Worker 和 Scheduler。任务进行中不要轮换密钥。
- **回滚**　停发、排空任务，核对上一版要求的库版本。迁移 Job 仅支持升级，不能用于降级。若不兼容，由 DBA 按恢复方案处理数据和版本，禁止直接改版本号。回到 0012 或更早时还需恢复旧版模型 YAML。核对密钥和共享目录，先恢复上版 ConfigMap 和 Secret，再按上版流程预检、发布整组服务并验收。网关和网络策略按变更单恢复。不要删除 PVC、PV 或命名空间。
- **队列**　Worker 从 MySQL 每 0.5 秒领取任务，租约 60 秒，每 15 秒续租。Scheduler 恢复过期租约并触发计划。已有容器引用会先查原任务，未确认被测系统状态前避免重复下发。默认全局并发 4、单项目 2。监控最老排队时间、任务心跳、代理 429/503、MySQL、Redis 和 NFS 容量。
- **Redis 故障**　API 和代理就绪探针返回 503，存活探针独立。Worker 在领取前检查 Redis，故障期间待领取任务保留在 MySQL。恢复后检查队列和运行中任务，按 MySQL 游标续读进度。代理额度耗尽返回 429，无法取得额度返回 503。
- **容量**　沙箱默认 2 核、2 GiB、临时盘上限 2 GiB、普通任务 1800 秒、全自动任务至少 7200 秒。可在控制面配置中调整 `AQA_SANDBOX_CPU`、`AQA_SANDBOX_MEMORY`、`AQA_SANDBOX_TIMEOUT_S` 和 `AQA_AUTOPILOT_TIMEOUT_S`，同步复核配额及限额。

```bash
kubectl --context "$CTX" -n "$NS" get pods,jobs,pvc
kubectl --context "$CTX" -n "$NS" logs "$JOB"
kubectl --context "$CTX" -n "$NS" logs "deployment/${PREFIX}worker${SUFFIX}" --tail=100
kubectl --context "$CTX" -n "$SB" get jobs,pods,pvc
export SANDBOX_POD=your-sandbox-pod
kubectl --context "$CTX" -n "$SB" describe pod "$SANDBOX_POD"
kubectl --context "$CTX" -n "$SB" get events --sort-by=.metadata.creationTimestamp
```

| 现象 | 检查 |
|---|---|
| ImagePullBackOff | 当前空间的仓库 Secret、仓库项目、标签与节点架构 |
| 预检失败或 API 503 | Job 日志、密钥格式、数据库连接及 0015 表结构、NFS 目录写权限 |
| 任务连不上数据库 | 平台库检查 aqa-config 和 aqa-secrets。被测库检查项目内的只读连接、账号权限和沙箱出站规则 |
| 沙箱创建 403 或 Pending | 跨空间 RoleBinding、Job/Secret 权限、配额、PVC 和调度事件 |
| 任务启动后访问超时 | DNS 标签、NetworkPolicy 目标 IP 与端口、平台库地址、模型代理 |
| 页面 413、进度延迟、视频不能拖动 | 网关请求体、SSE 缓冲和超时、Range 头 |

## 5. 构建机可选操作

在仓库根目录执行。下列脚本仅用于构建镜像和本地 Docker 验收，不连接 Kubernetes。生产改用生产仓库。默认平台为 `linux/amd64`，可设置 `PLATFORM`。独立前端仓库可设置 `WEB_REGISTRY`。

```bash
export REGISTRY=registry.example.com/team/aqa-test
export TAG="${imageversion:-$(git rev-parse --short=12 HEAD)}"
bash scripts/k8s-images.sh build
mkdir -p dist
uv run --locked aqa db sql 0015 > dist/init.sql
API_IMAGE="$REGISTRY/aqa-api:$TAG" PROXY_IMAGE="$REGISTRY/aqa-provider-proxy:$TAG" \
  WEB_IMAGE="${WEB_REGISTRY:-$REGISTRY}/aqa-web:$TAG" \
  bash scripts/smoke_enterprise.sh dist/init.sql
# 验收通过后由有权限的流水线推送
bash scripts/k8s-images.sh push
```

脚本在独立 Docker 内网使用临时 MySQL、Redis 和独立凭据，验证发布预检、Redis 读写及代理就绪，检查 Web 页面回退与 API 转发，上传带 Git 历史的源码，通过两个 Worker 处理一次索引和 30 份报告，核对结果和租约释放。退出时清理临时容器和网络。模型调用、真实集群网络和沙箱调度仍需上线验收。

## 6. 物料与外部通知接入

按第 2 节升级至 `0015` 后，字段注释已补齐，模型配置保存在 `model_configs`。 `case_materials` 保存历史文件原文，`callback_tickets` 保存收件状态和短时密文。数据库和备份按项目数据要求管理。MySQL 的 `max_allowed_packet` 需容纳 8 MiB 文件和插入语句，网关需允许 multipart 开销。为沙箱按一批用例的生效文件总量预留临时盘，账号互斥会为每个执行中的 pytest 批次占用一个专用 MySQL 连接。

通知功能默认关闭。需要时在 `aqa-secrets` 设置以下值，重启读取配置的 API 和 Worker，再启动新任务。

|配置|用途|
|---|---|
|`AQA_CALLBACK_BASE_URL`|被测服务可访问的平台根地址，例如 `https://aqa.qa.example.com`，不带 `/api/v1`。网关仅需为通知开放下面两个 POST 路径|
|`AQA_CALLBACK_SIGNING_KEY`|至少 32 字符的独立随机签名密钥，由回调发送方或公司转发层与平台接收端共享。不要交给被测脚本或写入物料|
|`AQA_SECRET_KEY`|已有 32 字节主密钥的 Base64 值。API 与沙箱需保持一致，用于暂存回调正文|

动态通知用 `POST /api/v1/callbacks/{ticket}`。固定通知用 `POST /api/v1/callbacks`，额外设置 `X-AQA-Ticket`。编号使用登记返回的 32 位小写十六进制字符串。请求体为不超过 64 KiB 的 UTF-8 JSON 对象。发送方使用下面的签名方式，发送时直接使用同一份 body 字节。重试不能改变正文，时间戳采用 Unix 秒，允许前后 300 秒。

```python
import hashlib
import hmac
import json
import os
import time

def signed_notification(ticket, event):
    body = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode()
    ts = str(int(time.time()))
    key = os.environ["AQA_CALLBACK_SIGNING_KEY"].encode()
    signature = hmac.new(key, f"{ts}.{ticket}.".encode() + body, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "X-AQA-Timestamp": ts,
        "X-AQA-Ticket": ticket,
        "X-AQA-Signature": signature,
    }
    return headers, body
```

验收时分别发送正常通知、完全相同的重送、冲突正文和迟到通知。检查 HTTP 200、200、409、410。时间或签名不符返回 401。回调到达与业务断言分开，HTTP 200 仅说明已收件或已去重。平台当前使用一套环境级签名密钥，对接多个供应商时建议由公司网关分别完成供应商验签和路由，再由网关统一签名转交。外部服务只使用固定地址且不能透传编号时，适配层须在发起业务之前建立唯一关联关系。

企业模式 Scheduler 每分钟检查一次，回调到期 15 分钟后清除意外中断任务残留的正文。正常取件、任务取消和沙箱正常结束会主动清除。单机模式如未启用 Scheduler，可在平台环境定时执行 `python -c 'from aqa.callbacks import expire_tickets; expire_tickets()'`。
