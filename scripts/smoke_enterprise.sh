#!/usr/bin/env bash
# 在一次性内网验证发布包的建库 SQL、API、调度与消费。无宿主端口，不使用公司服务。
set -euo pipefail
cd "$(dirname "$0")/.."
sql="${1:?请传入发布目录中的 init.sql}"
test -s "$sql" || { echo "找不到建库脚本 $sql" >&2; exit 1; }
network="aqa-smoke-$(openssl rand -hex 6)"
cleanup() {
    for id in "${api:-}" "${proxy:-}" "${mq:-}" "${redis:-}" "${db:-}"; do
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
redis=$(docker run -d --network "$network" --network-alias redis redis:7.4.9-alpine)
mq=$(docker run -d --network "$network" --network-alias mq \
    -e JAVA_OPT_EXT='-Xms256m -Xmx384m -Xmn96m -XX:MaxDirectMemorySize=256m -XX:ActiveProcessorCount=2' \
    apache/rocketmq:5.3.2 sh -c 'sh mqnamesrv >/tmp/namesrv.log 2>&1 & sleep 4; sh mqbroker -n 127.0.0.1:9876 --enable-proxy')

for ((n=0; n<80; n++)); do
    if docker exec "$db" sh -c 'MYSQL_PWD=$MYSQL_PASSWORD mysql --protocol tcp -h127.0.0.1 -uaqa aqa -e "select 1"' >/dev/null 2>&1; then break; fi
    sleep 1
done
docker exec -i "$db" sh -c 'MYSQL_PWD=$MYSQL_PASSWORD mysql -uaqa aqa' < "$sql"
# mqadmin 在 Broker 尚未注册时也可能返回 0，须确认写入结果。
docker exec "$mq" sh -ec '
    for topic in SOURCE ANALYSIS AGENT EXECUTION REPORT NOTIFICATION; do
        tries=0
        until sh mqadmin updateTopic -n 127.0.0.1:9876 -c DefaultCluster -t "AQA_DEV_$topic" -r 1 -w 1 | grep "create topic to .* success"; do
            tries=$((tries+1))
            if [ "$tries" -ge 5 ]; then exit 1; fi
            sleep 2
        done
    done'

common=(--network "$network" --read-only --tmpfs "/data:uid=10000,gid=10000" --tmpfs /tmp
    -e AQA_TASK_TOKEN_SECRET -e AQA_SECRET_KEY)
proxy=$(docker run -d "${common[@]}" --network-alias proxy -e AQA_PROXY_HOST=0.0.0.0 \
    -v "$PWD/config/models.example.yaml:/etc/aqa/models.yaml:ro" "${PROXY_IMAGE:-aqa-v2-provider-proxy:enterprise}")
api=$(docker run -d "${common[@]}" -e AQA_PROFILE=production -e AQA_DATABASE_URL -e AQA_ADMIN_PASSWORD \
    -e AQA_PROXY_URL=http://proxy:8790 -v "$PWD/config/models.example.yaml:/opt/aqa/config/models.yaml:ro" \
    -e AQA_REDIS_URL=redis://redis:6379/0 -e AQA_QUEUE=rocketmq -e AQA_PREFIX=AQA_DEV -e AQA_MQ_ENDPOINT=mq:8081 \
    "${API_IMAGE:-aqa-v2-api:enterprise}")
for role in worker scheduler; do
    docker exec -d "$api" sh -c "python -m aqa.coordination.service $role >/tmp/$role.log 2>&1"
done
if ! docker exec -i "$api" python - < scripts/smoke_enterprise.py; then
    docker exec "$api" sh -c 'tail -n 20 /tmp/worker.log /tmp/scheduler.log' || true
    docker logs --tail 20 "$api"
    exit 1
fi
