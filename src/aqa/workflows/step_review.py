"""探索复盘。模型说明操作目的，平台独立记录观察；两者都不能替代断言。"""

from typing import Any

INTENT_FIELDS = {
    "purpose": {"type": "string", "description": "一句话说明选择此操作的业务依据，不含输入值或账号"},
    "expected": {"type": "string", "description": "完成后可观察的页面或业务变化，不含敏感数据"},
}


def review_step(current: dict, previous: dict | None, intent: dict[str, Any]) -> dict:
    """仅依据本步已落盘信号归类。页面变化不等价于业务成功，重复状态也可能符合预期。"""
    signals = {
        "控制台": "console_errors",
        "请求": "failed_requests",
        "业务": "business_errors",
        "页面": "ui_anomalies",
    }
    anomalies = [f"{label}异常 {len(current[key])} 项" for label, key in signals.items() if current.get(key)]
    # 异常优先于页面变化。即使点击后已跳转，也不能让地址变化掩盖同一步出现的请求失败。
    if anomalies:
        observation = "、".join(anomalies)
        advice = "核对截图与请求结果，确认能否复现，再判断是否为产品缺陷"
    elif not previous:
        observation = "已记录初始页面"
        advice = "核对入口和角色"
    elif current.get("url") != previous.get("url"):
        observation = "页面地址已变化"
        advice = "核对目标页面与业务数据"
    elif current.get("state_hash") and current.get("state_hash") != previous.get("state_hash"):
        observation = "页面状态已变化"
        advice = "核对变化内容是否符合预期"
    else:
        observation = "未观察到明确的页面变化"
        advice = "检查异步结果或补充业务断言，避免重复提交"

    return {
        **{key: str(intent.get(key) or "").strip()[:180] for key in INTENT_FIELDS},
        "observation": observation,
        "advice": advice,
        "has_anomaly": bool(anomalies),
    }
