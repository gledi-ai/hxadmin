from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal
from urllib.parse import urlencode

from sqlalchemy import ColumnElement, String, Table, and_, or_
from starlette.requests import Request

from hxadmin.fields import RelationField
from hxadmin.filters import (
    Filter,
    RelationScope,
    _bound,
    _choice_value,
    _range_value,
    _valid_choice,
    escape_like,
    related_visibility,
)
from hxadmin.i18n import gettext as _
from hxadmin.pk import pk_clauses_for

ADVANCED_PARAM = "advanced"
MAX_DEPTH = 4
MAX_RULES = 32
MAX_LENGTH = 4096

_OPERATORS = {
    "text": ("contains", "not_contains", "eq", "ne", "starts_with", "ends_with"),
    "range": ("eq", "ne", "gt", "gte", "lt", "lte"),
    "choice": ("eq", "ne"),
    "relation": ("eq", "ne"),
}
_NO_VALUE = ("empty", "not_empty", "matches")


@dataclass(frozen=True, slots=True)
class CustomFilter:
    """A named, request-aware SQL predicate available in the advanced filter builder."""

    name: str
    label: str
    predicate: Callable[[Request], ColumnElement[bool]]


@dataclass(frozen=True, slots=True)
class FilterRule:
    field: str
    operator: str
    value: str | None = None


@dataclass(frozen=True, slots=True)
class FilterGroup:
    logic: Literal["and", "or"]
    rules: tuple[FilterRule | FilterGroup, ...]

    def json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, separators=(",", ":"))


def validate_custom_filters(
    owner: str, filters: Sequence[Filter], custom: Sequence[CustomFilter]
) -> None:
    names = {filter_.name for filter_ in filters}
    for filter_ in custom:
        if (
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", filter_.name)
            or filter_.name in names
            or not filter_.label.strip()
            or not callable(filter_.predicate)
        ):
            raise ValueError(f"{owner}: invalid or duplicate custom filter {filter_.name!r}")
        names.add(filter_.name)


def operators(filter_: Filter | CustomFilter) -> tuple[str, ...]:
    if isinstance(filter_, CustomFilter):
        return ("matches",)
    choices = _OPERATORS[filter_.kind]
    return (*choices, "empty", "not_empty") if filter_.nullable else choices


def _validate_rule(raw: dict[str, Any], filters: dict[str, Filter | CustomFilter]) -> FilterRule:
    name, operator, value = raw.get("field"), raw.get("operator"), raw.get("value")
    if (
        set(raw) - {"field", "operator", "value"}
        or not isinstance(name, str)
        or name not in filters
        or operator not in operators(filters[name])
    ):
        raise ValueError("Unknown filter field or operator")
    filter_ = filters[name]
    if operator in _NO_VALUE:
        if value is not None:
            raise ValueError("This operator takes no value")
        return FilterRule(name, operator)
    if not isinstance(value, str) or not value.strip() or len(value) > 200 or "\x00" in value:
        raise ValueError("Invalid filter value")
    value.encode("utf-8")
    if isinstance(filter_, CustomFilter):
        raise ValueError("Invalid custom filter")
    if filter_.kind == "range":
        value = value.strip()
        _range_value(filter_, value)
    elif filter_.kind in ("choice", "relation") and not _valid_choice(filter_, value):
        raise ValueError("Invalid filter choice")
    return FilterRule(name, operator, value)


def parse_advanced(
    raw: str, filters: Sequence[Filter], custom: Sequence[CustomFilter]
) -> FilterGroup:
    """Validate the entire tree before using it; dropping a rule can broaden a selection."""
    if len(raw) > MAX_LENGTH:
        raise ValueError("Advanced filter is too long")
    by_name: dict[str, Filter | CustomFilter] = {f.name: f for f in (*filters, *custom)}
    remaining = MAX_RULES

    def group(node: Any, depth: int) -> FilterGroup:
        nonlocal remaining
        if (
            depth > MAX_DEPTH
            or not isinstance(node, dict)
            or set(node) != {"logic", "rules"}
            or node["logic"] not in ("and", "or")
            or not isinstance(node["rules"], list)
            or not node["rules"]
        ):
            raise ValueError("Invalid filter group")
        rules: list[FilterRule | FilterGroup] = []
        for item in node["rules"]:
            remaining -= 1
            if remaining < 0 or not isinstance(item, dict):
                raise ValueError("Invalid or too many filter rules")
            rules.append(
                group(item, depth + 1) if "logic" in item else _validate_rule(item, by_name)
            )
        return FilterGroup(node["logic"], tuple(rules))

    try:
        result = group(json.loads(raw), 1)
        if len(urlencode({ADVANCED_PARAM: result.json()})) > MAX_LENGTH:
            raise ValueError("Advanced filter is too long")
        return result
    except (RecursionError, OverflowError, TypeError) as exc:
        raise ValueError("Invalid advanced filter") from exc


def filter_schema(
    filters: Sequence[Filter], custom: Sequence[CustomFilter]
) -> list[dict[str, Any]]:
    labels = {
        "contains": _("Contains"),
        "not_contains": _("Does not contain"),
        "eq": _("Equals"),
        "ne": _("Does not equal"),
        "starts_with": _("Starts with"),
        "ends_with": _("Ends with"),
        "gt": _("Greater than"),
        "gte": _("Greater than or equal"),
        "lt": _("Less than"),
        "lte": _("Less than or equal"),
        "empty": _("Is empty"),
        "not_empty": _("Is not empty"),
        "matches": _("Matches"),
    }
    return [
        {
            "name": f.name,
            "label": f.label,
            "kind": f.kind if isinstance(f, Filter) else "custom",
            "input": f.input_type if isinstance(f, Filter) else "text",
            "choices": (
                [
                    (value, _(label) if f.field.kind == "bool" else label)
                    for value, label in f.choices
                ]
                if isinstance(f, Filter)
                else ()
            ),
            "operators": [
                {"name": op, "label": labels[op], "input": op not in _NO_VALUE}
                for op in operators(f)
            ],
        }
        for f in (*filters, *custom)
    ]


def relation_values(group: FilterGroup | None, filters: Sequence[Filter]) -> dict[str, set[str]]:
    names = {f.name for f in filters if f.kind == "relation"}
    values: dict[str, set[str]] = {}

    def visit(node: FilterGroup) -> None:
        for rule in node.rules:
            if isinstance(rule, FilterGroup):
                visit(rule)
            elif rule.field in names and rule.value is not None:
                values.setdefault(rule.field, set()).add(rule.value)

    if group is not None:
        visit(group)
    return values


def _scalar_clause(column: Any, filter_: Filter, rule: FilterRule) -> ColumnElement[bool]:
    op = rule.operator
    if op == "empty":
        return column.is_(None)
    if op == "not_empty":
        return column.is_not(None)
    if rule.value is None:
        raise ValueError("Filter operator needs a value")
    if filter_.kind == "text":
        value = escape_like(rule.value)
        pattern = {
            "contains": f"%{value}%",
            "not_contains": f"%{value}%",
            "starts_with": f"{value}%",
            "ends_with": f"%{value}",
        }.get(op, value)
        match = column.cast(String).ilike(pattern, escape="\\")
        return ~match if op in ("ne", "not_contains") else match
    value = (
        _choice_value(filter_, rule.value)
        if filter_.kind == "choice"
        else _bound(filter_, rule.value)
    )
    return {
        "eq": lambda: column == value,
        "ne": lambda: column != value,
        "gt": lambda: column > value,
        "gte": lambda: column >= value,
        "lt": lambda: column < value,
        "lte": lambda: column <= value,
    }[op]()


def _relation_clause(
    model: type[Any] | Table,
    field: RelationField,
    rule: FilterRule,
    relation_scope: RelationScope | None,
) -> ColumnElement[bool]:
    missing = and_(*(getattr(model, name).is_(None) for name in field.fk_columns))
    if rule.operator == "empty":
        return missing
    if rule.operator == "not_empty":
        return ~missing
    if rule.value is None:
        raise ValueError("Filter operator needs a value")
    match = and_(*pk_clauses_for(field.target, rule.value))
    if rule.operator == "ne":
        match = ~match
    match = and_(match, related_visibility(field.target, field.target, relation_scope))
    return getattr(model, field.name).has(match)


def advanced_clause(
    model: type[Any] | Table,
    group: FilterGroup,
    filters: Sequence[Filter],
    custom: Sequence[CustomFilter],
    request: Request,
    relation_scope: RelationScope | None,
) -> ColumnElement[bool]:
    by_name: dict[str, Filter | CustomFilter] = {f.name: f for f in (*filters, *custom)}

    def clause(node: FilterRule | FilterGroup) -> ColumnElement[bool]:
        if isinstance(node, FilterGroup):
            combine = and_ if node.logic == "and" else or_
            return combine(*(clause(rule) for rule in node.rules))
        filter_ = by_name[node.field]
        if isinstance(filter_, CustomFilter):
            return filter_.predicate(request)
        field = filter_.field
        if isinstance(field, RelationField):
            return _relation_clause(model, field, node, relation_scope)
        column = model.c[field.name] if isinstance(model, Table) else getattr(model, field.name)
        return _scalar_clause(column, filter_, node)

    return clause(group)
