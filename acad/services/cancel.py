"""Cancel handling: cancel every active enrollment, refund paid ones, notify all."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..events import AcademyEvent
from ..models import (
    AcademyEnrollment,
    AcademySession,
    ActivityCancelReceipt,
    LearningRecord,
    TrainingCampApplication,
)
from . import notifications, refunds

ACTOR = "academy_session_change_handler"
ACTIVE_STATUSES = ("pending_review", "waitlisted", "confirmed")


@dataclass
class CancelStats:
    event_id: str
    session_id: str
    activity_cancelled: bool
    enrollments_cancelled: int
    refunds_written: int
    learning_records_cancelled: int
    training_applications_marked: int
    notifications_queued: int
    notifications_sent: int
    notifications_outstanding: int
    duration_ms: int
    skipped_reason: str | None = None

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


def active_enrollments(db: Session, session_id) -> list[AcademyEnrollment]:
    return list(
        db.execute(
            select(AcademyEnrollment)
            .where(
                AcademyEnrollment.session_id == session_id,
                AcademyEnrollment.status.in_(ACTIVE_STATUSES),
                AcademyEnrollment.deleted_at.is_(None),
            )
            .order_by(AcademyEnrollment.created_at, AcademyEnrollment.id)
        ).scalars()
    )


def handle(
    db: Session,
    ev: AcademyEvent,
    *,
    now: datetime,
    activity,
    notifier,
    reason_summary: str,
) -> CancelStats:
    """Run the cancel branch inside the caller transaction."""
    session = db.get(AcademySession, ev.session_id)
    if session is None:
        raise LookupError(f"session {ev.session_id} not found")

    enrollments = active_enrollments(db, session.id)

    # 1. Business idempotency: a second cancel event on the same session finds
    #    nothing active, so it refunds nothing and notifies nobody.
    if not enrollments:
        return CancelStats(
            event_id=ev.event_id,
            session_id=str(session.id),
            activity_cancelled=session.activity_cancelled_at is not None,
            enrollments_cancelled=0,
            refunds_written=0,
            learning_records_cancelled=0,
            training_applications_marked=0,
            notifications_queued=0,
            notifications_sent=0,
            notifications_outstanding=0,
            duration_ms=0,
            skipped_reason="no_active_enrollment",
        )

    # 2. Activity module: cancel the activity with every active enrollment id.
    receipt = activity.cancel_activity(session.id, [e.id for e in enrollments])
    db.add(
        ActivityCancelReceipt(
            event_id=ev.event_id,
            session_id=session.id,
            cancelled_count=receipt.cancelled_count,
            activity_ref=receipt.activity_ref,
        )
    )
    session.activity_cancelled_at = now
    session.status = "cancelled"
    session.updated_at = now

    # 3. Enrollment status is flipped first so the refund plan reads a stable set.
    for e in enrollments:
        e.status = "cancelled"
        e.cancelled_at = now
        e.cancel_reason = refunds.REASON_SESSION_CANCELLED
        e.updated_at = now

    d = refunds.write(
        db,
        session_id=session.id,
        org_id=session.org_id,
        site_id=session.site_id,
        event_id=ev.event_id,
        plans=refunds.plan(db, enrollments),
        now=now,
        actor=ACTOR,
    )

    lr = db.execute(
        update(LearningRecord)
        .where(LearningRecord.session_id == session.id, LearningRecord.status != "cancelled")
        .values(status="cancelled", updated_at=now)
    ).rowcount

    db.execute(
        update(TrainingCampApplication)
        .where(
            TrainingCampApplication.session_id == session.id,
            TrainingCampApplication.deleted_at.is_(None),
            TrainingCampApplication.session_cancelled.is_(False),
        )
        .values(session_cancelled=True, updated_at=now)
    )
    db.flush()
    apps = db.execute(
        select(TrainingCampApplication).where(
            TrainingCampApplication.session_id == session.id,
            TrainingCampApplication.status == "accepted",
            TrainingCampApplication.session_cancelled.is_(True),
            TrainingCampApplication.deleted_at.is_(None),
        )
    ).scalars().all()
    # Accepted stays accepted; only the operator follow-up flag is raised.
    for app in apps:
        app.needs_manual_followup = True
        app.updated_at = now

    title, body = notifications.cancel_copy(session, reason_summary)
    logs = notifications.enqueue(
        db,
        event_id=ev.event_id,
        event_type="academy.session.cancelled",
        session=session,
        enrollments=enrollments,
        title=title,
        body=body,
        now=now,
        actor=ACTOR,
    )
    db.flush()
    # Delivery is deliberately not part of this transaction: rows stay pending and
    # the consumer dispatches them after commit (see notifications.dispatch_pending).

    return CancelStats(
        event_id=ev.event_id,
        session_id=str(session.id),
        activity_cancelled=True,
        enrollments_cancelled=len(enrollments),
        refunds_written=d,
        learning_records_cancelled=int(lr or 0),
        training_applications_marked=len(apps),
        notifications_queued=len(logs),
        notifications_sent=0,
        notifications_outstanding=len(logs),
        duration_ms=0,
    )
