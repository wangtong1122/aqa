from aqa.workflows.step_review import review_step


def test_observation_differs_from_expectation():
    intent = {"purpose": "选择订单", "expected": "详情出现", "value": "不应保存"}
    prev = {"url": "/orders", "state_hash": "1"}
    review = review_step(prev, prev, intent)
    assert review["purpose"] == "选择订单"
    assert "value" not in review
    assert "未观察" in review["observation"]
    changed = {"url": "/details", "ui_anomalies": [{"type": "layout"}]}
    result = review_step(changed, prev, intent)
    assert result["has_anomaly"] and "页面异常" in result["observation"]
    assert result["expected"] == "详情出现"
