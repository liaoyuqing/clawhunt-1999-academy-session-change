"""Shared fixtures.

Two backends are supported and both run the same four acceptance suites:

* default: a temp SQLite file (no external service), see README section 2;
* ACAD_DATABASE_URL set to a PostgreSQL 16 DSN: tables are created by running the
  real Alembic migration, which is what proves the migration itself works.

The PostgreSQL run never hard-codes a credential: the DSN arrives through the
environment variable only.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from acad.config import Settings
from acad.db import Base, make_engine, make_session_factory
from acad.mocks.activity_module import ActivityStub
from acad.mocks.notifier import NotificationStub
from acad.models import (
    AcademyEnrollment,
    AcademySession,
    EntitlementEntry,
    LearningRecord,
    NotificationSubscription,
    TrainingCampApplication,
)

T0 = datetime(2027, 3, 1, 2, 0, tzinfo=timezone.utc)


def backend_url() -> str:
    return os.environ.get("ACAD_DATABASE_URL", "")


def _is_pg(url: str) -> bool:
    return url.startswith(("postgresql", "postgres"))


@pytest.fixture(scope="session")
def engine():
    url = backend_url()
    if not url:
        import tempfile

        path = os.path.join(tempfile.mkdtemp(prefix="acad-"), "acad.db")
        url = f"sqlite+pysqlite:///{path}"
    eng = make_engine(url)
    if _is_pg(url):
        # Run the real migration; if it fails the whole session fails loudly.
        from alembic import command
        from alembic.config import Config

        cfg = Config(os.path.join(os.path.dirname(__file__), "..", "alembic.ini"))
        cfg.set_main_option("script_location", os.path.join(os.path.dirname(__file__), "..", "alembic"))
        os.environ["ACAD_DATABASE_URL"] = url
        with eng.begin() as conn:
            for table in reversed(Base.metadata.sorted_tables):
                conn.execute(text(f'DROP TABLE IF EXISTS "{table.name}" CASCADE'))
            conn.execute(text("DROP TABLE IF EXISTS alembic_version CASCADE"))
        command.upgrade(cfg, "head")
    else:
        Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def db(engine):
    factory = make_session_factory(engine)
    session = factory()
    # Truncate in reverse dependency order so every test starts empty.
    with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())
    try:
        yield session
    finally:
        session.rollback()
        session.close()


@pytest.fixture()
def settings() -> Settings:
    return Settings(reschedule_threshold=timedelta(minutes=30), free_cancel_window=timedelta(hours=48))


@pytest.fixture()
def activity() -> ActivityStub:
    return ActivityStub()


@pytest.fixture()
def notifier() -> NotificationStub:
    return NotificationStub()


def make_session_row(db, *, org_id=None, site_id=None, start=T0, hours=2, cancel_deadline_hours=24, course="会员空间运营实战课"):
    org = org_id or uuid.UUID("11111111-1111-1111-1111-111111111111")
    site = site_id or uuid.UUID("22222222-2222-2222-2222-222222222222")
    s = AcademySession(
        course_name=course,
        start_at=start,
        end_at=start + timedelta(hours=hours),
        cancel_deadline_hours=cancel_deadline_hours,
        status="scheduled",
        org_id=org,
        site_id=site,
        created_at=T0,
        created_by="fixture",
        updated_at=T0,
    )
    db.add(s)
    db.flush()
    return s


def add_enrollment(db, session, *, status="confirmed", paid_fen=None, learner=None, subscribed=False):
    learner_id = learner or uuid.uuid4()
    debit = None
    if paid_fen is not None:
        debit = EntitlementEntry(
            learner_id=learner_id,
            entry_type="debit",
            amount_fen=paid_fen,
            source_type="academy_enrollment",
            source_id=session.id,
            org_id=session.org_id,
            site_id=session.site_id,
            created_at=T0,
            created_by="fixture",
            updated_at=T0,
        )
        db.add(debit)
        db.flush()
    e = AcademyEnrollment(
        session_id=session.id,
        learner_id=learner_id,
        status=status,
        entitlement_entry_id=debit.id if debit else None,
        paid_amount=paid_fen or 0,
        org_id=session.org_id,
        site_id=session.site_id,
        created_at=T0,
        created_by="fixture",
        updated_at=T0,
    )
    db.add(e)
    db.flush()
    db.add(
        LearningRecord(
            session_id=session.id,
            enrollment_id=e.id,
            learner_id=learner_id,
            status="scheduled",
            attendance="none",
            progress_percent=0,
            org_id=session.org_id,
            site_id=session.site_id,
            created_at=T0,
            created_by="fixture",
            updated_at=T0,
        )
    )
    if subscribed:
        db.add(
            NotificationSubscription(
                learner_id=learner_id,
                template_key="academy_session_change",
                granted_at=T0,
                org_id=session.org_id,
                site_id=session.site_id,
                created_at=T0,
                created_by="fixture",
                updated_at=T0,
            )
        )
    db.flush()
    return e


def add_enrollments_bulk(db, session, *, paid, unpaid, subscribed_every=2, base_fen=1000):
    """Seed many enrollments with executemany inserts instead of one flush per row.

    Produces exactly the rows add_enrollment produces (same columns, same learning
    record, same optional subscription grant) but writes them in a handful of
    statements, so a 500 row fixture does not turn into 2000 round trips.
    """
    learner_ids = [uuid.uuid4() for _ in range(paid + unpaid)]
    org, site = session.org_id, session.site_id

    debit_ids: list = []
    if paid:
        debit_rows = []
        for i in range(paid):
            entry_id = uuid.uuid4()
            debit_ids.append(entry_id)
            debit_rows.append(
                {
                    "id": entry_id,
                    "learner_id": learner_ids[i],
                    "entry_type": "debit",
                    "amount_fen": base_fen + i,
                    "source_type": "academy_enrollment",
                    "source_id": session.id,
                    "org_id": org,
                    "site_id": site,
                    "created_at": T0,
                    "created_by": "fixture",
                    "updated_at": T0,
                }
            )
        db.execute(EntitlementEntry.__table__.insert(), debit_rows)

    enroll_rows = []
    for i in range(paid + unpaid):
        is_paid = i < paid
        enroll_rows.append(
            {
                "id": uuid.uuid4(),
                "session_id": session.id,
                "learner_id": learner_ids[i],
                "status": "confirmed",
                "entitlement_entry_id": debit_ids[i] if is_paid else None,
                "paid_amount": (base_fen + i) if is_paid else 0,
                "org_id": org,
                "site_id": site,
                "created_at": T0,
                "created_by": "fixture",
                "updated_at": T0,
            }
        )
    db.execute(AcademyEnrollment.__table__.insert(), enroll_rows)

    db.execute(
        LearningRecord.__table__.insert(),
        [
            {
                "id": uuid.uuid4(),
                "session_id": session.id,
                "enrollment_id": row["id"],
                "learner_id": row["learner_id"],
                "status": "scheduled",
                "attendance": "none",
                "progress_percent": 0,
                "org_id": org,
                "site_id": site,
                "created_at": T0,
                "created_by": "fixture",
                "updated_at": T0,
            }
            for row in enroll_rows
        ],
    )

    subs = [
        {
            "id": uuid.uuid4(),
            "learner_id": row["learner_id"],
            "template_key": "academy_session_change",
            "granted_at": T0,
            "org_id": org,
            "site_id": site,
            "created_at": T0,
            "created_by": "fixture",
            "updated_at": T0,
        }
        for i, row in enumerate(enroll_rows)
        if i < paid and subscribed_every and i % subscribed_every == 0
    ]
    if subs:
        db.execute(NotificationSubscription.__table__.insert(), subs)

    db.flush()
    return enroll_rows


def envelope(session, *, event_id, event_type="academy.session.cancelled", occurred_at=None, **payload):
    return {
        "event_id": event_id,
        "event_type": event_type,
        "session_id": str(session.id),
        "org_id": str(session.org_id),
        "occurred_at": (occurred_at or T0 - timedelta(days=2)).isoformat(),
        "payload": payload,
    }
