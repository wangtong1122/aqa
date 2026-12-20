"""每个测试使用独立 Redis，避免读写开发环境的缓存与任务事件。"""

import fakeredis
import pytest

from aqa.coordination import redis_client


@pytest.fixture(autouse=True)
def isolated_redis(monkeypatch):
    monkeypatch.delenv("AQA_REDIS_CLUSTER_NODES", raising=False)
    monkeypatch.setenv("AQA_REDIS_HOST", "127.0.0.1")
    monkeypatch.setenv("AQA_REDIS_PORT", "6379")
    monkeypatch.setenv("AQA_REDIS_PASSWORD", "test-password")
    monkeypatch.setenv("AQA_REDIS_TIMEOUT", "3s")
    monkeypatch.setenv("AQA_PREFIX", "aqa_unit")
    monkeypatch.setattr(redis_client, "Redis", lambda **kwargs: fakeredis.FakeRedis(protocol=2))
    redis_client.cache.cache_clear()
    yield
    redis_client.cache.cache_clear()
