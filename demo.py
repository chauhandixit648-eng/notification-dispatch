"""End-to-end walkthrough for the screen recording. Uses only the standard library.

Terminal 1:  python run.py
Terminal 2:  python -m app.worker
Terminal 3:  python demo.py <admin api key>
"""
import json
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"


def call(method, path, body=None, key=None, headers=None, show=True):
    all_headers = {"Content-Type": "application/json", **(headers or {})}
    if key:
        all_headers["Authorization"] = f"Bearer {key}"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(BASE + path, data=data, headers=all_headers, method=method)
    try:
        with urllib.request.urlopen(request) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
    result = json.loads(raw) if raw else None
    if show:
        print(f"\n> {method} {path}  ->  {status}")
        print(json.dumps(result, indent=2, ensure_ascii=False))
    return status, result


def step(title):
    if sys.stdin.isatty():
        input(f"\n=== {title} ===  (press Enter)")
    else:
        print(f"\n=== {title} ===")


def wait_for(notification_id, key):
    last = None
    for _ in range(120):
        _, n = call("GET", f"/v1/notifications/{notification_id}", key=key, show=False)
        state = (n["status"], n["attempts"])
        if state != last:
            print(f"  #{notification_id}: {n['status']} (attempt {n['attempts']}/{n['max_attempts']})")
            last = state
        if n["status"] in ("sent", "dead"):
            break
        time.sleep(0.25)
    else:
        sys.exit("Timed out. Is the worker running (python -m app.worker)?")
    call("GET", f"/v1/notifications/{notification_id}", key=key)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # so ₹ prints on Windows
    if len(sys.argv) != 2:
        sys.exit("usage: python demo.py <admin api key>")
    key = sys.argv[1]
    suffix = str(int(time.time()))

    step("1. Authentication and the error format")
    call("GET", "/v1/templates")

    step("2. Create a template")
    status, template = call("POST", "/v1/templates", {
        "name": f"order_confirmed_{suffix}", "channel": "email",
        "subject": "Order {{order_id}} confirmed",
        "body": "Namaste {{name}}, we received {{amount}} on {{order_date}}.",
        "variables": {"order_id": "string", "name": "string", "amount": "money", "order_date": "date"},
    }, key)
    if status != 201:
        sys.exit("Could not create the template. Check the admin key.")
    values = {"order_id": "KV-1001", "name": "Asha", "amount": "123456.5", "order_date": "29/12/2026"}

    def queue_one(recipient, **extra):
        headers = extra.pop("headers", None)
        return call("POST", "/v1/notifications",
                    {"template_id": template["id"], "recipient": recipient, "variables": values, **extra},
                    key, headers)[1]

    step("3. Validation error")
    call("POST", "/v1/notifications", {"template_id": template["id"], "recipient": "not-an-email"}, key)

    step("4. Send with an idempotency key, then repeat it (no duplicate)")
    idem = {"Idempotency-Key": f"KV-1001-{suffix}"}
    first = queue_one("asha@example.com", headers=dict(idem))
    queue_one("asha@example.com", headers=dict(idem))
    wait_for(first["id"], key)

    step("5. Temporary failures: exponential backoff, then success")
    wait_for(queue_one("asha+flaky@example.com")["id"], key)

    step("6. Dead letters: attempts exhausted, and a permanent failure")
    wait_for(queue_one("asha+down@example.com", max_attempts=3)["id"], key)
    wait_for(queue_one("asha+bounce@example.com")["id"], key)
    _, letters = call("GET", "/v1/dead-letters?per_page=2", key=key)

    step("7. Requeue a dead letter")
    call("POST", f"/v1/dead-letters/{letters['data'][1]['id']}/requeue", key=key)

    step("8. Per-channel rate limit: email throttled to 1 every 2 seconds")
    _, limits = call("GET", "/v1/rate-limits", key=key)
    original = next(x for x in limits["data"] if x["channel"] == "email")
    try:
        call("PUT", "/v1/rate-limits/email", {"capacity": 1, "per_minute": 30}, key)
        ids = [queue_one(f"user{i}@example.com")["id"] for i in range(4)]
        for notification_id in ids:
            wait_for(notification_id, key)
    finally:
        call("PUT", "/v1/rate-limits/email",
             {"capacity": original["capacity"], "per_minute": original["per_minute"]}, key)

    step("9. Pagination and queue status")
    call("GET", "/v1/notifications?per_page=2&page=1&status=sent", key=key)
    call("GET", "/v1/status", key=key)


if __name__ == "__main__":
    main()
