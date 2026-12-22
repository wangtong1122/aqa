# AQA Kubernetes 操作附录

部署从[操作单](README.md)开始。以下命令复用「选环境」中设置的变量，按需查阅。

## 下发凭据

优先通过密钥管理系统下发。字段见当前环境的 `examples/aqa-secrets.example.yaml`，不要直接应用示例。若修改仓库凭据名，需同步修改 `PULL`、各清单的 `imagePullSecrets` 和 `AQA_K8S_PULL_SECRET`。

手动创建时，在仓库外准备受限文件 `registry.json`（Docker 登录配置）和 `platform.env`（下表五项）。将命令中的路径替换为实际路径。

`platform.env` 每行 `KEY=VALUE`，不用 shell 引号。已有 Secret 由原管理渠道更新。这些值不能放进镜像、ConfigMap、版本目录或工单日志。

| 必填键 | 取值 |
|---|---|
| `AQA_DATABASE_PASSWORD` | MySQL 平台账号原始密码，保留特殊字符，不做 URL 编码 |
| `AQA_REDIS_PASSWORD` | Redis 原始密码，集群所有节点使用同一凭据 |
| `AQA_SECRET_KEY` | 32 字节主密钥的 Base64 值，用 `openssl rand -base64 32` 生成。单独备份并妥善保管，重试部署时沿用原值 |
| `AQA_TASK_TOKEN_SECRET`、`AQA_JWT_SECRET` | 分别独立执行 `openssl rand -hex 32`，每项至少 32 字符 |

```bash
kubectl --context "$CTX" -n "$NS" create secret generic "$PULL" --type=kubernetes.io/dockerconfigjson --from-file=.dockerconfigjson=/secure/aqa/registry.json
kubectl --context "$CTX" -n "$SB" create secret generic "$PULL" --type=kubernetes.io/dockerconfigjson --from-file=.dockerconfigjson=/secure/aqa/registry.json
kubectl --context "$CTX" -n "$NS" create secret generic aqa-secrets --from-env-file=/secure/aqa/platform.env
kubectl --context "$CTX" -n "$NS" get secret aqa-secrets -o name
```

## 创建平台库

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

Job 从 `aqa-config` 逐项读取 MySQL 地址、端口、库名和用户名，从 `aqa-secrets` 只读取 `AQA_DATABASE_PASSWORD`，无需 Redis、NFS、模型或沙箱权限。确认连接指向正确的环境和数据库，迁移账号需要相应的 DDL 和数据读写权限。若应用账号无 DDL 权限，单独下发包含同名键的迁移 Secret，修改迁移清单中的 `secretKeyRef.name`，用户名不同时将 `AQA_DATABASE_USERNAME` 指到迁移账号。运行账号与迁移账号必须指向同一库。

## 建表异常

若提示 `AlreadyExists`、失败或超时，先看同名 Job 的状态和日志。

```bash
kubectl --context "$CTX" -n "$NS" describe job aqa-migrate-job
kubectl --context "$CTX" -n "$NS" logs job/aqa-migrate-job
```

- 正在运行时等待结束。Job 最长运行 15 分钟，结束一小时后自动清理。
- 已成功时核对目标库和版本。已达 `0015` 就无需重跑。
- 失败时请 DBA 核对表结构和版本。MySQL 可能已提交部分改动，先修复或恢复备份。

仅在旧 Job 已结束、日志已保存且确认需要重跑时，删除旧 Job，再回到操作单第 3 步。

```bash
kubectl --context "$CTX" -n "$NS" delete job aqa-migrate-job --ignore-not-found --wait=true
```

## 本地验收

网关尚未接入时，在部署终端执行端口转发。检查完按 Ctrl+C 结束。

```bash
kubectl --context "$CTX" -n "$NS" get deployment,svc,pods -o wide
kubectl --context "$CTX" -n "$NS" get configmap aqa-config -o jsonpath='{.data.AQA_SANDBOX_IMAGE}'
kubectl --context "$CTX" -n "$NS" port-forward "service/${PREFIX}web-deployment" 18080:80
```

在另一终端验证三个接口。网关就绪后再将地址换成站点根地址验证一遍。

```bash
curl -fsS http://127.0.0.1:18080/healthz
curl -fsS http://127.0.0.1:18080/api/v1/health
curl -fsS http://127.0.0.1:18080/api/v1/ready
```

Web 返回 `ok`，API 的两个 JSON 响应均应包含 `"ok":true`。浏览器刷新 `/projects`，登录、测模型连通、上传测试 ZIP、跑一条受控用例。观察沙箱 Job 和实时进度。确认任务结束后仍能读取截图、录像、源码和报告，临时 Secret 已清理。沙箱 Job 默认完成后保留 120 秒。

如需 NodePort，只修改 Web Service 的类型和 `spec.ports[0].nodePort`。不要对外暴露模型代理和数据库。

## 常见故障

| 现象 | 检查 |
|---|---|
| ImagePullBackOff | 当前空间的仓库 Secret、仓库项目、标签与节点架构 |
| 预检失败或 API 503 | Job 日志、密钥格式、数据库连接及 0015 表结构、NFS 目录写权限 |
| 任务连不上数据库 | 平台库检查 aqa-config 和 aqa-secrets。被测库检查项目内的只读连接、账号权限和沙箱出站规则 |
| 沙箱创建 403 或 Pending | 跨空间 RoleBinding、Job/Secret 权限、配额、PVC 和调度事件 |
| 任务启动后访问超时 | DNS 标签、NetworkPolicy 目标 IP 与端口、平台库地址、模型代理 |
| 页面 413、进度延迟、视频不能拖动 | 网关请求体、SSE 缓冲和超时、Range 头 |

`$JOB` 为本次预检输出的名称，`your-sandbox-pod` 换成实际沙箱 Pod 名。

```bash
kubectl --context "$CTX" -n "$NS" get pods,jobs,pvc
kubectl --context "$CTX" -n "$NS" logs "$JOB"
kubectl --context "$CTX" -n "$NS" logs -l "app=${PREFIX}worker" --prefix --tail=100
kubectl --context "$CTX" -n "$SB" get jobs,pods,pvc
export SANDBOX_POD=your-sandbox-pod
kubectl --context "$CTX" -n "$SB" describe pod "$SANDBOX_POD"
kubectl --context "$CTX" -n "$SB" get events --sort-by=.metadata.creationTimestamp
```

### 按任务 ID 排查沙箱启动

沿用[操作单](README.md)中的环境变量，填入完整任务 ID。Worker 有多个副本时用标签查询。Job 默认在结束 120 秒后清理，建议复现时同步查看。

```bash
TASK_ID=your-task-id
kubectl --context "$CTX" -n "$NS" logs -l "app=${PREFIX}worker" --prefix --timestamps --since=30m --tail=-1 | grep -F "task_id=$TASK_ID"
kubectl --context "$CTX" -n "$SB" get jobs,pods -l "aqa.task_id=$TASK_ID" -o wide
kubectl --context "$CTX" -n "$SB" describe job -l "aqa.task_id=$TASK_ID"
kubectl --context "$CTX" -n "$SB" describe pod -l "aqa.task_id=$TASK_ID"
kubectl --context "$CTX" -n "$SB" logs -l "aqa.task_id=$TASK_ID" -c sandbox --timestamps --tail=100
```

- `stage=prepare_mounts` 失败时，按 `mount` 检查 Worker 的共享目录和权限。`create_secret` 或 `create_job` 失败时，查看 HTTP 状态、`reason` 和校验字段。
- 已创建 Job 仅代表集群接受了请求。Worker 在 Job 状态变化时记录一次，持续等待时每分钟记录一次。没有 Pod 时查 Job 事件，Pod 长期未就绪时查 Pod 事件中的调度、挂载和镜像拉取错误。Worker 的角色没有 Pod 读取权限，以上查询需使用有权限的运维账号。
- Pod 日志中出现“沙箱进程启动”说明已进入 `worker-exec`。出现“沙箱开始执行”说明已读取任务并通过沙箱授权检查。

### 运行环境

使用 Redis Cluster 时，应用必须能访问种子节点和集群返回的全部地址。使用 NodeLocal DNS 或集群内数据库时，按实际 DNS、命名空间和 Pod 标签调整网络策略。保持沙箱默认拒绝规则。

- **队列**　Worker 从 MySQL 每 0.5 秒领取任务，租约 60 秒，每 15 秒续租。每个 Worker 的后台线程每秒尝试获取或检查当前数据库对应的 MySQL 命名锁。持锁副本额外占用一个数据库连接，负责恢复过期租约并触发计划。连接断开后其他副本可接管。已有容器引用会先查原任务，未确认被测系统状态前避免重复下发。默认全局并发 4、单项目 2。监控最老排队时间、任务心跳、代理 429/503、MySQL、Redis 和 NFS 容量。
- **Redis 故障**　API 和代理就绪探针返回 503，存活探针独立。Worker 在领取前检查 Redis，故障期间待领取任务保留在 MySQL。恢复后检查队列和运行中任务，按 MySQL 游标续读进度。代理额度耗尽返回 429，无法取得额度返回 503。
- **容量**　沙箱默认 2 核、2 GiB、临时盘上限 2 GiB、普通任务 1800 秒、全自动任务至少 7200 秒。可在控制面配置中调整 `AQA_SANDBOX_CPU`、`AQA_SANDBOX_MEMORY`、`AQA_SANDBOX_TIMEOUT_S` 和 `AQA_AUTOPILOT_TIMEOUT_S`，同步复核配额及限额。

## 修改配置后重启

服务启动后，若修改了 ConfigMap 或 Secret（包括沙箱镜像），先确认没有运行中的任务，再按[操作单第 4 步](README.md#4-预检)预检。通过后依次重启 API 和 Worker，每次等上一个服务就绪再继续，最后重新验收。

```bash
kubectl --context "$CTX" -n "$NS" rollout restart "deployment/${PREFIX}api-deployment"
kubectl --context "$CTX" -n "$NS" rollout status "deployment/${PREFIX}api-deployment" --timeout=600s
kubectl --context "$CTX" -n "$NS" rollout restart "deployment/${PREFIX}worker-deployment"
kubectl --context "$CTX" -n "$NS" rollout status "deployment/${PREFIX}worker-deployment" --timeout=600s
```

## 沙箱挂载检查

沙箱内 AQA 的 ORM 会话按项目过滤读写，默认报告模板和评审清单可跨项目只读。**平台库账号由各项目共用，直接使用该账号连接 MySQL 会绕过应用层过滤。** 沙箱还需平台解密和签名密钥，仅运行受信任的代码。

沿用同一环境的共享 NFS 和两个同源 PVC。Worker 在派发前创建目录，沙箱不挂载 PVC 根目录。常规任务只挂载下列子目录，盲测任务省略项目输入和源码。上传源码包时需保持快照目录完整，缺失时任务会失败。

| 沙箱挂载点 | 权限 | 范围 |
|---|---|---|
| `/data/storage/<项目ID>` | 只读 | 项目文件、需求附件及历史输入，包含项目内其他版本 |
| `/data/storage/_sources/<快照ID>` | 只读 | 当前版本和任务关联用例涉及的版本，逐个快照挂载 |
| `/data/workspace/<项目ID>/tasks/<任务ID>` | 读写 | 会话、索引缓存、运行证据及探索截图。全自动子任务共用父任务目录 |
| `/opt/aqa/skills` | 只读 | 公共技能 |

启动两个不同项目的任务，检查下方输出中的 `subPath` 和 `readOnly`。同一项目两个并发任务的写目录也应不同。任务完成后在控制台检查进度、报告和截图下载。新产物保存在任务目录，备份和清理策略需覆盖该目录。

```bash
kubectl --context "$CTX" -n "$SB" get pods -l app.kubernetes.io/name=aqa-sandbox-worker \
  -o custom-columns='POD:.metadata.name,SUBPATH:.spec.containers[0].volumeMounts[*].subPath,RO:.spec.containers[0].volumeMounts[*].readOnly'
```

## 镜像构建

| 镜像 | 构建入口 | 用途与入口 |
|---|---|---|
| `aqa-web` | `deploy/Dockerfile.web` | Web 服务 80 → Nginx 8080，`/healthz` |
| `aqa-api` | `deploy/Dockerfile.api` | API 服务 `aqa-api:4810`（含内部模型代理 `/proxy`），Worker、迁移和预检 Job 复用 |
| `aqa-sandbox` | `sandbox/Dockerfile` | Worker 每次执行创建临时 Secret 与 Job，无常驻服务 |

在仓库根目录执行。下列脚本仅用于构建镜像和本地 Docker 验收，不连接 Kubernetes。生产改用生产仓库。默认平台为 `linux/amd64`，可设置 `PLATFORM`。独立前端仓库可设置 `WEB_REGISTRY`。

```bash
export REGISTRY=registry.example.com/team/aqa-test
export TAG="${imageversion:-$(git rev-parse --short=12 HEAD)}"
bash scripts/k8s-images.sh build
mkdir -p dist
uv run --locked aqa db sql 0015 > dist/init.sql
API_IMAGE="$REGISTRY/aqa-api:$TAG" \
  WEB_IMAGE="${WEB_REGISTRY:-$REGISTRY}/aqa-web:$TAG" \
  bash scripts/smoke_enterprise.sh dist/init.sql
# 验收通过后由有权限的流水线推送
bash scripts/k8s-images.sh push
```

脚本在独立 Docker 内网使用临时 MySQL、Redis 和独立凭据，验证发布预检、Redis 读写及代理就绪，检查 Web 页面回退与 API 转发，上传带 Git 历史的源码，通过两个 Worker 处理一次索引和 30 份报告，核对结果和租约释放，再停止持锁 Worker，验证另一副本接管调度并完成一份租约过期的报告。退出时清理临时容器和网络。模型调用、真实集群网络和沙箱调度仍需上线验收。

## 外部通知接入

`case_materials` 保存历史文件原文，`callback_tickets` 保存收件状态和短时密文。数据库和备份按项目数据要求管理。MySQL 的 `max_allowed_packet` 需容纳 8 MiB 文件和插入语句，网关需允许 multipart 开销。为沙箱按一批用例的生效文件总量预留临时盘，账号互斥会为每个执行中的 pytest 批次占用一个专用 MySQL 连接。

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

负责调度的 Worker 每分钟检查一次，回调到期 15 分钟后清除意外中断任务残留的正文。正常取件、任务取消和沙箱正常结束会主动清除。
