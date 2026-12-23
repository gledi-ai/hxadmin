"""Declarative contextual field choices and dependent relationship pickers."""

from __future__ import annotations

import enum
import inspect
import json
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import BaseModel
from sqlalchemy import ColumnElement, Select, Table, and_, exists, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapper
from sqlalchemy.sql.elements import KeyedColumnElement
from starlette.requests import Request

from hxadmin.deps import Database
from hxadmin.fields import (
    CollectionField,
    ExtraField,
    Field,
    FileField,
    FormControl,
    FormWidget,
    ListField,
    RelationField,
)
from hxadmin.forms import FormErrors, build_schema, validate
from hxadmin.i18n import gettext as _
from hxadmin.pk import _pk_keys, fetch_by_pks, pk_string_for
from hxadmin.structured import structured_definition
from hxadmin.write_policy import WriteParent

if TYPE_CHECKING:
    from hxadmin.admin import HxAdmin
    from hxadmin.views import ModelView

type ChoiceOperation = Literal["create", "edit", "action", "import"]
type ChoiceScalar = str | int | enum.Enum
type ChoiceItem = tuple[ChoiceScalar, str] | str
type ChoicesCallback[T = Any] = Callable[
    ["ChoiceContext[T]"], Sequence[ChoiceItem] | Awaitable[Sequence[ChoiceItem]]
]
type ResolveChoicesCallback[T = Any] = Callable[
    ["ChoiceContext[T]", Sequence[str]],
    Mapping[Any, str] | Awaitable[Mapping[Any, str]],
]
type RelationQueryCallback[T = Any] = Callable[
    ["ChoiceContext[T]", Select[Any]], Select[Any] | Awaitable[Select[Any]]
]

MAX_FORWARD_BYTES = 8192


@dataclass(frozen=True, slots=True)
class ForwardField:
    """Forward another form field's current value to a dependent choice or query callback."""

    source: str
    key: str | None = None
    from_parent: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source:
            raise ValueError("ForwardField source must be a non-empty field name")
        if self.key is not None and (not isinstance(self.key, str) or not self.key):
            raise ValueError("ForwardField key must be a non-empty string")

    @property
    def target(self) -> str:
        return self.source if self.key is None else self.key


@dataclass(frozen=True, slots=True)
class ForwardConst:
    """Forward a constant value under `key` to a dependent choice or query callback."""

    key: str
    value: Any

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key:
            raise ValueError("ForwardConst key must be a non-empty string")


type ForwardSpec = str | ForwardField | ForwardConst


def _normalize_forward(
    forward: Sequence[ForwardSpec],
) -> tuple[ForwardField | ForwardConst, ...]:
    if isinstance(forward, (str, ForwardField, ForwardConst)):
        raise TypeError(
            "forward must be a sequence of field names or forward specs, e.g. ('project',)"
        )
    normalized: list[ForwardField | ForwardConst] = []
    keys: set[str] = set()
    for item in forward:
        if isinstance(item, str):
            spec: ForwardField | ForwardConst = ForwardField(item)
        elif isinstance(item, (ForwardField, ForwardConst)):
            spec = item
        else:
            raise TypeError(
                f"Invalid forward spec {item!r}; use str, ForwardField, or ForwardConst"
            )
        target = spec.target if isinstance(spec, ForwardField) else spec.key
        if target in keys:
            raise ValueError(f"Duplicate forwarded key {target!r}")
        keys.add(target)
        normalized.append(spec)
    return tuple(normalized)


@dataclass(frozen=True, slots=True)
class ChoiceContext[T = Any]:
    """Request, record, and forwarded form context for dynamic field choices."""

    request: Request
    database: Database
    operation: ChoiceOperation
    record: T | None = None
    forwarded: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    parent: WriteParent | None = None
    search: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.forwarded, MappingProxyType):
            object.__setattr__(self, "forwarded", MappingProxyType(dict(self.forwarded)))

    @property
    def user(self) -> Any:
        return self.request.state.hxadmin_user


@dataclass(frozen=True, slots=True)
class FieldChoices[T = Any]:
    """Declarative contextual choices for a scalar column or ExtraField."""

    choices: ChoicesCallback[T]
    forward: Sequence[ForwardSpec] = ()
    searchable: bool = False
    resolve: ResolveChoicesCallback[T] | None = None

    def __post_init__(self) -> None:
        if not callable(self.choices):
            raise TypeError("FieldChoices.choices must be callable")
        if self.resolve is not None:
            if not callable(self.resolve):
                raise TypeError("FieldChoices.resolve must be callable")
            if not self.searchable:
                raise ValueError("FieldChoices.resolve requires searchable=True")
        object.__setattr__(self, "forward", _normalize_forward(self.forward))

    @property
    def forward_specs(self) -> tuple[ForwardField | ForwardConst, ...]:
        return cast(tuple[ForwardField | ForwardConst, ...], self.forward)


@dataclass(frozen=True, slots=True)
class RelationChoices[T = Any]:
    """Declarative contextual query scoping and forwarding for a relationship picker."""

    query: RelationQueryCallback[T]
    forward: Sequence[ForwardSpec] = ()

    def __post_init__(self) -> None:
        if not callable(self.query):
            raise TypeError("RelationChoices.query must be callable")
        object.__setattr__(self, "forward", _normalize_forward(self.forward))

    @property
    def forward_specs(self) -> tuple[ForwardField | ForwardConst, ...]:
        return cast(tuple[ForwardField | ForwardConst, ...], self.forward)


type FieldChoice[T = Any] = FieldChoices[T] | RelationChoices[T]


def choice_key(value: Any) -> str:
    """Convert a scalar choice value to its canonical HTML/form string representation."""
    if isinstance(value, enum.Enum):
        return str(value.value)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def normalize_choices(items: Sequence[ChoiceItem]) -> tuple[tuple[str, str], ...]:
    """Normalize callback results into unique `(value_str, label)` pairs preserving order."""
    result: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, str):
            key, label = item, item
        elif isinstance(item, tuple) and len(item) == 2:
            raw_key, raw_label = item
            if raw_key is None:
                raise ValueError("Choice value cannot be None")
            key, label = choice_key(raw_key), raw_label
        else:
            raise TypeError(f"Invalid choice item {item!r}; expected (value, label) or str")
        if key not in seen:
            seen.add(key)
            result.append((key, label))
    return tuple(result)


async def _maybe_await[R](value: R | Awaitable[R]) -> R:
    if inspect.isawaitable(value):
        return await value
    return value


def validate_field_choices(
    owner: str,
    specs: Mapping[str, FieldChoice[Any]],
    form_fields: Sequence[FormControl],
    all_fields: Mapping[str, Field | RelationField],
    *,
    allow_relations: bool,
    allow_parent_forward: bool,
) -> tuple[str, ...]:
    """Validate `field_choices` declarations and return dependent fields in topological order."""
    if not specs:
        return ()
    by_form = {f.name: f for f in form_fields}
    fk_to_relation: dict[str, str] = {}
    for f in form_fields:
        if isinstance(f, RelationField):
            for fk in f.fk_columns:
                fk_to_relation[fk] = f.name

    for name, spec in specs.items():
        if not isinstance(spec, (FieldChoices, RelationChoices)):
            raise TypeError(
                f"{owner}: field_choices[{name!r}] must be FieldChoices or RelationChoices"
            )
        control = by_form.get(name)
        if control is None:
            raise ValueError(f"{owner}: field_choices target {name!r} is not a form field")
        if isinstance(control, FileField):
            raise ValueError(f"{owner}: field_choices cannot target file field {name!r}")
        if isinstance(control, (CollectionField, ListField)):
            raise ValueError(f"{owner}: field_choices cannot target structured field {name!r}")
        if isinstance(spec, RelationChoices):
            if not allow_relations:
                raise ValueError(f"{owner}: RelationChoices for {name!r} requires ModelView")
            if not isinstance(control, RelationField):
                raise ValueError(
                    f"{owner}: RelationChoices target {name!r} must be a relationship field"
                )
        else:
            if isinstance(control, RelationField):
                raise ValueError(
                    f"{owner}: use RelationChoices instead of FieldChoices for "
                    f"relationship {name!r}"
                )
            if control.kind == "other":
                raise ValueError(f"{owner}: field_choices cannot target {name!r}")
            if isinstance(control.widget, FormWidget) or control.widget == "password":
                raise ValueError(
                    f"{owner}: field_choices cannot target password or custom widget field {name!r}"
                )

        for fwd in spec.forward_specs:
            if isinstance(fwd, ForwardConst):
                continue
            if fwd.from_parent:
                if not allow_parent_forward:
                    raise ValueError(
                        f"{owner}: from_parent forwarding on {name!r} requires ModelView"
                    )
                continue
            if fwd.source == name:
                raise ValueError(f"{owner}: field {name!r} cannot forward itself")
            source_control = by_form.get(fwd.source) or all_fields.get(fwd.source)
            if source_control is None:
                raise ValueError(f"{owner}: unknown forwarded field {fwd.source!r} on {name!r}")
            if fwd.source in fk_to_relation and fwd.source not in by_form:
                raise ValueError(
                    f"{owner}: forward relationship {fk_to_relation[fwd.source]!r} "
                    f"instead of foreign key {fwd.source!r} on {name!r}"
                )
            if isinstance(source_control, (FileField, CollectionField, ListField)) or (
                isinstance(source_control, (Field, ExtraField))
                and source_control.widget == "password"
            ):
                raise ValueError(
                    f"{owner}: cannot forward file, structured, or password field "
                    f"{fwd.source!r} on {name!r}"
                )

    return _topological_order(owner, specs)


def _topological_order(owner: str, specs: Mapping[str, FieldChoice[Any]]) -> tuple[str, ...]:
    names = list(specs)
    name_set = set(names)
    indegree: dict[str, int] = dict.fromkeys(names, 0)
    dependents: dict[str, list[str]] = {name: [] for name in names}
    for name, spec in specs.items():
        seen_deps: set[str] = set()
        for fwd in spec.forward_specs:
            if (
                isinstance(fwd, ForwardField)
                and not fwd.from_parent
                and fwd.source in name_set
                and fwd.source not in seen_deps
            ):
                seen_deps.add(fwd.source)
                dependents[fwd.source].append(name)
                indegree[name] += 1
    queue = deque(name for name in names if indegree[name] == 0)
    ordered: list[str] = []
    while queue:
        current = queue.popleft()
        ordered.append(current)
        for child in dependents[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    if len(ordered) != len(names):
        cyclic = ", ".join(sorted(name for name in names if indegree[name] > 0))
        raise ValueError(f"{owner}: cyclic field dependency involving {cyclic}")
    return tuple(ordered)


def parse_forward_param(raw: str | None) -> dict[str, Any]:
    """Decode the JSON `forward` query parameter safely."""
    if not raw:
        return {}
    if len(raw) > MAX_FORWARD_BYTES:
        raise ValueError("Forward payload too large.")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("Invalid forward payload.") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Forward payload must be a JSON object.")
    return parsed


def coerce_forwarded_scalar(
    source_model: type[Any] | Table | None,
    control: Field | ExtraField,
    raw_value: Any,
) -> Any:
    """Coerce a client-supplied forwarded scalar value to the field's typed value (or None)."""
    if control.kind == "bool" and not isinstance(control.widget, FormWidget):
        if isinstance(raw_value, bool):
            return raw_value
        if isinstance(raw_value, str):
            return raw_value.lower() in {"1", "true", "on", "yes"}
        return False
    if raw_value is None or raw_value == "":
        return None
    if isinstance(raw_value, (list, dict)):
        return None
    text = str(raw_value)
    if control.kind == "enum" and control.choices:
        allowed = {k for k, _ in control.choices}
        return text if text in allowed else None
    if control.kind in ("str", "text", "enum"):
        stripped = text.strip()
        return stripped or None
    probe_field: Field | ExtraField
    if isinstance(control, Field):
        probe_field = Field(
            control.name,
            control.kind,
            nullable=True,
            required=False,
            choices=control.choices,
        )
    else:
        probe_field = ExtraField(
            control.name,
            control.kind,
            required=False,
            choices=control.choices,
        )
    if source_model is not None and isinstance(probe_field, Field):
        schema = build_schema(source_model, (probe_field,), custom_widgets=False)
    else:
        from hxadmin.forms import build_extra_schema

        extra_probe = ExtraField(
            control.name,
            control.kind,
            required=False,
            choices=control.choices,
        )
        schema = build_extra_schema("_ForwardProbe", (extra_probe,))
    validated, errors = validate(schema, {control.name: text})
    if errors:
        return None
    return validated.get(control.name)


def coerce_forwarded_relation_pks(
    control: RelationField, raw_value: Any
) -> str | tuple[str, ...] | None:
    """Normalize raw forwarded relation PKs (or `(pk, label)` chip pairs) before scope check."""

    def _extract(item: Any) -> str | None:
        if isinstance(item, tuple) and len(item) == 2:
            item = item[0]
        if item in (None, ""):
            return None
        return str(item)

    if control.multiple:
        if raw_value is None or raw_value == "":
            return ()
        items = raw_value if isinstance(raw_value, (list, tuple)) else [raw_value]
        extracted = [pk for item in items if (pk := _extract(item)) is not None]
        return tuple(dict.fromkeys(extracted))
    if raw_value is None or raw_value == "":
        return None
    if isinstance(raw_value, (list, tuple)):
        if (
            isinstance(raw_value, tuple)
            and len(raw_value) == 2
            and not isinstance(raw_value[0], (list, tuple))
        ):
            return _extract(raw_value)
        for item in raw_value:
            pk = _extract(item)
            if pk is not None:
                return pk
        return None
    return _extract(raw_value)


def record_field_value(
    view: ModelView[Any],
    control: FormControl | Field | RelationField,
    obj: Any,
) -> Any:
    """Read a controlling field's canonical forwarded value from a persisted record."""
    if isinstance(control, RelationField):
        if control.multiple:
            items = getattr(obj, control.name) or ()
            return tuple(pk_string_for(control.target, item) for item in items)
        if control.fk_columns and len(control.fk_columns) == 1:
            # Avoid lazy load when the FK column gives the exact PK for single-key targets.
            fk_val = view._record_value(obj, control.fk_columns[0])
            if fk_val is None:
                return None
            target_mapper = cast(Mapper[Any], sa_inspect(control.target))
            if len(target_mapper.primary_key) == 1:
                return str(fk_val)
        related = getattr(obj, control.name)
        return None if related is None else pk_string_for(control.target, related)
    if isinstance(control, Field):
        value = view._record_value(obj, control.name)
        if isinstance(value, enum.Enum):
            return str(value.value)
        return value
    return None


def default_field_value(control: FormControl | Field | RelationField) -> Any:
    """Initial forwarded value for a controlling field on create."""
    if isinstance(control, RelationField):
        return () if control.multiple else None
    if isinstance(control, Field):
        if control.kind == "bool" and control.default is None:
            return False
        if isinstance(control.default, enum.Enum):
            return str(control.default.value)
        return control.default
    if isinstance(control, ExtraField) and control.kind == "bool":
        return False
    return None


def _intersect_relation_scope(
    model: type[Any],
    base_stmt: Select[Any],
    scoped_stmt: Select[Any],
) -> Select[Any]:
    """Ensure `scoped_stmt` can only return rows also present in `base_stmt`."""
    base_subq = base_stmt.order_by(None).subquery()
    clauses: list[ColumnElement[bool]] = []
    for _name, column in _pk_keys(model):
        projected = base_subq.corresponding_column(cast(KeyedColumnElement[Any], column))
        if projected is None:
            raise ValueError("Target view get_query must select all primary key columns")
        clauses.append(column == projected)
    return scoped_stmt.where(exists(select(1).select_from(base_subq).where(and_(*clauses))))


async def scoped_relation_query(
    admin: HxAdmin,
    request: Request,
    field: RelationField,
    spec: RelationChoices[Any] | None,
    ctx: ChoiceContext[Any] | None,
) -> Select[Any]:
    """Build the final Select for `field`, intersecting `RelationChoices` with target scope."""
    base_stmt = admin.relation_scope(request, field.target)
    if base_stmt is None:
        raise LookupError(field.name)
    if spec is None or ctx is None:
        return base_stmt
    custom = await _maybe_await(spec.query(ctx, base_stmt))
    if not isinstance(custom, Select):
        raise TypeError(f"RelationChoices.query for {field.name!r} must return a Select statement")
    return _intersect_relation_scope(field.target, base_stmt, custom)


async def resolve_field_choices(
    spec: FieldChoices[Any],
    ctx: ChoiceContext[Any],
) -> tuple[tuple[str, str], ...]:
    """Evaluate `FieldChoices.choices` and normalize its `(value, label)` pairs."""
    raw = await _maybe_await(spec.choices(ctx))
    return normalize_choices(raw)


async def resolve_searchable_labels(
    spec: FieldChoices[Any],
    ctx: ChoiceContext[Any],
    keys: Sequence[str],
) -> list[tuple[str, str]]:
    """Validate and label specific keys for a `FieldChoices(searchable=True)` control."""
    unique_keys = list(dict.fromkeys(k for k in keys if k))
    if not unique_keys:
        return []
    if spec.resolve is not None:
        raw_map = await _maybe_await(spec.resolve(ctx, unique_keys))
        normalized = {choice_key(k): v for k, v in raw_map.items()}
        return [(k, normalized[k]) for k in unique_keys if k in normalized]
    all_options = await resolve_field_choices(
        spec,
        ChoiceContext(
            request=ctx.request,
            database=ctx.database,
            operation=ctx.operation,
            record=ctx.record,
            forwarded=ctx.forwarded,
            parent=ctx.parent,
            search="",
        ),
    )
    by_key = dict(all_options)
    return [(k, by_key[k]) for k in unique_keys if k in by_key]


async def search_field_choices(
    spec: FieldChoices[Any],
    ctx: ChoiceContext[Any],
    *,
    limit: int,
) -> list[tuple[str, str]]:
    """Search options for a `FieldChoices(searchable=True)` control."""
    options = await resolve_field_choices(spec, ctx)
    if spec.resolve is not None:
        return list(options[:limit])
    needle = ctx.search.casefold()
    if not needle:
        return list(options[:limit])
    return [
        (key, label)
        for key, label in options
        if needle in label.casefold() or needle in key.casefold()
    ][:limit]


def _matches_choice(control: Field | ExtraField, value: Any, allowed_keys: set[str]) -> bool:
    if choice_key(value) in allowed_keys:
        return True
    # Support numeric/canonical formatting differences like Decimal('10.00') vs '10'.
    if control.kind in ("int", "float", "decimal", "uuid", "date", "datetime", "time"):
        for key in allowed_keys:
            parsed = coerce_forwarded_scalar(None, control, key)
            if parsed is not None and parsed == value:
                return True
    return False


async def validate_field_choice_value(
    control: Field | ExtraField,
    spec: FieldChoices[Any],
    ctx: ChoiceContext[Any],
    value: Any,
) -> bool:
    """Return True if `value` is allowed under `spec` and `ctx`."""
    if value is None:
        return True
    if spec.searchable and spec.resolve is not None:
        key = choice_key(value)
        matched = await resolve_searchable_labels(spec, ctx, [key])
        return len(matched) == 1
    options = await resolve_field_choices(
        spec,
        ChoiceContext(
            request=ctx.request,
            database=ctx.database,
            operation=ctx.operation,
            record=ctx.record,
            forwarded=ctx.forwarded,
            parent=ctx.parent,
            search="",
        ),
    )
    allowed_keys = {key for key, _ in options}
    return _matches_choice(control, value, allowed_keys)


async def build_forwarded_for_spec(
    spec: FieldChoice[Any],
    *,
    available: Mapping[str, Any],
    parent_values: Mapping[str, Any] = MappingProxyType({}),
) -> dict[str, Any]:
    """Extract the `forwarded` mapping for one field's choice spec."""
    result: dict[str, Any] = {}
    for fwd in spec.forward_specs:
        if isinstance(fwd, ForwardConst):
            result[fwd.key] = fwd.value
        elif fwd.from_parent:
            result[fwd.target] = parent_values.get(fwd.source)
        else:
            result[fwd.target] = available.get(fwd.source)
    return result


def parent_bound_values(
    view: ModelView[Any],
    parent: WriteParent | None,
) -> dict[str, Any]:
    """Resolve child values implicitly bound by a parent record in inline/related forms."""
    if parent is None or parent.record is None or isinstance(view._source, Table):
        return {}
    parent_record = parent.record
    parent_mapper = cast(Mapper[Any], sa_inspect(type(parent_record)))
    relationship = parent_mapper.relationships.get(parent.relationship)
    if relationship is None or relationship.mapper.class_ is not view.model:
        return {}
    bound: dict[str, Any] = {}
    child_mapper = relationship.mapper
    parent_pk = pk_string_for(type(parent_record), parent_record)
    fk_keys: set[str] = set()
    for parent_col, child_col in relationship.synchronize_pairs:
        parent_key = parent_mapper.get_property_by_column(parent_col).key
        child_key = child_mapper.get_property_by_column(child_col).key
        bound[child_key] = getattr(parent_record, parent_key)
        fk_keys.add(child_key)
    if relationship.back_populates:
        bound[relationship.back_populates] = parent_pk
    for field_name, field_obj in view.fields.items():
        if (
            isinstance(field_obj, RelationField)
            and not field_obj.multiple
            and field_obj.fk_columns
            and fk_keys.issuperset(field_obj.fk_columns)
        ):
            bound[field_name] = parent_pk
    return bound


async def verify_relation_pks(
    admin: HxAdmin,
    request: Request,
    session: AsyncSession,
    control: RelationField,
    raw_pks: str | tuple[str, ...] | None,
    spec: RelationChoices[Any] | None = None,
    ctx: ChoiceContext[Any] | None = None,
) -> str | tuple[str, ...] | None:
    """Verify forwarded relation PK(s) against their allowed scope; strip out-of-scope PKs."""
    if raw_pks is None:
        return None
    if isinstance(raw_pks, tuple) and not raw_pks:
        return ()
    try:
        stmt = await scoped_relation_query(admin, request, control, spec, ctx)
    except LookupError:
        return () if control.multiple else None
    pk_list = list(raw_pks) if isinstance(raw_pks, tuple) else [raw_pks]
    rows = await fetch_by_pks(session, control.target, pk_list, stmt=stmt)
    valid = tuple(pk_string_for(control.target, row) for row in rows)
    if control.multiple:
        return valid
    return valid[0] if valid else None


@dataclass(frozen=True, slots=True)
class ResolvedChoices:
    values: dict[str, Any]
    parent_values: dict[str, Any]
    relation_scopes: dict[str, Select[Any]]
    errors: FormErrors


@dataclass(frozen=True, slots=True)
class RenderedChoices:
    choices: dict[str, tuple[tuple[str, str], ...]]
    dependencies: dict[str, dict[str, Any]]
    chips: dict[str, list[tuple[str, str]]]


async def resolve_forwarded_values(
    admin: HxAdmin,
    request: Request,
    database: Database,
    *,
    view: ModelView[Any],
    operation: ChoiceOperation,
    fields: Sequence[FormControl],
    specs: Mapping[str, FieldChoice[Any]],
    order: Sequence[str],
    record: Any = None,
    submitted: Mapping[str, Any] = MappingProxyType({}),
    raw_forwarded: Mapping[str, Any] | None = None,
    parent: WriteParent | None = None,
    parent_view: ModelView[Any] | None = None,
    parent_raw_forwarded: Mapping[str, Any] | None = None,
    validate_submitted: bool = False,
) -> ResolvedChoices:
    """Evaluate controlling values, scoped relation queries, and choice validation in topo order."""
    editable_by_name = {f.name: f for f in fields if not f.readonly}
    all_controls: dict[str, FormControl] = (
        {f.name: f for f in fields}
        if operation == "action"
        else {**view.fields, **{f.name: f for f in fields}}
    )
    active_names = {f.name for f in fields}
    needed_names: set[str] = set()
    parent_needed: set[str] = set()
    active_specs: set[str] = set()
    stack = [name for name in specs if name in active_names]
    while stack:
        current = stack.pop()
        if current in active_specs:
            continue
        active_specs.add(current)
        needed_names.add(current)
        for fwd in specs[current].forward_specs:
            if isinstance(fwd, ForwardField):
                if fwd.from_parent:
                    parent_needed.add(fwd.source)
                else:
                    needed_names.add(fwd.source)
                    if fwd.source in specs and fwd.source not in active_specs:
                        stack.append(fwd.source)
    mapped_record = view._mapped_record(record) if record is not None else None
    bound = {} if operation == "action" else parent_bound_values(view, parent)

    # 1. Resolve parent controlling values (only those referenced by `from_parent=True` specs).
    parent_available: dict[str, Any] = {}
    if parent is not None and parent_needed:
        parent_available.update(parent.values)
        if parent_view is not None:
            parent_record = parent.record
            parent_created = parent_record is None
            parent_editable = {
                f.name: f
                for f in parent_view._form_fields_for(
                    request,
                    parent_view.writable_fields if parent_created else parent_view.edit_fields,
                    created=parent_created,
                    obj=parent_record,
                )
                if not f.readonly
            }
            parent_all: dict[str, FormControl] = {
                **parent_view.fields,
                **{f.name: f for f in parent_view.writable_fields},
            }
            for pname in parent_needed:
                pcontrol = parent_all.get(pname)
                if pcontrol is None or pname in parent_available:
                    continue
                if parent_raw_forwarded is not None and pname in parent_editable:
                    raw_val = parent_raw_forwarded.get(pname)
                    if isinstance(pcontrol, RelationField) and isinstance(database, AsyncSession):
                        pks = coerce_forwarded_relation_pks(pcontrol, raw_val)
                        parent_available[pname] = await verify_relation_pks(
                            admin, request, database, pcontrol, pks
                        )
                    elif isinstance(pcontrol, (Field, ExtraField)):
                        parent_available[pname] = coerce_forwarded_scalar(
                            parent_view._source, pcontrol, raw_val
                        )
                elif parent_record is not None:
                    parent_available[pname] = record_field_value(
                        parent_view, pcontrol, parent_record
                    )
                else:
                    parent_available[pname] = default_field_value(pcontrol)

    # 2. Seed current-form controlling values (only fields referenced by specs).
    available: dict[str, Any] = {}
    for name in needed_names:
        control = all_controls.get(name)
        if control is None:
            continue
        if name in bound:
            available[name] = bound[name]
            continue
        if name in editable_by_name:
            if raw_forwarded is not None:
                if name in raw_forwarded:
                    raw_val = raw_forwarded[name]
                    if isinstance(control, RelationField):
                        available[name] = coerce_forwarded_relation_pks(control, raw_val)
                    elif isinstance(control, (Field, ExtraField)):
                        available[name] = coerce_forwarded_scalar(
                            None if operation == "action" else view._source, control, raw_val
                        )
                elif record is not None and operation != "action":
                    available[name] = record_field_value(view, control, record)
                else:
                    available[name] = default_field_value(control)
            elif name in submitted:
                val = submitted[name]
                if isinstance(control, RelationField):
                    available[name] = coerce_forwarded_relation_pks(control, val)
                elif isinstance(control, (Field, ExtraField)):
                    if isinstance(val, enum.Enum):
                        available[name] = str(val.value)
                    elif isinstance(val, str) and control.kind not in ("str", "text", "enum"):
                        available[name] = coerce_forwarded_scalar(
                            None if operation == "action" else view._source, control, val
                        )
                    elif isinstance(val, str) and control.kind in ("str", "text", "enum"):
                        available[name] = val.strip() or None
                    else:
                        available[name] = val
                else:
                    available[name] = val
            elif record is not None and operation not in ("create", "action"):
                available[name] = record_field_value(view, control, record)
            else:
                available[name] = default_field_value(control)
        else:
            # Non-editable fields (hidden, readonly, excluded, PK) NEVER trust client input.
            if record is not None and operation != "action":
                available[name] = record_field_value(view, control, record)
            else:
                available[name] = default_field_value(control)

    # Verify non-dependent editable relation fields in `available` against base scope when
    # reading from client `raw_forwarded`, so an attacker cannot probe via out-of-scope PKs.
    if raw_forwarded is not None and isinstance(database, AsyncSession):
        for name, control in editable_by_name.items():
            if isinstance(control, RelationField) and name not in specs and name in available:
                available[name] = await verify_relation_pks(
                    admin, request, database, control, available[name]
                )

    # 3. Walk active dependent fields in topological order.
    relation_queries: dict[str, Select[Any]] = {}
    choice_errors: dict[str, str] = {}
    for name in order:
        if name not in active_specs:
            continue
        spec = specs[name]
        control = all_controls.get(name)
        if control is None:
            continue
        forwarded = await build_forwarded_for_spec(
            spec, available=available, parent_values=parent_available
        )
        ctx = ChoiceContext(
            request=request,
            database=database,
            operation=operation,
            record=mapped_record,
            forwarded=forwarded,
            parent=parent,
        )
        if isinstance(spec, RelationChoices) and isinstance(control, RelationField):
            if isinstance(database, AsyncSession):
                try:
                    stmt = await scoped_relation_query(admin, request, control, spec, ctx)
                except LookupError:
                    if validate_submitted and name in editable_by_name and name in submitted:
                        choice_errors[name] = _("Unknown selection.")
                        available[name] = () if control.multiple else None
                    continue
                relation_queries[name] = stmt
                if name in editable_by_name and name in available:
                    if validate_submitted and name in submitted:
                        raw_pks = available[name]
                        pk_list = (
                            list(raw_pks)
                            if isinstance(raw_pks, tuple)
                            else [raw_pks]
                            if raw_pks is not None
                            else []
                        )
                        if pk_list:
                            rows = await fetch_by_pks(database, control.target, pk_list, stmt=stmt)
                            if len(rows) != len(pk_list):
                                choice_errors[name] = _("Choose a valid option.")
                                available[name] = () if control.multiple else None
                    elif raw_forwarded is not None:
                        available[name] = await verify_relation_pks(
                            admin, request, database, control, available[name], spec, ctx
                        )
        elif (
            isinstance(spec, FieldChoices)
            and isinstance(control, (Field, ExtraField))
            and name in editable_by_name
            and name in available
        ):
            val = available[name]
            if val is not None:
                ok = await validate_field_choice_value(control, spec, ctx, val)
                if not ok:
                    if validate_submitted and name in submitted:
                        choice_errors[name] = _("Choose a valid option.")
                    available[name] = None

    return ResolvedChoices(available, parent_available, relation_queries, FormErrors(choice_errors))


async def render_choice_context(
    admin: HxAdmin,
    request: Request,
    database: Database,
    *,
    view: ModelView[Any],
    operation: ChoiceOperation,
    fields: Sequence[FormControl],
    specs: Mapping[str, FieldChoice[Any]],
    order: Sequence[str],
    values: Mapping[str, Any],
    record: Any = None,
    parent: WriteParent | None = None,
    parent_view: ModelView[Any] | None = None,
    parent_raw_forwarded: Mapping[str, Any] | None = None,
    action_name: str | None = None,
    record_pk: str | None = None,
    parent_pk: str | None = None,
    parent_rel: str | None = None,
) -> RenderedChoices:
    """Compute initial rendered choices, client dependency metadata, and searchable labels."""
    if not specs:
        return RenderedChoices({}, {}, {})

    editable_names = {f.name for f in fields if not f.readonly}
    resolved = await resolve_forwarded_values(
        admin,
        request,
        database,
        view=view,
        operation=operation,
        fields=fields,
        specs=specs,
        order=order,
        record=record,
        submitted=values,
        parent=parent,
        parent_view=parent_view,
        parent_raw_forwarded=parent_raw_forwarded,
        validate_submitted=False,
    )
    available = resolved.values
    parent_available = resolved.parent_values
    mapped_record = view._mapped_record(record) if record is not None else None
    dynamic_choices: dict[str, tuple[tuple[str, str], ...]] = {}
    searchable_chips: dict[str, list[tuple[str, str]]] = {}
    dep_configs: dict[str, dict[str, Any]] = {}

    parent_editable_names: set[str] = set()
    if parent_view is not None:
        parent_created = parent is None or parent.record is None
        parent_editable_names = {
            f.name
            for f in parent_view._form_fields_for(
                request,
                parent_view.writable_fields if parent_created else parent_view.edit_fields,
                created=parent_created,
                obj=None if parent is None else parent.record,
            )
            if not f.readonly
        }

    for name in order:
        spec = specs[name]
        control = next((f for f in fields if f.name == name), None)
        if control is None:
            continue
        forwarded = await build_forwarded_for_spec(
            spec, available=available, parent_values=parent_available
        )
        ctx = ChoiceContext(
            request=request,
            database=database,
            operation=operation,
            record=mapped_record,
            forwarded=forwarded,
            parent=parent,
        )
        if isinstance(spec, FieldChoices) and isinstance(control, (Field, ExtraField)):
            if spec.searchable:
                current_val = values.get(name)
                if current_val not in (None, ""):
                    if isinstance(current_val, list):
                        # Already chip-formatted
                        searchable_chips[name] = current_val
                    else:
                        searchable_chips[name] = await resolve_searchable_labels(
                            spec, ctx, [choice_key(current_val)]
                        )
                else:
                    searchable_chips[name] = []
            else:
                dynamic_choices[name] = await resolve_field_choices(spec, ctx)

        if control.readonly:
            continue
        client_forward = []
        for fwd in spec.forward_specs:
            if isinstance(fwd, ForwardConst):
                continue
            if fwd.from_parent:
                if fwd.source in parent_editable_names:
                    client_forward.append({"source": fwd.source, "key": fwd.target, "parent": True})
            elif fwd.source in editable_names:
                client_forward.append({"source": fwd.source, "key": fwd.target, "parent": False})
        if client_forward:
            options_url = _options_url(
                admin,
                request,
                view,
                name,
                action_name=action_name,
                record_pk=record_pk,
                parent_view=parent_view,
                parent_pk=parent_pk,
                parent_rel=parent_rel,
            )
            is_combobox = isinstance(control, RelationField) or (
                isinstance(spec, FieldChoices) and spec.searchable
            )
            dep_configs[name] = {
                "url": options_url,
                "forward": client_forward,
                "kind": "combobox" if is_combobox else "select",
                "required": bool(control.required),
                "multiple": isinstance(control, RelationField) and control.multiple,
            }

    return RenderedChoices(dynamic_choices, dep_configs, searchable_chips)


def _options_url(
    admin: HxAdmin,
    request: Request,
    view: ModelView[Any],
    field_name: str,
    *,
    action_name: str | None = None,
    record_pk: str | None = None,
    parent_view: ModelView[Any] | None = None,
    parent_pk: str | None = None,
    parent_rel: str | None = None,
) -> str:
    from urllib.parse import urlencode

    if action_name is not None:
        base = admin.url(request, f"/{view.identity}/_action-options/{action_name}/{field_name}")
    else:
        base = admin.url(request, f"/{view.identity}/_field-options/{field_name}")
    params: list[tuple[str, str]] = []
    if record_pk is not None:
        params.append(("record_pk", record_pk))
    if parent_view is not None and parent_rel is not None:
        params.append(("parent_identity", parent_view.identity))
        params.append(("parent_rel", parent_rel))
        if parent_pk is not None:
            params.append(("parent_pk", parent_pk))
    return f"{base}?{urlencode(params)}" if params else base


def lookup_url_for(
    admin: HxAdmin,
    request: Request,
    view: ModelView[Any],
    field_name: str,
    *,
    action_name: str | None = None,
    record_pk: str | None = None,
    parent_view: ModelView[Any] | None = None,
    parent_pk: str | None = None,
    parent_rel: str | None = None,
) -> str:
    """Build the `_lookup` or `_action-lookup` URL carrying record and parent context."""
    from urllib.parse import urlencode

    if action_name is not None:
        base = admin.url(request, f"/{view.identity}/_action-lookup/{action_name}/{field_name}")
        params: list[tuple[str, str]] = []
        if record_pk is not None:
            params.append(("record_pk", record_pk))
        return f"{base}?{urlencode(params)}" if params else base

    base = admin.url(request, f"/{view.identity}/_lookup/{field_name}")
    params = []
    needs_record = view._field_has_rule(field_name) or field_name in view.field_choices
    if record_pk is not None and needs_record:
        params.append(("record_pk", record_pk))
    if parent_view is not None and parent_rel is not None and field_name in view.field_choices:
        params.append(("parent_identity", parent_view.identity))
        params.append(("parent_rel", parent_rel))
        if parent_pk is not None:
            params.append(("parent_pk", parent_pk))
    return f"{base}?{urlencode(params)}" if params else base


def is_searchable_choice(
    specs: Mapping[str, FieldChoice[Any]],
    field_name: str,
) -> bool:
    spec = specs.get(field_name)
    return isinstance(spec, FieldChoices) and spec.searchable


def action_schema(
    name: str,
    fields: Sequence[ExtraField | RelationField | CollectionField | ListField],
    specs: Mapping[str, FieldChoice[Any]] = MappingProxyType({}),
) -> type[BaseModel]:
    """Build a pydantic schema validating raw action form inputs."""
    from pydantic import ConfigDict, create_model
    from pydantic import Field as PydField

    from hxadmin.forms import _extra_definition, _relation_definition

    definitions: dict[str, Any] = {}
    for control in fields:
        if control.readonly:
            continue
        if isinstance(control, RelationField):
            if control.multiple and control.required:
                definitions[control.name] = (list[str], PydField(min_length=1))
            else:
                definitions[control.name] = _relation_definition(control)
        elif isinstance(control, (CollectionField, ListField)):
            definitions[control.name] = structured_definition(control)
        else:
            definitions[control.name] = _extra_definition(control)
    return create_model(
        name,
        __config__=ConfigDict(extra="ignore", str_strip_whitespace=True),
        **definitions,
    )
