# AQA Kubernetes 部署与回滚操作单

构建机生成一个版本目录，DBA 审核离线 SQL，运维用包内的 `release.sh` 操作指定集群。沿用工作号的工作负载命名与探针、KRE 的发布前 Job 和独立配置、LUI 的 Web 与执行环境隔离方式。AQA 只使用自己的命名空间。仓库内的 YAML 是模板，**不要直接对整个目录执行 kubectl apply**，其中有示例 Secret 和按次创建的 Job。

## 1. 确认资源和环境

| `--environment` | 控制面 | 沙箱 | Deployment 示例 | 默认镜像拉取 Secret |
|---|---|---|---|---|
| `test` | `aqa-test` | `aqa-sandbox-test` | `test-aqa-api-deployment` | `lingji-docker` |
| `prod` | `aqa-prod` | `aqa-sandbox-prod` | `aqa-api-deployment` | `cmic-harbor` |
| `standalone`（兼容原命令，省略参数时使用） | `aqa-control` | `aqa-sandbox` | `aqa-api` | 无，私仓须传 `--pull-secret` |

测试环境每个常驻服务 1 副本。生产和 standalone 的 API、Worker、Provider Proxy、Web 各 2 副本，滚动更新时额外需要 1 个副本的资源。Scheduler 单副本，使用 Recreate。升级老环境继续用原环境名，不要让两套调度器连接同一库。

| 镜像 | 构建入口 | 用途与入口 |
|---|---|---|
| `aqa-v2-web` | `deploy/Dockerfile.web` | Web 服务 80 → Nginx 8080，`/healthz` |
| `aqa-v2-api` | `deploy/Dockerfile.api` | API 服务 `aqa-api:4810`，Worker、Scheduler 和预检 Job 复用 |
| `aqa-v2-provider-proxy` | `services/provider-proxy/Dockerfile` | 内部模型代理 `aqa-provider-proxy:8790`，`/health` |
| `aqa-v2-sandbox` | `sandbox/Dockerfile` | Worker 每次执行创建临时 Secret 与 Job，无常驻服务 |

上线前准备以下资源。

- 每个环境独立的 MySQL 8.0 库（InnoDB、utf8mb4、建议 `max_allowed_packet=64M`）、数据库账号、模型配置、镜像仓库和网关。Redis 可选。控制面能访问 Kubernetes API、MySQL 和模型服务，沙箱能访问 DNS、内部代理、平台库与获准测试目标。
- 一个环境一份专用 NFS 目录，节点支持 NFS，UID/GID 10000 可读写。生成器在两个空间各绑定一个 `aqa-data-pvc`，两个静态 PV 预留同一导出目录，RWX、50Gi、Retain。容量标注不等于目录配额。若运维已提供同源 PVC，改用 `--existing-pvc`，省去 PV 创建权限。分别申请两块动态盘会导致任务找不到源码和证据。
- 集群 CNI 需执行 NetworkPolicy。沙箱默认拒绝出入站，只放通指定 DNS、API、代理和外部白名单。若集群使用 NodeLocal DNS、不同 DNS 标签或集群内数据库，按实际 DNS 及数据库 Pod/命名空间调整生成的 `01-network-policy.yaml` 并复核。不要把生产业务网段整体开放给沙箱。

## 2. 构建和交付

构建机需要 Bash、Docker BuildKit、Git、uv 和 Python 3.11+。清单校验使用 kubeconform，离线环境预置对应版本的 schemas。以下域名、路径、IP 均为示例，换成运维分配值。在仓库根目录运行，先登录目标仓库。

```bash
export ENVIRONMENT=test
export REGISTRY=registry.example.com/team/aqa-test
export TAG="${imageversion:-$(git rev-parse --short=12 HEAD)}"
export OUT="dist/$ENVIRONMENT/$TAG"

bash scripts/k8s-images.sh build
# 检查镜像后由有推送权限的流水线执行
bash scripts/k8s-images.sh push

uv run --locked python scripts/prepare_release.py \
  --environment "$ENVIRONMENT" --registry "$REGISTRY" --tag "$TAG" \
  --nfs-host storage.example.com --nfs-path "/exports/aqa/$ENVIRONMENT" \
  --cidr 192.0.2.10/32 --cidr 198.51.100.0/28 \
  --output "$OUT"
bash "$OUT/release.sh" validate
```

- 生产设置 `ENVIRONMENT=prod`，使用生产仓库、独立目录和白名单，重新计算 `OUT`。保留上一版目录。生成器拒绝覆盖已有目录和使用 `latest`；四个镜像的标签应一致。构建默认 `linux/amd64`，可通过 `PLATFORM` 覆盖。只处理单个组件可在 build 或 push 后追加 `api`、`provider-proxy`、`sandbox` 或 `web`。
- 前端单独推送时设置 `WEB_REGISTRY`，生成时追加 `--web-registry "$WEB_REGISTRY" --web-pull-secret <前端拉取凭据名>`。默认 Web 与后端共用仓库和凭据。后端也可通过 `--pull-secret` 覆盖表中默认值。
- `--cidr` 可重复，示例第一个地址为平台 MySQL，第二段为被测环境。默认放通 TCP 80、443、3306、9000。添加 `--port 443 --port 3306` 会替换整组端口，作用于所有给定网段。若数据库与被测环境的端口要求不同，拆成独立 egress 规则后审核。
- Web 默认 ClusterIP，使用 NodePort 时生成命令追加 `--web-node-port <已分配端口>`。只给 Web 分配入口。不要复用其他项目的端口。
- 将整个 `$OUT` 归档交付。保留 `release.info`、脚本、清单和 SQL，不打包真实 Secret。运维端只需 Bash 和 kubectl，配置 `BASE_URL` 验收时还需 curl。

## 3. 首次安装

在发布目录执行。下面以测试为例。生产将 `ENVIRONMENT`、`CTX`、`NS` 和 `SB` 一起替换为生产值。脚本要求环境与包匹配，每条 kubectl 命令显式传入上下文。人工确认上下文所指的集群。

```bash
cd "$OUT"
export ENVIRONMENT=test CTX=your-test-context NS=aqa-test SB=aqa-sandbox-test
kubectl config get-contexts "$CTX"
cat release.info
bash release.sh infra "$ENVIRONMENT" "$CTX"
```

`infra` 依次应用 00 命名空间与 RBAC、01 网络策略、02 沙箱配额和可选的 03 存储。首次安装由有相应权限的管理员执行。已有 PVC 模式需在两个空间就绪后由存储管理员绑定。API、Worker 和 Scheduler 使用 `aqa-orchestrator` 管理沙箱 Job、临时 Secret 和读取 Pod 日志。Web、代理、预检及沙箱 Pod 均不挂载服务账号令牌。

### 下发凭据

镜像拉取 Secret 按命名空间隔离。在 **两个空间** 分别下发同名仓库凭据。Web 专属凭据只需在控制面。业务 Secret `aqa-secrets` 只下发到控制面。通过公司密钥管理系统参考 `03-secret.example.yaml` 填写，或使用仓库外的受限文件，例如在新环境执行以下命令。文件必须与目标仓库和环境匹配。

```bash
export PULL=lingji-docker
for ns in "$NS" "$SB"; do
  kubectl --context "$CTX" -n "$ns" create secret generic "$PULL" \
    --type=kubernetes.io/dockerconfigjson \
    --from-file=.dockerconfigjson=/secure/aqa/registry.json
done
kubectl --context "$CTX" -n "$NS" create secret generic aqa-secrets \
  --from-env-file=/secure/aqa/platform.env
```

`platform.env` 每行 `KEY=VALUE`，不用 shell 引号。已有 Secret 由原管理渠道更新。这些值不能放进镜像、ConfigMap、版本目录或工单日志。

| 必填键 | 取值 |
|---|---|
| `AQA_DATABASE_URL` | `mysql+pymysql://aqa:<URL编码的密码>@mysql.example.com:3306/aqa_platform?charset=utf8mb4`，使用跨空间可解析地址 |
| `AQA_SECRET_KEY` | 32 字节主密钥的 Base64 值，新环境可用 `openssl rand -base64 32`。存量环境沿用原值，随数据库备份单独保管 |
| `AQA_TASK_TOKEN_SECRET`、`AQA_JWT_SECRET` | 分别独立执行 `openssl rand -hex 32`，每项至少 32 字符 |

可选 `AQA_PROXY_DATABASE_URL` 为代理连接同一库的只读账号，至少可查 `model_configs`。模型表可为空，管理员登录后在「AI 模型」配置模型和路由。供应商环境变量按模型引用单独注入。沙箱任务需要数据库和部分任务密钥，仅运行受信任的测试任务。

### DBA 初始化或升级

1. 先核对 `SELECT DATABASE();`。空库只执行 `init.sql`。已有库查 `SELECT version_num FROM alembic_version;`，按起点选一份 `upgrade-from-XXXX.sql`。随包提供 0004、0005、0006、0011、0012、0013，目标为 0014。已到目标跳过。其他起点在仓库用 `uv run --locked aqa db sql 0009:0014 > upgrade-from-0009.sql` 按实际版本生成并审核。
2. 新库按仓库 `docs/database-init.md` 生成管理员 Argon2id 哈希。在同一个 MySQL 会话执行 `SET @aqa_admin_hash = '完整哈希';` 后执行 `SOURCE init_data.sql`，核对管理员、默认清单、报告模板和并发配额。存量项目缺基线时按需运行 `backfill_baselines.sql`。不要导入开发账号。
3. 再次查询版本号。应用启动和预检均不会执行 DDL 或创建管理员。

### 发布与验收

```bash
bash release.sh check "$ENVIRONMENT" "$CTX"
bash release.sh deploy "$ENVIRONMENT" "$CTX"
bash release.sh status "$ENVIRONMENT" "$CTX"
```

`check` 等待两个 PVC 绑定、确认 Secret 存在，并对应用和预检 Job 执行服务端 dry-run。`deploy` 自动重复这些检查，用 `kubectl create` 创建独立预检 Job，检查必填项、数据库修订号和共享目录读写，补齐缺失技能。失败时停止发布。成功后应用 `04-deployments.yaml` 中的 ConfigMap、后端和服务，等待 API 就绪，再应用 `05-web.yaml` 并检查五个 Deployment 的发布状态和镜像标签。默认每次等待 600 秒，可设置 `ROLLOUT_TIMEOUT=900s`。没有流水线时也可按上述顺序逐份操作，务必等预检成功。

网关将站点根路径转发到测试 `test-aqa-web-deployment:80` 或生产 `aqa-web-deployment:80`，TLS 在网关终止。放行 110 MiB 请求体，关闭 SSE 缓冲、保留 Range 头并配置长连接超时。Web 会保留 `/api/` 路径转发给 API，页面刷新回退到 index.html。可先在单独终端执行下列端口转发，再执行验收。

```bash
kubectl --context "$CTX" -n "$NS" port-forward service/test-aqa-web-deployment 18080:80
# 另一终端在发布目录执行，网关就绪后 BASE_URL 改为正式站点根地址
BASE_URL=http://127.0.0.1:18080 bash release.sh verify test your-test-context
```

检查 `/healthz`、`/api/v1/health` 和 `/api/v1/ready`。不设置 `BASE_URL` 时仅验证集群发布状态和服务。浏览器刷新 `/projects`、登录、测模型连通、上传测试 ZIP、跑一条受控用例。观察沙箱 Job 和任务实时进度。任务结束后确认截图、录像、源码和报告仍可读，临时 Secret 已清理。Job 默认完成后保留 120 秒。

## 4. 日常发布、回滚与故障处理

- **升级**　暂停计划与新任务，等旧队列和沙箱清空，备份 MySQL、NFS、密钥及上一版发布包。涉及不兼容迁移时先停旧进程。旧消息队列迁移须先核对 `task_outbox` 中的 sending、sent、dead。仅基础设施有变更时重审并运行 `infra`。DBA 完成所需迁移后，用新包执行 `check`、`deploy` 和验收。技能初始化只补缺，已定制技能升级需单独对比发布。
- **仅变更配置**　`aqa-config` 和 `aqa-secrets` 通过环境变量注入。更新后对受影响的 Deployment 逐一执行 `kubectl --context "$CTX" -n "$NS" rollout restart deployment/<名称>` 并等待就绪。任务进行中不要轮换密钥。切换沙箱版本时随控制面同步发布。
- **回滚**　停发、排空任务，核对上一版要求的库版本。若版本不同，由 DBA 按恢复方案处理数据和版本，禁止直接改版本号。回到 0012 或更早时还需恢复旧版模型 YAML。核对对应密钥和共享目录，进入上一版目录，重新执行 `bash release.sh deploy "$ENVIRONMENT" "$CTX"` 及验收。没有脚本的旧包按旧操作单恢复整组清单。若有网关、网络策略改动，按变更单恢复。不要删除 PVC、PV 或命名空间。
- **队列**　Worker 从 MySQL 每 0.5 秒领取任务，租约 60 秒，每 15 秒续租。Scheduler 恢复过期租约并触发计划。已有容器引用会先查原任务，未确认被测系统状态前避免重复下发。默认全局并发 4、单项目 2。可选 `AQA_REDIS_URL`、独立 `AQA_PREFIX` 和代理限流 `AQA_MODEL_LIMITS`。监控最老排队时间、任务心跳、代理 429/503、MySQL 和 NFS 容量。
- **容量**　沙箱默认 2 核、2 GiB、临时盘上限 2 GiB、普通任务 1800 秒、全自动任务至少 7200 秒。可在控制面配置中调整 `AQA_SANDBOX_CPU`、`AQA_SANDBOX_MEMORY`、`AQA_SANDBOX_TIMEOUT_S` 和 `AQA_AUTOPILOT_TIMEOUT_S`，同步复核配额及限额。

```bash
kubectl --context "$CTX" -n "$NS" get pods,jobs,pvc
kubectl --context "$CTX" -n "$NS" logs job/<预检任务名>
kubectl --context "$CTX" -n "$NS" logs deployment/test-aqa-worker-deployment --tail=100
kubectl --context "$CTX" -n "$SB" get jobs,pods,pvc
kubectl --context "$CTX" -n "$SB" describe pod <沙箱Pod名>
kubectl --context "$CTX" -n "$SB" get events --sort-by=.metadata.creationTimestamp
```

| 现象 | 检查 |
|---|---|
| ImagePullBackOff | 当前空间的仓库 Secret、仓库项目、标签与节点架构 |
| 预检失败或 API 503 | Job 日志、密钥格式、数据库连接及 0014 表结构、NFS 目录写权限 |
| 沙箱创建 403 或 Pending | 跨空间 RoleBinding、Job/Secret 权限、配额、PVC 和调度事件 |
| 任务启动后访问超时 | DNS 标签、NetworkPolicy 目标 IP 与端口、平台库地址、模型代理 |
| 页面 413、进度延迟、视频不能拖动 | 网关请求体、SSE 缓冲和超时、Range 头 |

## 5. 构建机离线验收

在仓库根目录可选执行。需要 Docker、OpenSSL、Bash 和本地可用的 `mysql:8.4.9`，无需连接公司服务。

```bash
API_IMAGE="$REGISTRY/aqa-v2-api:$TAG" PROXY_IMAGE="$REGISTRY/aqa-v2-provider-proxy:$TAG" \
  WEB_IMAGE="${WEB_REGISTRY:-$REGISTRY}/aqa-v2-web:$TAG" \
  bash scripts/smoke_enterprise.sh "$OUT/init.sql"
```

脚本在独立 Docker 内网使用临时账号和空库，检查 Web 页面回退与 API 转发，上传带 Git 历史的源码，通过两个 Worker 处理一次索引和 30 份报告，核对结果和租约释放。退出时清理临时容器和网络。模型调用、真实集群网络和沙箱调度仍需上线验收。

## 6. 物料与外部通知接入

平台库目标版本为 `0014`。从 `0013` 升级只执行 `upgrade-from-0013.sql`，补齐字段注释。从 `0012` 升级只执行 `upgrade-from-0012.sql`，新增模型配置表 `model_configs`。从 `0011` 升级只执行 `upgrade-from-0011.sql`。新表 `case_materials` 保存历史文件原文，`callback_tickets` 保存收件状态和短时密文。数据库和备份按项目数据要求管理。MySQL 的 `max_allowed_packet` 需容纳 8 MiB 文件和插入语句，网关需允许 multipart 开销。为沙箱按一批用例的生效文件总量预留临时盘，账号互斥会为每个执行中的 pytest 批次占用一个专用 MySQL 连接。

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
