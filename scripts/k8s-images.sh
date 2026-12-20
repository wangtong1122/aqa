#!/usr/bin/env bash
# 四个镜像共用一个不可变版本。Web 可走独立的前端流水线。
set -euo pipefail
cd "$(dirname "$0")/.."
case ${1:-} in
  build|push) action=$1 ;;
  *) echo "用法：REGISTRY=... TAG=... $0 build|push [api|sandbox|provider-proxy|web]" >&2; exit 2 ;;
esac
: "${REGISTRY:?指定镜像仓库及项目路径}"
tag=${TAG:-${imageversion:?指定 TAG 或流水线 imageversion}}
if [[ $tag == latest || ! $tag =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]]; then
  echo "请使用固定镜像版本" >&2
  exit 2
fi

components=(api provider-proxy sandbox web)
if (( $# == 2 )); then components=("$2"); elif (( $# > 2 )); then exit 2; fi
for component in "${components[@]}"; do
  registry=$REGISTRY
  context=.
  case "$component" in
    api) file=deploy/Dockerfile.api ;;
    sandbox) file=sandbox/Dockerfile ;;
    provider-proxy) file=services/provider-proxy/Dockerfile; context=services/provider-proxy ;;
    web) file=deploy/Dockerfile.web; registry=${WEB_REGISTRY:-$REGISTRY} ;;
    *) echo "未知组件 $component" >&2; exit 2 ;;
  esac
  image="$registry/aqa-v2-$component:$tag"
  if [[ $action == build ]]; then
    docker build --platform "${PLATFORM:-linux/amd64}" -f "$file" -t "$image" "$context"
  else
    docker push "$image"
  fi
done
