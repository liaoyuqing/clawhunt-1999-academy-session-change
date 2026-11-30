"""Acceptance 3: after a 45 minute reschedule a learner can still cancel free.

Expected: reschedule exports free_cancel_until = occurred_at + 48h; cancelling at
occurred_at + 47h59m is accepted and refunds; at +48h01m the regular deadline rule
applies again and the cancel is rejected with CANCEL_DEADLINE_PASSED.
"""

from __future__ import annotations

from datetime import timedelta, timezone

UTC = timezone.utc

import pytest
from sqlalchemy import select

from acad.consumers.academy_session_change import handle_event
from acad.models import EntitlementRefund
from acad.services.learner_cancel import CancelRejected, cancel_enrollment
from tests.conftest import T0, add_enrollment, envelope, make_session_row

# The session starts at T0. With cancel_deadline_hours = 24 the regular deadline is
# T0 - 24h = 2027-02-28 02:00Z. The reschedule happens 120h before T0 and a cancel at
# reschedule + 47h59m lands on 2027-02-26 01:59Z (49h01m before start, 25h01m after
# the deadline), so the regular rule rejects it unless the free window applies.
RESCHEDULE_AT = T0 - timedelta(days=5)


def _session_with_learners(db, n=3, start=None):
    """Session row plus n paid learners.

    start defaults to T0. The deadline-sensitive cases pass a session that starts
    far enough after the reschedule that the regular 24h deadline has provably
    passed, whatever the calendar arithmetic looks like.
    """
    session = make_session_row(db, start=start or T0, cancel_deadline_hours=24)
    learners = [add_enrollment(db, session, paid_fen=6800 + i) for i in range(n)]
    db.commit()
    return session, learners


def _reschedule(db, session, activity, notifier, settings, minutes=45, event_id="evt-ac3-0001"):
    # Re-read the row so the payload carries the timestamps as stored by the
    # database (SQLite hands back naive datetimes, PostgreSQL aware ones).
    db.refresh(session)
    old_start = session.start_at
    old_end = session.end_at
    env = envelope(
        session,
        event_id=event_id,
        event_type="academy.session.rescheduled",
        occurred_at=RESCHEDULE_AT,
        old_start_at=_iso(old_start),
        old_end_at=_iso(old_end),
        new_start_at=_iso(old_start + timedelta(minutes=minutes)),
        new_end_at=_iso(old_end + timedelta(minutes=minutes)),
    )
    return handle_event(db, env, notifier=notifier, settings=settings)


def _iso(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def test_ac3_reschedule_45min_then_cancel_within_48h_refunds(db, activity, notifier, settings):
    session, learners = _session_with_learners(db)
    r = _reschedule(db, session, activity, notifier, settings)

    assert r.stats["threshold_met"] is True
    assert r.stats["moved_minutes"] == pytest.approx(45.0)
    expected_until = RESCHEDULE_AT + timedelta(hours=48)
    assert r.stats["free_cancel_until"].startswith(expected_until.date().isoformat())
    assert expected_until.isoformat().startswith(r.stats["free_cancel_until"][:19])

    db.refresh(session)
    assert session.free_cancel_until.replace(tzinfo=session.free_cancel_until.tzinfo) is not None
    for e in learners:
        db.refresh(e)
        got = e.free_cancel_until
        if got.tzinfo is None:
            got = got.replace(tzinfo=expected_until.tzinfo)
        assert got == expected_until

    # 47h59m later: the regular deadline has passed, the free window has not.
    outcome = cancel_enrollment(
        db,
        learner_id=learners[0].learner_id,
        session_id=session.id,
        now=RESCHEDULE_AT + timedelta(hours=47, minutes=59),
    )
    db.commit()
    assert outcome.used_free_window is True
    assert outcome.refund_written is True
    refunds = db.execute(
        select(EntitlementRefund).where(EntitlementRefund.enrollment_id == outcome.enrollment_id)
    ).scalars().all()
    assert len(refunds) == 1 and refunds[0].amount_fen == learners[0].paid_amount
    # The reschedule event_id must not be reused as the refund key, otherwise the
    # refund row would collide with any row carrying the same (event_id, enrollment).
    assert refunds[0].event_id != r.event_id
    assert refunds[0].debit_entry_id == learners[0].entitlement_entry_id


# Deadline-sensitive cases use a session that starts only 36 hours after the
# reschedule. With cancel_deadline_hours = 24 the regular deadline lands 12 hours
# after the reschedule, so both the 47h59m and the 48h01m cancels are past it and only
# the free window can decide the outcome.
LATE_START_OFFSET = timedelta(hours=36)


def test_ac3_free_window_expires_after_48h(db, activity, notifier, settings):
    session, learners = _session_with_learners(db, start=RESCHEDULE_AT + LATE_START_OFFSET)
    _reschedule(db, session, activity, notifier, settings)

    late = RESCHEDULE_AT + timedelta(hours=48, minutes=1)
    with pytest.raises(CancelRejected) as exc:
        cancel_enrollment(db, learner_id=learners[1].learner_id, session_id=session.id, now=late)
    assert exc.value.code == "CANCEL_DEADLINE_PASSED"
    assert exc.value.http_status == 400
    db.rollback()

    assert db.execute(
        select(EntitlementRefund).where(EntitlementRefund.learner_id == learners[1].learner_id)
    ).scalars().all() == []


def test_ac3_free_window_boundary_at_exactly_48h_is_free(db, activity, notifier, settings):
    session, learners = _session_with_learners(db)
    _reschedule(db, session, activity, notifier, settings)

    edge = RESCHEDULE_AT + timedelta(hours=48)
    outcome = cancel_enrollment(db, learner_id=learners[2].learner_id, session_id=session.id, now=edge)
    db.commit()
    assert outcome.used_free_window is True and outcome.refund_written is True


def test_ac3_regular_deadline_rejects_without_reschedule(db, activity, notifier, settings):
    """Control case: no reschedule, so only the regular deadline applies and it rejects."""
    session, learners = _session_with_learners(db, start=RESCHEDULE_AT + LATE_START_OFFSET)
    with pytest.raises(CancelRejected) as exc:
        cancel_enrollment(
            db,
            learner_id=learners[0].learner_id,
            session_id=session.id,
            now=RESCHEDULE_AT + timedelta(hours=47, minutes=59),
        )
    assert exc.value.code == "CANCEL_DEADLINE_PASSED"
    db.rollback()


def test_ac3_reschedule_below_threshold_updates_times_but_does_not_notify(db, activity, notifier, settings):
    session, learners = _session_with_learners(db)
    old_start, old_end = session.start_at, session.end_at
    r = _reschedule(db, session, activity, notifier, settings, minutes=29, event_id="evt-ac3-0029")
    assert r.stats["threshold_met"] is False
    assert r.stats["skipped_reason"] == "below_threshold"
    assert r.stats["free_cancel_until"] is None
    assert r.stats["notifications_queued"] == 0
    assert r.stats["enrollments_notified"] == 0
    db.refresh(session)
    assert _iso(session.start_at) == _iso(old_start + timedelta(minutes=29))
    assert _iso(session.end_at) == _iso(old_end + timedelta(minutes=29))
    assert session.free_cancel_until is None
    assert notifier.count() == 0
    for e in learners:
        db.refresh(e)
        assert e.free_cancel_until is None


def test_ac3_reschedule_exactly_30min_grants_free_window(db, activity, notifier, settings):
    session, learners = _session_with_learners(db)
    r = _reschedule(db, session, activity, notifier, settings, minutes=30, event_id="evt-ac3-0030")
    assert r.stats["threshold_met"] is True
    db.refresh(session)
    assert session.free_cancel_until is not None


def test_ac3_reschedule_notifies_only_active_enrollments(db, activity, notifier, settings):
    session, learners = _session_with_learners(db, n=3)
    gone = add_enrollment(db, session, status="cancelled")
    db.commit()
    r = _reschedule(db, session, activity, notifier, settings)
    assert r.stats["enrollments_notified"] == 3
    assert gone.learner_id not in {m.learner_id for m in notifier.sent}
    assert notifier.count() == 3
