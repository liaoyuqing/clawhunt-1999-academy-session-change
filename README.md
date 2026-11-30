# Academy session change handler

Consumer that processes `academy.session.cancelled` and `academy.session.rescheduled` events for the
member-space academy: it cancels or moves an academy session, refunds consumed entitlements, keeps
learning records and training-camp applications consistent, and notifies every affected learner.

## What it does

| Event | Effect |
| --- | --- |
| `academy.session.cancelled` | session + still-active enrollments move to `cancelled`, one refund row per
consumed entitlement (amount copied from the original debit, in integer fen), learning records move to
`cancelled`, accepted training-camp applications keep `accepted` but get `session_cancelled` and
`needs_manual_followup`, every learner is notified (inbox for all, mini-program subscription only for
learners who granted it) |
| `academy.session.rescheduled` | when the start time moves by at least 30 minutes the session times are
updated and `free_cancel_until = occurred_at + 48h` is written on the session and on every active
enrollment; a smaller move leaves the window untouched but still notifies |

A learner cancelling inside `free_cancel_until` is refunded regardless of the normal
`start_at - cancel_deadline_hours` deadline; after the window the normal deadline applies again and a
late cancellation is rejected with `CANCEL_DEADLINE_PASSED` (HTTP 400).

Concurrent cancellations of the same enrollment serialise on the enrollment row: `cancel_enrollment`
selects it with `SELECT ... FOR UPDATE` before it decides anything, so of two simultaneous requests one
writes the refund and the other returns `ENROLLMENT_ALREADY_CANCELLED` (HTTP 409) instead of a 500 or a
second refund. That behaviour is a property of the database, so
`tests/test_learner_cancel_concurrency.py` runs it with two real threads on PostgreSQL and skips itself on
the temporary SQLite backend, which has no row locks.

The refund row of a learner cancellation is keyed on the enrollment itself
(`uuid5('learner-cancel:<enrollment_id>')`, see `_refund_event_id` in
`acad/services/learner_cancel.py`), never on the event that opened the window, so a reschedule and a
later cancellation can never collide on `(event_id, enrollment_id)` and a second cancel request for the
same enrollment cannot produce a second refund.

## Idempotency

Three layers, so a broker redelivery can never double-refund or double-notify:

1. `processed_events.event_id` is the primary key and is claimed before any side effect; the claim row
   is then locked with `SELECT ... FOR UPDATE` until the transaction ends, so a racing consumer waits
   instead of half-applying, and a redelivery returns `outcome=duplicated` immediately.
2. `entitlement_refunds` is unique on `(event_id, enrollment_id)` and on `debit_entry_id`;
   `notification_logs` is unique on `(event_id, enrollment_id, channel)`.
3. The cancel branch only touches enrollments that are still active, so a second event for the same
   session refunds nothing and notifies nobody.

A failing notification channel never rolls back refunds: the row stays `pending_retry` and a later flush
sends it once.

## Layout

```
acad/
  config.py                 settings, all read from ACAD_* environment variables
  db.py ids.py models.py    SQLAlchemy 2 models: UUID ids, org_id/site_id, soft delete, integer fen
  events.py                 envelope parsing for both the nested and the flat payload form
  consumers/academy_session_change.py   handle_event entry point
  services/cancel.py        cancel flow
  services/reschedule.py    reschedule flow
  services/refunds.py       refund planning and writing
  services/learner_cancel.py  learner self-service cancel with the free window
  services/notifications.py inbox + subscription channels with retry
  mocks/activity_module.py  activity module stub
  mocks/notifier.py         notification stub
app/main.py                 FastAPI surface
alembic/versions/0001_initial.py   schema migration
tests/                      AC1..AC4 suites plus the two-thread learner cancel case
tools/emit_evidence.py      regenerates docs/checks/ac-evidence.log
tools/run_perf.py           regenerates docs/checks/perf-500.log
```

## Run it

Python 3.11 or newer.

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt      # Linux/macOS: .venv/bin/python
# point ACAD_DATABASE_URL at your own PostgreSQL 16 instance, then run the migration
.venv/Scripts/python -m alembic upgrade head
.venv/Scripts/python -m pytest -q
.venv/Scripts/python -m uvicorn app.main:app --port 8000
```

Without `ACAD_DATABASE_URL` the test suite creates a temporary SQLite file and calls
`Base.metadata.create_all`, so it runs with no external service. With the variable set, `conftest.py` runs
the real Alembic migration first, so the PostgreSQL path is exercised by the same commands.

## HTTP surface

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/internal/events/academy` | event envelope from the message broker |
| POST | `/api/v1/sessions/{session_id}/cancel` | learner cancellation, honours the free window |
| GET | `/api/v1/sessions/{session_id}/free-cancel-window` | current window for the app |
| GET | `/health` | liveness |

## Evidence

`docs/checks/ac-evidence.log` holds one line per assertion, in the fixed five column form
`AC编号|状态项|期望值|实测值|证据文件`, and is regenerated by `tools/emit_evidence.py` from a live run so it
cannot drift from the tests.

| AC | Scenario | Result |
| --- | --- | --- |
| AC1 | cancel a session with 30 enrollments (confirmed, waitlisted and pending review), 20 with a consumed entitlement | one activity call carrying all 30 ids, 20 refund rows, 30 cancelled |
| AC2 | redeliver the same event five times | notification count unchanged, refunds unchanged |
| AC3 | reschedule by 45 minutes, cancel 47h59m later | free window used, refund written |
| AC3 | cancel the same enrollment twice, and twice at the same instant on PostgreSQL | second request is a stable 409, exactly one refund row |
| AC4 | cancel with 500 enrollments | well inside the 60 second budget |

`docs/checks/pytest.log` and `docs/checks/pytest-postgres16.log` are the raw pytest output on SQLite and
on PostgreSQL 16 with pgvector, `docs/checks/clean-run.log` is a fresh-venv install and run, and
`docs/checks/perf-500.log` is the measured performance run.

Each log also ships as a rendered screenshot of the same file, so the performance claim can be read
visually without trusting a text file:

| Screenshot | Shows |
| --- | --- |
| `docs/checks/perf-500-screenshot.png` | the 500 enrollment run on PostgreSQL 16: elapsed_seconds, budget, SQL statement count, refund rows |
| `docs/checks/pytest-screenshot.png` | the SQLite suite result |
| `docs/checks/pytest-postgres16-screenshot.png` | the PostgreSQL 16 suite result |
| `docs/checks/clean-run-screenshot.png` | the fresh venv install and run |

The images are drawn from the log files by `tools/render_log_screenshot.ps1` and never edited by hand,
so regenerating them after a rerun keeps picture and log identical:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools/render_log_screenshot.ps1 -Source docs/checks/perf-500.log -Destination docs/checks/perf-500-screenshot.png -Title 'python tools/run_perf.py  (PostgreSQL 16 + pgvector)'
```

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `ACAD_DATABASE_URL` | _unset_ | SQLAlchemy URL, the only place credentials live |
| `ACAD_RESCHEDULE_THRESHOLD_MINUTES` | 30 | minimum move that opens the free window |
| `ACAD_FREE_CANCEL_HOURS` | 48 | length of the free window |
| `ACAD_CANCEL_DEADLINE_HOURS` | 24 | normal cancellation deadline before the start time |
| `ACAD_NOTIFY_BATCH_SIZE` | 200 | notification rows per flush |

No secret, credential or host address is stored in this repository; everything sensitive comes from the
environment.
