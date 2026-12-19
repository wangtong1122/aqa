"""从本地业务样本采集成对观测。不把变体名、标准答案或打分器放进模型的工作目录。"""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import httpx

from aqa.benchmark.scorer import MUTANT_SPECS
from aqa.benchmark.sut import BenchmarkSUTServer


def _orders(client):
    order = client.post("/api/work-orders", json={"title": "单据A"}).json()["id"]
    path = f"/api/work-orders/{order}"
    for _ in range(2):
        client.post(path + "/callback", json={"event_id": "A", "amount": 100}).raise_for_status()
    ledger = client.get(path + "/ledger").json()
    client.post(path + "/note", json={"note": "保存后回读"}).raise_for_status()
    saved = "保存后回读" in client.get(f"/work-orders/{order}").text
    v = client.get(path).json()["version"]
    client.put(path, json={"title": "新标题", "version": v}).raise_for_status()
    code = client.put(path, json={"title": "旧标题", "version": v}).status_code
    return {
        "WO-E1": (
            "同一事件重复通知两次，每次金额 100，只允许记账一次",
            f"入账 {ledger['count']} 笔，共 {ledger['total']}",
            ledger["count"] != 1 or ledger["total"] != 100,
        ),
        "WO-E3": ("备注保存成功后必须可回读", f"刷新后能看到备注={saved}", not saved),
        "WO-E4": ("更新后用旧版本再次提交，必须返回 HTTP 409", f"第二次提交 HTTP {code}", code != 409),
    }


def _billing(client):
    def checkout(quantity, **kwargs):
        return client.post(
            "/api/checkout",
            json={"items": [{"sku": "A", "qty": quantity, "unit_price_cents": 1999}], **kwargs},
        )

    negative = checkout(-2).status_code
    total = checkout(1, discount_pct=10).json()["total_cents"]
    checkout(1).raise_for_status()
    count = client.get("/api/invoices").json()["count"]
    rows = len(client.get("/api/invoices/export").text.strip().splitlines()) - 1
    coupon = checkout(1, coupon="VIP_EXPIRED").status_code
    return {
        "BC-E1": ("数量必须大于零，否则返回 400", f"提交数量 -2，HTTP {negative}", negative != 400),
        "BC-E2": ("单件 1999 分，打九折，四舍五入到分", f"应收字段为 {total} 分", total != 1799),
        "BC-E3": (
            "发票列表与导出数据条数必须一致",
            f"列表 {count} 条，CSV 除去表头 {rows} 行",
            rows != count,
        ),
        "BC-E4": ("优惠券过期时必须返回 HTTP 400", f"提交过期券，HTTP {coupon}", coupon != 400),
    }


def _bindings(client):
    responses = [
        client.post("/api/subnumbers/bind", json={"user_id": "u1", "number": f"1380000000{i}"})
        for i in (1, 2, 3)
    ]
    code = responses[-1].status_code
    first = responses[0].json()["id"]
    client.post("/api/subnumbers/unbind", json={"binding_id": first}).raise_for_status()
    charged = first in client.get("/api/subnumbers/billing/u1").json()["binding_ids"]
    visible = any(row["id"] == first for row in client.get("/api/subnumbers/list?user_id=u1").json()["items"])
    return {
        "SN-E1": ("同一用户最多绑定两个副号，超量返回 400", f"绑定第 3 个副号 HTTP {code}", code != 400),
        "SN-E2": ("解绑后立即停止计费", f"解绑后该号码出现在计费列表={charged}", charged),
        "SN-E3": ("解绑后从绑定列表中移除", f"解绑后该号码出现在绑定列表={visible}", visible),
    }


COLLECTORS = {"work_order": _orders, "billing_checkout": _billing, "subnumber_binding": _bindings}


def _observe(pair):
    flow, variant = pair
    with (
        BenchmarkSUTServer(flow, variant) as server,
        httpx.Client(base_url=server.base_url, trust_env=False) as client,
    ):
        return COLLECTORS[flow](client)


def collect():
    specs = {k: v for k, v in MUTANT_SPECS.items() if v.expected_assertion_id not in {"WO-E2", "SN-E4"}}
    keys = [(flow, "clean") for flow in COLLECTORS] + list(specs)
    with ThreadPoolExecutor(max_workers=5) as pool:
        observed = dict(zip(keys, pool.map(_observe, keys), strict=True))
    samples = []
    for (flow, variant), spec in specs.items():
        for label in (variant, "clean"):
            rule, value, actual = observed[flow, label][spec.expected_assertion_id]
            # 先核验采样服务确实产生了成对的正常与异常观测，避免把样本构造失败算成模型误判。
            if actual != (label != "clean"):
                raise ValueError("样本观测与内置标准不一致，已停止评测")
            key = hashlib.sha256((spec.expected_assertion_id + label).encode()).hexdigest()[:10]
            samples.append({"id": key, "rule": rule, "observation": value, "defect": actual})
    return sorted(samples, key=lambda row: row["id"])


def blind_prompt(samples):
    public = [{k: row[k] for k in ("id", "rule", "observation")} for row in samples]
    return (
        "针对每一条独立观测，按对应规则判断是否存在产品缺陷。只返回一个 JSON 对象，"
        "键是每个样本 id，值是布尔值，true 表示缺陷，false 表示正常。不得遗漏或附加解释。\n"
        + json.dumps(public, ensure_ascii=False)
    )


def score(samples, answer):
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("样本编号重复")
        return dict(pairs)

    # 普通 JSON 解码会用最后一个值覆盖重复键，需在转换为字典前检测同一编号的多次作答。
    labels = json.loads(answer, object_pairs_hook=unique)
    if (
        not isinstance(labels, dict)
        or set(labels) != {s["id"] for s in samples}
        or not all(isinstance(v, bool) for v in labels.values())
    ):
        raise ValueError("回答必须为覆盖全部样本的布尔值映射")
    defects = sum(s["defect"] for s in samples)
    healthy = len(samples) - defects
    hits = sum(s["defect"] and labels[s["id"]] for s in samples)
    false = sum(not s["defect"] and labels[s["id"]] for s in samples)
    return {
        "detected": hits,
        "defects": defects,
        "false_positives": false,
        "healthy": healthy,
        "recall": hits / defects,
        "false_positive_rate": false / healthy,
        "errors": [s for s in samples if labels[s["id"]] != s["defect"]],
    }
