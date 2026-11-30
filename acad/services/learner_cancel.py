"""Learner-facing cancellation entry point used by the profile workbench."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import AcademyEnrollment, AcademySession
from . import refunds


class CancelRejected(Exception):
    """Business rejection with a stable machine readable code."""

    def __init__(self, code: str, http_status: int = 400) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status


@dataclass
class CancelOutcome:
    enrollment_id: uuid.UUID
    status: str
    used_free_window: bool
    refund_written: bool
    cancel_deadline: datetime


def _refund_event_id(enrollment_id: uuid.UUID, cancelling_event_id: str | None) -> str:
    """Stable idempotency key for the learner refund, independent of any course event.

    The key is derived from the enrollment alone, so a reschedule that granted the
    free window and a later learner cancel never share an event_id, and two cancel
    requests for the same enrollment collapse onto one refund row.
    """
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"learner-cancel:{enrollment_id}"))


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def cancel_enrollment(
    db: Session,
    *,
    learner_id: uuid.UUID,
    session_id: uuid.UUID,
    now: datetime,
    event_id: str | None = None,
    actor: str = "learner",
) -> CancelOutcome:
    """Cancel one enrollment, honouring the free-cancel window before the regular deadline.

    The enrollment row is read with SELECT ... FOR UPDATE, so two concurrent cancel
    requests for the same enrollment serialise: the loser blocks, then re-reads the
    row committed by the winner and gets the stable ENROLLMENT_ALREADY_CANCELLED 409
    instead of racing into a duplicate refund. The unique keys on entitlement_refunds
    stay as the second line of defence for a lost lock, and the IntegrityError is
    translated to the same 409 rather than leaking a 500.
    """
    now = _aware(now)
    session = db.get(AcademySession, session_id)
    if session is None:
        raise CancelRejected("SESSION_NOT_FOUND", 404)

    enrollment = (
        db.execute(
            select(AcademyEnrollment)
            .where(
                AcademyEnrollment.session_id == session_id,
                AcademyEnrollment.learner_id == learner_id,
                AcademyEnrollment.deleted_at.is_(None),
            )
            .with_for_update()  # row lock: one cancel per enrollment at a time
        )
        .scalars()
        .one_or_none()
    )
    if enrollment is None:
        raise CancelRejected("ENROLLMENT_NOT_FOUND", 404)
    if enrollment.status == "cancelled":
        raise CancelRejected("ENROLLMENT_ALREADY_CANCELLED", 409)

    regular_deadline = _aware(session.start_at) - timedelta(hours=session.cancel_deadline_hours)
    free_until = enrollment.free_cancel_until or session.free_cancel_until
    used_free = free_until is not None and now <= _aware(free_until)

    if not used_free and now > regular_deadline:
        raise CancelRejected("CANCEL_DEADLINE_PASSED", 400)

    enrollment.status = "cancelled"
    enrollment.cancelled_at = now
    enrollment.cancel_reason = "learner_free_cancel" if used_free else "learner_cancel"
    enrollment.updated_at = now

    written = 0
    if enrollment.entitlement_entry_id is not None:
        try:
            written = refunds.write(
                db,
                session_id=session.id,
                org_id=session.org_id,
                site_id=session.site_id,
                event_id=_refund_event_id(enrollment.id, event_id),
                plans=refunds.plan(db, [enrollment]),
                now=now,
                actor=actor,
                reason="learner_free_cancel" if used_free else "learner_cancel",
            )
        except IntegrityError as exc:  # lost the race against a concurrent cancel
            raise CancelRejected("ENROLLMENT_ALREADY_CANCELLED", 409) from exc
    db.flush()
    return CancelOutcome(
        enrollment_id=enrollment.id,
        status=enrollment.status,
        used_free_window=used_free,
        refund_written=written > 0,
        cancel_deadline=free_until if used_free else regular_deadline,
    )
