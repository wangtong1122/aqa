"""测试运行时：生成的 pytest 脚本只依赖这里暴露的 API。

    from aqa.runtime import check, check_ui

    TEST_POINT_ID = "TP-FINOPS-0001"

    def test_xxx(api, page_as, db, aqa):
        r = api("pm_lin").get("/company-api/finops/person-rate/list")
        check("E1", r.status_code, "==", 403)

凭证、只读守卫、证据采集、出口白名单都在运行时内部完成，脚本（以及写脚本的 Agent）看不到明文凭证。
"""

from aqa.runtime.checks import check, check_ui
from aqa.runtime.race import race_burst

__all__ = ["check", "check_ui", "race_burst"]
