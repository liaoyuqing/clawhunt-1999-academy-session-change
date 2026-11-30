"""Typed configuration. Every secret and DSN comes from environment variables only."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timedelta


@dataclass(frozen=True)
class Settings:
    """Runtime settings resolved from the process environment."""

    database_url: str = ""
    # Reschedule is only announced when start_at or end_at moved at least this much.
    reschedule_threshold: timedelta = timedelta(minutes=30)
    # Free cancellation window granted to learners after a reschedule.
    free_cancel_window: timedelta = timedelta(hours=48)
    # Default regular cancellation deadline when the session has no explicit value.
    default_cancel_deadline_hours: int = 24
    # Notification flush chunk; keeps a single transaction bounded for 500+ learners.
    notify_batch_size: int = 500

    def __post_init__(self) -> None:
        # No baked-in default host, credential or file path: the service always takes
        # its DSN from the environment, so a deployment cannot fall back to a local file.
        if self.database_url and not self.database_url.strip():
            raise ValueError("ACAD_DATABASE_URL must not be blank")

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        e = os.environ if env is None else env
        return cls(
            database_url=e.get("ACAD_DATABASE_URL", ""),
            reschedule_threshold=timedelta(minutes=int(e.get("ACAD_RESCHEDULE_THRESHOLD_MINUTES", "30"))),
            free_cancel_window=timedelta(hours=int(e.get("ACAD_FREE_CANCEL_HOURS", "48"))),
            default_cancel_deadline_hours=int(e.get("ACAD_CANCEL_DEADLINE_HOURS", "24")),
            notify_batch_size=int(e.get("ACAD_NOTIFY_BATCH_SIZE", "500")),
        )
