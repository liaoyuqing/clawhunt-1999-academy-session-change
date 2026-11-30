"""Notification fan-out for both channels with layered idempotency.

Layer 1 (business): only enrollments not yet cancelled in this run are notified,
so a second cancel event with a different event_id notifies nobody.
Layer 2 (storage): (event_id, enrollment_id, channel) is unique; rows already
committed for a completed event are skipped. If a delivery confirmation is lost,
the same immutable row id is retried with the same provider idempotency key.
Layer 3 (locking): dispatch_pending selects the pending rows FOR UPDATE, so two
consumers racing on the same event serialise and the loser finds status sent.
Layer 4 (provider): the immutable notification_logs.id is sent as a stable
idempotency key. A production adapter must persist or query that key atomically so
a crash after acceptance but before the sent marker commits still cannot duplicate
the external side effect. The stub keeps this provider-side ledger in memory.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ids import notification_key
from ..models import AcademyEnrollment, AcademySession, NotificationLog, NotificationSubscription

SUBSCRIPTION_TEMPLATE = "academy_session_change"
INBOX_TITLE_CANCEL = "课程已取消"
INBOX_TITLE_RESCHEDULE = "课程时间已调整"


@dataclass
class NotifyResult:
    queued: int = 0
    sent: int = 0
    skipped_duplicate: int = 0
    failed: int = 0
    subscription_sent: int = 0
    inbox_sent: int = 0


def format_when(value: datetime) -> str:
    if value.tzinfo is not None:
        value = value.astimezone(__import__("datetime").timezone.utc)
    return value.strftime("%Y-%m-%d %H:%M")


def cancel_copy(session: AcademySession, reason_summary: str) -> tuple[str, str]:
    body = (
        f"课程 {session.course_name} 原定 {format_when(session.start_at)} 开课，"
        f"现已取消。取消原因：{reason_summary}。已缴纳的权益将原路退回，无需操作。"
    )
    return INBOX_TITLE_CANCEL, body


def reschedule_copy(session: AcademySession, old_start: datetime, old_end: datetime, free_until: datetime) -> tuple[str, str]:
    body = (
        f"课程 {session.course_name} 时间已调整：原定 {format_when(old_start)} 至 {format_when(old_end)}，"
        f"调整为 {format_when(session.start_at)} 至 {format_when(session.end_at)}。"
        f"如需取消，可在 {format_when(free_until)} 之前免费取消并退回权益。"
    )
    return INBOX_TITLE_RESCHEDULE, body


def _granted_templates(db: Session, learner_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    if not learner_ids:
        return set()
    rows = db.execute(
        select(NotificationSubscription.learner_id).where(
            NotificationSubscription.template_key == SUBSCRIPTION_TEMPLATE,
            NotificationSubscription.revoked_at.is_(None),
            NotificationSubscription.deleted_at.is_(None),
            NotificationSubscription.learner_id.in_(learner_ids),
        )
    ).scalars()
    return set(rows)


def enqueue(
    db: Session,
    *,
    event_id: str,
    event_type: str,
    session: AcademySession,
    enrollments: list[AcademyEnrollment],
    title: str,
    body: str,
    now: datetime,
    actor: str,
) -> list[NotificationLog]:
    """Insert notification rows for inbox and (when granted) subscription channels."""
    granted = _granted_templates(db, [e.learner_id for e in enrollments])
    existing = set()
    if enrollments:
        rows = db.execute(
            select(NotificationLog.enrollment_id, NotificationLog.channel).where(
                NotificationLog.event_id == event_id,
                NotificationLog.enrollment_id.in_([e.id for e in enrollments]),
            )
        ).all()
        existing = {(r[0], r[1]) for r in rows}
    out: list[NotificationLog] = []
    for e in enrollments:
        channels = ["inbox"]
        if e.learner_id in granted:
            channels.append("miniprogram_subscription")
        for channel in channels:
            if (e.id, channel) in existing:
                continue
            log = NotificationLog(
                event_id=event_id,
                event_type=event_type,
                session_id=session.id,
                enrollment_id=e.id,
                learner_id=e.learner_id,
                channel=channel,
                template_key=SUBSCRIPTION_TEMPLATE if channel != "inbox" else "inbox",
                title=title,
                body=body,
                status="pending",
                org_id=session.org_id,
                site_id=session.site_id,
                created_at=now,
                created_by=actor,
                updated_at=now,
            )
            db.add(log)
            out.append(log)
    db.flush()
    return out


def flush(db: Session, notifier, logs: list[NotificationLog], now: datetime, *, commit: bool = False) -> NotifyResult:
    """Deliver pending rows once. Provider failures stay pending for retry, never raise."""
    result = NotifyResult(queued=len(logs))
    for log in logs:
        if log.status == "sent":
            result.skipped_duplicate += 1
            continue
        try:
            # The immutable outbox row id is the provider idempotency key on every
            # retry. The business commit may crash after the provider accepted the
            # message but before the sent marker commits; the adapter deduplicates it.
            idem_key = notification_key(log.id)
            if log.channel == "miniprogram_subscription":
                ref = notifier.send_subscription_message(
                    log.learner_id,
                    log.template_key,
                    {"thing1": log.title, "thing2": log.body, "time3": format_when(now)},
                    event_id=log.event_id,
                    enrollment_id=log.enrollment_id,
                    idempotency_key=idem_key,
                )
                result.subscription_sent += 1
            else:
                ref = notifier.write_inbox_notice(
                    log.event_id, log.enrollment_id, log.learner_id, log.title, log.body,
                    idempotency_key=idem_key,
                )
                result.inbox_sent += 1
            log.status = "sent"
            log.provider_ref = str(ref)[:120]
            log.updated_at = now
            result.sent += 1
        except Exception:  # provider outage is retryable and must not roll back refunds
            log.status = "pending_retry"
            result.failed += 1
    if commit:
        db.commit()
    return result


def dispatch_pending(
    db: Session, notifier, *, event_id: str, now: datetime, commit: bool = False, batch_size: int = 500
) -> NotifyResult:
    """Deliver the rows the business transaction committed, in a separate transaction.

    The cancel/reschedule transaction only writes outbox rows with status pending;
    nothing is delivered inside it. Delivery runs after that commit, so a crash or a
    provider outage leaves rows pending or pending_retry for the next dispatch, and a
    lost confirmation can never delete an already committed refund.

    Batch size bounds each delivery chunk. With commit=False every chunk stays in
    the caller transaction and the caller commits once; with commit=True each chunk
    commits separately. The chunk size never changes how many notices are delivered.
    """
    if notifier is None:
        return NotifyResult()
    logs = list(
        db.execute(
            select(NotificationLog)
            .where(
                NotificationLog.event_id == event_id,
                NotificationLog.status.in_(("pending", "pending_retry")),
            )
            .order_by(NotificationLog.created_at, NotificationLog.id)
            .with_for_update()   # row lock: one sender per outbox row
        ).scalars()
    )
    if not logs:
        return NotifyResult()
    size = max(1, int(batch_size))
    total = NotifyResult()
    for offset in range(0, len(logs), size):
        part = flush(db, notifier, logs[offset:offset + size], now, commit=False)
        total.queued += part.queued
        total.sent += part.sent
        total.skipped_duplicate += part.skipped_duplicate
        total.failed += part.failed
        total.subscription_sent += part.subscription_sent
        total.inbox_sent += part.inbox_sent
        if commit:
            db.commit()
    return total
