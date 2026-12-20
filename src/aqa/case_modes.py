"""用例的检查点类型、回归方式与脚本分流。"""

from typing import Any, Literal, get_args

from aqa.db.tables import TestCaseRow
from aqa.models import CheckKind

CHECK_KINDS = get_args(CheckKind)


def regression_kind(kinds: list[str] | None, expectations: list[dict] | None, dimension: str | None) -> Literal["ui", "api"]:
    """同一用例有多种核验方式时，页面操作仍必须在浏览器中执行。"""
    # 维度仅用作缺少执行类型时的兜底，UX 维度也可能只核验接口数据。
    if (not kinds and dimension == "ux") or any(str(k).strip().lower() == "ui" for k in kinds or []):
        return "ui"
    if any(isinstance(e, dict) and e.get("check") == "ui" for e in expectations or []):
        return "ui"
    return "api"


def requires_browser(case: TestCaseRow) -> bool:
    # 兼容历史数据中标成 api 的混合用例，也尊重手动指定的页面回归。
    return case.regression_kind == "ui" or regression_kind(case.kinds, case.expectations, case.dimension) == "ui"


def check_errors(raw: dict[str, Any], path: str) -> list[str]:
    """在 AI 写入前校验，避免旧数据的容错逻辑将描述性 check 静默转换成 api。"""
    items = raw.get("expectations")
    if not isinstance(items, list) or not items:
        return [f"{path}.expectations 不能为空"]
    errors = [
        f"{path}.expectations[{i}].check 必须是 {' / '.join(CHECK_KINDS)}，检查内容请写在 text 中"
        for i, item in enumerate(items)
        if not isinstance(item, dict) or item.get("check") not in CHECK_KINDS
    ]
    if (
        not errors
        and regression_kind(raw.get("kinds"), [], raw.get("dimension")) == "ui"
        and not any(e["check"] == "ui" for e in items)
    ):
        errors.append(f"{path} 涉及页面操作，请为页面结果提供 check=ui 的检查点")
    return errors
