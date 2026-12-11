# AQA v2 Kubernetes 部署指南

沿用 `data-agent` 生产集群安全基线：
- **双命名空间**：控制面部署在 `aqa-control`，临时执行沙箱 Job 部署在 `aqa-sandbox`（Pod Security Standard：`enforce=baseline`，`warn/audit=restricted`）。
- **最小权限 RBAC**：`aqa-orchestrator` ServiceAccount 只对 `aqa-sandbox` 拥有 `jobs`、`pods/log`、`secrets` 权限。
- **默认拒绝网络策略**：`aqa-sandbox` 默认拒绝所有出入站，只放通 DNS、控制面（Provider Proxy / API）及按需配置的被测测试环境 CIDR。

## 部署顺序

```bash
# 1. 创建命名空间、RBAC、默认拒绝网络策略与资源配额
kubectl apply -f deploy/k8s/00-namespaces-rbac.yaml
kubectl apply -f deploy/k8s/01-network-policy.yaml   # 部署前请按实际测试网段修改 allow-sut-template
kubectl apply -f deploy/k8s/02-quota-limitrange.yaml

# 2. 创建密钥与模型配置（不要把真实密钥提交 Git）
cp deploy/k8s/03-secret.example.yaml /tmp/aqa-secret.yaml
# 编辑 /tmp/aqa-secret.yaml 填入真实密钥后：
kubectl apply -f /tmp/aqa-secret.yaml && rm -f /tmp/aqa-secret.yaml
kubectl -n aqa-control create configmap aqa-models-config \
  --from-file=models.yaml=config/models.yaml --dry-run=client -o yaml | kubectl apply -f -

# 3. 构建并推送镜像
docker build -t aqa-v2-provider-proxy:latest services/provider-proxy
docker build -f deploy/Dockerfile.api -t aqa-v2-api:latest .
docker build -f sandbox/Dockerfile -t aqa-v2-sandbox:latest .

# 4. 部署控制面服务（Provider Proxy + Platform API & Web）
kubectl apply -f deploy/k8s/04-deployments.yaml
kubectl -n aqa-control rollout status deploy/aqa-provider-proxy deploy/aqa-api
```
