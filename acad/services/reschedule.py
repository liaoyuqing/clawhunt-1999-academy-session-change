"""Reschedule handling: threshold check, free-cancel window, notify active learners."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import update
from sqlalchemy.orm import Session

from ..events import AcademyEvent
from ..models import AcademyEnrollment, AcademySession
from . import notifications
from .cancel import ACTIVE_STATUSES, ACTOR, active_enrollments


@dataclass
class RescheduleStats:
    event_id: str
    session_id: str
    moved_minutes: float
    threshold_met: bool
    free_cancel_until: str | None
    enrollments_notified: int
    notifications_queued: int
    notifications_sent: int
    duration_ms: int
    skipped_reason: str | None = None

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


def _minutes(delta: timedelta) -> float:
    return delta.total_seconds() / 60.0


def handle(
    db: Session,
    ev: AcademyEvent,
    *,
    now: datetime,
    notifier,
    threshold: timedelta,
    free_cancel_window: timedelta,
) -> RescheduleStats:
    """Run the reschedule branch inside the caller transaction."""
    session = db.get(AcademySession, ev.session_id)
    if session is None:
        raise LookupError(f"session {ev.session_id} not found")

    payload = ev.payload or {}
    old_start = _as_dt(payload.get("old_start_at")) or session.start_at
    old_end = _as_dt(payload.get("old_end_at")) or session.end_at
    new_start = _as_dt(payload.get("new_start_at")) or session.start_at
    new_end = _as_dt(payload.get("new_end_at")) or session.end_at

    moved = max(abs(_minutes(new_start - old_start)), abs(_minutes(new_end - old_end)))

    # A move always updates the stored times. Below the threshold it does not
    # open a free window and does not notify anybody.
    session.start_at = new_start
    session.end_at = new_end
    session.updated_at = now

    # Threshold is closed on purpose: exactly 30 minutes still counts as a change.
    if moved < _minutes(threshold):
        return RescheduleStats(
            event_id=ev.event_id,
            session_id=str(session.id),
            moved_minutes=round(moved, 3),
            threshold_met=False,
            free_cancel_until=None,
            enrollments_notified=0,
            notifications_queued=0,
            notifications_sent=0,
            duration_ms=0,
            skipped_reason="below_threshold",
        )

    free_until = ev.occurred_at + free_cancel_window
    session.free_cancel_until = free_until
    db.execute(
        update(AcademyEnrollment)
        .where(
            AcademyEnrollment.session_id == session.id,
            AcademyEnrollment.status.in_(ACTIVE_STATUSES),
            AcademyEnrollment.deleted_at.is_(None),
        )
        .values(free_cancel_until=free_until, updated_at=now)
    )
    db.flush()

    enrollments = active_enrollments(db, session.id)
    title, body = notifications.reschedule_copy(session, old_start, old_end, free_until)
    logs = notifications.enqueue(
        db,
        event_id=ev.event_id,
        event_type="academy.session.rescheduled",
        session=session,
        enrollments=enrollments,
        title=title,
        body=body,
        now=now,
        actor=ACTOR,
    )
    db.flush()
    # Outbox only; the consumer delivers these rows after the commit.
    return RescheduleStats(
        event_id=ev.event_id,
        session_id=str(session.id),
        moved_minutes=round(moved, 3),
        threshold_met=True,
        free_cancel_until=free_until.isoformat(),
        enrollments_notified=len(enrollments),
        notifications_queued=len(logs),
        notifications_sent=0,
        duration_ms=0,
    )


def _as_dt(value) -> datetime | None:
    """Normalise a payload timestamp to an aware UTC datetime.

    SQLite returns naive datetimes while PostgreSQL returns aware ones, so every
    value that enters a comparison goes through here and comes out timezone-aware.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
