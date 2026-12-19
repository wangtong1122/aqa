#!/usr/bin/env bash
# 在一次性内网验证发布包的建库 SQL、API、MySQL 入队与领取。无宿主端口，不使用公司服务。
set -euo pipefail
cd "$(dirname "$0")/.."
sql="${1:?请传入发布目录中的 init.sql}"
test -s "$sql" || { echo "找不到建库脚本 $sql" >&2; exit 1; }
network="aqa-smoke-$(openssl rand -hex 6)"
cleanup() {
    for id in "${api:-}" "${proxy:-}" "${db:-}"; do
        if [[ -n "$id" ]]; then docker rm -f -v "$id" >/dev/null 2>&1 || true; fi
    done
    docker network rm "$network" >/dev/null
}
# 每次随机生成凭据，只传给相关容器。
export AQA_ADMIN_PASSWORD AQA_TASK_TOKEN_SECRET AQA_SECRET_KEY MYSQL_PASSWORD MYSQL_ROOT_PASSWORD
AQA_ADMIN_PASSWORD="$(openssl rand -hex 18)"
AQA_TASK_TOKEN_SECRET="$(openssl rand -hex 32)"
AQA_SECRET_KEY="$(openssl rand -base64 32)"
MYSQL_PASSWORD="$(openssl rand -hex 12)"
MYSQL_ROOT_PASSWORD="$(openssl rand -hex 12)"
export AQA_DATABASE_URL="mysql+pymysql://aqa:$MYSQL_PASSWORD@db:3306/aqa?charset=utf8mb4"

docker network create --internal "$network" >/dev/null
trap cleanup EXIT
db=$(docker run -d --network "$network" --network-alias db -e MYSQL_ROOT_PASSWORD \
    -e MYSQL_DATABASE=aqa -e MYSQL_USER=aqa -e MYSQL_PASSWORD mysql:8.4.9)
for ((n=0; n<80; n++)); do
    if docker exec "$db" sh -c 'MYSQL_PWD=$MYSQL_PASSWORD mysql --protocol tcp -h127.0.0.1 -uaqa aqa -e "select 1"' >/dev/null 2>&1; then break; fi
    sleep 1
done
# 先导入待发布的建库 SQL，再单独初始化账号，确保验证的是发布包提供的表结构。
docker exec -i "$db" sh -c 'MYSQL_PWD=$MYSQL_PASSWORD mysql -uaqa aqa' < "$sql"
common=(--network "$network" --read-only --tmpfs "/data:uid=10000,gid=10000" --tmpfs /tmp
    -e AQA_TASK_TOKEN_SECRET -e AQA_SECRET_KEY)
docker run --rm "${common[@]}" -e AQA_PROFILE=production -e AQA_DATABASE_URL -e AQA_ADMIN_PASSWORD \
    "${API_IMAGE:-aqa-v2-api:enterprise}" python -c '
from aqa.db.seed import ensure_defaults
from aqa.db.session import session_scope
with session_scope() as db:
    ensure_defaults(db)
'
api=$(docker run -d "${common[@]}" -e AQA_PROFILE=production -e AQA_DATABASE_URL -e AQA_ADMIN_PASSWORD \
    -e AQA_PROXY_URL=http://proxy:8790 \
    "${API_IMAGE:-aqa-v2-api:enterprise}")
for ((n=0; n<60; n++)); do
    if docker exec "$api" python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:4810/api/v1/ready')" >/dev/null 2>&1; then break; fi
    sleep 1
done
proxy=$(docker run -d "${common[@]}" --network-alias proxy -e AQA_PROXY_HOST=0.0.0.0 \
    -e AQA_DATABASE_URL "${PROXY_IMAGE:-aqa-v2-provider-proxy:enterprise}")
# 两个独立 Worker 竞争同一批任务，验证数据库租约可防止重复执行。
for role in worker-1 worker-2 scheduler; do
    docker exec -d "$api" sh -c "python -m aqa.coordination.service ${role%-*} >/tmp/$role.log 2>&1"
done
if ! docker exec -i "$api" python - < scripts/smoke_enterprise.py; then
    docker exec "$api" sh -c 'tail -n 20 /tmp/worker-*.log /tmp/scheduler.log' || true
    docker logs --tail 20 "$api"
    exit 1
fi
