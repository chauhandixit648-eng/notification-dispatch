"""Mock delivery providers. Replace `send` with real SES / MSG91 / WhatsApp Cloud API calls.

Failure behaviour is chosen by the recipient, so every path can be demonstrated:

    email local part    phone ending    behaviour
    +flaky              1111            fails twice, then succeeds
    +down               0000            always a temporary failure  -> dead letter after max attempts
    +bounce             2222            permanent failure           -> dead letter immediately
"""
import uuid


class TransientError(Exception):
    """Worth retrying: timeouts, 429, 5xx."""


class PermanentError(Exception):
    """Retrying cannot help: invalid number, hard bounce, rejected template."""


def send(job):
    to = job["recipient"]
    local = to.split("@")[0] if job["channel"] == "email" else ""
    if local.endswith("+bounce") or to.endswith("2222"):
        raise PermanentError("recipient rejected by provider")
    if local.endswith("+down") or to.endswith("0000"):
        raise TransientError("provider returned 503")
    if (local.endswith("+flaky") or to.endswith("1111")) and job["attempts"] <= 2:
        raise TransientError("provider timed out")
    return f"mock-{job['channel']}-{uuid.uuid4().hex[:12]}"
