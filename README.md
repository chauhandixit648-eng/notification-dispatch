# Notification Dispatch Service

Queue-backed email / SMS / WhatsApp notifications from templates, for a D2C ethnic-wear brand.
Python, Flask, Pydantic and SQLite. Delivery providers are **mocked**; no real messages are sent.

## Run it

Needs Python 3.10+.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt

python -m app.cli migrate
python -m app.cli create-key admin admin    # prints the key once

python run.py                      # terminal 1: API on http://127.0.0.1:8000
python -m app.worker               # terminal 2: worker (activate the venv here too)
python demo.py <admin key>         # terminal 3: guided walkthrough

pytest -q                          # tests
```

API docs: <http://127.0.0.1:8000/docs> (Swagger UI, loads from a CDN). The source is [`openapi.yaml`](openapi.yaml).

## How it works

```
client -> API (auth, validate, render) -> notifications table (the queue) -> worker -> provider
                                                    |                          |
                                             rate_limits (token bucket)   delivery_attempts, dead_letters
```

```
queued -> processing -> sent
              |-> retrying -> processing ...
              |-> dead  (permanent error, or attempts exhausted) -> requeue -> queued
queued / retrying -> cancelled
```

| Requirement | Where |
|---|---|
| Schema, migrations, indexes | `migrations/`, applied by `app/db.py` |
| Validation | `app/schemas.py`, `app/templating.py` |
| Authentication, pagination, error format | `app/api.py` |
| Exponential backoff, dead letters | `app/queue.py` |
| Per-channel rate limiting | `claim()` in `app/queue.py` |
| Status endpoints | `GET /v1/notifications/{id}`, `GET /v1/status` |
| India locale | `app/locale_in.py` |

## Design decisions

- **The database is the queue.** A notification and its job are one row, so they cannot drift apart.
  Workers claim inside `BEGIN IMMEDIATE`, so two workers never claim the same job.
- **At-least-once delivery.** A crashed worker's lease (30 s) expires and the job is retried.
  If it crashed after the provider accepted the message, the customer may receive it twice.
- **Backoff:** 2 s, 4 s, 8 s, 16 s, doubling up to 15 min, each with 50-100% jitter.
- **Throttling is not failure.** A job waiting for a rate-limit token does not use up an attempt.
- **Text is rendered when queued**, so editing a template never changes messages already in the queue.
- **Money** is parsed as `Decimal`, never computed in floating point. Send it as a string.
- **Time** is stored as UTC and returned in IST.

## Configuration

| Variable | Default |
|---|---|
| `DATABASE_PATH` | `dispatch.db` |
| `PORT` | `8000` |
| `BACKOFF_BASE_MS` | `2000` |
| `BACKOFF_CAP_MS` | `900000` |
| `LEASE_MS` | `30000` (keep well above the provider timeout) |

## Before real use

- Replace `app/providers.py` with real provider calls, using timeouts shorter than the lease.
- SMS in India needs DLT-registered templates, and business-initiated WhatsApp messages need
  approved templates. `provider_template_id` stores the id but the mocks do not use it.
- A message containing `₹` is sent as Unicode SMS (70 characters per segment, not 160).
- SQLite suits a single host. For multiple hosts, move to PostgreSQL and claim jobs with
  `FOR UPDATE SKIP LOCKED`.
- Run behind HTTPS and a production WSGI server.
- Customer consent, opt-outs, key revocation and data retention are not implemented.
- All keys see all notifications; this is a single-brand internal service.
