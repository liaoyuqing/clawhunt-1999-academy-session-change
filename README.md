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
learners who granted it); the notice text carries the event `cancel_reason` summary, or `课期取消` when the
body has none |
| `academy.session.rescheduled` | every event updates the stored start/end times. When either time moves
by at least 30 minutes, `free_cancel_until = occurred_at + 48h` is written on the session and on every
active enrollment and active learners are notified. A smaller move returns `below_threshold`: it leaves
the free window untouched and sends no notification. |

A learner cancelling inside `free_cancel_until` is refunded regardless of the normal
`start_at - cancel_deadline_hours` deadline; after the window the normal deadline applies again and a
late cancellation is rejected with `CANCEL_DEADLINE_PASSED` (HTTP 400).

Concurrent cancellations of the same enrollment serialise on the enrollment row: `cancel_enrollment`
selects it with `SELECT ... FOR UPDATE` before it decides anything, so of two simultaneous requests one
writes the refund and the other returns `ENROLLMENT_ALREADY_CANCELLED` (HTTP 409) instead of a 500 or a
second refund. That behaviour is a property of the database, so
`tests/test_learner_cancel_concurrency.py` runs it with two real threads on PostgreSQL and skips itself on
the temporary SQLite backend, which has no row locks. `tools/emit_evidence.py` also runs the same two
threads and a barrier on PostgreSQL; when only SQLite is configured, its evidence row explicitly says
`未运行（仅 PostgreSQL）` and never substitutes a sequential result.

The refund row of a learner cancellation is keyed on the enrollment itself
(`uuid5('learner-cancel:<enrollment_id>')`, see `_refund_event_id` in
`acad/services/learner_cancel.py`), never on the event that opened the window, so a reschedule and a
later cancellation can never collide on `(event_id, enrollment_id)` and a second cancel request for the
same enrollment cannot produce a second refund.

## Inbound event contract

Both events accept the nested `payload` form and the flat top-level form; the consumer flattens both into
one body mapping before handling (`acad/events.py::_merge_payload`).

| Event | Body field | Meaning |
| --- | --- | --- |
| `academy.session.cancelled` | `cancel_reason` | Human readable cancellation reason supplied by the upstream academy service. It is collapsed to one line and truncated to 120 characters (`…` appended) before it is written into the inbox notice and the mini-program subscription message as the `取消原因` summary. When the field is missing or blank the copy falls back to the fixed default `课期取消`. |
| `academy.session.rescheduled` | `old_start_at`, `old_end_at`, `new_start_at`, `new_end_at` | ISO timestamps that bracket the move; any value missing from the body falls back to the stored session row. A move of at least `ACAD_RESCHEDULE_THRESHOLD_MINUTES` opens the free window. |

The academy service that emits these events is the counterpart of this consumer (order dependency S3-MINI
for the mini-program side); the reason field is the only extra contract this handler relies on, and it is
read but never trusted for control flow: an unknown or overly long value is summarised, not acted on.

## Idempotency

Four layers protect business data and make external delivery retry-safe when the adapter honours the
provider contract:

1. `processed_events.event_id` is the primary key and is claimed before any side effect; the claim row
   is then locked with `SELECT ... FOR UPDATE` until the transaction ends, so a racing consumer waits
   instead of half-applying, and a redelivery returns `outcome=duplicated` immediately.
2. `entitlement_refunds` is unique on `(event_id, enrollment_id)` and on `debit_entry_id`;
   `notification_logs` is unique on `(event_id, enrollment_id, channel)`.
3. The cancel branch only touches enrollments that are still active, so a second event for the same
   session refunds nothing and notifies nobody.
4. Every delivery call carries `academy-session-notice:<notification_logs.id>` as its idempotency key.
   `NotificationStub` keeps a provider-side ledger and returns the first provider reference for the same
   key, without sending again. `test_ac2_send_then_uncommitted_redelivery_only_sends_once` sends both
   channels, drops the actual confirmation commit to simulate a crash before it lands, then
   redelivers and proves the external send count stays unchanged. **A production adapter must persist
   that key atomically with its side effect, or query the provider before retrying.** Without that
   contract, a crash after provider acceptance but before the outbox commit remains an at-least-once
   duplicate window; this repository does not claim the stub can enforce a third party’s contract.

A failing notification channel never rolls back refunds: the row stays `pending_retry` and a later flush
retries it with the same provider key.

`stats.notifications_sent` counts confirmed outbox rows, not distinct provider sends. On a redelivery that
re-confirms an already accepted row the counter rises again while the provider key keeps the external send
count flat, so read it as an outbox progress marker, not as an exactly-once guarantee.

`processed_events` and `activity_cancel_receipts` are internal idempotency/receipt ledgers, not business
aggregates. Their event-keyed identity and short claim/receipt lifecycle are intentionally append-only:
a new row is inserted on first claim, existing lifecycle fields are updated as processing progresses, and
they are never physically deleted or soft-deleted during normal operation. Keeping the event history
makes replay, audit and crash recovery explainable, while the business tables retain the common
`id/org_id/site_id/created_at/created_by/updated_at/deleted_at` columns.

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
  mocks/notifier.py         notification stub with provider-side idempotency keys
app/main.py                 FastAPI surface with startup-validated shared engine
alembic/versions/0001_initial.py   business tables
alembic/versions/0002_subscription_base_columns.py   subscription audit columns
tests/                      AC1..AC4, notification crash-window and runtime suites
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

`app.main:create_app` resolves settings once and starts one shared engine in the FastAPI lifespan.
Starting the service with an empty or whitespace-only `ACAD_DATABASE_URL` fails during startup with
`ACAD_DATABASE_URL is required at service startup`; request handlers reuse `app.state.engine` and
`app.state.session_factory`, and shutdown disposes the engine. There is no built-in service database
fallback.

The test suite is deliberately different: without `ACAD_DATABASE_URL`, `conftest.py` creates a temporary
SQLite file and calls `Base.metadata.create_all`; with the variable set, it runs the real Alembic
migration first, so the PostgreSQL path is exercised by the same commands.

## HTTP surface

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/internal/events/academy` | event envelope from the message broker |
| POST | `/api/v1/sessions/{session_id}/cancel` | learner cancellation, honours the free window |
| GET | `/api/v1/sessions/{session_id}/free-cancel-window` | current window for the app |
| GET | `/health` | liveness |

## Evidence

`docs/checks/ac-evidence.log` holds one line per assertion, in the fixed five column form
`AC编号|状态项|期望值|实测值|证据文件`, and is regenerated by `tools/emit_evidence.py` from live scenarios;
values are measured by the generator, and the PostgreSQL concurrency row is produced only by two real
threads on that backend. The generator's own stdout is kept in `docs/checks/emit-evidence.log`, so every
AC2 line points at the run it came from; that run seeds the same dataset as
`tests/test_ac2_idempotent_notify.py::_seed` (20 paid learners with a subscription grant + 10 unpaid =
30 inbox + 20 subscription = 50 sends), which is exactly the count the suite asserts.

| AC | Scenario | Result |
| --- | --- | --- |
| AC1 | cancel a session with 30 enrollments (confirmed, waitlisted and pending review), 20 with a consumed entitlement | one activity call carrying all 30 ids, 20 refund rows, 30 cancelled |
| AC1 | cancel with a `cancel_reason` on the event, and cancel with none | the body reason appears in both inbox and subscription copy; no reason falls back to `课期取消`; an overlong reason is truncated |
| AC2 | redeliver the same event five times | notification count unchanged, refunds unchanged |
| AC2 | cancel 50 enrollments with `ACAD_NOTIFY_BATCH_SIZE=7` | delivery is chunked; all 50 notices and 20 refunds are preserved |
| AC2 | send both channels, lose the confirmation commit, then redeliver | provider keys deduplicate; each channel is sent once |
| AC3 | reschedule by 45 minutes, cancel 47h59m later | free window used, refund written |
| AC3 | reschedule by 29 minutes | times updated, no free window, no notification |
| AC3 | cancel the same enrollment twice, and twice at the same instant on PostgreSQL | second request is a stable 409, exactly one refund row |
| AC4 | cancel with 500 enrollments | well inside the 60 second budget; 500 inbox + 150 authorised subscription notices |

`docs/checks/pytest.log` and `docs/checks/pytest-postgres16.log` are the raw pytest output on SQLite and
on PostgreSQL 16 with pgvector, `docs/checks/clean-run.log` is a fresh-venv install and run, and
`docs/checks/perf-500.log` is the measured performance run. `docs/checks/emit-evidence.log` is the
evidence-table run itself: it prints the 42-line table (header + 41 assertion rows) and ends with `EXIT=0`.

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
| `ACAD_DATABASE_URL` | _unset_ | SQLAlchemy URL, required at service startup; tests may leave it empty for SQLite |
| `ACAD_RESCHEDULE_THRESHOLD_MINUTES` | 30 | minimum move that opens the free window |
| `ACAD_FREE_CANCEL_HOURS` | 48 | length of the free window |
| `ACAD_CANCEL_DEADLINE_HOURS` | 24 | normal cancellation deadline before the start time |
| `ACAD_NOTIFY_BATCH_SIZE` | 500 | maximum outbox rows per delivery chunk; with the consumer caller-owned commit it does not change notice counts |

No secret, credential or host address is stored in this repository; everything sensitive comes from the
environment.
