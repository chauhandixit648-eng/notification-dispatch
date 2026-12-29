"""Request bodies and query strings. Unknown fields are rejected."""
import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

Channel = Literal["email", "sms", "whatsapp"]
VarType = Literal["string", "number", "money", "date", "datetime"]
Status = Literal["queued", "processing", "retrying", "sent", "dead", "cancelled"]

EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class TemplateCreate(Strict):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{2,63}$")
    channel: Channel
    subject: Optional[str] = Field(None, min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=4000)
    variables: dict[str, VarType] = Field(default_factory=dict)
    provider_template_id: Optional[str] = Field(None, max_length=100)


class TemplateUpdate(Strict):
    subject: Optional[str] = Field(None, min_length=1, max_length=200)
    body: Optional[str] = Field(None, min_length=1, max_length=4000)
    variables: Optional[dict[str, VarType]] = None
    provider_template_id: Optional[str] = Field(None, max_length=100)


class Preview(Strict):
    variables: dict[str, Any] = Field(default_factory=dict)


class NotificationCreate(Strict):
    template_id: int = Field(ge=1, le=2**53)
    recipient: str = Field(min_length=3, max_length=254)
    variables: dict[str, Any] = Field(default_factory=dict)
    send_at: Optional[str] = None
    max_attempts: int = Field(5, ge=1, le=10)


class RateLimitUpdate(Strict):
    capacity: int = Field(ge=1, le=10_000)
    per_minute: int = Field(ge=1, le=100_000)


class Page(Strict):
    page: int = Field(1, ge=1, le=1_000_000)
    per_page: int = Field(20, ge=1, le=100)


class TemplateQuery(Page):
    channel: Optional[Channel] = None


class NotificationQuery(Page):
    channel: Optional[Channel] = None
    status: Optional[Status] = None


class DeadLetterQuery(Page):
    channel: Optional[Channel] = None


def normalise_recipient(channel, value):
    """Return the canonical address, or raise ValueError."""
    if channel == "email":
        if not EMAIL.fullmatch(value):
            raise ValueError("must be a valid email address")
        return value
    compact = re.sub(r"[ \-]", "", value)
    match = re.fullmatch(r"(?:\+91|91|0)?([6-9][0-9]{9})", compact)
    if not match:
        raise ValueError("must be an Indian mobile number, e.g. +91 98765 43210")
    return "+91" + match.group(1)
