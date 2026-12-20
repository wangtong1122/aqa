"""按业务规则归属分配设计范围，保留全量上下文和跨模块流程。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

CASE_DIMENSIONS = ("functional", "ux", "unit", "security", "integration")


@dataclass(frozen=True)
class DesignGroup:
    modules: tuple[str, ...] = ()
    target: int = 0
    dimensions: tuple[str, ...] = ()

    @property
    def scope(self) -> tuple[str, ...]:
        return self.modules or self.dimensions

    def instructions(self, index: int, groups: list[DesignGroup]) -> str:
        if self.dimensions:
            return (
                f"\n## 测试维度分工 {index}/{len(groups)}\n"
                f"本组只提交以下主维度的用例：{'、'.join(self.dimensions)}。"
                "遵守人工限定的业务范围，以真实业务模块填写 module。"
                "对照完整需求和规则，保留场景所需的跨端断言、上下游前置条件和清理步骤。"
                "跨维度场景按主要测试目的归属，勿将同一场景改换维度重复提交。"
                "浏览器用例比例按所有组汇总计算，各组保留本维度适用的真实交互。\n"
            )
        if not self.modules:
            return ""
        ownership = (
            "本组同时负责跨模块完整链路、公共规则及未分配的页面、需求、接口和风险，核对状态流转、权限和数据一致性。"
            if index == 1
            else "跨组链路由第 1 组负责，保留本组的上下游前置条件和接口边界检查。"
        )
        return (
            f"\n## 业务模块分工 {index}/{len(groups)}\n"
            f"本组负责：{'、'.join(self.modules)}。其他组负责："
            + "、".join(m for g in groups if g is not self for m in g.modules)
            + f"。{ownership}\n"
            "分工只用于划分产出，所有组都要对照完整需求与项目规则，遵守人工限定范围。"
            "逐条填写真实 module 和 rule_codes，勿重复其他组的场景，不得为凑数降低断言质量。\n"
        )


def plan_dimension_groups(dimensions: list[str], target: int, concurrency: int) -> list[DesignGroup]:
    """只在显式选择多路且没有独立模块时使用。保持每个维度的完整性。"""
    selected = list(dict.fromkeys(dimensions))
    count = min(concurrency, len(selected), target or concurrency)
    if count < 2 or not set(selected).issubset(CASE_DIMENSIONS):
        return [DesignGroup(target=target)]
    per_group, extra = divmod(target, count)
    return [
        DesignGroup(dimensions=tuple(selected[i::count]), target=per_group + int(i < extra))
        for i in range(count)
    ]


def plan_groups(
    rules: list[dict[str, Any]],
    *,
    scope: str,
    target: int,
    concurrency: int,
    api_shards: list[dict[str, Any]] | None = None,
) -> list[DesignGroup]:
    """显式限定范围时只拆出点名的模块。目标值为提示，分配后总数不变。"""
    limit = min(concurrency, target) if target > 0 else concurrency
    if limit < 2:
        return [DesignGroup(target=target)]
    weights: dict[str, int] = {}
    scope = scope.casefold()
    names: dict[str, str] = {}
    for rule in rules:
        module = rule["module"].strip()
        if not module or (scope and module.casefold() not in scope and rule["code"].casefold() not in scope):
            continue
        name = names.setdefault(module.casefold(), module)
        weights[name] = weights.get(name, 0) + 1
    if not scope and len(weights) < 2 and api_shards:
        weights = {
            item["module_key"]: item["uncovered_count"]
            for item in api_shards
            if item["module_key"] != "misc_other" and item["uncovered_count"] > 0
        }
    if len(weights) < 2:
        return [DesignGroup(target=target)]

    # 同一模块不能拆开。按规则数或未覆盖接口数平衡工作量，最轻的一组兼顾跨模块。
    buckets: list[list[str]] = [[] for _ in range(min(limit, len(weights)))]
    loads = [0] * len(buckets)
    for module in sorted(weights, key=lambda m: (-weights[m], m)):
        i = loads.index(min(loads))
        buckets[i].append(module)
        loads[i] += weights[module]
    buckets.sort(key=lambda group: sum(weights[m] for m in group))
    per_group, extra = divmod(target, len(buckets))
    return [DesignGroup(tuple(group), per_group + int(i < extra)) for i, group in enumerate(buckets)]
