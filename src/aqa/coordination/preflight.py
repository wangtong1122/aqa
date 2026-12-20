"""发布前验证平台密钥、MySQL 版本和 Redis 所需权限，不修改业务数据。"""

import base64
import os
from uuid import uuid4

from alembic.script import ScriptDirectory
from sqlalchemy import text

from aqa.coordination.events import signal, wait_for_change
from aqa.coordination.redis_client import cache, key
from aqa.db.session import _alembic_config, database_url, get_engine


def check_redis() -> None:
    client = cache()
    client.ping()
    probe = f"preflight:{uuid4().hex}"
    stream = key("task:" + probe)
    index = key("source:v1:" + probe)
    limit = key("inflight:" + probe)
    try:
        signal("task:" + probe)
        if wait_for_change(probe, "0-0") == "0-0":
            raise SystemExit("Redis Stream 读写检查失败")
        client.set(index, "ok", ex=60)
        if client.get(index) != b"ok":
            raise SystemExit("Redis 索引读写检查失败")
        client.eval(
            "redis.call('TIME'); redis.call('ZADD',KEYS[1],1,'probe'); "
            "redis.call('PEXPIRE',KEYS[1],60000); redis.call('ZREMRANGEBYSCORE',KEYS[1],0,0); "
            "return redis.call('ZCARD',KEYS[1])",
            1,
            limit,
        )
        if not client.zrem(limit, "probe"):
            raise SystemExit("Redis 模型限流检查失败")
    finally:
        # Cluster 中每个键可能分属不同槽。
        for name in (stream, index, limit):
            client.delete(name)


def main() -> None:
    for name in (
        "AQA_DATABASE_PASSWORD",
        "AQA_REDIS_PASSWORD",
        "AQA_SECRET_KEY",
        "AQA_TASK_TOKEN_SECRET",
        "AQA_JWT_SECRET",
    ):
        value = os.getenv(name, "").strip()
        if not value or "REPLACE_" in value or (name.endswith("SECRET") and len(value) < 32):
            raise SystemExit(f"请核对 Secret 中的 {name}")
    if len(base64.b64decode(os.environ["AQA_SECRET_KEY"], validate=True)) != 32:
        raise SystemExit("AQA_SECRET_KEY 解码后需为 32 字节")
    url = database_url()
    if not url.startswith("mysql+pymysql://"):
        raise SystemExit("需要 MySQL 平台库")
    head = ScriptDirectory.from_config(_alembic_config(url)).get_current_head()
    with get_engine().connect() as conn:
        current = conn.scalar(text("SELECT version_num FROM alembic_version"))
        if current != head:
            raise SystemExit(f"数据库当前版本 {current}，镜像要求 {head}，请联系 DBA")
    print("数据库版本核验通过", head)
    check_redis()
    print("Redis 事件、缓存和模型限流检查通过")


if __name__ == "__main__":
    main()
