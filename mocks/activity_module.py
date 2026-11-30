"""Activity module interface stub.

Real contract (owned by the activity module, S3-MINI sibling):
    cancel_activity(activity_id: UUID, enrollment_ids: list[UUID]) -> CancelReceipt

The stub records every call verbatim so tests can assert call count and payload.
README section 5 documents the replacement point.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field


@dataclass
class ActivityCall:
    activity_id: uuid.UUID
    enrollment_ids: list[uuid.UUID]


@dataclass
class CancelReceipt:
    activity_ref: str
    cancelled_count: int


@dataclass
class ActivityStub:
    calls: list[ActivityCall] = field(default_factory=list)
    fail_with: Exception | None = None

    def cancel_activity(self, activity_id: uuid.UUID, enrollment_ids: list[uuid.UUID]) -> CancelReceipt:
        if self.fail_with is not None:
            raise self.fail_with
        self.calls.append(ActivityCall(activity_id=activity_id, enrollment_ids=list(enrollment_ids)))
        return CancelReceipt(
            activity_ref=f"act-cancel-{len(self.calls)}-{str(activity_id)[:8]}",
            cancelled_count=len(enrollment_ids),
        )

    @property
    def call_count(self) -> int:
        return len(self.calls)
