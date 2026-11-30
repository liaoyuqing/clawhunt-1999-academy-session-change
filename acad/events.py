"""Event envelope parsing for the two academy events this consumer owns."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

CANCELLED = "academy.session.cancelled"
RESCHEDULED = "academy.session.rescheduled"
SUPPORTED = (CANCELLED, RESCHEDULED)


ENVELOPE_KEYS = ("event_id", "event_type", "session_id", "org_id", "occurred_at")


def _merge_payload(raw: dict) -> dict:
    """Body fields live either at the top level or under a nested payload key.

    Both shapes are accepted because brokers differ; nested values are merged
    first so an explicit top level field wins.
    """
    merged: dict = {}
    nested = raw.get("payload")
    if isinstance(nested, dict):
        merged.update(nested)
    merged.update({k: v for k, v in raw.items() if k not in ENVELOPE_KEYS and k != "payload"})
    return merged


class EventFormatError(ValueError):
    """Raised when an event envelope cannot be trusted; caller must not retry blindly."""


@dataclass(frozen=True)
class AcademyEvent:
    """Parsed envelope. payload is the flat body so handlers read one mapping."""

    event_id: str
    event_type: str
    session_id: uuid.UUID
    org_id: uuid.UUID
    occurred_at: datetime
    payload: dict

    def get(self, key: str, default=None):
        return self.payload.get(key, default)

    @classmethod
    def parse(cls, raw: dict) -> "AcademyEvent":
        missing = [k for k in ("event_id", "event_type", "session_id", "org_id", "occurred_at") if not raw.get(k)]
        if missing:
            raise EventFormatError(f"missing fields: {','.join(missing)}")
        if raw["event_type"] not in SUPPORTED:
            raise EventFormatError(f"unsupported event_type: {raw['event_type']}")
        try:
            session_id = uuid.UUID(str(raw["session_id"]))
            org_id = uuid.UUID(str(raw["org_id"]))
        except ValueError as exc:
            raise EventFormatError(f"bad uuid: {exc}") from exc
        occurred_at = raw["occurred_at"]
        if isinstance(occurred_at, str):
            text = occurred_at.replace("Z", "+00:00")
            occurred_at = datetime.fromisoformat(text)
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=timezone.utc)
        return cls(
            event_id=str(raw["event_id"]),
            event_type=str(raw["event_type"]),
            session_id=session_id,
            org_id=org_id,
            occurred_at=occurred_at,
            payload=_merge_payload(raw),
        )
