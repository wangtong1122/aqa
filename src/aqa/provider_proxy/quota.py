"""和旧代理共享 Redis 键及租期，滚动升级时按模型统一计数。"""

from aqa.coordination.redis_client import cache, key

_ACQUIRE = """
local ts = redis.call('TIME')
local now = ts[1]*1000 + math.floor(ts[2]/1000)
redis.call('ZREMRANGEBYSCORE',KEYS[1],'-inf',now)
if redis.call('ZCARD',KEYS[1]) >= tonumber(ARGV[1]) then return 0 end
redis.call('ZADD',KEYS[1],now+tonumber(ARGV[2]),ARGV[3])
redis.call('PEXPIRE',KEYS[1],ARGV[2])
return 1
"""


def reserve(alias: str, request_id: str, limits: dict, timeout_ms: int) -> bool:
    limit = limits.get(alias, limits.get("*", 8))
    return cache().eval(_ACQUIRE, 1, key("inflight:" + alias), limit, timeout_ms + 5000, request_id) == 1


def release(alias: str, request_id: str):
    cache().zrem(key("inflight:" + alias), request_id)
