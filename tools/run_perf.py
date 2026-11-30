"""Measure a 500 enrollment cancellation and write docs/checks/perf-500.log.

Runs against ACAD_DATABASE_URL when it is set (the PostgreSQL 16 + pgvector run
recorded in docs/checks/perf-500.log) and against a temp SQLite file otherwise
(docs/checks/perf-500-sqlite.log). The DSN is read from the environment only; no
credential ever reaches the repository or the log.

    python tools/run_perf.py                 # SQLite
    ACAD_DATABASE_URL=... python tools/run_perf.py   # PostgreSQL

The fixture is seeded with executemany inserts because the seeding is not what is
being measured; the clock only wraps the single handle_event call.
"""

from __future__ import annotations

import os
import platform
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from sqlalchemy import func, select, text  # noqa: E402
from sqlalchemy import event  # noqa: E402

from acad.config import Settings  # noqa: E402
from acad.consumers.academy_session_change import handle_event  # noqa: E402
from acad.db import Base, make_engine, make_session_factory  # noqa: E402
from acad.mocks.activity_module import ActivityStub  # noqa: E402
from acad.mocks.notifier import NotificationStub  # noqa: E402
from acad.models import AcademyEnrollment, EntitlementRefund, NotificationLog  # noqa: E402
from tests.conftest import T0, add_enrollments_bulk, envelope, make_session_row  # noqa: E402

PAID = 300
UNPAID = 200
BUDGET = 60.0


def prepare_pg(url: str):
    from alembic import command
    from alembic.config import Config

    cfg = Config(os.path.join(ROOT, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(ROOT, "alembic"))
    engine = make_engine(url)
    with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(text(f'DROP TABLE IF EXISTS "{table.name}" CASCADE'))
        conn.execute(text("DROP TABLE IF EXISTS alembic_version CASCADE"))
    command.upgrade(cfg, "head")
    return engine, "PostgreSQL 16 with pgvector (ACAD_DATABASE_URL)"


def prepare_sqlite():
    path = os.path.join(tempfile.mkdtemp(prefix="acad-perf-"), "perf.db")
    engine = make_engine("sqlite+pysqlite:///" + path)
    Base.metadata.create_all(engine)
    return engine, "SQLite temp file"


def main() -> int:
    url = os.environ.get("ACAD_DATABASE_URL", "")
    if url:
        engine, backend = prepare_pg(url)
        target = os.path.join(ROOT, "docs", "checks", "perf-500.log")
    else:
        engine, backend = prepare_sqlite()
        target = os.path.join(ROOT, "docs", "checks", "perf-500-sqlite.log")

    db = make_session_factory(engine)()
    session = make_session_row(db, start=T0, cancel_deadline_hours=24)
    add_enrollments_bulk(db, session, paid=PAID, unpaid=UNPAID)
    db.commit()
    seeded = db.scalar(select(func.count()).select_from(AcademyEnrollment))

    stmts = {"n": 0}

    def _count(*_a, **_k):
        stmts["n"] += 1

    event.listen(engine, "before_cursor_execute", _count)
    started = time.perf_counter()
    try:
        result = handle_event(
            db,
            envelope(session, event_id="perf-500-run"),
            activity=ActivityStub(),
            notifier=NotificationStub(),
            settings=Settings(),
        )
        elapsed = time.perf_counter() - started
        refunds = db.scalar(select(func.count()).select_from(EntitlementRefund))
        cancelled = db.execute(select(AcademyEnrollment.status)).scalars().all().count("cancelled")
        notif = db.scalar(select(func.count()).select_from(NotificationLog))
    finally:
        event.remove(engine, "before_cursor_execute", _count)

    ok = elapsed <= BUDGET and refunds == PAID and cancelled == 500 and notif == 650
    lines = [
        "academy session cancel: 500 enrollment performance run",
        f"timestamp_utc        : {datetime.now(timezone.utc).isoformat(timespec='seconds')}",
        f"python               : {platform.python_version()}",
        f"platform             : {platform.system()} {platform.release()}",
        f"database_backend     : {backend}",
        f"enrollments_seeded   : {seeded} (300 with a consumed entitlement, 200 without)",
        "scenario             : one academy.session.cancelled event, handled end to end",
        f"outcome              : {result.outcome}",
        f"elapsed_seconds      : {elapsed:.3f}",
        "budget_seconds       : 60.000",
        f"budget_met           : {'YES' if elapsed <= BUDGET else 'NO'}",
        f"sql_statements       : {stmts['n']}",
        f"refund_rows          : {refunds}",
        f"enrollments_cancelled: {cancelled}",
        f"notification_rows    : {notif} (500 inbox + 150 subscription = 650 expected)",
        f"result               : {'PASS' if ok else 'FAIL'}",
        "",
    ]
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines))
    print("\n".join(lines))
    db.close()
    engine.dispose()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
