"""评审完成后的用例锁定与清单同步，由工作流控制事务。"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.db.repositories.cases import review_candidates
from aqa.db.tables import RunManifestItemRow
from aqa.quality_gates import compute_expected_hash, effective_expected_hash
from aqa.workflows.runtime_bridge import _case_to_test_point, expectation_hash


@dataclass
class LockResult:
    approved: int = 0
    unapproved: list[str] = field(default_factory=list)
    warnings: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


def lock_reviewed_cases(
    db: Session,
    project_id: str,
    version_id: str,
    manifest_id: str | None,
    candidate_ids: list[str],
    review: dict[str, Any],
    created_by: str,
) -> LockResult:
    """仅锁定显式通过或已修订且预期未变的用例。新补充的条目仍需评审。"""
    result = LockResult()
    if not candidate_ids:
        return result
    eligible_ids = (
        {str(x) for x in review.get("passed_case_ids") or [] if x}
        | {str(x) for x in review.get("revised_case_ids") or [] if x}
    ) - {str(x) for x in review.get("supplemented_case_ids") or [] if x}
    reviewed_hashes = {str(k): str(v) for k, v in (review.get("reviewed_hashes") or {}).items() if v}
    now = datetime.now(UTC)
    to_lock = db.scalars(review_candidates(project_id, version_id, candidate_ids)).all()
    m_items_by_case: dict[str, list[RunManifestItemRow]] = defaultdict(list)
    if manifest_id:
        for mit in db.scalars(
            select(RunManifestItemRow).where(
                RunManifestItemRow.manifest_id == manifest_id,
                RunManifestItemRow.test_case_id.in_(candidate_ids),
            )
        ).all():
            m_items_by_case[mit.test_case_id].append(mit)

    for tc in to_lock:
        if tc.id not in eligible_ids:
            if tc.status == "draft":
                tc.status = "in_review"
            result.unapproved.append(tc.id)
            continue
        try:
            tp_lock = _case_to_test_point(tc)
            norm_exps_lock = [e.model_dump(mode="json") for e in tp_lock.expectations]
        except Exception as exc:  # noqa: BLE001
            result.warnings.append(
                (
                    f"无法锁定，已跳过用例 {getattr(tc, 'code', '') or getattr(tc, 'id', '')}：{type(exc).__name__}: {exc}",
                    {
                        "case_id": getattr(tc, "id", None),
                        "case_code": getattr(tc, "code", ""),
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                )
            )
            if tc.status == "draft":
                tc.status = "in_review"
            result.unapproved.append(tc.id)
            continue
        if not norm_exps_lock:
            if tc.status == "draft":
                tc.status = "in_review"
            result.unapproved.append(tc.id)
            continue
        # 规范化可能补齐默认字段。兼容原始和规范化两种预期的摘要，避免格式差异阻止锁定。
        if tc.id in reviewed_hashes:
            rv_h = reviewed_hashes[tc.id]
            if rv_h not in (
                compute_expected_hash(norm_exps_lock),
                compute_expected_hash(tc.expectations),
                expectation_hash(norm_exps_lock),
            ):
                result.warnings.append(
                    (
                        f"用例 {tc.code} 预期内容在评审后发生变化，已阻止自动锁定",
                        {"case_id": tc.id, "case_code": tc.code},
                    )
                )
                if tc.status == "draft":
                    tc.status = "in_review"
                result.unapproved.append(tc.id)
                continue
        tc.expectations = norm_exps_lock
        tc.status = "approved"
        tc.locked_hash = expectation_hash(norm_exps_lock)
        tc.reviewed_by = created_by
        tc.reviewed_at = now
        if tc.priority in ("P0", "P1"):
            tc.in_regression = True
        result.approved += 1
        # 同一用例可对应多个参数项。全部同步到本次锁定的版本，避免执行时部分参数仍引用旧预期。
        for mit in m_items_by_case.get(tc.id) or []:
            mit.case_status = "approved"
            mit.expected_hash = effective_expected_hash(tc)
            mit.test_case_version = int(tc.version or 1)
    return result
