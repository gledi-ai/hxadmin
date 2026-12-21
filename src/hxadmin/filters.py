import datetime
import decimal
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast

from sqlalchemy import (
    ColumnElement,
    DateTime,
    Enum,
    Select,
    String,
    Table,
    Time,
    and_,
    false,
    inspect,
    or_,
    select,
    true,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapper, aliased
from sqlalchemy.types import TypeEngine
from starlette.datastructures import QueryParams
from starlette.requests import Request

from hxadmin.fields import Field, FieldKind, RelationField
from hxadmin.pk import (
    fetch_by_pks,
    in_int64_range,
    pk_clauses_for,
    pk_string_for,
    wide_literal,
)

if TYPE_CHECKING:
    from hxadmin.admin import HxAdmin

type FilterKind = Literal["choice", "range", "text", "relation"]
type RelationScope = Callable[[type[Any]], Select[Any] | None]

PREFIX = "f."
_TEXT_MAX = 200
_BOOL_CHOICES = (("true", "Yes"), ("false", "No"))
_RANGE_INPUTS: dict[FieldKind, str] = {
    "int": "number",
    "float": "number",
    "decimal": "number",
    "date": "date",
    "datetime": "datetime-local",
    "time": "time",
}
_TEXT_KINDS: frozenset[FieldKind] = frozenset({"str", "text", "uuid", "other"})
_NUMERIC_MAX_ADJUSTED = 131071
_NUMERIC_MIN_EXPONENT = -16383


def filter_key(name: str) -> str:
    """The query param of filter `name`; `.min`, `.max` and `.empty` extend it."""
    return f"{PREFIX}{name}"


@dataclass(frozen=True, slots=True)
class Filter:
    """One declared list filter, resolved from a column or many-to-one relation."""

    name: str
    label: str
    kind: FilterKind
    field: Field | RelationField
    nullable: bool
    choices: tuple[tuple[str, str], ...] = ()
    input_type: str = "text"
    column_type: TypeEngine[Any] | None = None

    @property
    def key(self) -> str:
        return filter_key(self.name)


@dataclass(frozen=True, slots=True)
class FilterValue:
    """The validated query values of one active filter; range bounds in canonical form."""

    name: str
    values: tuple[str, ...] = ()
    min: str | None = None
    max: str | None = None
    empty: bool = False

    def pairs(self) -> list[tuple[str, str]]:
        key = filter_key(self.name)
        pairs = [(key, value) for value in self.values]
        if self.min is not None:
            pairs.append((f"{key}.min", self.min))
        if self.max is not None:
            pairs.append((f"{key}.max", self.max))
        if self.empty:
            pairs.append((f"{key}.empty", "1"))
        return pairs


def escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _resolve_one(owner: str, model: type[Any] | Table, field: Field | RelationField) -> Filter:
    if isinstance(field, RelationField):
        if field.multiple:
            raise ValueError(f"{owner}: cannot filter on to-many relation {field.name!r}")
        if not field.fk_columns:
            raise ValueError(f"{owner}: cannot filter on non-many-to-one relation {field.name!r}")
        return Filter(field.name, field.label, "relation", field, not field.required)
    columns = model.c if isinstance(model, Table) else cast(Mapper[Any], inspect(model)).columns
    if field.kind in ("enum", "bool"):
        choices = field.choices if field.kind == "enum" else _BOOL_CHOICES
        return Filter(
            field.name,
            field.label,
            "choice",
            field,
            field.nullable,
            choices,
            column_type=columns[field.name].type,
        )
    if field.kind in _RANGE_INPUTS:
        input_type = _RANGE_INPUTS[field.kind]
        type_ = columns[field.name].type
        return Filter(
            field.name, field.label, "range", field, field.nullable, (), input_type, type_
        )
    if field.kind in _TEXT_KINDS:
        return Filter(field.name, field.label, "text", field, field.nullable)
    raise ValueError(f"{owner}: cannot filter on {field.kind} column {field.name!r}")


def resolve_filters(
    owner: str,
    model: type[Any] | Table,
    fields: Mapping[str, Field | RelationField],
    names: Sequence[str],
) -> tuple[Filter, ...]:
    """Resolve `list_filters` names; ValueError for unknown or unfilterable fields."""
    resolved: list[Filter] = []
    for name in names:
        field = fields.get(name)
        if field is None:
            raise ValueError(f"{owner}: unknown field {name!r}")
        resolved.append(_resolve_one(owner, model, field))
    return tuple(resolved)


def _naive_column(filter_: Filter) -> bool:
    type_ = filter_.column_type
    return isinstance(type_, DateTime | Time) and not type_.timezone


def _range_value(filter_: Filter, raw: str) -> Any:
    """The bound `raw` parsed for the filter's column; ValueError if no database accepts it.

    An aware datetime on a naive column becomes naive UTC; an aware time there is rejected.
    """
    kind = filter_.field.kind
    try:
        if kind == "int":
            number = int(raw)
            if not in_int64_range(number):
                raise ValueError(raw)
            return number
        if kind == "float":
            number = float(raw)
            if not math.isfinite(number):
                raise ValueError(raw)
            return number
        if kind == "decimal":
            amount = decimal.Decimal(raw)
            exponent = amount.as_tuple().exponent
            if (
                not isinstance(exponent, int)
                or exponent < _NUMERIC_MIN_EXPONENT
                or amount.adjusted() > _NUMERIC_MAX_ADJUSTED
            ):
                raise ValueError(raw)
            return amount
        if kind == "date":
            return datetime.date.fromisoformat(raw)
        if kind == "datetime":
            moment = datetime.datetime.fromisoformat(raw)
            if moment.tzinfo is not None and _naive_column(filter_):
                return moment.astimezone(datetime.UTC).replace(tzinfo=None)
            return moment
        clock = datetime.time.fromisoformat(raw)
        if clock.tzinfo is not None and _naive_column(filter_):
            raise ValueError(raw)
        return clock
    except ArithmeticError:
        raise ValueError(raw) from None


def _canonical(value: Any) -> str:
    """`value` written the way the filter's HTML input writes it."""
    if isinstance(value, datetime.datetime | datetime.time):
        whole_minutes = value.second == 0 and value.microsecond == 0
        return value.isoformat(timespec="minutes" if whole_minutes else "auto")
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return format(value, "f")
    if isinstance(value, float) and value.is_integer() and abs(value) < 2**53:
        return str(int(value))
    return repr(value) if isinstance(value, float) else str(value)


def _valid_bound(filter_: Filter, raw: str | None) -> str | None:
    if isinstance(filter_.field, RelationField) or raw is None or raw.strip() == "":
        return None
    try:
        return _canonical(_range_value(filter_, raw.strip()))
    except ValueError:
        return None


def _valid_choice(filter_: Filter, raw: str) -> bool:
    if isinstance(filter_.field, RelationField):
        try:
            pk_clauses_for(filter_.field.target, raw)
        except ValueError:
            return False
        return True
    return raw in dict(filter_.choices)


def parse_filters(filters: Sequence[Filter], source: QueryParams) -> tuple[FilterValue, ...]:
    """Active filter values from query params; invalid values are dropped."""
    active: list[FilterValue] = []
    for filter_ in filters:
        key = filter_.key
        values: tuple[str, ...] = ()
        low = high = None
        if filter_.kind == "range":
            low = _valid_bound(filter_, source.get(f"{key}.min"))
            high = _valid_bound(filter_, source.get(f"{key}.max"))
        elif filter_.kind == "text":
            text = (source.get(key) or "").strip()[:_TEXT_MAX]
            values = (text,) if text else ()
        else:
            picked = (v for v in source.getlist(key) if _valid_choice(filter_, v))
            values = tuple(dict.fromkeys(picked))
        empty = filter_.nullable and source.get(f"{key}.empty") == "1"
        if values or low is not None or high is not None or empty:
            active.append(FilterValue(filter_.name, values, low, high, empty))
    return tuple(active)


def _choice_value(filter_: Filter, raw: str) -> Any:
    if filter_.field.kind == "bool":
        return raw == "true"
    type_ = filter_.column_type
    if isinstance(type_, Enum) and type_.enum_class is not None:
        return next(m for m in type_.enum_class if str(m.value) == raw)
    return raw


def _bound(filter_: Filter, raw: str) -> Any:
    value = _range_value(filter_, raw)
    return value if filter_.column_type is None else wide_literal(filter_.column_type, value)


def _clause(model: type[Any] | Table, filter_: Filter, value: FilterValue) -> ColumnElement[bool]:
    field = filter_.field
    conditions: list[ColumnElement[bool]] = []
    if isinstance(field, RelationField):
        relation = getattr(model, field.name)
        if value.values:
            matches = [and_(*pk_clauses_for(field.target, pk)) for pk in value.values]
            conditions.append(relation.has(or_(*matches)))
        missing = and_(*(getattr(model, name).is_(None) for name in field.fk_columns))
    else:
        column = model.c[field.name] if isinstance(model, Table) else getattr(model, field.name)
        missing = column.is_(None)
        if filter_.kind == "choice" and value.values:
            conditions.append(column.in_([_choice_value(filter_, v) for v in value.values]))
        elif filter_.kind == "text" and value.values:
            pattern = f"%{escape_like(value.values[0])}%"
            conditions.append(column.cast(String).ilike(pattern, escape="\\"))
        if value.min is not None:
            conditions.append(column >= _bound(filter_, value.min))
        if value.max is not None:
            conditions.append(column <= _bound(filter_, value.max))
    if not value.empty:
        return and_(*conditions)
    if not conditions:
        return missing
    return or_(and_(*conditions), missing)


def apply_filters(
    stmt: Select[Any],
    model: type[Any] | Table,
    filters: Sequence[Filter],
    values: Sequence[FilterValue],
) -> Select[Any]:
    """Narrow `stmt` by every active filter value (AND across filters)."""
    by_name = {f.name: f for f in filters}
    for value in values:
        filter_ = by_name.get(value.name)
        if filter_ is not None:
            stmt = stmt.where(_clause(model, filter_, value))
    return stmt


def visible_filters(
    admin: "HxAdmin", request: Request, filters: Sequence[Filter]
) -> tuple[Filter, ...]:
    """Filters the current user may use: relation filters need an accessible target."""
    return tuple(
        f
        for f in filters
        if not isinstance(f.field, RelationField) or admin.can_reach(request, f.field.target)
    )


def related_visibility(
    target: type[Any], model: type[Any], relation_scope: RelationScope | None
) -> ColumnElement[bool]:
    if relation_scope is None:
        return true()
    scope = relation_scope(model)
    if scope is None:
        return false()
    # Checking membership avoids duplicating rows when a scope joins other tables.
    scoped = aliased(model, scope.subquery())
    mapper = inspect(model)
    keys = [mapper.get_property_by_column(column).key for column in mapper.primary_key]
    return (
        select(1)
        .where(*(getattr(scoped, key) == getattr(target, key) for key in keys))
        .correlate(target)
        .exists()
    )


async def relation_labels(
    admin: "HxAdmin",
    request: Request,
    session: AsyncSession,
    filters: Sequence[Filter],
    values: Sequence[FilterValue],
) -> dict[str, list[tuple[str, str]]]:
    """`(pk, label)` pairs for the selected rows of each relation filter."""
    selected = {v.name: v.values for v in values}
    labels: dict[str, list[tuple[str, str]]] = {}
    for filter_ in filters:
        field = filter_.field
        chosen = selected.get(filter_.name, ())
        if not isinstance(field, RelationField) or not chosen:
            continue
        stmt = admin.relation_scope(request, field.target)
        if stmt is None:
            continue
        rows = await fetch_by_pks(session, field.target, chosen, stmt=stmt)
        labels[filter_.name] = [
            (pk_string_for(field.target, row), admin._display_for(row, request)) for row in rows
        ]
    return labels
