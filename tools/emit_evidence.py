"""Notification evidence generator.

Concurrency is measured only on a real PostgreSQL engine, with two actual threads
and a barrier. On SQLite the row is marked not run; sequential cancellation is
never presented as concurrent evidence.
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from datetime import timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from sqlalchemy import func, select, text  # noqa: E402

from acad.config import Settings  # noqa: E402
from acad.consumers.academy_session_change import handle_event  # noqa: E402
from acad.db import Base, make_engine, make_session_factory  # noqa: E402
from acad.mocks.activity_module import ActivityStub  # noqa: E402
from acad.mocks.notifier import NotificationStub  # noqa: E402
from acad.models import (  # noqa: E402
    AcademyEnrollment,
    EntitlementRefund,
    NotificationLog,
    TrainingCampApplication,
)
from acad.services.learner_cancel import CancelRejected, cancel_enrollment  # noqa: E402

UTC = timezone.utc
T0 = __import__("tests.conftest", fromlist=["T0"]).T0
add_enrollment = __import__("tests.conftest", fromlist=["add_enrollment"]).add_enrollment
envelope = __import__("tests.conftest", fromlist=["envelope"]).envelope
make_session_row = __import__("tests.conftest", fromlist=["make_session_row"]).make_session_row

ROWS: list[tuple[str, str, str, str, str]] = []


def row(ac, item, expect, actual, evidence):
    ROWS.append((ac, item, expect, actual, evidence))


def fresh_db():
    path = os.path.join(tempfile.mkdtemp(prefix="acad-evd-"), "evd.db")
    eng = make_engine("sqlite+pysqlite:///" + path)
    Base.metadata.create_all(eng)
    return make_session_factory(eng)()


def build(db, n_paid, n_unpaid, start=None, subscribed_all=False):
    session = make_session_row(db, start=start or T0, cancel_deadline_hours=24)
    paid = [
        add_enrollment(db, session, paid_fen=9800 + i, subscribed=(True if subscribed_all else i % 2 == 0))
        for i in range(n_paid)
    ]
    unpaid = [add_enrollment(db, session) for _ in range(n_unpaid)]
    db.commit()
    return session, paid, unpaid


def _measure_pg_concurrent_cancel():
    """Run the real two-thread row-lock scenario and return measured values.

    The schema is migrated with Alembic first, exactly as the PostgreSQL test
    fixture does. Data is isolated in one session and cleaned up afterwards.
    """
    from alembic import command
    from alembic.config import Config

    url = os.environ.get("ACAD_DATABASE_URL", "")
    if not url.startswith(("postgresql", "postgres")):
        return None
    engine = make_engine(url)
    cfg = Config(os.path.join(ROOT, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(ROOT, "alembic"))
    with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(text(f'DROP TABLE IF EXISTS "{table.name}" CASCADE'))
        conn.execute(text("DROP TABLE IF EXISTS alembic_version CASCADE"))
    command.upgrade(cfg, "head")

    factory = make_session_factory(engine)
    db = factory()
    session, paid, _ = build(db, 1, 0)
    learner_id, session_id = paid[0].learner_id, session.id
    cancel_at = T0 - timedelta(days=2)
    barrier = threading.Barrier(2)
    outcomes, errors = [], []

    def cancel():
        worker = factory()
        try:
            barrier.wait(timeout=30)
            out = cancel_enrollment(worker, learner_id=learner_id, session_id=session_id, now=cancel_at)
            worker.commit()
            outcomes.append("ok" if out.refund_written else "no_refund")
        except CancelRejected as exc:
            worker.rollback()
            errors.append(f"{exc.code}/HTTP {exc.http_status}")
        except Exception as exc:
            worker.rollback()
            errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            worker.close()

    threads = [threading.Thread(target=cancel) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
        if thread.is_alive():
            raise RuntimeError("concurrent cancellation evidence thread did not finish")
    refunds = db.scalar(
        select(func.count()).select_from(EntitlementRefund).where(EntitlementRefund.learner_id == learner_id)
    )
    db.close()
    with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(text(f'DROP TABLE IF EXISTS "{table.name}" CASCADE'))
        conn.execute(text("DROP TABLE IF EXISTS alembic_version CASCADE"))
    engine.dispose()
    return refunds, outcomes, errors


def ac1():
    db = fresh_db()
    session, paid, _ = build(db, 20, 10)
    act, ntf = ActivityStub(), NotificationStub()
    handle_event(db, envelope(session, event_id="evd-ac1"), activity=act, notifier=ntf, settings=Settings())

    n_refunds = db.scalar(select(func.count()).select_from(EntitlementRefund))
    n_cancel = db.execute(select(AcademyEnrollment.status)).scalars().all().count("cancelled")
    refund_amounts_ok = all(
        r.amount_fen == e.paid_amount
        for r in db.execute(select(EntitlementRefund)).scalars().all()
        for e in paid
        if e.id == r.enrollment_id
    )
    reasons = {r.reason for r in db.execute(select(EntitlementRefund)).scalars().all()}

    row("AC1", "报名总数", "30", str(db.scalar(select(func.count()).select_from(AcademyEnrollment))), "tests/test_ac1_cancel_30.py")
    row("AC1", "退回流水条数", "20", str(n_refunds), "tests/test_ac1_cancel_30.py")
    row("AC1", "退回原因", "只含 session_cancelled", ",".join(sorted(reasons)), "tests/test_ac1_cancel_30.py")
    row("AC1", "退回金额与原扣减相等（分）", "全部相等", "全部相等" if refund_amounts_ok else "存在不一致", "tests/test_ac1_cancel_30.py")
    row("AC1", "报名状态 cancelled 条数", "30", str(n_cancel), "tests/test_ac1_cancel_30.py")
    row("AC1", "活动模块 cancel_activity 调用次数", "1", str(act.call_count), "acad/mocks/activity_module.py")
    row("AC1", "活动模块取消的报名 id 数", "30", str(len(act.calls[0].enrollment_ids)), "acad/mocks/activity_module.py")
    row("AC1", "站内通知条数", "30", str(ntf.count("inbox")), "tests/test_ac1_cancel_30.py")
    row("AC1", "小程序订阅消息条数（10 人已授权）", "10", str(ntf.count("miniprogram_subscription")), "tools/emit_evidence.py")

    app = TrainingCampApplication(
        session_id=session.id, applicant_learner_id=paid[0].learner_id, status="accepted",
        org_id=session.org_id, site_id=session.site_id, created_at=T0, created_by="evd", updated_at=T0,
    )
    db.add(app)
    db.flush()
    session2, _, _ = build(db, 1, 0)
    db.add(TrainingCampApplication(
        session_id=session2.id, applicant_learner_id=paid[0].learner_id, status="accepted",
        org_id=session2.org_id, site_id=session2.site_id, created_at=T0, created_by="evd", updated_at=T0,
    ))
    db.commit()
    handle_event(db, envelope(session2, event_id="evd-ac1-app"), activity=ActivityStub(), notifier=NotificationStub(), settings=Settings())
    fresh = db.execute(select(TrainingCampApplication).where(TrainingCampApplication.session_id == session2.id)).scalars().one()
    row("AC1", "已录取训练营申请状态", "accepted 且 session_cancelled=True", f"{fresh.status} 且 session_cancelled={fresh.session_cancelled}", "tests/test_ac1_cancel_30.py")

    # Cancellation reason carried on the event must reach both notice channels; a body
    # without one must fall back to the fixed default copy.
    reason_text = "主讲老师临时住院，课程整体取消"
    db4 = fresh_db()
    s4, paid4, unpaid4 = build(db4, 1, 1, subscribed_all=True)
    ntf4 = NotificationStub()
    handle_event(db4, envelope(s4, event_id="evd-ac1-reason", cancel_reason=reason_text), activity=ActivityStub(), notifier=ntf4, settings=Settings())
    inbox_body = next(m.body for m in ntf4.sent if m.channel == "inbox")
    sub_body = next(m.body for m in ntf4.sent if m.channel == "miniprogram_subscription")
    row("AC1", "事件带 cancel_reason 时站内文案含原因摘要", reason_text, "含" if reason_text in inbox_body else "不含", "tools/emit_evidence.py")
    row("AC1", "事件带 cancel_reason 时订阅文案含原因摘要", reason_text, "含" if reason_text in sub_body else "不含", "tools/emit_evidence.py")

    db5 = fresh_db()
    s5, _, _ = build(db5, 1, 0, subscribed_all=True)
    ntf5 = NotificationStub()
    handle_event(db5, envelope(s5, event_id="evd-ac1-noreason"), activity=ActivityStub(), notifier=ntf5, settings=Settings())
    default_body = next(m.body for m in ntf5.sent if m.channel == "inbox")
    row("AC1", "事件无 cancel_reason 时文案回退默认", "取消原因：课期取消", "取消原因：课期取消" if "取消原因：课期取消" in default_body else "未回退", "tools/emit_evidence.py")


def ac2():
    # Same dataset as tests/test_ac2_idempotent_notify.py::_seed: 20 paid learners who
    # all granted the subscription plus 10 unpaid learners, so the measured send count
    # (30 inbox + 20 subscription = 50) is the exact value that suite asserts.
    db = fresh_db()
    session, _, _ = build(db, 20, 10, subscribed_all=True)
    act, ntf = ActivityStub(), NotificationStub()
    env = envelope(session, event_id="evd-ac2")
    handle_event(db, env, activity=act, notifier=ntf, settings=Settings())
    first_sends = ntf.count()
    ref_after_first = db.scalar(select(func.count()).select_from(EntitlementRefund))
    r2 = handle_event(db, env, activity=act, notifier=ntf, settings=Settings())
    for _ in range(3):
        handle_event(db, env, activity=act, notifier=ntf, settings=Settings())

    # Every value below is measured by this script in the run logged to
    # docs/checks/emit-evidence.log, on the same seed the test suite uses, so the
    # recorded number and the assertion in tests/test_ac2_idempotent_notify.py:49-51
    # are the same measurement instead of two different datasets.
    src = "docs/checks/emit-evidence.log（tools/emit_evidence.py 本次运行）"
    row("AC2", "首次投递后通知发送次数（seed 同 tests/test_ac2_idempotent_notify.py::_seed：20 已付全订阅 + 10 未付）", "50（30 站内 + 20 订阅，tests/test_ac2_idempotent_notify.py:49-51 断言）", str(first_sends), src)
    row("AC2", "重复投递（共 5 次）后通知发送次数（同上 seed 与本脚本）", "50", str(ntf.count()), src)
    row("AC2", "重复投递结果标识", "duplicated", r2.outcome, "acad/consumers/academy_session_change.py")
    row("AC2", "退回流水条数（重投后仍不变，同上 seed 与本脚本）", "20", str(db.scalar(select(func.count()).select_from(EntitlementRefund))), src)
    row("AC2", "通知日志行数（同上 seed 与本脚本）", "50", str(db.scalar(select(func.count()).select_from(NotificationLog))), src)

    r3 = handle_event(db, envelope(session, event_id="evd-ac2-b"), activity=act, notifier=ntf, settings=Settings())
    row("AC2", "同课期不同 event_id 的通知增量", "0", str(ntf.count() - first_sends), "tests/test_ac2_idempotent_notify.py")
    row("AC2", "同课期不同 event_id 的处理结论", "no_active_enrollment", str(r3.stats.get("skipped_reason")), "acad/services/cancel.py")


def ac3():
    resched_at = T0 - timedelta(days=5)
    late_start = resched_at + timedelta(hours=36)
    db = fresh_db()
    session, learners, _ = build(db, 3, 0, start=late_start)
    ntf = NotificationStub()
    db.refresh(session)
    env = envelope(
        session, event_id="evd-ac3", event_type="academy.session.rescheduled", occurred_at=resched_at,
        old_start_at=session.start_at.replace(tzinfo=UTC).isoformat(),
        old_end_at=session.end_at.replace(tzinfo=UTC).isoformat(),
        new_start_at=(session.start_at.replace(tzinfo=UTC) + timedelta(minutes=45)).isoformat(),
        new_end_at=(session.end_at.replace(tzinfo=UTC) + timedelta(minutes=45)).isoformat(),
    )
    r = handle_event(db, env, notifier=ntf, settings=Settings())
    row("AC3", "改期幅度（分钟）", "45", f"{r.stats['moved_minutes']}", "tests/test_ac3_free_cancel_48h.py")
    row("AC3", "是否达到 30 分钟阈值", "是", "是" if r.stats["threshold_met"] else "否", "acad/services/reschedule.py")
    row("AC3", "free_cancel_until", "改期时刻 + 48 小时", str(r.stats["free_cancel_until"]), "acad/services/reschedule.py")
    row("AC3", "改期通知人数", "3", str(r.stats["enrollments_notified"]), "tests/test_ac3_free_cancel_48h.py")

    out = cancel_enrollment(db, learner_id=learners[0].learner_id, session_id=session.id, now=resched_at + timedelta(hours=47, minutes=59))
    db.commit()
    row("AC3", "改期后 47h59m 取消是否走免费窗口", "是", "是" if out.used_free_window else "否", "tests/test_ac3_free_cancel_48h.py")
    row("AC3", "改期后 47h59m 取消是否退回权益", "是", "是" if out.refund_written else "否", "tests/test_ac3_free_cancel_48h.py")
    refund_row = db.execute(
        select(EntitlementRefund).where(EntitlementRefund.enrollment_id == out.enrollment_id)
    ).scalars().one()
    row("AC3", "退回流水的 event_id 是否复用了改期事件", "否（按报名独立派生）", "是" if refund_row.event_id == env["event_id"] else "否（按报名独立派生）", "acad/services/learner_cancel.py")

    try:
        cancel_enrollment(db, learner_id=learners[1].learner_id, session_id=session.id, now=resched_at + timedelta(hours=48, minutes=1))
        late = "未拦截"
        db.commit()
    except CancelRejected as exc:
        late = f"{exc.code}/HTTP {exc.http_status}"
        db.rollback()
    row("AC3", "改期后 48h01m 取消的结论", "CANCEL_DEADLINE_PASSED/HTTP 400", late, "acad/services/learner_cancel.py")

    db2 = fresh_db()
    s2, _, _ = build(db2, 1, 0, start=late_start)
    ntf2 = NotificationStub()
    db2.refresh(s2)
    old_start2 = s2.start_at
    old_end2 = s2.end_at
    r29 = handle_event(db2, envelope(
        s2, event_id="evd-ac3-29", event_type="academy.session.rescheduled", occurred_at=resched_at,
        old_start_at=old_start2.replace(tzinfo=UTC).isoformat(), old_end_at=old_end2.replace(tzinfo=UTC).isoformat(),
        new_start_at=(old_start2.replace(tzinfo=UTC) + timedelta(minutes=29)).isoformat(),
        new_end_at=(old_end2.replace(tzinfo=UTC) + timedelta(minutes=29)).isoformat(),
    ), notifier=ntf2, settings=Settings())
    db2.refresh(s2)
    notified = ntf2.count()
    row("AC3", "改期 29 分钟：更新时间但不通知", f"{_iso(old_start2 + timedelta(minutes=29))} / 0", f"{_iso(s2.start_at)} / {notified}", "acad/services/reschedule.py")
    row("AC3", "改期 29 分钟是否写 free_cancel_until", "否（None）", "是" if r29.stats["threshold_met"] else "否（None）", "acad/services/reschedule.py")

    db3 = fresh_db()
    s3, paid3, _ = build(db3, 1, 0)
    cancel_at = T0 - timedelta(days=2)
    out_a = cancel_enrollment(db3, learner_id=paid3[0].learner_id, session_id=s3.id, now=cancel_at)
    db3.commit()
    try:
        cancel_enrollment(db3, learner_id=paid3[0].learner_id, session_id=s3.id, now=cancel_at)
        second = "未拦截"
    except CancelRejected as exc:
        second = f"{exc.code}/HTTP {exc.http_status}"
        db3.rollback()
    row("AC3", "同一报名第二次取消的结论", "ENROLLMENT_ALREADY_CANCELLED/HTTP 409", second, "acad/services/learner_cancel.py")

    measured = _measure_pg_concurrent_cancel()
    if measured is None:
        row("AC3", "并发取消（PostgreSQL 两线程行锁）", "1 条退回 + 1 个 ENROLLMENT_ALREADY_CANCELLED/HTTP 409", "未运行（仅 PostgreSQL）", "tests/test_learner_cancel_concurrency.py")
    else:
        refunds, outcomes, errors = measured
        actual = f"{refunds} 条退回 + {len(outcomes)} 个成功 + {len(errors)} 个拒绝"
        if len(errors) == 1:
            actual += f"（{errors[0]}）"
        row("AC3", "并发取消（PostgreSQL 两线程行锁）", "1 条退回 + 1 个 ENROLLMENT_ALREADY_CANCELLED/HTTP 409", actual, "tests/test_learner_cancel_concurrency.py")


def _iso(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def perf_log_value():
    """Read the recorded performance run so the evidence row quotes the log verbatim."""
    path = os.path.join(ROOT, "docs", "checks", "perf-500.log")
    data = {"elapsed": None, "backend": "", "rows": {}}
    if not os.path.exists(path):
        return data
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if ":" not in line:
                continue
            key, _, value = line.partition(":")
            data["rows"][key.strip()] = value.strip()
    data["elapsed"] = float(data["rows"].get("elapsed_seconds", "nan"))
    data["backend"] = data["rows"].get("database_backend", "")
    return data


def ac4():
    db = fresh_db()
    session, _, _ = build(db, 300, 200)
    act, ntf = ActivityStub(), NotificationStub()
    started = time.perf_counter()
    res = handle_event(db, envelope(session, event_id="evd-ac4"), activity=act, notifier=ntf, settings=Settings())
    elapsed = time.perf_counter() - started
    refunds = db.scalar(select(func.count()).select_from(EntitlementRefund))
    recorded = perf_log_value()
    row("AC4", "500 条报名取消处理耗时（秒，性能日志实测）", "<= 60", f"{recorded['elapsed']:.3f}", "docs/checks/perf-500.log")
    row("AC4", "性能日志所用数据库后端", "PostgreSQL 16", recorded["backend"].split("(")[0].strip(), "docs/checks/perf-500.log")
    row("AC4", "性能日志 SQL 语句数（无 N+1）", "<= 40", recorded["rows"].get("sql_statements", "?"), "docs/checks/perf-500.log")
    row("AC4", "进程内复测耗时（秒，SQLite）", "<= 60", f"{elapsed:.3f}", "tests/test_ac4_perf_500.py")
    row("AC4", "500 条中扣过权益的退回流水条数", "300", str(refunds), "tests/test_ac4_perf_500.py")
    row("AC4", "处理结论", "processed", res.outcome, "tests/test_ac4_perf_500.py")
    row("AC4", "通知入队条数", "500 站内 + 150 订阅 = 650", f"{db.scalar(select(func.count()).select_from(NotificationLog))}", "tests/test_ac4_perf_500.py")
    row("AC4", "实测耗时是否满足 60 秒预算", "满足", "满足" if recorded["elapsed"] <= 60 and elapsed <= 60 else "超时", "docs/checks/perf-500.log")
    shot = os.path.join(ROOT, "docs", "checks", "perf-500-screenshot.png")
    shot_size = os.path.getsize(shot) if os.path.exists(shot) else 0
    row("AC4", "性能日志截图", "存在且非空 PNG", f"perf-500-screenshot.png {shot_size} 字节", "docs/checks/perf-500-screenshot.png")


def main():
    ac1(); ac2(); ac3(); ac4()
    out = os.path.join(ROOT, "docs", "checks", "ac-evidence.log")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    lines = ["AC编号|状态项|期望值|实测值|证据文件"]
    lines += ["|".join(r) for r in ROWS]
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    print(f"wrote {len(ROWS)} assertion rows to docs/checks/ac-evidence.log")
    for line in lines:
        print(line)


if __name__ == "__main__":
    main()
