"""Consumer entry point: academy.session.cancelled / academy.session.rescheduled.

Idempotency is layered:
  1. processed_events.event_id is the primary key and is claimed BEFORE any side
     effect, so a redelivery is skipped without touching refunds or notifications.
  2. entitlement_refunds is unique on (event_id, enrollment_id) and on
     debit_entry_id, and notification_logs is unique on
     (event_id, enrollment_id, channel), so even a lost claim cannot double-write.
  3. The cancel branch only acts on enrollments that are still active, so a second
     event for the same session (e.g. cancel after reschedule) refunds nothing
     again and notifies nobody.
Any exception rolls the whole transaction back, dropping the claim so the broker
redelivery is processed normally. A failed notification stays pending_retry and
never rolls back refunds.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import Settings
from ..events import CANCELLED, RESCHEDULED, AcademyEvent
from ..models import ProcessedEvent
from ..services import cancel as cancel_service
from ..services import notifications
from ..services import reschedule as reschedule_service

# Upstream contract: a cancellation carries a human readable reason on the event
# body under ``cancel_reason`` (documented in README, Inbound event contract).
DEFAULT_CANCEL_REASON = "课期取消"
CANCEL_REASON_FIELD = "cancel_reason"
CANCEL_REASON_MAX_CHARS = 120


@dataclass
class EventResult:
    event_id: str
    outcome: str
    stats: dict
    duration_ms: int


def _cancel_reason_summary(ev: AcademyEvent, fallback: str) -> str:
    """Return the reason carried by the cancel event, or the fallback text.

    The reason is read from the event body (``cancel_reason``). It is collapsed to a
    single line and truncated so it always fits the notification template; only when
    the event carries no usable reason does the caller fallback apply.
    """
    raw = ev.get(CANCEL_REASON_FIELD)
    if isinstance(raw, str):
        text = " ".join(raw.split())
        if text:
            if len(text) > CANCEL_REASON_MAX_CHARS:
                text = text[:CANCEL_REASON_MAX_CHARS].rstrip() + "…"
            return text
    return fallback


def _claim(db: Session, ev: AcademyEvent, now: datetime) -> bool:
    """Atomically claim the event; return False when it was already claimed.

    There is deliberately no read-then-insert: the primary key on
    processed_events.event_id is the only arbiter, so two consumers racing on the
    same event cannot both pass. The loser gets IntegrityError from the flush, the
    whole transaction (including any pending work) is rolled back, and it returns
    False without touching refunds or notifications.
    """
    claim = ProcessedEvent(
        event_id=ev.event_id,
        event_type=ev.event_type,
        session_id=ev.session_id,
        org_id=ev.org_id,
        claimed_at=now,
        status="processing",
    )
    db.add(claim)
    try:
        db.flush()
    except IntegrityError:
        # Lost the race: another consumer already owns this event.
        db.rollback()
        return False
    # Serialise on the claim row: a racing consumer blocks here until this
    # transaction ends, so the duplicate sees a finished, committed claim.
    db.execute(select(ProcessedEvent.event_id)
               .where(ProcessedEvent.event_id == ev.event_id)
               .with_for_update())
    return True


def handle_event(
    db: Session,
    raw: dict,
    *,
    activity=None,
    notifier=None,
    settings: Settings | None = None,
    reason_summary: str = DEFAULT_CANCEL_REASON,
    now: datetime | None = None,
    commit: bool = True,
) -> EventResult:
    """Process one raw event envelope and return a machine readable result."""
    started = time.perf_counter()
    settings = settings or Settings.from_env()
    now = _aware(now or datetime.now(timezone.utc))
    ev = AcademyEvent.parse(raw)
    reason_summary = _cancel_reason_summary(ev, reason_summary)

    claimed = _claim(db, ev, now)
    if not claimed:
        # A redelivery also finishes any delivery a previous run could not confirm.
        if commit:
            notifications.dispatch_pending(
                db, notifier, event_id=ev.event_id, now=now, batch_size=settings.notify_batch_size
            )
            db.commit()
        return EventResult(ev.event_id, "duplicated", {"skipped_reason": "duplicated"}, 0)

    try:
        if ev.event_type == CANCELLED:
            stats = cancel_service.handle(
                db, ev, now=now, activity=activity, notifier=notifier, reason_summary=reason_summary
            )
        else:
            stats = reschedule_service.handle(
                db,
                ev,
                now=now,
                notifier=notifier,
                threshold=settings.reschedule_threshold,
                free_cancel_window=settings.free_cancel_window,
            )
        stats.duration_ms = int((time.perf_counter() - started) * 1000)
        claim = db.get(ProcessedEvent, ev.event_id)
        claim.finished_at = now
        claim.status = "done"
        claim.stats_json = stats.to_json()
        if not commit:
            return EventResult(ev.event_id, "processed", stats.__dict__, stats.duration_ms)
        # 1. business side effects commit first (refunds, statuses, outbox rows)
        db.commit()
        # 2. delivery runs in its own transaction, after that commit
        delivered = notifications.dispatch_pending(
            db, notifier, event_id=ev.event_id, now=now, batch_size=settings.notify_batch_size
        )
        if delivered.queued:
            stats.notifications_sent = delivered.sent
            if hasattr(stats, "notifications_outstanding"):
                stats.notifications_outstanding = delivered.failed
            claim = db.get(ProcessedEvent, ev.event_id)
            claim.stats_json = stats.to_json()
        db.commit()
        return EventResult(ev.event_id, "processed", stats.__dict__, stats.duration_ms)
    except Exception:
        db.rollback()
        raise


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def is_processed(db: Session, event_id: str) -> bool:
    return db.get(ProcessedEvent, event_id) is not None


def statement_count_since(db: Session, fn) -> int:
    """Utility used by the performance test to prove no N+1 fan-out."""
    from sqlalchemy import event

    counter = {"n": 0}

    def _count(*_args, **_kwargs):
        counter["n"] += 1

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", _count)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    return counter["n"]