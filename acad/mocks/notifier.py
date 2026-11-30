"""Notification interface stub covering both delivery channels.

Real contracts (owned by the notification module, S3-MINI sibling):
    send_subscription_message(learner_id, template_key, data) -> str  (returns provider ref)
    write_inbox_notice(event_id, enrollment_id, learner_id, title, body) -> str

The stub keeps a flat list of sent messages so tests can count per channel.
An optional fail_once set lets tests inject a transient provider failure.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field


@dataclass
class SentMessage:
    channel: str
    learner_id: uuid.UUID
    template_key: str
    title: str
    body: str
    event_id: str
    enrollment_id: uuid.UUID


@dataclass
class NotificationStub:
    sent: list[SentMessage] = field(default_factory=list)
    fail_learners: set[uuid.UUID] = field(default_factory=set)

    def send_subscription_message(
        self,
        learner_id: uuid.UUID,
        template_key: str,
        data: dict,
        *,
        event_id: str = "",
        enrollment_id: uuid.UUID | None = None,
    ) -> str:
        if learner_id in self.fail_learners:
            raise RuntimeError("SUBSCRIPTION_PROVIDER_UNAVAILABLE")
        self.sent.append(
            SentMessage(
                channel="miniprogram_subscription",
                learner_id=learner_id,
                template_key=template_key,
                title=str(data.get("thing1", "")),
                body=str(data.get("thing2", "")),
                event_id=event_id,
                enrollment_id=enrollment_id or uuid.uuid4(),
            )
        )
        return f"sub-{len(self.sent)}"

    def write_inbox_notice(
        self,
        event_id: str,
        enrollment_id: uuid.UUID,
        learner_id: uuid.UUID,
        title: str,
        body: str,
    ) -> str:
        if learner_id in self.fail_learners:
            raise RuntimeError("INBOX_STORE_UNAVAILABLE")
        self.sent.append(
            SentMessage(
                channel="inbox",
                learner_id=learner_id,
                template_key="inbox",
                title=title,
                body=body,
                event_id=event_id,
                enrollment_id=enrollment_id,
            )
        )
        return f"inbox-{len(self.sent)}"

    def count(self, channel: str | None = None) -> int:
        if channel is None:
            return len(self.sent)
        return sum(1 for m in self.sent if m.channel == channel)

    def reset(self) -> None:
        self.sent.clear()
