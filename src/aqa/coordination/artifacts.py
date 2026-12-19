"""只缓存不可变源码索引。新上传总会生成新 ID，删除时由数据库授权先阻断读取。"""

import json
from pathlib import Path

import redis

from aqa.coordination.events import cache, key


def read_index(folder: Path, name: str):
    client = cache()
    path = folder / name
    if client is None:
        return json.loads(path.read_bytes())
    identity = key(f"source:v1:{folder.name}:{name}")
    try:
        data = client.get(identity)
        if data is not None:
            return json.loads(data)
    except (redis.RedisError, ValueError):
        pass
    # 缓存不可用或内容损坏时以磁盘文件为准。大索引仍可读取，只跳过缓存写入。
    raw = path.read_bytes()
    result = json.loads(raw)
    if len(raw) <= 512 * 1024:
        try:
            client.set(identity, raw, ex=86400)
        except redis.RedisError:
            pass
    return result
