"""SQLAlchemy 2.0 models for the academy module touched by this consumer."""

from __future__ import annotations

import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base
from .ids import BaseColumns, new_uuid


class AcademySession(Base, BaseColumns):
    """One scheduled class session (a course period)."""

    __tablename__ = "academy_sessions"

    course_name: Mapped[str] = mapped_column(String(200), nullable=False)
    start_at: Mapped[object] = mapped_column(DateTime(timezone=True), nullable=False)
    end_at: Mapped[object] = mapped_column(DateTime(timezone=True), nullable=False)
    cancel_deadline_hours: Mapped[int] = mapped_column(Integer, nullable=False, default=24)
    free_cancel_until: Mapped[object] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="scheduled")
    activity_cancelled_at: Mapped[object] = mapped_column(DateTime(timezone=True), nullable=True)


class AcademyEnrollment(Base, BaseColumns):
    """A learner registration for a session."""

    __tablename__ = "academy_enrollments"
    __table_args__ = (
        UniqueConstraint("session_id", "learner_id", name="uq_enrollment_session_learner"),
        Index("ix_enrollment_session_status", "session_id", "status"),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("academy_sessions.id"), nullable=False)
    learner_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="confirmed")
    entitlement_entry_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=True)
    paid_amount: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    free_cancel_until: Mapped[object] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[object] = mapped_column(DateTime(timezone=True), nullable=True)
    cancel_reason: Mapped[str] = mapped_column(String(64), nullable=True)


class EntitlementEntry(Base, BaseColumns):
    """Ledger row of the entitlement module (debit or credit), amounts in fen."""

    __tablename__ = "entitlement_entries"

    learner_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    entry_type: Mapped[str] = mapped_column(String(16), nullable=False)
    amount_fen: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=True)


class EntitlementRefund(Base, BaseColumns):
    """Refund ledger row for every enrollment that had consumed an entitlement."""

    __tablename__ = "entitlement_refunds"
    __table_args__ = (
        UniqueConstraint("event_id", "enrollment_id", name="uq_refund_event_enrollment"),
        UniqueConstraint("debit_entry_id", name="uq_refund_debit_entry"),
        Index("ix_refund_session", "session_id"),
    )

    event_id: Mapped[str] = mapped_column(String(64), nullable=False)
    session_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    enrollment_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    learner_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    debit_entry_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    amount_fen: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason: Mapped[str] = mapped_column(String(64), nullable=False)


class LearningRecord(Base, BaseColumns):
    """Per learner per session learning progress row."""

    __tablename__ = "learning_records"

    session_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    enrollment_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    learner_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="scheduled")
    attendance: Mapped[str] = mapped_column(String(24), nullable=False, default="none")
    progress_percent: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class TrainingCampApplication(Base, BaseColumns):
    """Training camp application attached to a session."""

    __tablename__ = "training_camp_applications"

    session_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    applicant_learner_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="submitted")
    session_cancelled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    needs_manual_followup: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class NotificationSubscription(Base):
    """Mini program subscription grant. An absent row means no grant."""

    __tablename__ = "notification_subscriptions"
    __table_args__ = (UniqueConstraint("learner_id", "template_key", name="uq_subscription_learner_tpl"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=new_uuid)
    learner_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    template_key: Mapped[str] = mapped_column(String(64), nullable=False)
    granted_at: Mapped[object] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[object] = mapped_column(DateTime(timezone=True), nullable=True)


class NotificationLog(Base, BaseColumns):
    """One row per channel per learner per event; unique keys make sends idempotent."""

    __tablename__ = "notification_logs"
    __table_args__ = (
        UniqueConstraint("event_id", "enrollment_id", "channel", name="uq_notify_event_enrollment_channel"),
        Index("ix_notify_session_event", "session_id", "event_id"),
    )

    event_id: Mapped[str] = mapped_column(String(64), nullable=False)
    event_type: Mapped[str] = mapped_column(String(48), nullable=False)
    session_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    enrollment_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    learner_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    channel: Mapped[str] = mapped_column(String(24), nullable=False)
    template_key: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    provider_ref: Mapped[str] = mapped_column(String(120), nullable=True)


class ProcessedEvent(Base):
    """Event-level idempotency claim, written before any side effect."""

    __tablename__ = "processed_events"

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(48), nullable=False)
    session_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    claimed_at: Mapped[object] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[object] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="processing")
    stats_json: Mapped[str] = mapped_column(Text, nullable=True)


class ActivityCancelReceipt(Base):
    """Receipt of the activity module cancel call, keyed by event for replay safety."""

    __tablename__ = "activity_cancel_receipts"

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    cancelled_count: Mapped[int] = mapped_column(Integer, nullable=False)
    activity_ref: Mapped[str] = mapped_column(String(120), nullable=False)
