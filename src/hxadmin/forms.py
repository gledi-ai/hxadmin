import dataclasses
import datetime
import decimal
import enum
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Json,
    JsonValue,
    StringConstraints,
    ValidationError,
    create_model,
)
from pydantic import Field as PydField
from sqlalchemy import (
    JSON,
    BigInteger,
    Enum,
    Integer,
    Select,
    SmallInteger,
    String,
    Table,
    and_,
    inspect,
    or_,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapper, RelationshipDirection
from sqlalchemy.types import TypeEngine
from starlette.datastructures import FormData
from starlette.requests import Request

from hxadmin.concurrency import lock_edit_query
from hxadmin.fields import (
    CollectionField,
    ExtraField,
    Field,
    FieldKind,
    FileField,
    FormControl,
    FormWidget,
    ListField,
    RelationField,
)
from hxadmin.i18n import current_locale
from hxadmin.i18n import gettext as _
from hxadmin.pk import fetch_by_pks, pk_string_for
from hxadmin.structured import (
    initial_structured_value,
    merge_structured_value,
    parse_structured,
    relabel_structured,
    structured_definition,
    to_json_value,
)

if TYPE_CHECKING:
    from hxadmin.admin import HxAdmin
    from hxadmin.views import ModelView

_TYPES: dict[FieldKind, Any] = {
    "str": str,
    "text": str,
    "uuid": uuid.UUID,
    "int": int,
    "float": float,
    "decimal": decimal.Decimal,
    "bool": bool,
    "date": datetime.date,
    "datetime": datetime.datetime,
    "time": datetime.time,
    "json": Json[Any],
}

_STRING_KINDS: frozenset[FieldKind] = frozenset({"str", "text"})

_INT_RANGES: tuple[tuple[type[Integer], int], ...] = ((SmallInteger, 15), (BigInteger, 63))


def _annotation(field: Field | ExtraField) -> Any:
    if field.kind == "enum":
        if not field.choices:
            return str
        return cast(Any, Literal)[tuple(value for value, _ in field.choices)]
    return _TYPES[field.kind]


def _form_annotation(field: Field | ExtraField, *, custom_widgets: bool) -> Any:
    annotation = _annotation(field)
    widget = field.widget
    if not custom_widgets or not isinstance(widget, FormWidget):
        return annotation
    parser = widget.parse
    if parser is not None:

        def parse_value(value: str | None) -> Any:
            if value is None:
                raise ValueError(_("This field is required."))
            return parser(value)

        if field.kind == "json":
            annotation = JsonValue  # The parser already returns a Python value.
        annotation = Annotated[annotation, BeforeValidator(parse_value)]
    validator = widget.validate
    if validator is not None:

        def validate_value(value: Any) -> Any:
            validator(value)
            return value

        annotation = Annotated[annotation, AfterValidator(validate_value)]
    return annotation


def is_required(field: Field) -> bool:
    """A `Field` with `required=None` is required exactly when its column is non-nullable."""
    return not field.nullable if field.required is None else field.required


def _bounds(field: Field, type_: TypeEngine[Any] | None) -> dict[str, Any]:
    """Limits the column's type puts on values: string length, integer range."""
    if field.kind in _STRING_KINDS and isinstance(type_, String) and type_.length:
        return {"max_length": type_.length}
    if field.kind == "int" and isinstance(type_, Integer):
        bits = next((b for cls, b in _INT_RANGES if isinstance(type_, cls)), 31)
        return {"ge": -(2**bits), "le": 2**bits - 1}
    return {}


def _column_definition(
    field: Field,
    type_: TypeEngine[Any] | None,
    *,
    nullable_booleans: bool,
    custom_widgets: bool,
) -> tuple[Any, Any]:
    custom = custom_widgets and isinstance(field.widget, FormWidget)
    if field.kind == "bool" and not custom and not (nullable_booleans and field.nullable):
        return bool, False
    annotation = _form_annotation(field, custom_widgets=custom_widgets)
    bounds = _bounds(field, type_)
    if not is_required(field):
        return annotation | None, PydField(None, **bounds)
    if field.kind in _STRING_KINDS:
        return annotation, PydField(min_length=1, **bounds)
    return annotation, PydField(..., **bounds)


def _relation_definition(field: RelationField) -> tuple[Any, Any]:
    if field.multiple:
        return list[str], PydField(default_factory=list)
    if field.required:
        return str, PydField(min_length=1)
    return str | None, None


def _extra_definition(field: ExtraField) -> tuple[Any, Any]:
    if field.kind == "bool" and not isinstance(field.widget, FormWidget):
        return (Literal[True], ...) if field.required else (bool, False)
    annotation = _form_annotation(field, custom_widgets=True)
    if field.widget == "password" and field.kind in _STRING_KINDS:
        annotation = Annotated[str, StringConstraints(strip_whitespace=False)]
    if not field.required:
        return annotation | None, None
    if field.kind in _STRING_KINDS:
        return annotation, PydField(min_length=1)
    return annotation, ...


def build_schema(
    model: type[Any] | Table,
    fields: Sequence[FormControl],
    *,
    nullable_booleans: bool = False,
    custom_widgets: bool = True,
    strip_whitespace: bool = True,
) -> type[BaseModel]:
    """Build a pydantic model validating raw form values for the given fields."""
    columns = model.c if isinstance(model, Table) else cast(Mapper[Any], inspect(model)).columns
    definitions: dict[str, Any] = {}
    for field in fields:
        if field.readonly:
            continue
        if isinstance(field, RelationField):
            definitions[field.name] = _relation_definition(field)
        elif isinstance(field, (CollectionField, ListField)):
            definitions[field.name] = structured_definition(
                field, custom_widgets=custom_widgets, strip_whitespace=strip_whitespace
            )
        elif isinstance(field, ExtraField):
            definitions[field.name] = _extra_definition(field)
        elif isinstance(field, Field):
            column = columns.get(field.name)
            definitions[field.name] = _column_definition(
                field,
                column.type if column is not None else None,
                nullable_booleans=nullable_booleans,
                custom_widgets=custom_widgets,
            )
    return create_model(
        f"{model.name if isinstance(model, Table) else model.__name__}Form",
        __config__=ConfigDict(extra="ignore", str_strip_whitespace=strip_whitespace),
        **definitions,
    )


def build_extra_schema(name: str, fields: Sequence[ExtraField]) -> type[BaseModel]:
    """Build a form schema for inputs independent of mapped columns."""
    definitions: dict[str, Any] = {field.name: _extra_definition(field) for field in fields}
    return create_model(
        name,
        __config__=ConfigDict(extra="ignore", str_strip_whitespace=True),
        **definitions,
    )


class FormError(Exception):
    """Raise from a save hook to reject a save with a message on `field` or the whole form."""

    def __init__(self, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.field = field


@dataclasses.dataclass(frozen=True, slots=True)
class FormErrors:
    fields: dict[str, str] = dataclasses.field(default_factory=dict)
    form: str | None = None

    def __bool__(self) -> bool:
        return bool(self.fields or self.form)


_REQUIRED_TYPES = frozenset({"missing", "string_too_short"})


def _single(form: FormData, name: str) -> str | None:
    value = form.get(name)
    return value if isinstance(value, str) else None


_OMITTED = object()


def _column_raw(field_: Field, value: str, *, created: bool) -> Any:
    if value != "":
        return value
    if field_.nullable:
        return None
    return _OMITTED if created and not is_required(field_) else value


def parse_form(
    fields: Sequence[FormControl], form: FormData, *, created: bool, prefix: str = ""
) -> dict[str, Any]:
    """Turn submitted form data into raw values keyed by field name.

    An empty non-nullable column is left out on create so the model default applies at
    flush; on edit it stays in as `""` and validation reports it as required.
    """
    raw: dict[str, Any] = {}
    for field_ in fields:
        if field_.readonly:
            continue
        name = prefix + field_.name
        if isinstance(field_, RelationField):
            if field_.multiple:
                raw[field_.name] = [v for v in form.getlist(name) if isinstance(v, str) and v != ""]
            else:
                raw[field_.name] = _single(form, name) or None
        elif isinstance(field_, (CollectionField, ListField)):
            raw[field_.name] = parse_structured(field_, form, name)
        elif isinstance(field_, ExtraField):
            if field_.kind == "bool" and not isinstance(field_.widget, FormWidget):
                raw[field_.name] = _single(form, name) == "on"
            else:
                raw[field_.name] = _single(form, name) or None
        elif isinstance(field_, Field):
            if field_.kind == "bool" and not isinstance(field_.widget, FormWidget):
                raw[field_.name] = "on" if name in form else False
                continue
            value = _column_raw(field_, _single(form, name) or "", created=created)
            if value is not _OMITTED:
                raw[field_.name] = value
    return raw


def csv_column_raw(field_: Field, value: str, raw: dict[str, Any], *, created: bool) -> None:
    if created and field_.kind == "bool" and value == "":
        return
    converted = _column_raw(field_, value, created=created)
    if converted is not _OMITTED:
        raw[field_.name] = converted


def _message(error: Mapping[str, Any]) -> str:
    kind = error["type"]
    if kind == "value_error" and (cause := error.get("ctx", {}).get("error")) is not None:
        return str(cause)
    if kind in _REQUIRED_TYPES or error.get("input") in (None, ""):
        return _("This field is required.")
    if current_locale() != "en":
        context = error.get("ctx", {})
        match kind:
            case "string_too_long":
                return _("Use at most %(limit)s characters.", limit=context["max_length"])
            case "greater_than_equal":
                return _("Enter a value greater than or equal to %(limit)s.", limit=context["ge"])
            case "less_than_equal":
                return _("Enter a value less than or equal to %(limit)s.", limit=context["le"])
            case "int_type" | "int_parsing" | "int_from_float" | "int_parsing_size":
                return _("Enter a valid integer.")
            case (
                "float_type"
                | "float_parsing"
                | "finite_number"
                | "decimal_type"
                | "decimal_parsing"
            ):
                return _("Enter a valid number.")
            case (
                "date_type"
                | "date_parsing"
                | "date_from_datetime_parsing"
                | "date_from_datetime_inexact"
            ):
                return _("Enter a valid date.")
            case "datetime_type" | "datetime_parsing" | "datetime_from_date_parsing":
                return _("Enter a valid date and time.")
            case "time_type" | "time_parsing":
                return _("Enter a valid time.")
            case "json_type" | "json_invalid":
                return _("Enter valid JSON.")
            case "uuid_type" | "uuid_parsing":
                return _("Enter a valid UUID.")
            case "literal_error" if context.get("expected") == "True":
                return _("This field is required.")
            case "enum" | "literal_error":
                return _("Choose a valid option.")
    return str(error["msg"])


def validate(schema: type[BaseModel], raw: Mapping[str, Any]) -> tuple[dict[str, Any], FormErrors]:
    """Validate raw values against `schema`; return (values, errors) with one message per field."""
    try:
        model = schema.model_validate(raw)
    except ValidationError as exc:
        fields: dict[str, str] = {}
        form: str | None = None
        for error in exc.errors():
            loc = error["loc"]
            if loc:
                path = ".".join(str(part) for part in loc)
                fields.setdefault(path, _message(error))
            elif form is None:
                form = error["msg"]
        return {}, FormErrors(fields, form)
    dumped = model.model_dump()
    return {name: dumped[name] for name in model.model_fields_set}, FormErrors()


def column_value(type_: TypeEngine[Any], value: Any) -> Any:
    if value is None:
        return None
    if isinstance(type_, JSON):
        return to_json_value(value)
    if not isinstance(type_, Enum) or type_.enum_class is None:
        return value
    members: dict[str, enum.Enum] = {str(m.value): m for m in type_.enum_class}
    return members[str(value)]


def relation_scope(admin: "HxAdmin", request: Request, field_: RelationField) -> Select[Any]:
    """Statement a form may resolve `field_`'s pks against; LookupError if the target is locked."""
    stmt = admin.relation_scope(request, field_.target)
    if stmt is None:
        raise LookupError(field_.name)
    return stmt


async def _relation_value(
    session: AsyncSession, stmt: Select[Any], field_: RelationField, value: Any
) -> Any:
    if field_.multiple:
        pks = list(dict.fromkeys(str(v) for v in value))
        rows = await fetch_by_pks(session, field_.target, pks, stmt=stmt)
        if len(rows) != len(pks):
            raise LookupError(field_.name)
        return rows
    if value is None:
        return None
    rows = await fetch_by_pks(session, field_.target, [str(value)], stmt=stmt)
    if not rows:
        raise LookupError(field_.name)
    return rows[0]


async def resolve_relation(
    admin: "HxAdmin", request: Request, session: AsyncSession, field_: RelationField, value: Any
) -> Any:
    return await _relation_value(session, relation_scope(admin, request, field_), field_, value)


async def _check_related_write(
    admin: "HxAdmin",
    request: Request,
    session: AsyncSession,
    view: "ModelView[Any]",
    field: RelationField,
    obj: Any | None,
    value: Any,
) -> None:
    target = admin.view_for(field.target)
    if target is None or not target.field_permissions:
        return
    relationship = inspect(view.model, raiseerr=True).relationships[field.name]
    names: set[str] = set()
    if relationship.direction is RelationshipDirection.ONETOMANY:
        # A collection assignment writes the child's foreign key even though the child
        # is not the record being edited in this form.
        names.update(
            relationship.mapper.get_property_by_column(child).key
            for _, child in relationship.synchronize_pairs
        )
    if (
        relationship.direction is not RelationshipDirection.MANYTOONE
        and relationship.back_populates
    ):
        names.add(relationship.back_populates)
    if not any(target._field_has_rule(name) for name in names):
        return
    current = (
        await session.run_sync(lambda _: getattr(obj, field.name)) if obj is not None else None
    )
    previous = current if field.multiple else ([] if current is None else [current])
    proposed = value if field.multiple else ([] if value is None else [value])
    old = {target.pk_of(row): row for row in previous or []}
    new = {target.pk_of(row): row for row in proposed or []}
    keys = old.keys() ^ new.keys()
    if not keys:
        return
    changed = [old[key] if key in old else new[key] for key in keys]
    if target._dynamic_field_permissions:
        stmt = target.get_query(request).where(
            or_(*(and_(*target.pk_clauses(key)) for key in keys))
        )
        stmt = await lock_edit_query(session, target.model, stmt, require_supported=False)
        changed = list((await session.scalars(stmt)).unique().all())
        if len(changed) != len(keys):
            raise FormError(_("Unknown selection."), field=field.name)
    if any(
        not target._field_editable(request, "edit", name, row) for row in changed for name in names
    ):
        raise FormError(
            _("You don't have permission to change this related field."), field=field.name
        )


async def _assignments(
    admin: "HxAdmin",
    request: Request,
    session: AsyncSession,
    view: "ModelView[Any]",
    values: Mapping[str, Any],
    fields: Sequence[FormControl],
    obj: Any | None,
    *,
    relation_scopes: Mapping[str, Select[Any]] | None = None,
) -> AsyncIterator[tuple[Field | RelationField | CollectionField | ListField, Any]]:
    columns = cast(Mapper[Any], inspect(view.model)).columns
    for field in fields:
        if field.readonly or field.name not in values:
            continue
        value = values[field.name]
        if isinstance(field, RelationField):
            if relation_scopes is not None and field.name in relation_scopes:
                related = await _relation_value(session, relation_scopes[field.name], field, value)
            else:
                related = await resolve_relation(admin, request, session, field, value)
            await _check_related_write(admin, request, session, view, field, obj, related)
            yield field, related
        elif isinstance(field, (CollectionField, ListField)):
            existing = view._record_value(obj, field.name) if obj is not None else None
            merged = merge_structured_value(field, value, existing)
            yield field, column_value(columns[field.name].type, merged)
        elif isinstance(field, Field):
            yield field, column_value(columns[field.name].type, value)


@dataclasses.dataclass(frozen=True, slots=True)
class PreparedValues:
    values: Mapping[str, object]
    extra: Mapping[str, object]
    _assignments: tuple[tuple[str, object], ...]

    def apply(self, obj: Any) -> None:
        for name, value in self._assignments:
            setattr(obj, name, value)


async def prepare_values(
    admin: "HxAdmin",
    request: Request,
    session: AsyncSession,
    view: "ModelView[Any]",
    values: Mapping[str, Any],
    fields: Sequence[FormControl],
    *,
    obj: Any | None = None,
    relation_scopes: Mapping[str, Select[Any]] | None = None,
) -> PreparedValues:
    """Resolve assignments without updating a record, and describe the proposal by field name."""
    assignments: list[tuple[str, object]] = []
    proposed: dict[str, object] = {}
    with session.no_autoflush:
        async for field, value in _assignments(
            admin, request, session, view, values, fields, obj, relation_scopes=relation_scopes
        ):
            assignments.append((field.name, value))
            if isinstance(field, RelationField) and value is not None:
                if field.multiple:
                    value = tuple(pk_string_for(field.target, obj) for obj in value)
                else:
                    value = pk_string_for(field.target, value)
            proposed[field.name] = value
    extra = {
        field.name: values[field.name]
        for field in fields
        if isinstance(field, ExtraField) and not field.readonly and field.name in values
    }
    return PreparedValues(proposed, extra, tuple(assignments))


async def apply(
    admin: "HxAdmin",
    request: Request,
    session: AsyncSession,
    view: "ModelView[Any]",
    obj: Any,
    values: Mapping[str, Any],
    fields: Sequence[FormControl],
    *,
    relation_scopes: Mapping[str, Select[Any]] | None = None,
) -> None:
    """Write validated values onto `obj`, resolving relation pk strings through the target view."""
    prepared = await prepare_values(
        admin, request, session, view, values, fields, obj=obj, relation_scopes=relation_scopes
    )
    prepared.apply(obj)


def _relation_initial(
    admin: "HxAdmin", field_: RelationField, obj: Any, request: Request | None
) -> list[tuple[str, str]]:
    related = getattr(obj, field_.name)
    items = related if field_.multiple else ([] if related is None else [related])
    return [
        (pk_string_for(field_.target, item), admin._display_for(item, request)) for item in items
    ]


def _column_initial(view: "ModelView[Any]", field_: Field, obj: Any | None) -> Any:
    if obj is None:
        if field_.kind == "bool" and field_.default is None:
            return False
        return field_.default
    value = view._record_value(obj, field_.name)
    return str(value.value) if isinstance(value, enum.Enum) else value


def initial_values(
    admin: "HxAdmin",
    view: "ModelView[Any]",
    obj: Any | None,
    fields: Sequence[FormControl],
    *,
    request: Request | None = None,
) -> dict[str, Any]:
    """Values to pre-fill a form: column defaults for create, object state for edit."""
    values: dict[str, Any] = {}
    for field_ in fields:
        if isinstance(field_, RelationField):
            values[field_.name] = (
                [] if obj is None else _relation_initial(admin, field_, obj, request)
            )
        elif isinstance(field_, (CollectionField, ListField)):
            existing = None if obj is None else view._record_value(obj, field_.name)
            values[field_.name] = initial_structured_value(field_, existing, created=obj is None)
        elif isinstance(field_, Field):
            values[field_.name] = _column_initial(view, field_, obj)
        elif isinstance(field_, FileField) and obj is not None:
            values[field_.name] = view._record_value(obj, field_.name)
    return values


def form_relations(fields: Sequence[FormControl]) -> list[str]:
    return [f.name for f in fields if isinstance(f, RelationField)]


async def relabel(
    admin: "HxAdmin",
    request: Request,
    session: AsyncSession,
    fields: Sequence[FormControl],
    raw: Mapping[str, Any],
    *,
    relation_scopes: Mapping[str, Select[Any]] | None = None,
    existing: Mapping[str, Any] | None = None,
    created: bool = True,
) -> dict[str, Any]:
    """Prepare a failed submission for display, resolving relation labels and omitting passwords."""
    values = dict(raw)
    for field_ in fields:
        if isinstance(field_, ExtraField) and field_.widget == "password":
            values.pop(field_.name, None)
        elif isinstance(field_, (CollectionField, ListField)) and field_.name in raw:
            values[field_.name] = relabel_structured(
                field_,
                raw[field_.name],
                existing.get(field_.name) if existing is not None else None,
                created=created,
            )
        if not isinstance(field_, RelationField):
            continue
        value = raw.get(field_.name)
        pks = [str(v) for v in value] if isinstance(value, list) else [str(value)] if value else []
        try:
            stmt = (
                relation_scopes[field_.name]
                if relation_scopes is not None and field_.name in relation_scopes
                else relation_scope(admin, request, field_)
            )
        except LookupError:
            values[field_.name] = []
            continue
        rows = await fetch_by_pks(session, field_.target, pks, stmt=stmt)
        values[field_.name] = [
            (pk_string_for(field_.target, r), admin._display_for(r, request)) for r in rows
        ]
    return values
