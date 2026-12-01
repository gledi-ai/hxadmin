import re
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache
from gettext import GNUTranslations, NullTranslations
from importlib.resources import files

SUPPORTED_LOCALES = ("en", "fr")
_TAG = re.compile(r"[a-z]{1,8}(?:-[a-z0-9]{1,8})*")
_QUALITY = re.compile(r"q=(0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)", re.IGNORECASE)
_locale: ContextVar[str] = ContextVar("hxadmin_locale", default="en")


def normalize_locale(value: str) -> str:
    return value.strip().lower().replace("_", "-")


def match_locale(value: str) -> str | None:
    tag = normalize_locale(value)
    if _TAG.fullmatch(tag):
        while tag:
            if tag in SUPPORTED_LOCALES:
                return tag
            tag = tag.rpartition("-")[0]
    return None


def browser_locale(header: str) -> str | None:
    preferences: list[tuple[float, str]] = []
    rejected: set[str] = set()
    for item in header.split(","):
        tag, sep, parameter = item.partition(";")
        tag = tag.strip().lower()
        if not _TAG.fullmatch(tag):
            continue
        weight = _QUALITY.fullmatch(parameter.strip()) if sep else None
        if sep and weight is None:
            continue
        quality = float(weight[1]) if weight else 1.0
        if quality > 0:
            preferences.append((quality, tag))
        else:
            rejected.add(tag)
    preferences.sort(key=lambda preference: preference[0], reverse=True)
    for _, tag in preferences:
        locale = match_locale(tag)
        if locale and locale not in rejected:
            return locale
    return None


def current_locale() -> str:
    return _locale.get()


@contextmanager
def use_locale(locale: str) -> Generator[None]:
    token = _locale.set(locale)
    try:
        yield
    finally:
        _locale.reset(token)


@cache
def _catalog(locale: str) -> NullTranslations:
    if locale == "en":
        return NullTranslations()
    resource = files("hxadmin").joinpath("locales", locale, "LC_MESSAGES", "hxadmin.mo")
    with resource.open("rb") as catalog:
        return GNUTranslations(catalog)


def gettext(message: str, **values: object) -> str:
    translated = _catalog(current_locale()).gettext(message)
    return translated % values if values else translated


def ngettext(singular: str, plural: str, count: int, **values: object) -> str:
    translated = _catalog(current_locale()).ngettext(singular, plural, count)
    return translated % values if values else translated
