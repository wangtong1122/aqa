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
  --cidr 192.0.2.0/24 --output "dist/$TAG"
cd "dist/$TAG"
kubeconform -strict -summary .
```

可重复传入 `--cidr`，仅填写已授权的被测环境和外部数据库目标网段。网络策略模板允许 80、443、3306、9000，其他端口须按实际情况调整。平台 MySQL、入口网关、私有仓库及 NFS 由公司现有基础设施提供。网关将站点根路径转到 aqa-api:4810，放行至少 101 MiB 请求体，SSE 关闭缓冲并配置长超时，视频保留 Range 头。无需对外暴露代理或数据库。

## 2. 数据库和配置

- 空库使用 init.sql。旧库按当前修订号选择 upgrade-from-0004.sql 或 upgrade-from-0005.sql。只执行其中一份，DBA 审核后执行。核查 `SELECT version_num FROM alembic_version`。服务启动不执行 DDL。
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

沙箱 Job 默认 2 核、2 GiB、1800 秒。可在 API 环境中调整 AQA_SANDBOX_CPU、AQA_SANDBOX_MEMORY、AQA_SANDBOX_TIMEOUT_S 和 AQA_AUTOPILOT_TIMEOUT_S。API 保持单副本，当前实时事件总线和取消跟踪使用进程内状态。测试与生产使用不同集群或另行隔离命名空间及 PV 名称。
