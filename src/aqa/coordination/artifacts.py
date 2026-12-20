"""只缓存不可变源码索引。新上传总会生成新 ID，删除时由数据库授权先阻断读取。"""

import json
import os
from pathlib import Path

from aqa.coordination.redis_client import cache, key


def read_index(folder: Path, name: str):
    path = folder / name
    if os.getenv("AQA_SANDBOX") == "1":
        return json.loads(path.read_bytes())
    client = cache()
    identity = key(f"source:v1:{folder.name}:{name}")
    data = client.get(identity)
    if data is not None:
        try:
            return json.loads(data)
        except ValueError:
            client.delete(identity)
    # 首次读取或内容损坏时从不可变快照填充缓存，大索引只读不写。
    raw = path.read_bytes()
    result = json.loads(raw)
    if len(raw) <= 512 * 1024:
        client.set(identity, raw, ex=86400)
    return result
