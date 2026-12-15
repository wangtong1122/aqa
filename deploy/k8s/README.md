# AQA v2 Kubernetes 部署指南

沿用 `data-agent` 生产集群纵深防御安全基线：
- **双命名空间**：控制面部署在 `aqa-control`，每任务一次性执行沙箱 Job 部署在 `aqa-sandbox`（Pod Security Standard：`enforce=baseline`，`warn/audit=restricted`）。
- **最小权限 RBAC**：`aqa-orchestrator` ServiceAccount 只对 `aqa-sandbox` 拥有 `jobs`、`pods`、`pods/log`、`secrets` 权限。
- **每任务独立一次性 Job + 临时 Secret**：每个 AI 任务由 `KubernetesSandboxDriver`（`src/aqa/sandbox_driver/k8s_driver.py`）创建独立 Secret `<job>-env` 与 `batch/v1` Job（非 root `10000:10000`、`readOnlyRootFilesystem: true`、`capabilities.drop: [ALL]`、`automountServiceAccountToken: false`、`backoffLimit: 0`）；任务完成、失败或手动取消时自动销毁临时 Secret，取消或超时同时删除 Job。
- **默认拒绝网络策略**：`aqa-sandbox` 默认拒绝所有出入站，只放通 DNS、控制面（Provider Proxy / API / MySQL 8.0）及按需配置的被测测试环境 CIDR。

## 部署顺序

```bash
# 1. 创建命名空间、RBAC、默认拒绝网络策略与资源配额
kubectl apply -f deploy/k8s/00-namespaces-rbac.yaml
kubectl apply -f deploy/k8s/01-network-policy.yaml   # 部署前请按实际测试网段修改 allow-sut-template
kubectl apply -f deploy/k8s/02-quota-limitrange.yaml

# 2. 创建密钥与模型配置（不要把真实密钥提交 Git）
cp deploy/k8s/03-secret.example.yaml /tmp/aqa-secret.yaml
# 编辑 /tmp/aqa-secret.yaml 填入真实密钥（AQA_SECRET_KEY / AQA_TASK_TOKEN_SECRET / AQA_JWT_SECRET / AQA_DATABASE_URL / AQA_ADMIN_PASSWORD / 模型密钥 / 可选 AQA_WEBHOOK_TOKEN）后：
# 注意：aqa-secrets 同时注入 Provider Proxy 与 aqa-api，两者必须共用同一个 AQA_SECRET_KEY，否则 Proxy 无法解密控制台写入的 enc:v1: 模型密钥
kubectl apply -f /tmp/aqa-secret.yaml && rm -f /tmp/aqa-secret.yaml

# 注意：aqa-models-config 需同时创建在 aqa-control（给 Provider Proxy 和 API）和 aqa-sandbox（给一次性沙箱 Job 只读挂载）
for ns in aqa-control aqa-sandbox; do
  kubectl -n "$ns" create configmap aqa-models-config \
    --from-file=models.yaml=config/models.yaml --dry-run=client -o yaml | kubectl apply -f -
done

# 3. 构建并推送镜像
docker build -t aqa-v2-provider-proxy:latest services/provider-proxy
docker build -f deploy/Dockerfile.api -t aqa-v2-api:latest .
docker build -f sandbox/Dockerfile -t aqa-v2-sandbox:latest .

# 4. 部署控制面服务（Provider Proxy + Platform API & Web）
# 04-deployments.yaml 默认开启 AQA_EXECUTION_MODE=kubernetes 与 AQA_K8S_SANDBOX_NAMESPACE=aqa-sandbox
# 如需在多副本之间共享上传的需求附件和探索截图，请创建 RWX PVC 并填入 AQA_K8S_DATA_PVC
kubectl apply -f deploy/k8s/04-deployments.yaml
kubectl -n aqa-control rollout status deploy/aqa-provider-proxy deploy/aqa-api
```

## 常用运维环境变量（控制面 `aqa-api`）

| 变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `AQA_EXECUTION_MODE` | `kubernetes`（K8s 部署） | `local` / `docker` / `kubernetes` |
| `AQA_SANDBOX_IMAGE` | `aqa-v2-sandbox:latest` | 每任务一次性沙箱镜像 |
| `AQA_K8S_SANDBOX_NAMESPACE` | `aqa-sandbox` | 创建一次性 Job 与 Secret 的命名空间 |
| `AQA_K8S_MODELS_CONFIGMAP` | `aqa-models-config` | 挂载到沙箱 `/opt/aqa/config` 的 ConfigMap 名称 |
| `AQA_K8S_DATA_PVC` | 空 | 可选：挂载到 `/opt/aqa/storage` 的共享 PVC |
| `AQA_K8S_PULL_POLICY` | `IfNotPresent` | 沙箱 Job 的镜像拉取策略 |
| `AQA_K8S_JOB_TTL_S` | `120` | Job 结束后自动回收的 `ttlSecondsAfterFinished` |
| `AQA_K8S_API_URL` / `AQA_K8S_TOKEN` / `AQA_K8S_CA_FILE` | 空 / 空 / ServiceAccount CA | 仅在集群外运行控制面时需要；集群内默认使用 `KUBERNETES_SERVICE_HOST` 与 ServiceAccount 凭证 |
| `AQA_SANDBOX_CPU` / `AQA_SANDBOX_MEMORY` / `AQA_SANDBOX_TIMEOUT_S` | `2` / `2Gi` / `1800` | 单任务容器配额与超时秒数 |
| `AQA_WEBHOOK_TOKEN` | 空 | 配置后启用 `POST /api/v1/webhooks/trigger` CI 提测触发（调用方需带请求头 `X-AQA-Webhook-Token`；未配置时接口返回 503） |
