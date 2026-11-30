"""Alembic script template."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "${up_revision}"
down_revision = "${down_revision | comma,n}"
branch_labels = "${branch_labels}"
depends_on = "${depends_on}"


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    ${downgrades if downgrades else "pass"}
