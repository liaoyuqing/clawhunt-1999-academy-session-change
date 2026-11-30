"""add common business columns to notification subscriptions

Revision ID: 0002_subscription_base_columns
Revises: 0001_initial
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_subscription_base_columns"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Defaults only backfill pre-existing grants; they are removed immediately so
    # new writes must supply the same audit context as every other business table.
    op.add_column("notification_subscriptions", sa.Column("org_id", sa.Uuid(as_uuid=True), nullable=False, server_default=sa.text("'00000000-0000-0000-0000-000000000000'")))
    op.add_column("notification_subscriptions", sa.Column("site_id", sa.Uuid(as_uuid=True), nullable=False, server_default=sa.text("'00000000-0000-0000-0000-000000000000'")))
    op.add_column("notification_subscriptions", sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    op.add_column("notification_subscriptions", sa.Column("created_by", sa.String(64), nullable=False, server_default="migration"))
    op.add_column("notification_subscriptions", sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    op.add_column("notification_subscriptions", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_notification_subscriptions_org_id", "notification_subscriptions", ["org_id"])
    op.create_index("ix_notification_subscriptions_site_id", "notification_subscriptions", ["site_id"])
    for name in ("org_id", "site_id", "created_at", "created_by", "updated_at"):
        op.alter_column("notification_subscriptions", name, server_default=None)


def downgrade() -> None:
    op.drop_index("ix_notification_subscriptions_site_id", table_name="notification_subscriptions")
    op.drop_index("ix_notification_subscriptions_org_id", table_name="notification_subscriptions")
    for name in ("deleted_at", "updated_at", "created_by", "created_at", "site_id", "org_id"):
        op.drop_column("notification_subscriptions", name)

