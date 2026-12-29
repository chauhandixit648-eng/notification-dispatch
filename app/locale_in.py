"""India-locale formatting. No floats for money, no dependency on the OS locale."""
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

# India has no daylight saving, so a fixed offset is exact and needs no tz database.
IST = timezone(timedelta(hours=5, minutes=30), "IST")

_PLAIN_DECIMAL = re.compile(r"-?\d{1,15}(\.\d+)?")


def to_decimal(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("must be a number")
    text = str(value).strip()
    if not _PLAIN_DECIMAL.fullmatch(text):
        raise ValueError("must be a plain number without commas or symbols")
    try:
        return Decimal(text)
    except InvalidOperation:
        raise ValueError("must be a number") from None


def group_indian(digits):
    """'12345678' -> '1,23,45,678': last three digits, then pairs."""
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    pairs = []
    while len(head) > 2:
        pairs.insert(0, head[-2:])
        head = head[:-2]
    return ",".join([head, *pairs, tail])


def format_number(value):
    d = to_decimal(value)
    sign = "-" if d < 0 else ""
    whole, _, frac = format(abs(d), "f").partition(".")
    return sign + group_indian(whole) + (f".{frac}" if frac else "")


def format_inr(value):
    d = to_decimal(value)
    if d != d.quantize(Decimal("0.01")):
        raise ValueError("money allows at most 2 decimal places")
    sign = "-" if d < 0 else ""
    whole, _, frac = format(abs(d), ".2f").partition(".")
    return f"{sign}₹{group_indian(whole)}.{frac}"


def format_date(value):
    """Accepts DD/MM/YYYY or ISO YYYY-MM-DD; always returns DD/MM/YYYY."""
    if not isinstance(value, str):
        raise ValueError("must be a date string")
    try:
        if re.fullmatch(r"\d{2}/\d{2}/\d{4}", value):
            parsed = datetime.strptime(value, "%d/%m/%Y").date()
        else:
            parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError("must be a valid date as DD/MM/YYYY or YYYY-MM-DD") from None
    return parsed.strftime("%d/%m/%Y")


def parse_datetime(value):
    """'DD/MM/YYYY HH:MM' is read as IST. ISO 8601 must carry an offset."""
    if not isinstance(value, str):
        raise ValueError("must be a datetime string")
    try:
        if re.fullmatch(r"\d{2}/\d{2}/\d{4} \d{2}:\d{2}", value):
            return datetime.strptime(value, "%d/%m/%Y %H:%M").replace(tzinfo=IST)
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(IST)
    except (ValueError, OverflowError):
        raise ValueError("must be 'DD/MM/YYYY HH:MM' (IST) or ISO 8601 with an offset") from None


def display_datetime(dt):
    return dt.astimezone(IST).strftime("%d/%m/%Y %H:%M IST")


def timestamp(ms):
    """API representation of a stored time: machine-readable and human-readable."""
    if ms is None:
        return None
    dt = datetime.fromtimestamp(ms / 1000, IST)
    return {"iso": dt.isoformat(timespec="milliseconds"), "display": dt.strftime("%d/%m/%Y %H:%M:%S IST")}
