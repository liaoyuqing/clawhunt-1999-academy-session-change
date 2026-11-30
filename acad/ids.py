"""Identifier helpers. Money is always an integer number of fen."""

from __future__ import annotations

import uuid

from sqlalchemy import DateTime, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column


def new_uuid() -> uuid.UUID:
    return uuid.uuid4()


def notification_key(log_id: uuid.UUID | str) -> str:
    """Stable provider key derived from an immutable notification outbox row id."""
    return f"academy-session-notice:{log_id}"


class BaseColumns:
    """Columns every business table carries: id, org_id, site_id and the audit trio."""

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=new_uuid)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    site_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[object] = mapped_column(DateTime(timezone=True), nullable=False)
    deleted_at: Mapped[object] = mapped_column(DateTime(timezone=True), nullable=True)
