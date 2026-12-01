"""Helpers the component macros in `templates/components/` call as Jinja globals."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, localcontext
from functools import cache
from typing import Any

from babel import Locale
from babel.dates import format_date, format_datetime, format_time
from babel.numbers import format_decimal
from jinja2 import Undefined
from markupsafe import escape

from hxadmin.i18n import SUPPORTED_LOCALES, current_locale, gettext, use_locale

_NAME = re.compile(r"[@:A-Za-z_][\w.:@-]*")


@dataclass(frozen=True, slots=True)
class Attributes:
    """Extra HTML attributes that render themselves (Jinja treats them as safe markup).

    Each pair is a name and an escaped value, or None for a bare boolean attribute.
    """

    pairs: tuple[tuple[str, str | None], ...]

    def __html__(self) -> str:
        return "".join(f" {k}" if v is None else f' {k}="{v}"' for k, v in self.pairs)

    def __str__(self) -> str:
        return self.__html__()


def html_attrs(
    attrs: Mapping[str, Any] | None = None, kwargs: Mapping[str, Any] | None = None
) -> Attributes:
    """Render `attrs` as-is and `kwargs` with `_` turned into `-`, later keys winning.

    None, False and undefined values are dropped, True renders a bare attribute and anything
    else is escaped. Names must look like HTML, Alpine or htmx attribute names, and `class`
    is rejected because every component takes it as its own argument.
    """
    merged: dict[str, Any] = {}
    for key, value in (attrs or {}).items():
        merged[key] = value
    for key, value in (kwargs or {}).items():
        merged[key.replace("_", "-")] = value
    pairs: list[tuple[str, str | None]] = []
    for key, value in merged.items():
        if not _NAME.fullmatch(key):
            raise ValueError(f"Invalid attribute name {key!r}")
        if key == "class":
            raise ValueError("Pass class as the component's class argument, not as an attribute")
        if value is None or value is False or isinstance(value, Undefined):
            continue
        pairs.append((key, None if value is True else str(escape(value))))
    return Attributes(tuple(pairs))


def pick(options: Mapping[str, str], key: str, what: str) -> str:
    """`options[key]`, or a `ValueError` naming `what` and the allowed keys."""
    try:
        return options[key]
    except KeyError:
        allowed = ", ".join(options)
        raise ValueError(f"Unknown {what} {key!r}: use one of {allowed}") from None


DATE_FORMATS: Mapping[str, str] = {
    "date": "MM/dd/yyyy",
    "datetime": "MM/dd/yyyy HH:mm",
    "time": "HH:mm",
}


def date_format(kind: str) -> str:
    """Air Datepicker format for a date input of `kind`; lower-cased, its placeholder."""
    pattern = pick(DATE_FORMATS, kind, "date kind")
    return pattern.replace("MM/dd", "dd/MM") if current_locale() == "fr" else pattern


@cache
def date_picker_locales() -> dict[str, dict[str, Any]]:
    locales = {}
    for language in SUPPORTED_LOCALES:
        data = Locale.parse(language)
        days = (6, 0, 1, 2, 3, 4, 5)
        with use_locale(language):
            locales[language] = {
                "days": [data.days["format"]["wide"][day] for day in days],
                "daysShort": [data.days["format"]["abbreviated"][day] for day in days],
                "daysMin": [data.days["format"]["short"][day] for day in days],
                "months": [data.months["stand-alone"]["wide"][month] for month in range(1, 13)],
                "monthsShort": [
                    data.months["stand-alone"]["abbreviated"][month] for month in range(1, 13)
                ],
                "today": gettext("Today"),
                "clear": gettext("Clear"),
                "firstDay": 1 if language == "fr" else 0,
            }
    return locales


def display_value(value: Any) -> Any:
    """Format typed values for display. Keep the original English presentation."""
    locale = current_locale()
    if locale == "en":
        if isinstance(value, datetime):
            return value.isoformat(" ", "minutes")
        if isinstance(value, date | time):
            return value.isoformat()
    elif isinstance(value, datetime):
        return format_datetime(value, "short", locale=locale)
    elif isinstance(value, date):
        return format_date(value, "short", locale=locale)
    elif isinstance(value, time):
        return format_time(value, "medium", locale=locale)
    elif isinstance(value, int | float | Decimal) and not isinstance(value, bool):
        number = Decimal(str(value))
        if number.is_finite():
            parts = number.as_tuple()
            scale = max(0, -int(parts.exponent)) if isinstance(value, Decimal) else 0
            pattern = "#,##0" + ("." + "0" * scale if scale else "")
            with localcontext() as context:
                context.prec = max(context.prec, len(parts.digits), number.adjusted() + 1) + 3
                return format_decimal(number, pattern, locale=locale, decimal_quantization=False)
    return value
