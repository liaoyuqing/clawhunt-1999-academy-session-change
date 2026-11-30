"""Entitlement refund writer.

A refund row exists only for an enrollment whose debit_entry_id is set, which is
the single source of truth for had this learner actually paid with an entitlement.
The amount is copied from the original debit entry (never recomputed), so the
ledger stays penny-exact. Uniqueness on (event_id, enrollment_id) and
debit_entry_id is the storage-level idempotency guard.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import AcademyEnrollment, EntitlementEntry, EntitlementRefund

REASON_SESSION_CANCELLED = "session_cancelled"


@dataclass
class RefundPlan:
    enrollment: AcademyEnrollment
    debit: EntitlementEntry


def plan(db: Session, enrollments: list[AcademyEnrollment]) -> list[RefundPlan]:
    """Pick exactly the enrollments that consumed an entitlement."""
    paid = [e for e in enrollments if e.entitlement_entry_id is not None]
    if not paid:
        return []
    debit_ids = [e.entitlement_entry_id for e in paid]
    rows = db.execute(select(EntitlementEntry).where(EntitlementEntry.id.in_(debit_ids))).scalars().all()
    debit_map = {row.id: row for row in rows}
    out: list[RefundPlan] = []
    for e in paid:
        debit = debit_map.get(e.entitlement_entry_id)
        if debit is None or debit.entry_type != "debit":
            continue
        out.append(RefundPlan(enrollment=e, debit=debit))
    return out


def write(
    db: Session,
    *,
    session_id,
    org_id,
    site_id,
    event_id: str,
    plans: list[RefundPlan],
    now: datetime,
    actor: str,
    reason: str = REASON_SESSION_CANCELLED,
) -> int:
    """Insert one refund per plan, skipping any debit already refunded."""
    if not plans:
        return 0
    already = set(
        db.execute(
            select(EntitlementRefund.debit_entry_id).where(
                EntitlementRefund.debit_entry_id.in_([p.debit.id for p in plans])
            )
        ).scalars()
    )
    written = 0
    for p in plans:
        if p.debit.id in already:
            continue
        db.add(
            EntitlementRefund(
                event_id=event_id,
                session_id=session_id,
                enrollment_id=p.enrollment.id,
                learner_id=p.enrollment.learner_id,
                debit_entry_id=p.debit.id,
                amount_fen=int(p.debit.amount_fen),
                reason=reason,
                org_id=org_id,
                site_id=site_id,
                created_at=now,
                created_by=actor,
                updated_at=now,
            )
        )
        written += 1
    db.flush()
    return written
