"""Deliberately tiny {{variable}} renderer: no code execution, every variable typed."""
import math
import re

from . import locale_in
from .errors import ApiError

PLACEHOLDER = re.compile(r"\{\{\s*([a-z][a-z0-9_]*)\s*\}\}")


def _string(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 500:
        raise ValueError("must be a non-empty string of at most 500 characters")
    return value


FORMATTERS = {
    "string": _string,
    "number": locale_in.format_number,
    "money": locale_in.format_inr,
    "date": locale_in.format_date,
    "datetime": lambda v: locale_in.display_datetime(locale_in.parse_datetime(v)),
}


def check_definition(channel, subject, body, variables):
    """Return a list of problems with a template definition."""
    problems = []
    if channel == "email" and not subject:
        problems.append({"field": "subject", "issue": "is required for email"})
    if channel != "email" and subject:
        problems.append({"field": "subject", "issue": "is only allowed for email"})
    text = f"{subject or ''}\n{body}"
    used = set(PLACEHOLDER.findall(text))
    for name in sorted(used - set(variables)):
        problems.append({"field": "variables", "issue": f"'{name}' is used but not declared"})
    for name in sorted(set(variables) - used):
        problems.append({"field": "variables", "issue": f"'{name}' is declared but not used"})
    leftover = PLACEHOLDER.sub("", text)
    if "{{" in leftover or "}}" in leftover:
        problems.append({"field": "body", "issue": "has a malformed {{placeholder}}"})
    return problems


def render(subject, body, variables, values):
    problems, formatted = [], {}
    for name, kind in variables.items():
        if name not in values:
            problems.append({"field": f"variables.{name}", "issue": "is required"})
            continue
        try:
            formatted[name] = FORMATTERS[kind](values[name])
        except ValueError as exc:
            problems.append({"field": f"variables.{name}", "issue": str(exc)})
    for name in sorted(set(values) - set(variables)):
        problems.append({"field": f"variables.{name}", "issue": "is not used by this template"})
    if problems:
        raise ApiError(422, "validation_error", "Template variables are invalid", problems)

    def fill(text):
        return PLACEHOLDER.sub(lambda m: formatted[m.group(1)], text)

    rendered_subject = fill(subject) if subject else None
    if rendered_subject and ("\r" in rendered_subject or "\n" in rendered_subject):
        raise ApiError(422, "validation_error", "Subject must be a single line",
                       [{"field": "variables", "issue": "line breaks are not allowed in the subject"}])
    return rendered_subject, fill(body)


def sms_segments(text):
    """₹ is not in the GSM-7 alphabet, so it forces UCS-2 (70 chars, 67 when split).

    Conservative estimate: anything non-ASCII is treated as UCS-2.
    """
    if text.isascii():
        single, multi, units = 160, 153, len(text)
    else:
        single, multi, units = 70, 67, len(text.encode("utf-16-le")) // 2
    return 1 if units <= single else math.ceil(units / multi)
