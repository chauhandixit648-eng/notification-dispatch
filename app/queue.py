"""Durable job queue on the notifications table.

Delivery is at-least-once: if a worker dies after the provider accepted a message but
before recording it, the job is sent again once its lease expires.
"""
import os
import random
import uuid

from .db import now_ms, transaction

BACKOFF_BASE_MS = int(os.environ.get("BACKOFF_BASE_MS", 2000))
BACKOFF_CAP_MS = int(os.environ.get("BACKOFF_CAP_MS", 15 * 60 * 1000))
LEASE_MS = int(os.environ.get("LEASE_MS", 30_000))


def backoff_ms(attempt, rand=random.random):
    """base * 2^(attempt-1), capped, with 50-100% jitter so retries don't arrive in lockstep."""
    delay = min(BACKOFF_CAP_MS, BACKOFF_BASE_MS * 2 ** (attempt - 1))
    return int(delay * (0.5 + rand() / 2))


def _refill(limit, now):
    elapsed = max(0, now - limit["updated_at"])
    return min(limit["capacity"], limit["tokens"] + elapsed * limit["per_minute"] / 60_000)


def claim(conn, now=None):
    """Lease the oldest due job whose channel has a rate-limit token. None if nothing can run.

    Token bucket per channel, stored in the database so all workers share it. A throttled
    job just stays queued; waiting for a token never uses up a retry attempt.
    """
    with transaction(conn):
        now = now or now_ms()
        best = None
        for limit in conn.execute("SELECT * FROM rate_limits").fetchall():
            tokens = _refill(limit, now)
            if tokens < 1:
                continue
            job = conn.execute(
                "SELECT * FROM notifications WHERE channel = ? AND status IN ('queued', 'retrying') "
                "AND next_attempt_at <= ? ORDER BY next_attempt_at, id LIMIT 1",
                (limit["channel"], now),
            ).fetchone()
            if job and (best is None or job["next_attempt_at"] < best[0]["next_attempt_at"]):
                best = (job, tokens)
        if best is None:
            return None
        job, tokens = best
        lease = uuid.uuid4().hex
        conn.execute("UPDATE rate_limits SET tokens = ?, updated_at = ? WHERE channel = ?",
                     (tokens - 1, now, job["channel"]))
        conn.execute(
            "UPDATE notifications SET status = 'processing', attempts = attempts + 1, lease_token = ?, "
            "lease_expires_at = ?, updated_at = ? WHERE id = ?",
            (lease, now + LEASE_MS, now, job["id"]),
        )
        return dict(conn.execute("SELECT * FROM notifications WHERE id = ?", (job["id"],)).fetchone())


def _record(conn, job, outcome, error, started, now):
    conn.execute(
        "INSERT INTO delivery_attempts (notification_id, attempt_no, outcome, error, started_at, finished_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (job["id"], job["attempts"], outcome, error, started, now),
    )


def _still_ours(conn, job):
    return conn.execute(
        "SELECT 1 FROM notifications WHERE id = ? AND status = 'processing' AND lease_token = ?",
        (job["id"], job["lease_token"]),
    ).fetchone() is not None


def _retry_or_bury(conn, job, error, permanent, now):
    exhausted = job["attempts"] >= job["max_attempts"]
    if permanent or exhausted:
        status, next_at = "dead", job["next_attempt_at"]
        conn.execute(
            "INSERT INTO dead_letters (notification_id, reason, error, attempts, created_at) VALUES (?, ?, ?, ?, ?)",
            (job["id"], "permanent_error" if permanent else "max_attempts_exhausted", error, job["attempts"], now),
        )
    else:
        status, next_at = "retrying", now + backoff_ms(job["attempts"])
    conn.execute(
        "UPDATE notifications SET status = ?, next_attempt_at = ?, last_error = ?, lease_token = NULL, "
        "lease_expires_at = NULL, updated_at = ? WHERE id = ?",
        (status, next_at, error, now, job["id"]),
    )
    return status


def succeed(conn, job, provider_msg_id, started, now=None):
    with transaction(conn):
        now = now or now_ms()
        if not _still_ours(conn, job):
            return None  # lease lost; the newer owner decides the outcome
        _record(conn, job, "sent", None, started, now)
        conn.execute(
            "UPDATE notifications SET status = 'sent', provider_msg_id = ?, sent_at = ?, last_error = NULL, "
            "lease_token = NULL, lease_expires_at = NULL, updated_at = ? WHERE id = ?",
            (provider_msg_id, now, now, job["id"]),
        )
        return "sent"


def fail(conn, job, error, permanent, started, now=None):
    with transaction(conn):
        now = now or now_ms()
        if not _still_ours(conn, job):
            return None
        _record(conn, job, "permanent_error" if permanent else "transient_error", error, started, now)
        return _retry_or_bury(conn, job, error, permanent, now)


def reap_expired(conn, now=None):
    """Return jobs abandoned by a crashed or hung worker to the queue (or dead-letter them)."""
    with transaction(conn):
        now = now or now_ms()
        rows = conn.execute(
            "SELECT * FROM notifications WHERE status = 'processing' AND lease_expires_at < ?", (now,)
        ).fetchall()
        for job in rows:
            error = "worker lease expired"
            _record(conn, job, "lease_expired", error, job["updated_at"], now)
            _retry_or_bury(conn, job, error, False, now)
        return len(rows)
