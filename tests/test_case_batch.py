from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from aqa.db.case_batch import CaseBatch
from aqa.db.tables import TestCaseRow as Case


def test_case_batch_reads_number_once_and_reuses_pending_rows():
    engine = create_engine("sqlite://")
    Case.__table__.create(engine)
    statements = []
    with Session(engine, autoflush=False) as db:
        for code in ["TP-ORD-9999", "TP-ORD-10000", "TP-ORD-12345-old", "TP-REF-90000"]:
            db.add(Case(project_id="orders", version_id="a", code=code, title=code))
        db.commit()
        event.listen(engine, "before_cursor_execute", lambda _c, _cur, stmt, *_: statements.append(stmt))
        batch = CaseBatch(db, "orders", "ORD")
        rows = [batch.add(version_id="b", title=str(i)) for i in range(15)]
        assert rows[0].code == "TP-ORD-10001"
        assert rows[-1].code == "TP-ORD-10015"
        assert batch.get(rows[2].id) is rows[2]
        db.flush()
        assert len([q for q in statements if q.startswith("SELECT")]) == 1
        assert len([q for q in statements if q.startswith("INSERT")]) == 1
        db.rollback()
        assert CaseBatch(db, "orders", "ORD").add(version_id="b", title="新用例").code == "TP-ORD-10001"
