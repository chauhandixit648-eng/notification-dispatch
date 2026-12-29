import logging
import os
import signal
import threading

from . import providers, queue
from .db import connect, migrate, now_ms

log = logging.getLogger("worker")


def process_one(conn, send=providers.send):
    """Run at most one job. Returns its new status, or None if nothing was runnable."""
    job = queue.claim(conn)
    if job is None:
        return None
    started = now_ms()
    try:
        message_id = send(job)
    except providers.PermanentError as exc:
        status = queue.fail(conn, job, str(exc), True, started)
    except providers.TransientError as exc:
        status = queue.fail(conn, job, str(exc), False, started)
    except Exception as exc:  # unknown provider bug: retry, never lose the job
        log.exception("unexpected provider error")
        status = queue.fail(conn, job, f"unexpected: {type(exc).__name__}", False, started)
    else:
        status = queue.succeed(conn, job, message_id, started)
    log.info("notification=%s channel=%s attempt=%s/%s -> %s",
             job["id"], job["channel"], job["attempts"], job["max_attempts"], status)
    return status


def run(stop, poll_seconds=0.2):
    conn = connect()
    try:
        while not stop.is_set():
            try:
                queue.reap_expired(conn)
                if process_one(conn) is None:
                    stop.wait(poll_seconds)
            except Exception:
                log.exception("worker loop error")
                stop.wait(1)
    finally:
        conn.close()


def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(name)s %(message)s")
    migrate()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    log.info("worker started")
    # Short sleeps keep Ctrl+C responsive on Windows.
    run(stop)


if __name__ == "__main__":
    main()
