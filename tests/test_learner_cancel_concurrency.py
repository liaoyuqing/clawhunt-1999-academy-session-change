"""Concurrency case for the learner cancel endpoint.

Two threads cancel the same enrollment at the same instant. The row lock taken by
cancel_enrollment must serialise them, so exactly one refund row is written and the
loser gets the stable ENROLLMENT_ALREADY_CANCELLED / HTTP 409 answer instead of an
IntegrityError turned into a 500.

The row lock is provided by the database, and SQLite has no SELECT ... FOR UPDATE,
so this case only proves something on PostgreSQL; it is skipped on the default
temporary SQLite backend and runs for real under ACAD_DATABASE_URL.
"""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from acad.db import make_session_factory
from acad.models import EntitlementRefund
from acad.services.learner_cancel import CancelRejected, cancel_enrollment
from tests.conftest import T0, add_enrollment, make_session_row


def test_ac3_concurrent_learner_cancel_yields_one_refund(engine, db, activity, notifier, settings):
    if engine.dialect.name != "postgresql":
        pytest.skip("row locks are a PostgreSQL behaviour; SQLite has no SELECT ... FOR UPDATE")

    session = make_session_row(db, start=T0, cancel_deadline_hours=24)
    enrollment = add_enrollment(db, session, paid_fen=6800)
    learner_id, session_id = enrollment.learner_id, session.id
    db.commit()

    # Two days before the start time, so the regular 24 h deadline has not passed yet
    # and the outcome is decided by the lock, not by the deadline rule.
    cancel_at = T0 - timedelta(days=2)

    factory = make_session_factory(engine)
    outcomes: list[str] = []
    errors: list[str] = []
    barrier = threading.Barrier(2)

    def cancel() -> None:
        worker = factory()
        try:
            barrier.wait(timeout=30)
            result = cancel_enrollment(worker, learner_id=learner_id, session_id=session_id, now=cancel_at)
            worker.commit()
            outcomes.append("ok" if result.refund_written else "no_refund")
        except CancelRejected as exc:
            worker.rollback()
            errors.append(f"{exc.code}/{exc.http_status}")
        except Exception as exc:  # any other exception is exactly the 500 this test rules out
            worker.rollback()
            errors.append(type(exc).__name__ + ": " + str(exc))
        finally:
            worker.close()

    threads = [threading.Thread(target=cancel) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
        assert not t.is_alive(), "a cancel thread did not finish"

    assert sorted(outcomes) == ["ok"], f"expected exactly one successful cancel, got outcomes={outcomes}"
    assert errors == ["ENROLLMENT_ALREADY_CANCELLED/409"], f"loser must be a stable 409, got {errors}"

    db.expire_all()
    refunds = db.execute(
        select(func.count()).select_from(EntitlementRefund).where(EntitlementRefund.learner_id == learner_id)
    ).scalar()
    assert refunds == 1
