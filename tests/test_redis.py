"""Redis 是必需依赖。缓存和唤醒失败时不能切换到无 Redis 的执行路径。"""

from unittest.mock import Mock

import pytest
from redis import ConnectionError
from sqlalchemy.engine import make_url

from aqa.coordination import redis_client, service
from aqa.coordination.artifacts import read_index
from aqa.coordination.events import signal, wait_for_change
from aqa.coordination.redis_client import cache, key, redis_environment
from aqa.db.session import database_url
from aqa.sandbox_driver.base import SandboxConfig, TaskLaunchSpec
from aqa.sandbox_driver.k8s_driver import KubernetesSandboxDriver


def test_database_fields_and_cluster_reach_job(monkeypatch):
    database = {
        "AQA_DATABASE_HOST": "mysql",
        "AQA_DATABASE_PORT": "3312",
        "AQA_DATABASE_USERNAME": "test",
        "AQA_DATABASE_NAME": "aqa_test",
        "AQA_DATABASE_PASSWORD": "x@%2F/:# ",
    }
    for name, value in database.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("AQA_DATABASE_URL", "mysql://retired@old/db")
    url = make_url(database_url())
    assert url.password == database["AQA_DATABASE_PASSWORD"]
    assert (url.host, url.port, url.username, url.database) == ("mysql", 3312, "test", "aqa_test")

    nodes = "redis-a:7001, redis-b:7002,redis-c:7003"
    monkeypatch.setenv("AQA_REDIS_CLUSTER_NODES", nodes)
    with pytest.raises(ValueError, match="同时配置"):
        redis_environment()
    monkeypatch.delenv("AQA_REDIS_HOST")
    monkeypatch.delenv("AQA_REDIS_PORT")
    cluster = Mock()
    monkeypatch.setattr(redis_client, "RedisCluster", cluster)
    cache()
    args = cluster.call_args.kwargs
    assert args["password"] == "test-password" and args["socket_timeout"] == 3
    assert [(n.host, n.port) for n in args["startup_nodes"]] == [
        ("redis-a", 7001),
        ("redis-b", 7002),
        ("redis-c", 7003),
    ]
    spec = TaskLaunchSpec(task_id="one", project_id="orders", workflow="exploration")
    secret = KubernetesSandboxDriver(SandboxConfig(mode="kubernetes")).build_secret_manifest(spec, "job")
    data = secret["stringData"]
    assert database.items() <= data.items()
    assert "AQA_DATABASE_URL" not in data and "AQA_REDIS_HOST" not in data
    assert data["AQA_REDIS_CLUSTER_NODES"] == nodes
    assert data["AQA_REDIS_PASSWORD"] == args["password"]
    assert data["AQA_PREFIX"] == "aqa_unit"


@pytest.mark.parametrize("name", ["AQA_REDIS_HOST", "AQA_REDIS_PORT", "AQA_REDIS_PASSWORD", "AQA_PREFIX"])
def test_missing_redis_config_fails(monkeypatch, name):
    monkeypatch.delenv(name)
    with pytest.raises(ValueError, match=name):
        cache()


def test_stream_and_immutable_source_index(tmp_path):
    signal("task:one")
    stream = key("task:one")
    assert wait_for_change("one", "0-0") == cache().xrange(stream)[0][0]
    assert 0 < cache().ttl(stream) <= 3600

    path = tmp_path / "index.json"
    path.write_text('{"version": 1}')
    assert read_index(tmp_path, path.name) == {"version": 1}
    identity = key(f"source:v1:{tmp_path.name}:{path.name}")
    assert 0 < cache().ttl(identity) <= 86400
    path.unlink()
    assert read_index(tmp_path, path.name) == {"version": 1}


def test_redis_outage_blocks_claim_stream_and_cache(tmp_path, monkeypatch):
    failed = Mock(side_effect=ConnectionError("offline"))
    for name in ("ping", "xread", "pipeline", "get"):
        monkeypatch.setattr(cache(), name, failed)
    claim = Mock()
    monkeypatch.setattr(service, "due", lambda state: [("one", 1)])
    monkeypatch.setattr(service, "claim", claim)
    with pytest.raises(ConnectionError):
        service.poll_tasks(Mock())
    claim.assert_not_called()
    with pytest.raises(ConnectionError):
        signal("task:one")
    with pytest.raises(ConnectionError):
        wait_for_change("one", "$")
    (tmp_path / "index.json").write_text("[]")
    with pytest.raises(ConnectionError):
        read_index(tmp_path, "index.json")
