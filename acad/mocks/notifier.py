"""Notification provider contract used by both delivery channels.

A stable key derived from the immutable notification log id is passed to the
provider on every retry. A production adapter must persist that key atomically with
the side effect, or query its provider before retrying, so an accepted send survives
a crash before the outbox status transaction commits. The in-memory stub models the
contract by keeping the first provider reference and not sending a duplicate again.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from ..ids import notification_key


@dataclass
class SentMessage:
    channel: str
    learner_id: uuid.UUID
    template_key: str
    title: str
    body: str
    event_id: str
    enrollment_id: uuid.UUID
    provider_ref: str


@dataclass
class NotificationStub:
    sent: list[SentMessage] = field(default_factory=list)
    fail_learners: set[uuid.UUID] = field(default_factory=set)
    # Provider-side idempotency ledger. The first provider reference is retained.
    _accepted: dict[str, str] = field(default_factory=dict, repr=False)

    def _record(self, key: str, *, channel: str, learner_id: uuid.UUID, template_key: str,
                title: str, body: str, event_id: str, enrollment_id: uuid.UUID, prefix: str) -> str:
        if learner_id in self.fail_learners:
            raise RuntimeError("NOTIFICATION_PROVIDER_UNAVAILABLE")
        existing = self._accepted.get(key)
        if existing is not None:
            return existing
        ref = f"{prefix}-{len(self.sent) + 1}"
        self._accepted[key] = ref
        self.sent.append(SentMessage(channel, learner_id, template_key, title, body, event_id, enrollment_id, ref))
        return ref

    def send_subscription_message(
        self,
        learner_id: uuid.UUID,
        template_key: str,
        data: dict,
        *,
        event_id: str = "",
        enrollment_id: uuid.UUID | None = None,
        idempotency_key: str = "",
    ) -> str:
        return self._record(
            idempotency_key or notification_key(uuid.uuid4()),
            channel="miniprogram_subscription",
            learner_id=learner_id,
            template_key=template_key,
            title=str(data.get("thing1", "")),
            body=str(data.get("thing2", "")),
            event_id=event_id,
            enrollment_id=enrollment_id or uuid.uuid4(),
            prefix="sub",
        )

    def write_inbox_notice(
        self,
        event_id: str,
        enrollment_id: uuid.UUID,
        learner_id: uuid.UUID,
        title: str,
        body: str,
        *,
        idempotency_key: str = "",
    ) -> str:
        return self._record(
            idempotency_key or notification_key(uuid.uuid4()),
            channel="inbox",
            learner_id=learner_id,
            template_key="inbox",
            title=title,
            body=body,
            event_id=event_id,
            enrollment_id=enrollment_id,
            prefix="inbox",
        )

    def count(self, channel: str | None = None) -> int:
        if channel is None:
            return len(self.sent)
        return sum(1 for m in self.sent if m.channel == channel)

    def reset(self) -> None:
        self.sent.clear()
        self._accepted.clear()
