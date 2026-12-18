# AQA 公司环境上线操作单

沿用工作号配置仓的 Deployment + ClusterIP Service、滚动发布、资源限额与探针。参照招采卫士相关工程 data-agent 的测试环境清单，分离运行配置、凭据、共享文件和任务权限。这里不含公司地址、真实 Secret 或业务数据。

## 1. 备齐三个镜像与发布目录

在仓库根目录执行。示例域名和网段需要换成运维分配值。每个环境独占 NFS 目录，提前授权 UID/GID 10000 读写，并建好 config、skills、.aqa、workspace、storage/_sources 子目录。初始化容器会补齐缺失目录。镜像仓库需要认证时，在两个命名空间分别准备同名拉取 Secret。

```bash
REG=registry.example.com/qa
TAG=$(git rev-parse --short=12 HEAD)
docker build -t "$REG/aqa-v2-provider-proxy:$TAG" services/provider-proxy
docker build -f deploy/Dockerfile.api -t "$REG/aqa-v2-api:$TAG" .
docker build -f sandbox/Dockerfile -t "$REG/aqa-v2-sandbox:$TAG" .
# 三个镜像由公司流水线推送至 REG
uv run --locked python scripts/prepare_release.py \
  --registry "$REG" --tag "$TAG" --pull-secret registry \
  --nfs-host storage.example.com --nfs-path /exports/aqa-test \
  --cidr 192.0.2.0/24 --queue rocketmq --output "dist/$TAG"
cd "dist/$TAG"
kubeconform -strict -summary .
```

可重复传入 `--cidr`，仅填写已授权的被测环境和外部数据库目标网段。网络策略模板允许 80、443、3306、9000，其他端口须按实际情况调整。平台 MySQL、入口网关、私有仓库及 NFS 由公司现有基础设施提供。网关将站点根路径转到 aqa-api:4810，放行至少 101 MiB 请求体，SSE 关闭缓冲并配置长超时，视频保留 Range 头。无需对外暴露代理或数据库。

## 2. 数据库和配置

脚本默认 local，供单实例预览。上面的命令选择 rocketmq，生成两个 API、两个 Worker、一个 Scheduler 和两个模型代理。Worker 与 Scheduler 共用 API 镜像。选 mysql 也能独立调度，使用数据库轮询。三种模式必须显式切换，切换前暂停计划并排空运行中和待投递任务。

### 中间件申请单

1. RocketMQ 5 使用 gRPC Proxy。向运维确认接入协议、双向网络及代理公布的路由地址。只有 NameServer 地址的旧集群无法直接使用这个客户端。配置 AQA_MQ_ENDPOINT 如 mq-proxy.example.com:8081，按公司要求设置 AQA_MQ_TLS（1 启用）、AQA_MQ_AK、AQA_MQ_SK。
2. 提前创建普通消息主题。测试环境前缀 AQA_TEST，对应 AQA_TEST_SOURCE、AQA_TEST_ANALYSIS、AQA_TEST_AGENT、AQA_TEST_EXECUTION、AQA_TEST_REPORT、AQA_TEST_NOTIFICATION。最后一个保留给后续外部推送，站内消息随业务写入。授权 Scheduler 发送、消费者组 AQA_TEST_WORKERS 消费。生产使用另一个前缀，禁止两套环境共用消费者组。
3. Redis 使用独立访问凭据和前缀，支持 Streams、有序集合与 Lua。AQA_REDIS_URL 经密钥管理系统下发，AQA_MODEL_LIMITS 例如 `{"*":8,"design":3}`，按代理解析后的模型别名控制全局在途请求。超额返回 429，无法判断额度时返回 503。项目并发在平台配置，默认全局 4、每项目 2。
4. 根据生成的 03-coordination.example.yaml 创建 aqa-control 下的 aqa-coordination Secret。只给代理传递 Redis、前缀与并发配置。沙箱不需要中间件凭据。修改环境变量后滚动更新相关进程。
5. 上线后检查 API、Worker、Scheduler 和代理日志。独立进程启动命令分别为 `python -m aqa.coordination.service worker` 与 `python -m aqa.coordination.service scheduler`。执行节点须能访问平台数据库、共享目录和沙箱控制面。任务调度由 Worker 发起，资源与超时参数要同步给 Worker。

### 消息与恢复

- 任务和 task_outbox 一起提交。投递连续失败 5 次后进入 dead，可在「任务与权限 → 调度队列」重投。成功投递超过 120 秒未领取则重新投递。消息只传任务 ID 和轮次，重复消息通过数据库行锁去重。
- Worker 确认领取租约后 ACK，随后启动沙箱。15 秒续租，60 秒检查过期。无容器引用的中断任务可重新排队，已有引用先核对容器，发现仍运行则继续监控。已消失且无结果的任务标记失败，人工核对被测数据后再发起。不会自动重复订单提交等业务动作。
- 重点监控 task_outbox 的 dead 数量、最老 queued 时长、task_attempts 心跳、代理 429/503、MySQL 存储与 NFS 剩余容量。Redis 故障时暂停新领取，SSE 退回数据库补读，已启动任务可能因模型代理不可用失败。恢复后先用一个小型 ZIP 验证 history 状态为 ready，再验证实际沙箱任务。

- 空库使用 init.sql。旧库按当前修订号选择 upgrade-from-0004.sql、upgrade-from-0005.sql、upgrade-from-0006.sql 或 upgrade-from-0011.sql。只执行其中一份，DBA 审核后执行。核查 `SELECT version_num FROM alembic_version`。服务启动不执行 DDL。
- 确认 kubectl 上下文，按顺序应用以下文件。首次申请双 PV 需要集群存储管理员权限。已有存储时可由运维提供同名的两份 RWX PVC，必须映射同一目录。禁止为两者分别动态分配空盘。
- 将 03-secret.example.yaml 交给密钥管理系统填写并以 aqa-secrets 下发至 aqa-control，严禁直接应用示例。密钥轮换前备份加密配置。生产首次启动只创建 admin，后续修改 Secret 不会重设数据库密码。
- 用不含明文密钥的 models.yaml 初始化模型路由。示例中的 MODEL_FILE 指向运维准备的文件。后续通过控制台修改，代理和新任务读取共享目录。保留初始化 Secret 供 Pod 重建使用。

```bash
kubectl apply -f 00-namespaces-rbac.yaml
kubectl apply -f 01-network-policy.yaml
kubectl apply -f 02-quota-limitrange.yaml
kubectl apply -f 03-storage.yaml
kubectl -n aqa-control create secret generic aqa-models-bootstrap \
  --from-file=models.yaml="$MODEL_FILE" --dry-run=client -o yaml | kubectl apply -f -
# 确认 aqa-secrets、镜像拉取 Secret 和 PVC 已就绪后再发布
kubectl apply -f 04-deployments.yaml
kubectl -n aqa-control rollout status deploy/aqa-api --timeout=5m
kubectl -n aqa-control rollout status deploy/aqa-provider-proxy --timeout=5m
```

## 3. 验收、升级与回滚

1. 检查 /api/v1/health 和 /api/v1/ready。前者查进程，后者确认数据库可查询源码快照表和项目技能列。到模型管理页测连通。
2. 上传一个测试 ZIP，跑一条受控用例。看 aqa-sandbox 中 Job 的日志与状态，Pod 退出后验证源码、截图、录像仍可读。缺失时分别核查两个 PVC 的 NFS server/path、子目录权限与空间。API 读写 /data，沙箱仅写 workspace 和 storage，模型配置、技能和源码快照只读挂载。
3. 升级时先停发并等待任务结束，备份 MySQL 与共享目录，记录当前镜像版本。初始化只补缺失文件，团队修改过的技能和模型不会被镜像覆盖。升级内置技能时对比 SKILL.md 后按需在控制台发布。
4. 回滚时用上一版 04-deployments.yaml 同步恢复 API、代理和沙箱镜像。确认数据库兼容后恢复流量，涉及破坏性迁移时由 DBA 按备份恢复。不要删除 PVC。监控存储增长，按团队留存周期清理过期证据，保留在用版本及缺陷引用。

沙箱 Job 默认 2 核、2 GiB、1800 秒。可在 API 环境中调整 AQA_SANDBOX_CPU、AQA_SANDBOX_MEMORY、AQA_SANDBOX_TIMEOUT_S 和 AQA_AUTOPILOT_TIMEOUT_S。队列模式支持多副本，默认本地模式仍使用单副本。测试与生产使用不同集群或另行隔离命名空间及 PV 名称。

## 4. 发布前在本机验收队列

在仓库根目录执行。准备 Bash、OpenSSL、Docker 和上一节构建的 API、代理镜像。Docker 还需能取得 mysql:8.4.9、redis:7.4.9-alpine 和 apache/rocketmq:5.3.2。各环境使用相同的示例模型配置，测试过程不会请求模型。

```bash
API_IMAGE="$REG/aqa-v2-api:$TAG" PROXY_IMAGE="$REG/aqa-v2-provider-proxy:$TAG" \
  bash scripts/smoke_enterprise.sh "dist/$TAG/init.sql"
```

脚本在独立的 Docker 内网新建空库和临时账号，不映射宿主端口，结束时移除本次容器和网络。只传入本次发布生成的空库脚本。测试用管理账号新建项目和版本，上传包含改名 Git 目录的源码，核对提交说明，再连续提交 30 份异步报告并检查标题和数量。输出的提交时间包含 HTTP 接口和数据库入队，整批耗时包含轮询等待。模型生成质量、真实沙箱和集群网络需要按第 3 节单独验收。

## 5. 物料与外部通知接入

平台库目标版本为 `0012`。从 `0011` 升级只执行 `upgrade-from-0011.sql`。新表 `case_materials` 保存历史文件原文，`callback_tickets` 保存收件状态和短时密文。数据库和备份按项目数据要求管理。MySQL 的 `max_allowed_packet` 需容纳 8 MiB 文件和插入语句，网关需允许 multipart 开销。为沙箱按一批用例的生效文件总量预留临时盘，账号互斥会为每个执行中的 pytest 批次占用一个专用 MySQL 连接。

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
