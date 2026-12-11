#!/usr/bin/env bash
# 在加固 Docker 沙箱中执行 aqa 命令的便捷脚本。
# 用法：./sandbox/run-in-sandbox.sh finops design finops --task T1 --model glm-5.1
set -euo pipefail

if [ $# -lt 2 ]; then
  echo "用法: $0 <project_id> <aqa 子命令与参数...>" >&2
  exit 1
fi

PROJECT_ID="$1"
shift

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

exec uv run aqa sandbox run "$PROJECT_ID" -- "$@"
