"""Acceptance 2: the same cancel event delivered twice must not notify twice.

Expected: notification send count after the second delivery equals the count after
the first delivery; refund rows are still 20, not 40.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select

from acad.consumers.academy_session_change import handle_event
from acad.models import (
    EntitlementRefund,
    NotificationLog,
    ProcessedEvent,
)
from tests.conftest import add_enrollment, envelope, make_session_row


def _seed(db, n_paid=20, n_unpaid=10):
    session = make_session_row(db)
    for _ in range(n_paid):
        add_enrollment(db, session, paid_fen=5800, subscribed=True)
    for _ in range(n_unpaid):
        add_enrollment(db, session)
    db.commit()
    return session


def test_ac2_same_event_twice_does_not_resend(db, activity, notifier, settings):
    session = _seed(db)
    env = envelope(session, event_id="evt-ac2-dup-1")

    first = handle_event(db, env, activity=activity, notifier=notifier, settings=settings)
    after_first = notifier.count()
    logs_after_first = db.scalar(select(func.count()).select_from(NotificationLog))

    second = handle_event(db, env, activity=activity, notifier=notifier, settings=settings)

    assert first.outcome == "processed"
    assert second.outcome == "duplicated"
    assert notifier.count() == after_first, "notification send count changed on redelivery"
    assert db.scalar(select(func.count()).select_from(NotificationLog)) == logs_after_first
    assert after_first == 50  # 30 inbox + 20 subscription
    assert notifier.count("inbox") == 30
    assert notifier.count("miniprogram_subscription") == 20
    assert db.scalar(select(func.count()).select_from(EntitlementRefund)) == 20
    assert activity.call_count == 1


def test_ac2_five_redeliveries_keep_counts_stable(db, activity, notifier, settings):
    session = _seed(db)
    env = envelope(session, event_id="evt-ac2-dup-5")
    handle_event(db, env, activity=activity, notifier=notifier, settings=settings)
    baseline = notifier.count()

    for _ in range(5):
        r = handle_event(db, env, activity=activity, notifier=notifier, settings=settings)
        assert r.outcome == "duplicated"

    assert notifier.count() == baseline
    assert db.scalar(select(func.count()).select_from(EntitlementRefund)) == 20
    assert db.scalar(select(func.count()).select_from(ProcessedEvent)) == 1


def test_ac2_second_cancel_event_same_session_is_business_idempotent(db, activity, notifier, settings):
    """A different event_id for the same session must refund and notify nothing new."""
    session = _seed(db)
    handle_event(db, envelope(session, event_id="evt-ac2-a"), activity=activity, notifier=notifier, settings=settings)
    baseline = notifier.count()

    r = handle_event(db, envelope(session, event_id="evt-ac2-b"), activity=activity, notifier=notifier, settings=settings)

    assert r.outcome == "processed"
    assert r.stats["skipped_reason"] == "no_active_enrollment"
    assert notifier.count() == baseline
    assert db.scalar(select(func.count()).select_from(EntitlementRefund)) == 20


def test_ac2_processed_event_claim_blocks_side_effects(db, activity, notifier, settings):
    session = _seed(db)
    env = envelope(session, event_id="evt-ac2-claim")
    handle_event(db, env, activity=activity, notifier=notifier, settings=settings)

    claim = db.get(ProcessedEvent, "evt-ac2-claim")
    assert claim is not None and claim.status == "done"
    assert claim.stats_json is not None and "refunds_written" in claim.stats_json

    # A duplicate insert of the same primary key is rejected by the database itself.
    from sqlalchemy import insert
    from sqlalchemy.exc import IntegrityError

    try:
        db.execute(
            insert(ProcessedEvent).values(
                event_id="evt-ac2-claim",
                event_type="academy.session.cancelled",
                session_id=session.id,
                org_id=session.org_id,
                claimed_at=claim.claimed_at,
                status="processing",
            )
        )
    except IntegrityError:
        db.rollback()
    else:
        raise AssertionError("duplicate event claim was accepted")


def test_ac2_refund_unique_index_blocks_double_write(db, activity, notifier, settings):
    from sqlalchemy.exc import IntegrityError

    from acad.models import EntitlementRefund

    session = _seed(db, n_paid=1, n_unpaid=0)
    handle_event(db, envelope(session, event_id="evt-ac2-uq"), activity=activity, notifier=notifier, settings=settings)
    row = db.execute(select(EntitlementRefund)).scalars().one()

    db.add(
        EntitlementRefund(
            event_id=row.event_id,
            session_id=row.session_id,
            enrollment_id=row.enrollment_id,
            learner_id=row.learner_id,
            debit_entry_id=uuid.uuid4(),
            amount_fen=row.amount_fen,
            reason=row.reason,
            org_id=row.org_id,
            site_id=row.site_id,
            created_at=row.created_at,
            created_by="dup",
            updated_at=row.updated_at,
        )
    )
    try:
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
        else:
            raise AssertionError("duplicate refund was accepted")
    finally:
        pass


def test_ac2_notification_channel_unique_index_blocks_double_send(db, activity, notifier, settings):
    from sqlalchemy.exc import IntegrityError

    session = _seed(db, n_paid=1, n_unpaid=0)
    handle_event(db, envelope(session, event_id="evt-ac2-uq2"), activity=activity, notifier=notifier, settings=settings)
    row = db.execute(select(NotificationLog)).scalars().first()

    db.add(
        NotificationLog(
            event_id=row.event_id,
            event_type=row.event_type,
            session_id=row.session_id,
            enrollment_id=row.enrollment_id,
            learner_id=row.learner_id,
            channel=row.channel,
            template_key=row.template_key,
            title="dup",
            body="dup",
            status="pending",
            org_id=row.org_id,
            site_id=row.site_id,
            created_at=row.created_at,
            created_by="dup",
            updated_at=row.updated_at,
        )
    )
    try:
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
        else:
            raise AssertionError("duplicate notification log was accepted")
    finally:
        pass
