#!/usr/bin/env bash
# 随发布包交付。明确列出每次应用的文件，避免覆盖 Secret 或误执行迁移。
set -euo pipefail
cd "$(dirname "$0")"
usage() {
  echo "用法：$0 validate | {infra|check|deploy|verify|status} {test|prod|standalone} <kubectl-context>" >&2
  exit 2
}
[[ -f release.info ]] || { echo "请在 prepare_release.py 生成的发布目录执行" >&2; exit 2; }
{
  read -r environment
  read -r control
  read -r sandbox
  read -r prefix
  read -r suffix
  read -r tag
  read -r pull
  read -r web_pull
} < release.info

if [[ ${1:-} == validate ]]; then
  exec kubeconform -strict -summary ./*.yaml
fi
[[ $# == 3 && $2 == "$environment" && -n $3 ]] || usage
context=$3
echo "环境 $environment  版本 $tag  集群上下文 $context  命名空间 $control / $sandbox"
timeout=${ROLLOUT_TIMEOUT:-600s}
cluster() { kubectl --context "$context" "$@"; }
platform() { cluster -n "$control" "$@"; }
deployments=(provider-proxy api worker scheduler web)

check_dependencies() {
  for ns in "$control" "$sandbox"; do
    cluster -n "$ns" wait --for='jsonpath={.status.phase}=Bound' pvc/aqa-data-pvc --timeout=120s
    if [[ -n $pull ]]; then cluster -n "$ns" get secret "$pull" -o name; fi
  done
  if [[ -n $web_pull && $web_pull != "$pull" ]]; then platform get secret "$web_pull" -o name; fi
  platform get secret aqa-secrets -o name
  platform apply --dry-run=server -f 04-deployments.yaml -f 05-web.yaml
  platform create --dry-run=server -f 03-preflight.yaml
}

preflight() {
  local job condition
  job=$(platform create -f 03-preflight.yaml -o name)
  echo "正在检查 $job"
  for ((i=0; i<100; i++)); do
    condition=$(platform get "$job" -o 'jsonpath={range .status.conditions[?(@.status=="True")]}{.type}{" "}{end}')
    case "$condition" in
      *Complete*) return 0 ;;
      *Failed*) break ;;
    esac
    sleep 3
  done
  echo "预检失败或超时，请在 $control 检查 $job 的事件和日志" >&2
  return 1
}

verify() {
  local role name image response path
  for role in "${deployments[@]}"; do
    name="deployment/$prefix$role$suffix"
    platform rollout status "$name" --timeout="$timeout"
    image=$(platform get "$name" -o 'jsonpath={.spec.template.spec.containers[0].image}')
    [[ $image == *":$tag" ]] || { echo "$name 镜像版本不符 $image" >&2; return 1; }
  done
  image=$(platform get configmap aqa-config -o 'jsonpath={.data.AQA_SANDBOX_IMAGE}')
  [[ $image == *"/aqa-v2-sandbox:$tag" ]] || { echo "沙箱镜像版本不符 $image" >&2; return 1; }
  platform get service aqa-api aqa-provider-proxy "${prefix}web$suffix"
  if [[ -n ${BASE_URL:-} ]]; then
    for path in /healthz /api/v1/health /api/v1/ready; do
      response=$(curl --fail --silent --show-error --max-time 15 "${BASE_URL%/}$path")
      if [[ $path == /healthz ]]; then
        [[ $response == ok ]] || { echo "Web 健康检查失败" >&2; return 1; }
      else
        grep -Eq '"ok"[[:space:]]*:[[:space:]]*true' <<< "$response" || {
          echo "API 未就绪或网关转发错误 $path" >&2; return 1;
        }
      fi
      echo "$path 通过"
    done
  fi
}

case $1 in
  infra)
    for file in 00-namespaces-rbac.yaml 01-network-policy.yaml 02-quota-limitrange.yaml; do
      cluster apply -f "$file"
    done
    if [[ -f 03-storage.yaml ]]; then cluster apply -f 03-storage.yaml; fi
    ;;
  check) check_dependencies ;;
  deploy)
    check_dependencies
    preflight
    platform apply -f 04-deployments.yaml
    platform rollout status "deployment/${prefix}api$suffix" --timeout="$timeout"
    platform apply -f 05-web.yaml
    verify
    ;;
  verify) verify ;;
  status)
    for role in "${deployments[@]}"; do platform get "deployment/$prefix$role$suffix" -o wide; done
    platform get pvc aqa-data-pvc
    cluster -n "$sandbox" get jobs,pods,pvc
    ;;
  *) usage ;;
esac
