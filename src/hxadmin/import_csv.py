import enum
import json
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request

from hxadmin.concurrency import lock_edit_query
from hxadmin.deps import Database
from hxadmin.fields import CollectionField, Field, ListField, RelationField
from hxadmin.forms import (
    FormError,
    FormErrors,
    build_schema,
    column_value,
    csv_column_raw,
    validate,
)
from hxadmin.i18n import gettext as _
from hxadmin.import_files import CsvImportError, SourceRow
from hxadmin.import_relations import lookup_value
from hxadmin.pk import pk_string_for
from hxadmin.query import view_rows, with_relations

if TYPE_CHECKING:
    from hxadmin.admin import HxAdmin
    from hxadmin.views import ModelView


@dataclass(slots=True)
class CsvRow:
    line: int
    cells: list[str]
    values: dict[str, Any] = field(default_factory=dict)
    errors: FormErrors = field(default_factory=FormErrors)
    current: dict[str, Any] = field(default_factory=dict)
    update: bool | None = None


def import_fields_for(
    view: "ModelView[Any]", request: Request, *, update: bool, upsert: bool = False
) -> tuple[Field | RelationField, ...]:
    if upsert:
        return tuple(
            f
            for f in view.import_upsert_fields
            if view._field_editable(request, "create", f.name)
            and (f.name in view.import_match_fields or view._potentially_editable("edit", f.name))
        )
    if update:
        return (
            *view.import_key_fields,
            *(f for f in view.import_update_fields if view._potentially_editable("edit", f.name)),
        )
    return tuple(f for f in view.import_fields if view._field_editable(request, "create", f.name))


def check_import_access(
    request: Request, view: "ModelView[Any]", obj: Any, columns: Sequence[str], *, update: bool
) -> None:
    operation = "edit" if update else "create"
    for name in columns:
        if update and name in view.import_match_fields:
            if not view._query_field_allowed(name):
                raise FormError(_("No accessible record matches this row."))
        elif not view._field_editable(request, operation, name, obj):
            raise FormError(_("You don't have permission to write this field."), field=name)


def mapped_rows(
    source_columns: list[str], source_rows: list[SourceRow], mapping: list[str] | None
) -> tuple[list[str], list[CsvRow]]:
    if mapping is None:
        if "" in source_columns:
            raise CsvImportError(
                _("The header contains unknown columns. Use the template's field names.")
            )
        mapping = source_columns
    if len(mapping) != len(source_columns):
        raise CsvImportError(_("Map each uploaded column to a field or ignore it."))
    columns = [name for name in mapping if name]
    if not columns:
        raise CsvImportError(_("Map at least one column to a field."))
    if len(set(columns)) != len(columns):
        raise CsvImportError(_("Map each field at most once."))
    rows = []
    for source in source_rows:
        if len(source.cells) != len(source_columns):
            rows.append(
                CsvRow(
                    source.line,
                    [],
                    errors=FormErrors(
                        form=_("Expected %(count)s columns.", count=len(source_columns))
                    ),
                )
            )
            continue
        row = CsvRow(
            source.line, [cell for name, cell in zip(mapping, source.cells, strict=True) if name]
        )
        for index in source.invalid_cells:
            if index < len(mapping) and mapping[index]:
                row.errors.fields[mapping[index]] = _(
                    "Use a value instead of an Excel formula or error."
                )
        rows.append(row)
    return columns, rows


@dataclass(frozen=True, slots=True)
class ImportPlan:
    columns: list[str]
    fields: tuple[Field | RelationField, ...]
    create_schema: type[BaseModel]
    update_schema: type[BaseModel] | None
    key_schema: type[BaseModel] | None


def plan_import(
    view: "ModelView[Any]", request: Request, columns: list[str], *, update: bool, upsert: bool
) -> ImportPlan:
    fields = import_fields_for(view, request, update=update, upsert=upsert)
    if set(columns).difference(f.name for f in fields):
        raise CsvImportError(
            _("The header contains unknown columns. Use the template's field names.")
        )
    create_schema = view.import_schema
    if view.field_permissions and (not update or upsert):
        mapped_fields = tuple(
            replace(cast(Field, view.fields[f.name]), readonly=f.readonly)
            if isinstance(f, (CollectionField, ListField))
            else f
            for f in view.writable_fields
            if isinstance(f, (Field, RelationField, CollectionField, ListField))
        )
        create_schema = build_schema(
            view._source,
            view._form_fields_for(request, mapped_fields, created=True),
            custom_widgets=False,
        )
    update_schema = key_schema = None
    if update or upsert:
        required = [name for name in view.import_match_fields if name not in columns]
        if not required and set(columns) == set(view.import_match_fields):
            raise CsvImportError(_("Include at least one column to update."))
        update_schema = build_schema(
            view._source,
            [f for f in (*view.import_key_fields, *view.import_update_fields) if f.name in columns],
            custom_widgets=False,
        )
        key_schema = build_schema(view._source, view.import_key_fields, custom_widgets=False)
    else:
        required = [
            name
            for name, info in create_schema.model_fields.items()
            if info.is_required() and name not in columns
        ]
    if required:
        raise CsvImportError(
            _("Missing required columns: %(columns)s.", columns=", ".join(required))
        )
    return ImportPlan(columns, fields, create_schema, update_schema, key_schema)


def validate_match(plan: ImportPlan, row: CsvRow) -> None:
    if plan.key_schema is None:
        raise RuntimeError("Import match schema is missing")
    row.values, row.errors = validate(
        plan.key_schema, dict(zip(plan.columns, row.cells, strict=True))
    )


async def validate_import_row(
    admin: "HxAdmin",
    request: Request,
    session: Database,
    view: "ModelView[Any]",
    plan: ImportPlan,
    row: CsvRow,
    *,
    update: bool,
) -> None:
    raw: dict[str, Any] = {}
    by_name = dict(zip(plan.columns, row.cells, strict=True))
    schema = plan.update_schema if update else plan.create_schema
    if schema is None:
        raise RuntimeError("Import update schema is missing")
    fields = (*view.import_key_fields, *view.import_update_fields) if update else view.import_fields
    for import_field in fields:
        if import_field.name not in by_name:
            continue
        cell = by_name[import_field.name]
        lookup = view.import_lookups.get(import_field.name)
        if (
            lookup is not None
            and cell
            and not (update and import_field.name in view.import_match_fields)
        ):
            try:
                raw[import_field.name] = await lookup_value(admin, request, session, lookup, cell)
            except LookupError:
                row.errors.fields[import_field.name] = _(
                    "No unique accessible related record matches this value."
                )
        elif isinstance(import_field, Field):
            csv_column_raw(import_field, cell, raw, created=not update)
        elif cell or update:
            raw[import_field.name] = cell or None
    row.values, errors = validate(schema, raw)
    row.errors = FormErrors({**errors.fields, **row.errors.fields}, errors.form)


async def update_target(
    request: Request,
    session: Database,
    view: "ModelView[Any]",
    row: CsvRow,
    seen: set[str],
    *,
    confirm: bool,
    upsert: bool = False,
) -> Any:
    if any(not view._query_field_allowed(name) for name in view.import_match_fields):
        raise FormError(_("No accessible record matches this row."))
    stmt = view.get_query(request)
    if isinstance(session, AsyncConnection):
        table = view._source
        columns = table.c
        clauses = [
            columns[name] == column_value(columns[name].type, row.values[name])
            for name in view.import_match_fields
        ]
        stmt = stmt.where(*clauses)
        if confirm and (view.prevent_stale_writes or view._dynamic_field_permissions):
            stmt = await lock_edit_query(
                session, table, stmt, require_supported=view.prevent_stale_writes
            )
        matches = await view_rows(session, view, stmt.limit(2))
    else:
        columns = inspect(view.model, raiseerr=True).columns
        clauses = [
            getattr(view.model, name) == column_value(columns[name].type, row.values[name])
            for name in view.import_match_fields
        ]
        stmt = stmt.where(*clauses)
        if confirm and view._dynamic_field_permissions:
            stmt = await lock_edit_query(session, view.model, stmt, require_supported=False)
        elif confirm:
            stmt = stmt.with_for_update(of=view.model)
        else:
            fields = [f for f in view.import_update_fields if f.name in row.values]
            stmt = with_relations(stmt, view.model, fields)
        matches = (await session.scalars(stmt)).unique().fetchmany(2)
    if not matches:
        if upsert:
            # A record excluded by get_query must never become an insert candidate.
            exists = await session.scalar(select(select(1).where(*clauses).exists()))
            if not exists:
                return None
        raise FormError(_("No accessible record matches this row."))
    if len(matches) > 1:
        raise FormError(_("More than one record matches this row."))
    obj = matches[0]
    if not view._record_operation_allowed(request, "edit", obj):
        raise FormError(_("You don't have permission to edit this record."))
    pk = view.pk_of(obj)
    if pk in seen:
        message = (
            _("This record is already listed in the file.")
            if "xlsx" in view.import_formats
            else _("This record is already listed in the CSV.")
        )
        raise FormError(message)
    seen.add(pk)
    return obj


def current_update_values(view: "ModelView[Any]", row: CsvRow, obj: Any) -> dict[str, Any]:
    current = {}
    for import_field in view.import_update_fields:
        if import_field.name not in row.values:
            continue
        value = view._record_value(obj, import_field.name)
        if value is not None:
            if isinstance(import_field, RelationField):
                value = pk_string_for(import_field.target, value)
            elif isinstance(value, enum.Enum):
                value = value.value
            elif import_field.kind == "json":
                value = json.dumps(value, ensure_ascii=False, default=str)
            elif isinstance(value, bool):
                value = "true" if value else "false"
        current[import_field.name] = value
    return current
