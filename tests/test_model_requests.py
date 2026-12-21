from datetime import UTC, datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from aqa.api.routers.cockpit_evolution import _aggregate_usage
from aqa.db.tables import ModelRequestRow


def test_model_usage_counts_requests_and_isolates_projects():
    engine = create_engine("sqlite://")
    ModelRequestRow.__table__.create(engine)
    with Session(engine) as db:
        assert _aggregate_usage(db) == {"requests": 0, "input_tokens": 0, "output_tokens": 0, "by_model": {}}
        for i, (project, model, outcome) in enumerate(
            [("a", "x", "completed"), ("a", "x", "failed"), ("b", "x", "cancelled"), ("", "y", "completed")],
            1,
        ):
            db.add(
                ModelRequestRow(
                    request_id=str(i),
                    project_id=project,
                    task_id="task",
                    workflow="case_design",
                    model_alias=model,
                    provider="local",
                    upstream_model="upstream",
                    endpoint="messages",
                    stream=False,
                    status=200,
                    outcome=outcome,
                    duration_ms=10,
                    input_tokens=i,
                    output_tokens=2 * i,
                    created_at=datetime.now(UTC),
                )
            )

        assert _aggregate_usage(db, "a") == {
            "requests": 2,
            "input_tokens": 3,
            "output_tokens": 6,
            "by_model": {"x": {"requests": 2, "input_tokens": 3, "output_tokens": 6}},
        }
        totals = _aggregate_usage(db)
        assert totals["requests"] == 4 and totals["input_tokens"] == 10 and totals["output_tokens"] == 20
        assert totals["by_model"]["x"]["requests"] == 3
        assert totals["by_model"]["y"]["requests"] == 1
