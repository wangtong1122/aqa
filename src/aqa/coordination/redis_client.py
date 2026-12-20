"""API、Worker 和任务沙箱共用的 Redis 连接与键空间。"""

import os
import re
from functools import lru_cache

from redis import Redis, RedisCluster
from redis.backoff import NoBackoff
from redis.cluster import ClusterNode
from redis.retry import Retry


def key(suffix: str) -> str:
    return f"{os.environ['AQA_PREFIX']}:{suffix}"


def redis_environment() -> dict[str, str]:
    """只向沙箱传递所用连接模式的字段。集群节点使用逗号分隔的 host:port。"""
    names = ["AQA_REDIS_PASSWORD", "AQA_PREFIX"]
    if os.getenv("AQA_REDIS_CLUSTER_NODES", "").strip():
        if os.getenv("AQA_REDIS_HOST") or os.getenv("AQA_REDIS_PORT"):
            raise ValueError("AQA_REDIS_CLUSTER_NODES 与单入口 HOST、PORT 不能同时配置")
        names.append("AQA_REDIS_CLUSTER_NODES")
    else:
        names.extend(("AQA_REDIS_HOST", "AQA_REDIS_PORT"))
    for name in names:
        if not os.getenv(name, "").strip():
            raise ValueError(f"缺少 {name}")
    timeout = os.getenv("AQA_REDIS_TIMEOUT", "3s")
    if not re.fullmatch(r"[1-9][0-9]*s", timeout):
        raise ValueError("AQA_REDIS_TIMEOUT 应为正整数秒，例如 3s")
    env = {name: os.environ[name] for name in names} | {"AQA_REDIS_TIMEOUT": timeout}
    _endpoints(env)
    return env


def _endpoints(env: dict[str, str]) -> list[tuple[str, int]]:
    if nodes := env.get("AQA_REDIS_CLUSTER_NODES"):
        pairs = [entry.strip().rpartition(":")[::2] for entry in nodes.split(",")]
    else:
        pairs = [(env["AQA_REDIS_HOST"], env["AQA_REDIS_PORT"])]
    endpoints = []
    for host, port in pairs:
        if not host or re.search(r"[\s/@]", host) or not port.isdecimal() or not 1 <= int(port) <= 65535:
            raise ValueError("Redis 需要有效的 host:port")
        endpoints.append((host.strip("[]"), int(port)))
    return endpoints


@lru_cache(maxsize=1)
def cache() -> Redis | RedisCluster:
    env = redis_environment()
    timeout = int(env["AQA_REDIS_TIMEOUT"][:-1])
    options = {
        "password": env["AQA_REDIS_PASSWORD"],
        "socket_connect_timeout": timeout,
        "socket_timeout": timeout,
        "retry": Retry(NoBackoff(), 0),
        "protocol": 2,
    }
    endpoints = _endpoints(env)
    if "AQA_REDIS_CLUSTER_NODES" in env:
        return RedisCluster(startup_nodes=[ClusterNode(*address) for address in endpoints], **options)
    host, port = endpoints[0]
    return Redis(host=host, port=port, **options)
