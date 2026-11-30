"""Acceptance 4: cancelling a 500 enrollment session must finish within 60 seconds.

The timing is measured around one handle_event call on a real database connection
with 500 enrollments (300 of them having consumed an entitlement). The measured
value is printed and also written to docs/checks/perf-500.log by
tools/run_perf.py, which is the log quoted in ac-evidence.log.

Correctness is asserted alongside speed: exactly 300 refunds, 500 enrolments
cancelled, 500 inbox notifications, and a bounded number of SQL statements, so the
speed cannot come from skipping work (no N+1 fan-out).

Fixtures seed with executemany inserts (add_enrollments_bulk): the seeding is not
what is being measured, and per-row flushing would dominate the wall clock on a
networked PostgreSQL.
"""

from __future__ import annotations

import time

import pytest
from sqlalchemy import event, func, select

from acad.consumers.academy_session_change import handle_event
from acad.models import AcademyEnrollment, EntitlementRefund, NotificationLog, ProcessedEvent
from tests.conftest import add_enrollments_bulk, envelope, make_session_row

PAID = 300
UNPAID = 200
BUDGET_SECONDS = 60.0


def measure(db, fn):
    """Run fn() and return (result, elapsed_seconds, sql_statement_count)."""
    stmt_count = {"n": 0}

    def _count(*_a, **_k):
        stmt_count["n"] += 1

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", _count)
    started = time.perf_counter()
    try:
        result = fn()
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    return result, time.perf_counter() - started, stmt_count["n"]


@pytest.fixture()
def seeded_500(db):
    session = make_session_row(db)
    add_enrollments_bulk(db, session, paid=PAID, unpaid=UNPAID)
    db.commit()
    return session


def test_ac4_500_enrollments_cancel_within_60s(db, seeded_500, activity, notifier, settings):
    session = seeded_500
    assert db.scalar(select(func.count()).select_from(AcademyEnrollment)) == 500

    result, elapsed, stmts = measure(
        db,
        lambda: handle_event(
            db,
            envelope(session, event_id="evt-ac4-perf-500"),
            activity=activity,
            notifier=notifier,
            settings=settings,
        ),
    )

    print(f"AC4 cancel of 500 enrollments took {elapsed:.3f}s with {stmts} SQL statements")

    assert elapsed <= BUDGET_SECONDS, f"took {elapsed:.3f}s, budget {BUDGET_SECONDS}s"
    assert result.outcome == "processed"

    refunds = db.execute(select(func.count()).select_from(EntitlementRefund)).scalar()
    assert refunds == PAID, f"expected {PAID} refunds, got {refunds}"

    statuses = db.execute(select(AcademyEnrollment.status)).scalars().all()
    assert statuses.count("cancelled") == 500

    assert notifier.count("inbox") == 500
    assert notifier.count("miniprogram_subscription") == PAID // 2
    assert db.scalar(select(func.count()).select_from(NotificationLog)) == 500 + PAID // 2

    # No N+1: the whole fan-out stays in a small, constant number of statements.
    assert stmts <= 40, f"{stmts} SQL statements is too many (N+1 suspect)"

    # The processing budget must not be met by silently dropping the claim record.
    assert db.get(ProcessedEvent, "evt-ac4-perf-500") is not None


def test_ac4_all_unpaid_500_is_fast_and_refunds_nothing(db, activity, notifier, settings):
    session = make_session_row(db)
    add_enrollments_bulk(db, session, paid=0, unpaid=500)
    db.commit()

    _, elapsed, _ = measure(
        db,
        lambda: handle_event(
            db,
            envelope(session, event_id="evt-ac4-perf-unpaid"),
            activity=activity,
            notifier=notifier,
            settings=settings,
        ),
    )

    print(f"AC4 boundary: 500 unpaid enrollments took {elapsed:.3f}s")
    assert elapsed <= BUDGET_SECONDS
    assert db.scalar(select(func.count()).select_from(EntitlementRefund)) == 0
    assert notifier.count("inbox") == 500


def test_ac4_600_enrollments_still_within_budget(db, activity, notifier, settings):
    session = make_session_row(db)
    add_enrollments_bulk(db, session, paid=360, unpaid=240, base_fen=900)
    db.commit()

    _, elapsed, _ = measure(
        db,
        lambda: handle_event(
            db,
            envelope(session, event_id="evt-ac4-perf-600"),
            activity=activity,
            notifier=notifier,
            settings=settings,
        ),
    )

    print(f"AC4 boundary: 600 enrollments took {elapsed:.3f}s")
    assert elapsed <= BUDGET_SECONDS
    assert db.scalar(select(func.count()).select_from(EntitlementRefund)) == 360


def test_ac4_provider_failure_does_not_roll_back_refunds(db, activity, notifier, settings):
    session = make_session_row(db)
    rows = add_enrollments_bulk(db, session, paid=300, unpaid=200, subscribed_every=None, base_fen=2000)
    db.commit()
    # One learner's provider call fails: the refund ledger must stay complete.
    notifier.fail_learners.add(rows[0]["learner_id"])

    result = handle_event(
        db,
        envelope(session, event_id="evt-ac4-perf-fail"),
        activity=activity,
        notifier=notifier,
        settings=settings,
    )

    assert db.scalar(select(func.count()).select_from(EntitlementRefund)) == 300
    assert result.stats["notifications_outstanding"] >= 1
    pending = db.execute(select(NotificationLog).where(NotificationLog.status == "pending_retry")).scalars().all()
    assert len(pending) >= 1
