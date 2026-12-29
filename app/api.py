import hashlib
import json
import sqlite3
import uuid
from functools import wraps
from pathlib import Path

from flask import Flask, g, jsonify, request, send_file
from pydantic import ValidationError
from werkzeug.exceptions import HTTPException

from . import locale_in, schemas, templating
from .cli import hash_key
from .db import connect, db_path, migrate, now_ms, transaction
from .errors import ApiError, invalid

ROOT = Path(__file__).resolve().parent.parent

DOCS_HTML = """<!doctype html><meta charset="utf-8"><title>Notification Dispatch API</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css">
<div id="ui"></div>
<script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
<script>SwaggerUIBundle({url: "/openapi.yaml", dom_id: "#ui", persistAuthorization: true});</script>"""


def db():
    if "db" not in g:
        g.db = connect(g.db_file)
    return g.db


def error_response(status, code, message, details=None):
    body = {"error": {"code": code, "message": message, "details": details or [],
                      "request_id": g.get("request_id")}}
    return jsonify(body), status


def auth(admin=False):
    def wrap(view):
        @wraps(view)
        def inner(*args, **kwargs):
            scheme, _, key = request.headers.get("Authorization", "").partition(" ")
            client = None
            if scheme.lower() == "bearer" and key:
                client = db().execute("SELECT * FROM api_clients WHERE key_hash = ?",
                                      (hash_key(key.strip()),)).fetchone()
            if client is None:
                raise ApiError(401, "unauthorized", "A valid Bearer API key is required")
            if admin and client["role"] != "admin":
                raise ApiError(403, "forbidden", "This action needs an admin key")
            g.client = client
            return view(*args, **kwargs)
        return inner
    return wrap


def parse(model, data):
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        details = [{"field": ".".join(str(p) for p in e["loc"]) or "body", "issue": e["msg"]}
                   for e in exc.errors()]
        raise ApiError(422, "validation_error", "Request validation failed", details) from None


def body(model):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, "invalid_json", "Send a JSON object with Content-Type: application/json")
    return parse(model, data)


def paginate(sql_from, where, params, query, serialise, columns="*", order="id DESC"):
    clause = f" WHERE {' AND '.join(where)}" if where else ""
    total = db().execute(f"SELECT COUNT(*) FROM {sql_from}{clause}", params).fetchone()[0]
    rows = db().execute(f"SELECT {columns} FROM {sql_from}{clause} ORDER BY {order} LIMIT ? OFFSET ?",
                        [*params, query.per_page, (query.page - 1) * query.per_page]).fetchall()
    return jsonify({
        "data": [serialise(r) for r in rows],
        "pagination": {
            "page": query.page, "per_page": query.per_page, "total": total,
            "total_display": locale_in.format_number(total),
            "total_pages": -(-total // query.per_page),
        },
    })


def template_json(r):
    return {
        "id": r["id"], "name": r["name"], "channel": r["channel"], "subject": r["subject"],
        "body": r["body"], "variables": json.loads(r["variables"]),
        "provider_template_id": r["provider_template_id"], "version": r["version"],
        "created_at": locale_in.timestamp(r["created_at"]), "updated_at": locale_in.timestamp(r["updated_at"]),
    }


def notification_json(r):
    waiting = r["status"] in ("queued", "retrying")
    return {
        "id": r["id"], "channel": r["channel"], "recipient": r["recipient"],
        "template_id": r["template_id"], "template_version": r["template_version"],
        "subject": r["subject"], "body": r["body"], "status": r["status"],
        "attempts": r["attempts"], "max_attempts": r["max_attempts"], "last_error": r["last_error"],
        "provider_message_id": r["provider_msg_id"],
        "next_attempt_at": locale_in.timestamp(r["next_attempt_at"]) if waiting else None,
        "created_at": locale_in.timestamp(r["created_at"]), "sent_at": locale_in.timestamp(r["sent_at"]),
    }


def dead_letter_json(r):
    return {
        "id": r["id"], "notification_id": r["notification_id"], "channel": r["channel"],
        "recipient": r["recipient"], "reason": r["reason"], "error": r["error"], "attempts": r["attempts"],
        "created_at": locale_in.timestamp(r["created_at"]),
    }


def find_template(template_id):
    row = db().execute("SELECT * FROM templates WHERE id = ? AND active = 1", (template_id,)).fetchone()
    if row is None:
        raise ApiError(404, "not_found", "Template not found")
    return row


def find_notification(notification_id):
    row = db().execute("SELECT * FROM notifications WHERE id = ?", (notification_id,)).fetchone()
    if row is None:
        raise ApiError(404, "not_found", "Notification not found")
    return row


def create_app(database=None):
    database = database or db_path()
    migrate(database)
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
    app.json.sort_keys = False
    app.json.ensure_ascii = False  # send ₹ as ₹, not \u20b9

    @app.before_request
    def start():
        g.db_file = database
        g.request_id = uuid.uuid4().hex

    @app.after_request
    def tag(response):
        response.headers["X-Request-ID"] = g.get("request_id", "")
        return response

    @app.teardown_request
    def close(_exc):
        conn = g.pop("db", None)
        if conn:
            conn.close()

    # ---- errors: one shape for everything ----
    @app.errorhandler(ApiError)
    def on_api_error(exc):
        response, status = error_response(exc.status, exc.code, exc.message, exc.details)
        if status == 401:
            response.headers["WWW-Authenticate"] = "Bearer"
        return response, status

    @app.errorhandler(HTTPException)
    def on_http_error(exc):
        return error_response(exc.code, exc.name.lower().replace(" ", "_"), exc.description)

    @app.errorhandler(OverflowError)
    def on_huge_id(_exc):
        return error_response(404, "not_found", "Resource not found")

    @app.errorhandler(Exception)
    def on_crash(exc):
        app.logger.exception("unhandled error request_id=%s", g.get("request_id"))
        return error_response(500, "internal_error", "Something went wrong")

    # ---- public ----
    @app.get("/health")
    def health():
        db().execute("SELECT 1 FROM schema_migrations LIMIT 1")
        return jsonify({"status": "ok", "time": locale_in.timestamp(now_ms())})

    @app.get("/openapi.yaml")
    def openapi():
        return send_file(ROOT / "openapi.yaml", mimetype="application/yaml")

    @app.get("/docs")
    def docs():
        return DOCS_HTML

    # ---- templates ----
    @app.post("/v1/templates")
    @auth(admin=True)
    def create_template():
        data = body(schemas.TemplateCreate)
        problems = templating.check_definition(data.channel, data.subject, data.body, data.variables)
        if problems:
            raise ApiError(422, "validation_error", "Template is invalid", problems)
        now = now_ms()
        try:
            cursor = db().execute(
                "INSERT INTO templates (name, channel, subject, body, variables, provider_template_id, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (data.name, data.channel, data.subject, data.body, json.dumps(data.variables),
                 data.provider_template_id, now, now))
        except sqlite3.IntegrityError:
            raise ApiError(409, "conflict", "A template with this name and channel already exists") from None
        return jsonify(template_json(find_template(cursor.lastrowid))), 201

    @app.get("/v1/templates")
    @auth()
    def list_templates():
        query = parse(schemas.TemplateQuery, request.args.to_dict())
        where, params = ["active = 1"], []
        if query.channel:
            where.append("channel = ?")
            params.append(query.channel)
        return paginate("templates", where, params, query, template_json)

    @app.get("/v1/templates/<int:template_id>")
    @auth()
    def get_template(template_id):
        return jsonify(template_json(find_template(template_id)))

    @app.patch("/v1/templates/<int:template_id>")
    @auth(admin=True)
    def update_template(template_id):
        data = body(schemas.TemplateUpdate).model_dump(exclude_unset=True)
        if not data:
            raise invalid("body", "provide at least one field to change")
        for field in ("body", "variables"):
            if field in data and data[field] is None:
                raise invalid(field, "cannot be null")
        with transaction(db()):
            row = find_template(template_id)
            merged = {**template_json(row), **data}
            problems = templating.check_definition(row["channel"], merged["subject"], merged["body"],
                                                   merged["variables"])
            if problems:
                raise ApiError(422, "validation_error", "Template is invalid", problems)
            db().execute(
                "UPDATE templates SET subject = ?, body = ?, variables = ?, provider_template_id = ?, "
                "version = version + 1, updated_at = ? WHERE id = ?",
                (merged["subject"], merged["body"], json.dumps(merged["variables"]),
                 merged["provider_template_id"], now_ms(), template_id))
        return jsonify(template_json(find_template(template_id)))

    @app.delete("/v1/templates/<int:template_id>")
    @auth(admin=True)
    def delete_template(template_id):
        find_template(template_id)
        # Soft delete: sent notifications still reference the row.
        db().execute("UPDATE templates SET active = 0, updated_at = ? WHERE id = ?", (now_ms(), template_id))
        return "", 204

    @app.post("/v1/templates/<int:template_id>/preview")
    @auth()
    def preview_template(template_id):
        data = body(schemas.Preview)
        row = find_template(template_id)
        subject, text = templating.render(row["subject"], row["body"], json.loads(row["variables"]), data.variables)
        return jsonify({"subject": subject, "body": text,
                        "sms_segments": templating.sms_segments(text) if row["channel"] == "sms" else None})

    # ---- notifications ----
    @app.post("/v1/notifications")
    @auth()
    def create_notification():
        data = body(schemas.NotificationCreate)
        key = request.headers.get("Idempotency-Key")
        if key is not None and not 1 <= len(key) <= 128:
            raise invalid("Idempotency-Key", "must be 1 to 128 characters")
        fingerprint = hashlib.sha256(json.dumps(data.model_dump(), sort_keys=True).encode()).hexdigest()

        with transaction(db()):
            if key:
                existing = db().execute(
                    "SELECT * FROM notifications WHERE client_id = ? AND idempotency_key = ?",
                    (g.client["id"], key)).fetchone()
                if existing:
                    if existing["request_hash"] != fingerprint:
                        raise ApiError(409, "idempotency_conflict",
                                       "This Idempotency-Key was used with a different request")
                    return jsonify(notification_json(existing)), 200, {"Idempotent-Replayed": "true"}

            template = find_template(data.template_id)
            try:
                recipient = schemas.normalise_recipient(template["channel"], data.recipient)
            except ValueError as exc:
                raise invalid("recipient", str(exc)) from None
            subject, text = templating.render(template["subject"], template["body"],
                                              json.loads(template["variables"]), data.variables)
            now = now_ms()
            due = now
            if data.send_at is not None:
                try:
                    due = max(now, int(locale_in.parse_datetime(data.send_at).timestamp() * 1000))
                except ValueError as exc:
                    raise invalid("send_at", str(exc)) from None
            cursor = db().execute(
                "INSERT INTO notifications (client_id, template_id, template_version, channel, recipient, subject, "
                "body, max_attempts, next_attempt_at, idempotency_key, request_hash, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (g.client["id"], template["id"], template["version"], template["channel"], recipient, subject,
                 text, data.max_attempts, due, key, fingerprint, now, now))
            created = find_notification(cursor.lastrowid)
        return jsonify(notification_json(created)), 202, {"Location": f"/v1/notifications/{created['id']}"}

    @app.get("/v1/notifications")
    @auth()
    def list_notifications():
        query = parse(schemas.NotificationQuery, request.args.to_dict())
        where, params = [], []
        for column in ("channel", "status"):
            if getattr(query, column):
                where.append(f"{column} = ?")
                params.append(getattr(query, column))
        return paginate("notifications", where, params, query, notification_json)

    @app.get("/v1/notifications/<int:notification_id>")
    @auth()
    def notification_status(notification_id):
        result = notification_json(find_notification(notification_id))
        result["history"] = [
            {"attempt": a["attempt_no"], "outcome": a["outcome"], "error": a["error"],
             "finished_at": locale_in.timestamp(a["finished_at"])}
            for a in db().execute("SELECT * FROM delivery_attempts WHERE notification_id = ? ORDER BY id",
                                  (notification_id,))]
        return jsonify(result)

    @app.post("/v1/notifications/<int:notification_id>/cancel")
    @auth()
    def cancel_notification(notification_id):
        with transaction(db()):
            row = find_notification(notification_id)
            if row["status"] not in ("queued", "retrying"):
                raise ApiError(409, "invalid_state", f"A '{row['status']}' notification cannot be cancelled")
            db().execute("UPDATE notifications SET status = 'cancelled', updated_at = ? WHERE id = ?",
                         (now_ms(), notification_id))
        return jsonify(notification_json(find_notification(notification_id)))

    # ---- dead letters ----
    @app.get("/v1/dead-letters")
    @auth(admin=True)
    def list_dead_letters():
        query = parse(schemas.DeadLetterQuery, request.args.to_dict())
        where, params = ["d.requeued_at IS NULL"], []
        if query.channel:
            where.append("n.channel = ?")
            params.append(query.channel)
        return paginate("dead_letters d JOIN notifications n ON n.id = d.notification_id", where, params,
                        query, dead_letter_json, columns="d.*, n.channel, n.recipient", order="d.id DESC")

    @app.post("/v1/dead-letters/<int:dead_letter_id>/requeue")
    @auth(admin=True)
    def requeue(dead_letter_id):
        with transaction(db()):
            row = db().execute("SELECT * FROM dead_letters WHERE id = ?", (dead_letter_id,)).fetchone()
            if row is None:
                raise ApiError(404, "not_found", "Dead letter not found")
            if row["requeued_at"] is not None:
                raise ApiError(409, "invalid_state", "This dead letter was already requeued")
            now = now_ms()
            db().execute("UPDATE dead_letters SET requeued_at = ? WHERE id = ?", (now, dead_letter_id))
            db().execute(
                "UPDATE notifications SET status = 'queued', attempts = 0, next_attempt_at = ?, "
                "last_error = NULL, updated_at = ? WHERE id = ?", (now, now, row["notification_id"]))
        return jsonify(notification_json(find_notification(row["notification_id"]))), 202

    # ---- operations ----
    def limit_json(r):
        return {"channel": r["channel"], "capacity": r["capacity"], "per_minute": r["per_minute"],
                "per_minute_display": locale_in.format_number(r["per_minute"])}

    @app.get("/v1/rate-limits")
    @auth()
    def list_rate_limits():
        rows = db().execute("SELECT * FROM rate_limits ORDER BY channel")
        return jsonify({"data": [limit_json(r) for r in rows]})

    @app.put("/v1/rate-limits/<any(email, sms, whatsapp):channel>")
    @auth(admin=True)
    def set_rate_limit(channel):
        data = body(schemas.RateLimitUpdate)
        # MIN(): lowering the capacity takes effect at once; raising it doesn't grant a free burst.
        db().execute("UPDATE rate_limits SET capacity = ?, per_minute = ?, tokens = MIN(tokens, ?) "
                     "WHERE channel = ?", (data.capacity, data.per_minute, data.capacity, channel))
        row = db().execute("SELECT * FROM rate_limits WHERE channel = ?", (channel,)).fetchone()
        return jsonify(limit_json(row))

    @app.get("/v1/status")
    @auth()
    def queue_status():
        statuses = ["queued", "processing", "retrying", "sent", "dead", "cancelled"]
        channels = {c: dict.fromkeys(statuses, 0) for c in ("email", "sms", "whatsapp")}
        for r in db().execute("SELECT channel, status, COUNT(*) AS n FROM notifications GROUP BY channel, status"):
            channels[r["channel"]][r["status"]] = r["n"]
        total = sum(sum(c.values()) for c in channels.values())
        return jsonify({"channels": channels, "total": total,
                        "total_display": locale_in.format_number(total),
                        "generated_at": locale_in.timestamp(now_ms())})

    return app
