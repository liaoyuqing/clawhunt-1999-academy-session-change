"""initial academy session change tables

Revision ID: 0001_initial
Revises:
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def _base_columns() -> list[sa.Column]:
    return [
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("org_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("site_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        "academy_sessions",
        *_base_columns(),
        sa.Column("course_name", sa.String(200), nullable=False),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cancel_deadline_hours", sa.Integer(), nullable=False, server_default="24"),
        sa.Column("free_cancel_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(24), nullable=False, server_default="scheduled"),
        sa.Column("activity_cancelled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_academy_sessions_org_id", "academy_sessions", ["org_id"])
    op.create_index("ix_academy_sessions_site_id", "academy_sessions", ["site_id"])

    op.create_table(
        "academy_enrollments",
        *_base_columns(),
        sa.Column("session_id", sa.Uuid(as_uuid=True), sa.ForeignKey("academy_sessions.id"), nullable=False),
        sa.Column("learner_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="confirmed"),
        sa.Column("entitlement_entry_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("paid_amount", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("free_cancel_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_reason", sa.String(64), nullable=True),
        sa.UniqueConstraint("session_id", "learner_id", name="uq_enrollment_session_learner"),
    )
    op.create_index("ix_enrollment_session_status", "academy_enrollments", ["session_id", "status"])

    op.create_table(
        "entitlement_entries",
        *_base_columns(),
        sa.Column("learner_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("entry_type", sa.String(16), nullable=False),
        sa.Column("amount_fen", sa.BigInteger(), nullable=False),
        sa.Column("source_type", sa.String(32), nullable=False),
        sa.Column("source_id", sa.Uuid(as_uuid=True), nullable=True),
    )
    op.create_index("ix_entitlement_entries_learner_id", "entitlement_entries", ["learner_id"])

    op.create_table(
        "entitlement_refunds",
        *_base_columns(),
        sa.Column("event_id", sa.String(64), nullable=False),
        sa.Column("session_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("enrollment_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("learner_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("debit_entry_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("amount_fen", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.String(64), nullable=False),
        sa.UniqueConstraint("event_id", "enrollment_id", name="uq_refund_event_enrollment"),
        sa.UniqueConstraint("debit_entry_id", name="uq_refund_debit_entry"),
    )
    op.create_index("ix_refund_session", "entitlement_refunds", ["session_id"])

    op.create_table(
        "learning_records",
        *_base_columns(),
        sa.Column("session_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("enrollment_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("learner_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="scheduled"),
        sa.Column("attendance", sa.String(24), nullable=False, server_default="none"),
        sa.Column("progress_percent", sa.Integer(), nullable=False, server_default="0"),
    )

    op.create_table(
        "training_camp_applications",
        *_base_columns(),
        sa.Column("session_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("applicant_learner_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="submitted"),
        sa.Column("session_cancelled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("needs_manual_followup", sa.Boolean(), nullable=False, server_default=sa.false()),
    )

    op.create_table(
        "notification_subscriptions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("learner_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("template_key", sa.String(64), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("learner_id", "template_key", name="uq_subscription_learner_tpl"),
    )

    op.create_table(
        "notification_logs",
        *_base_columns(),
        sa.Column("event_id", sa.String(64), nullable=False),
        sa.Column("event_type", sa.String(48), nullable=False),
        sa.Column("session_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("enrollment_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("learner_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("channel", sa.String(24), nullable=False),
        sa.Column("template_key", sa.String(64), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("provider_ref", sa.String(120), nullable=True),
        sa.UniqueConstraint("event_id", "enrollment_id", "channel", name="uq_notify_event_enrollment_channel"),
    )
    op.create_index("ix_notify_session_event", "notification_logs", ["session_id", "event_id"])

    op.create_table(
        "processed_events",
        sa.Column("event_id", sa.String(64), primary_key=True),
        sa.Column("event_type", sa.String(48), nullable=False),
        sa.Column("session_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("org_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="processing"),
        sa.Column("stats_json", sa.Text(), nullable=True),
    )

    op.create_table(
        "activity_cancel_receipts",
        sa.Column("event_id", sa.String(64), primary_key=True),
        sa.Column("session_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("cancelled_count", sa.Integer(), nullable=False),
        sa.Column("activity_ref", sa.String(120), nullable=False),
    )


def downgrade() -> None:
    for table in (
        "activity_cancel_receipts",
        "processed_events",
        "notification_logs",
        "notification_subscriptions",
        "training_camp_applications",
        "learning_records",
        "entitlement_refunds",
        "entitlement_entries",
        "academy_enrollments",
        "academy_sessions",
    ):
        op.drop_table(table)
