import re
from pathlib import Path

import pytest
import yaml

from app import locale_in, queue, worker
from app.api import create_app
from app.db import connect, migrate, now_ms
from app.templating import sms_segments

SPEC = yaml.safe_load((Path(__file__).parent.parent / "openapi.yaml").read_text(encoding="utf-8"))


@pytest.fixture
def env(tmp_path, monkeypatch):
    path = str(tmp_path / "test.db")
    monkeypatch.setenv("DATABASE_PATH", path)
    monkeypatch.setattr(queue, "BACKOFF_BASE_MS", 1000)
    app = create_app(path)
    from app.cli import create_key
    client = app.test_client()
    admin = {"Authorization": f"Bearer {create_key('admin', 'admin')}"}
    sender = {"Authorization": f"Bearer {create_key('shop', 'sender')}"}
    conn = connect(path)
    yield client, admin, sender, conn
    conn.close()


def make_template(client, admin, channel="email", name="order_confirmed"):
    payload = {"name": name, "channel": channel, "body": "Hi {{name}}, paid {{amount}} on {{day}}",
               "variables": {"name": "string", "amount": "money", "day": "date"}}
    if channel == "email":
        payload["subject"] = "Order for {{name}}"
    response = client.post("/v1/templates", json=payload, headers=admin)
    assert response.status_code == 201, response.json
    return response.json["id"]


def payload(template_id, recipient="asha@example.com", **extra):
    return {"template_id": template_id, "recipient": recipient,
            "variables": {"name": "Asha", "amount": "12345678.5", "day": "2026-12-29"}, **extra}


def send(client, headers, template_id, recipient="asha@example.com", **extra):
    response = client.post("/v1/notifications", json=payload(template_id, recipient, **extra), headers=headers)
    assert response.status_code == 202, response.json
    return response.json["id"]


def make_due(conn):
    conn.execute("UPDATE notifications SET next_attempt_at = 0 WHERE status = 'retrying'")


@pytest.mark.parametrize("value,expected", [
    (0, "₹0.00"), (999, "₹999.00"), (1000, "₹1,000.00"), ("100000", "₹1,00,000.00"),
    ("12345678.5", "₹1,23,45,678.50"), (-150000, "-₹1,50,000.00"),
])
def test_inr(value, expected):
    assert locale_in.format_inr(value) == expected


@pytest.mark.parametrize("value", ["1.234", "1,000", "NaN", "1e5", True, None])
def test_inr_rejects(value):
    with pytest.raises(ValueError):
        locale_in.format_inr(value)


def test_dates_are_ist():
    assert locale_in.display_datetime(locale_in.parse_datetime("2026-12-31T20:00:00+00:00")) == "01/01/2027 01:30 IST"
    with pytest.raises(ValueError):
        locale_in.parse_datetime("2026-12-31T20:00:00")
    with pytest.raises(ValueError):
        locale_in.format_date("31/02/2026")


def test_rupee_sign_forces_unicode_sms():
    assert sms_segments("a" * 160) == 1
    assert sms_segments("₹" + "a" * 70) == 2


def test_auth_and_error_shape(env):
    client, admin, sender, _ = env
    for response, status in [
        (client.get("/v1/templates"), 401),
        (client.post("/v1/templates", json={}, headers=sender), 403),
        (client.post("/v1/templates", data="{bad", content_type="application/json", headers=admin), 400),
        (client.post("/v1/templates", json={"nope": 1}, headers=admin), 422),
        (client.get("/v1/notifications?per_page=1000", headers=sender), 422),
        (client.get("/v1/notifications/999", headers=sender), 404),
        (client.get("/nope"), 404),
        (client.get("/v1/templates/99999999999999999999", headers=sender), 404),
        (client.delete("/v1/status", headers=admin), 405),
    ]:
        assert response.status_code == status
        assert set(response.json["error"]) == {"code", "message", "details", "request_id"}


def test_render_locale_and_validation(env):
    client, admin, sender, _ = env
    tid = make_template(client, admin)
    nid = send(client, sender, tid)
    body = client.get(f"/v1/notifications/{nid}", headers=sender).json["body"]
    assert body == "Hi Asha, paid ₹1,23,45,678.50 on 29/12/2026"
    bad = client.post("/v1/notifications", headers=sender,
                      json={"template_id": tid, "recipient": "x@y", "variables": {}})
    assert bad.status_code == 422
    injected = payload(tid)
    injected["variables"]["name"] = "a\r\nBcc: x@evil.com"
    assert client.post("/v1/notifications", json=injected, headers=sender).status_code == 422


def test_phone_is_normalised(env):
    client, admin, sender, _ = env
    nid = send(client, sender, make_template(client, admin, "sms"), "098765 43210")
    assert client.get(f"/v1/notifications/{nid}", headers=sender).json["recipient"] == "+919876543210"


def test_idempotency(env):
    client, admin, sender, _ = env
    tid = make_template(client, admin)
    headers = {**sender, "Idempotency-Key": "order-1"}
    first = client.post("/v1/notifications", json=payload(tid), headers=headers)
    again = client.post("/v1/notifications", json=payload(tid), headers=headers)
    other = client.post("/v1/notifications", json=payload(tid, "b@example.com"), headers=headers)
    assert (first.status_code, again.status_code, other.status_code) == (202, 200, 409)
    assert first.json["id"] == again.json["id"]


def test_retry_with_exponential_backoff_then_success(env):
    client, admin, sender, conn = env
    nid = send(client, sender, make_template(client, admin), "asha+flaky@example.com")
    delays = []
    for _ in range(2):
        before = now_ms()
        assert worker.process_one(conn) == "retrying"
        row = conn.execute("SELECT next_attempt_at FROM notifications").fetchone()
        delays.append(row[0] - before)
        assert worker.process_one(conn) is None  # not due yet
        make_due(conn)
    assert worker.process_one(conn) == "sent"
    assert 500 <= delays[0] <= 1100 and 1000 <= delays[1] <= 2100
    history = client.get(f"/v1/notifications/{nid}", headers=sender).json["history"]
    assert [h["outcome"] for h in history] == ["transient_error", "transient_error", "sent"]


def test_backoff_is_capped():
    assert queue.backoff_ms(50, rand=lambda: 1.0) == queue.BACKOFF_CAP_MS


def test_dead_letter_and_requeue(env):
    client, admin, sender, conn = env
    tid = make_template(client, admin)
    send(client, sender, tid, "a+bounce@example.com")
    assert worker.process_one(conn) == "dead"
    send(client, sender, tid, "b+down@example.com", max_attempts=2)
    assert worker.process_one(conn) == "retrying"
    make_due(conn)
    assert worker.process_one(conn) == "dead"

    letters = client.get("/v1/dead-letters", headers=admin).json["data"]
    assert [x["reason"] for x in letters] == ["max_attempts_exhausted", "permanent_error"]
    url = f"/v1/dead-letters/{letters[0]['id']}/requeue"
    requeued = client.post(url, headers=admin)
    assert requeued.status_code == 202 and requeued.json["attempts"] == 0
    assert client.post(url, headers=admin).status_code == 409


def test_rate_limit_is_per_channel_and_costs_no_attempt(env):
    client, admin, sender, conn = env
    client.put("/v1/rate-limits/email", json={"capacity": 2, "per_minute": 60}, headers=admin)
    email = make_template(client, admin)
    sms = make_template(client, admin, "sms")
    for _ in range(4):
        send(client, sender, email)
    send(client, sender, sms, "9876543210")
    start = now_ms()
    claimed = []
    while job := queue.claim(conn, now=start + 5):
        claimed.append(job["channel"])
    assert sorted(claimed) == ["email", "email", "sms"]
    assert queue.claim(conn, now=start + 1100)["channel"] == "email"  # one token per second
    assert queue.claim(conn, now=start + 1100) is None
    waiting = conn.execute("SELECT attempts FROM notifications WHERE status = 'queued'").fetchall()
    assert [r[0] for r in waiting] == [0]


def test_crashed_worker_job_is_recovered_and_stale_result_ignored(env):
    client, admin, sender, conn = env
    send(client, sender, make_template(client, admin))
    stale = queue.claim(conn)
    assert queue.reap_expired(conn, now=now_ms() + queue.LEASE_MS + 1000) == 1
    assert queue.succeed(conn, stale, "late", now_ms()) is None
    assert conn.execute("SELECT status FROM notifications").fetchone()[0] == "retrying"


def test_concurrent_workers_never_double_send(env):
    import threading
    client, admin, sender, conn = env
    tid = make_template(client, admin)
    for _ in range(15):
        send(client, sender, tid)
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    sent = []

    def drain():
        own = connect(path)
        while worker.process_one(own, send=lambda job: sent.append(job["id"]) or "ok"):
            pass
        own.close()

    threads = [threading.Thread(target=drain) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(sent) == len(set(sent)) == 15


def test_future_send_and_cancel(env):
    client, admin, sender, conn = env
    nid = send(client, sender, make_template(client, admin), send_at="01/01/2099 10:00")
    assert worker.process_one(conn) is None
    assert client.post(f"/v1/notifications/{nid}/cancel", headers=sender).json["status"] == "cancelled"
    assert client.post(f"/v1/notifications/{nid}/cancel", headers=sender).status_code == 409


def test_pagination(env):
    client, admin, sender, _ = env
    tid = make_template(client, admin)
    ids = [send(client, sender, tid) for _ in range(5)]
    page = client.get("/v1/notifications?per_page=2&page=2", headers=sender).json
    assert [n["id"] for n in page["data"]] == [ids[2], ids[1]]
    assert page["pagination"]["total"] == 5 and page["pagination"]["total_pages"] == 3


def test_migrations_are_repeatable(tmp_path):
    path = str(tmp_path / "m.db")
    assert migrate(path) == ["001_init", "002_default_rate_limits"]
    assert migrate(path) == []


def test_every_route_is_documented(env):
    app = env[0].application
    actual = {(re.sub(r"<(?:[^<>]*:)?(\w+)>", r"{\1}", rule.rule), method.lower())
              for rule in app.url_map.iter_rules() if rule.endpoint != "static"
              for method in rule.methods - {"HEAD", "OPTIONS"}}
    documented = {(path, method) for path, item in SPEC["paths"].items()
                  for method in item if method != "parameters"}
    assert actual == documented


def test_responses_match_the_spec(env):
    try:  # jsonschema loads a compiled DLL that Windows Application Control may block
        from jsonschema import Draft4Validator
    except ImportError as exc:
        pytest.skip(f"jsonschema cannot be loaded: {exc}")
    client, admin, sender, conn = env
    tid = make_template(client, admin)
    nid = send(client, sender, tid, "a+bounce@example.com")
    worker.process_one(conn)

    def check(schema_name, data):
        schema = {"$ref": f"#/components/schemas/{schema_name}", "components": _nullable(SPEC["components"])}
        Draft4Validator(schema).validate(data)

    check("Template", client.get(f"/v1/templates/{tid}", headers=sender).json)
    check("Notification", client.get(f"/v1/notifications/{nid}", headers=sender).json)
    check("DeadLetter", client.get("/v1/dead-letters", headers=admin).json["data"][0])
    check("Error", client.get("/v1/status").json)


def _nullable(node):
    """Translate OpenAPI 3.0 `nullable` into plain JSON Schema."""
    if isinstance(node, list):
        return [_nullable(x) for x in node]
    if not isinstance(node, dict):
        return node
    out = {k: _nullable(v) for k, v in node.items() if k != "nullable"}
    if node.get("nullable"):
        return {"anyOf": [out, {"type": "null"}]}
    return out
