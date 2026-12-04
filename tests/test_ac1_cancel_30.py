"""Acceptance 1: cancelling a session with 30 enrollments, 20 of them paid.

Expected: exactly 20 refund rows, all 30 enrollments cancelled, all 30 learners
notified once, the activity module called once with all 30 enrollment ids.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select

from acad.consumers.academy_session_change import handle_event
from acad.models import (
    AcademyEnrollment,
    EntitlementRefund,
    LearningRecord,
    NotificationLog,
    TrainingCampApplication,
)
from tests.conftest import T0, add_enrollment, envelope, make_session_row


def _build(db):
    session = make_session_row(db)
    paid, unpaid = [], []
    for i in range(20):
        paid.append(add_enrollment(db, session, status="confirmed" if i < 14 else "waitlisted", paid_fen=9800 + i))
    for i in range(10):
        unpaid.append(add_enrollment(db, session, status="confirmed" if i < 6 else "pending_review"))
    db.commit()
    return session, paid, unpaid


def test_ac1_cancel_30_enrollments_writes_20_refunds(db, activity, notifier, settings):
    session, paid, unpaid = _build(db)

    assert db.scalar(select(func.count()).select_from(AcademyEnrollment)) == 30

    result = handle_event(
        db,
        envelope(session, event_id="evt-ac1-0001"),
        activity=activity,
        notifier=notifier,
        settings=settings,
    )

    refunds = db.execute(select(EntitlementRefund).where(EntitlementRefund.session_id == session.id)).scalars().all()
    assert len(refunds) == 20, f"expected 20 refund rows, got {len(refunds)}"
    assert result.stats["refunds_written"] == 20

    # Every refund belongs to one of the 20 paid enrollments and copies its debit amount.
    refund_learner_ids = {r.learner_id for r in refunds}
    assert refund_learner_ids == {e.learner_id for e in paid}
    assert refund_learner_ids.isdisjoint({e.learner_id for e in unpaid})
    paid_amount = {e.learner_id: e.paid_amount for e in paid}
    for r in refunds:
        assert r.reason == "session_cancelled"
        assert r.amount_fen == paid_amount[r.learner_id]

    # All 30 enrollments are cancelled, including waitlisted and pending_review ones.
    statuses = db.execute(
        select(AcademyEnrollment.status).where(AcademyEnrollment.session_id == session.id)
    ).scalars().all()
    assert statuses.count("cancelled") == 30

    # Learning records follow to cancelled.
    lr = db.execute(select(LearningRecord.status).where(LearningRecord.session_id == session.id)).scalars().all()
    assert len(lr) == 30 and set(lr) == {"cancelled"}

    # Activity module cancelled the whole list exactly once.
    assert activity.call_count == 1
    assert len(activity.calls[0].enrollment_ids) == 30
    assert set(activity.calls[0].enrollment_ids) == {e.id for e in paid + unpaid}

    # Everyone gets one inbox notification (no subscription grant was seeded here).
    assert notifier.count("inbox") == 30
    assert notifier.count("miniprogram_subscription") == 0
    assert db.scalar(select(func.count()).select_from(NotificationLog)) == 30

    body = notifier.sent[0].body
    assert session.course_name in body and "取消" in body and "原定" in body


def test_ac1_unpaid_enrollments_produce_no_refund(db, activity, notifier, settings):
    session, paid, unpaid = _build(db)
    handle_event(db, envelope(session, event_id="evt-ac1-0002"), activity=activity, notifier=notifier, settings=settings)

    rows = db.execute(
        select(EntitlementRefund.enrollment_id).where(EntitlementRefund.session_id == session.id)
    ).scalars().all()
    assert set(rows).isdisjoint({e.id for e in unpaid})
    assert len(rows) == 20


def test_ac1_previously_cancelled_enrollment_is_ignored(db, activity, notifier, settings):
    session = make_session_row(db)
    for _ in range(20):
        add_enrollment(db, session, paid_fen=5000)
    for _ in range(10):
        add_enrollment(db, session)
    # This learner already cancelled earlier and was refunded; it must not be touched again.
    already = add_enrollment(db, session, status="cancelled", paid_fen=5000)
    db.commit()

    handle_event(db, envelope(session, event_id="evt-ac1-0003"), activity=activity, notifier=notifier, settings=settings)

    assert db.scalar(select(func.count()).select_from(EntitlementRefund)) == 20
    assert already.status == "cancelled"
    assert db.scalar(select(func.count()).select_from(NotificationLog)) == 30


def test_ac1_subscription_channel_only_when_granted(db, activity, notifier, settings):
    session = make_session_row(db)
    for _ in range(28):
        add_enrollment(db, session, paid_fen=3000, subscribed=True)
    add_enrollment(db, session)
    add_enrollment(db, session)
    db.commit()

    handle_event(db, envelope(session, event_id="evt-ac1-0004"), activity=activity, notifier=notifier, settings=settings)

    assert notifier.count("miniprogram_subscription") == 28
    assert notifier.count("inbox") == 30


def test_ac1_accepted_training_camp_application_kept_accepted(db, activity, notifier, settings):
    session = make_session_row(db)
    paid = add_enrollment(db, session, paid_fen=7000)
    app = TrainingCampApplication(
        session_id=session.id,
        applicant_learner_id=paid.learner_id,
        status="accepted",
        org_id=session.org_id,
        site_id=session.site_id,
        created_at=T0,
        created_by="fixture",
        updated_at=T0,
    )
    rejected = TrainingCampApplication(
        session_id=session.id,
        applicant_learner_id=paid.learner_id,
        status="rejected",
        org_id=session.org_id,
        site_id=session.site_id,
        created_at=T0,
        created_by="fixture",
        updated_at=T0,
    )
    db.add_all([app, rejected])
    db.commit()

    handle_event(db, envelope(session, event_id="evt-ac1-0005"), activity=activity, notifier=notifier, settings=settings)

    db.refresh(app)
    db.refresh(rejected)
    assert app.status == "accepted"
    assert app.session_cancelled is True
    assert app.needs_manual_followup is True
    assert rejected.status == "rejected"
    assert len(refunds_of(db, session)) == 1


def refunds_of(db, session):
    from acad.models import EntitlementRefund

    return db.execute(select(EntitlementRefund).where(EntitlementRefund.session_id == session.id)).scalars().all()


def test_ac1_cancel_reason_from_event_is_in_both_channels(db, activity, notifier, settings):
    """A cancellation that carries a reason must print that reason in the notice copy."""
    session = make_session_row(db)
    paid = add_enrollment(db, session, paid_fen=5800, subscribed=True)
    add_enrollment(db, session)
    db.commit()

    reason = "主讲老师临时住院，课程整体取消"
    handle_event(
        db,
        envelope(session, event_id="evt-ac1-reason-1", cancel_reason=reason),
        activity=activity,
        notifier=notifier,
        settings=settings,
    )

    inbox = [m for m in notifier.sent if m.channel == "inbox"]
    subs = [m for m in notifier.sent if m.channel == "miniprogram_subscription"]
    assert len(inbox) == 2 and len(subs) == 1
    assert reason in inbox[0].body
    assert reason in subs[0].body
    assert "课期取消" not in inbox[0].body
    assert session.course_name in inbox[0].body and "原定" in inbox[0].body


def test_ac1_cancel_without_reason_uses_default_copy(db, activity, notifier, settings):
    """When the event carries no reason, the default cancellation text is used."""
    session = make_session_row(db)
    paid = add_enrollment(db, session, paid_fen=5800, subscribed=True)
    db.commit()

    handle_event(
        db,
        envelope(session, event_id="evt-ac1-reason-2"),
        activity=activity,
        notifier=notifier,
        settings=settings,
    )

    inbox = [m for m in notifier.sent if m.channel == "inbox"]
    subs = [m for m in notifier.sent if m.channel == "miniprogram_subscription"]
    assert len(inbox) == 1 and len(subs) == 1
    assert "取消原因：课期取消" in inbox[0].body
    assert "取消原因：课期取消" in subs[0].body


def test_ac1_long_cancel_reason_is_truncated(db, activity, notifier, settings):
    """An overlong reason is collapsed and truncated instead of blowing the template."""
    session = make_session_row(db)
    add_enrollment(db, session, paid_fen=5800)
    db.commit()

    reason = "场地" + "原因" * 200
    handle_event(
        db,
        envelope(session, event_id="evt-ac1-reason-3", cancel_reason=reason),
        activity=activity,
        notifier=notifier,
        settings=settings,
    )

    body = notifier.sent[0].body
    assert "场地" in body
    assert body.count("原因") < 200
    assert "…" in body
