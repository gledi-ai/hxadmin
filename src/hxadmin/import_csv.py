import csv
import enum
import io
import json
from base64 import b64decode
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import Request

from hxadmin.concurrency import lock_edit_query
from hxadmin.deps import Database
from hxadmin.fields import Field, RelationField
from hxadmin.forms import (
    FormError,
    FormErrors,
    build_schema,
    column_value,
    csv_column_raw,
    validate,
)
from hxadmin.i18n import gettext as _
from hxadmin.pk import pk_string_for
from hxadmin.query import view_rows, with_relations

if TYPE_CHECKING:
    from hxadmin.views import ModelView

MAX_ROWS = 500
MAX_BYTES = 1024 * 1024
MAX_ENCODED_BYTES = 4 * ((MAX_BYTES + 2) // 3)


class CsvImportError(ValueError):
    pass


@dataclass(slots=True)
class CsvRow:
    line: int
    cells: list[str]
    values: dict[str, Any]
    errors: FormErrors
    current: dict[str, Any] = dataclass_field(default_factory=dict)


def template_bytes(columns: Sequence[str]) -> bytes:
    buffer = io.StringIO(newline="")
    csv.writer(buffer).writerow(columns)
    return buffer.getvalue().encode("utf-8-sig")


async def import_payload(request: Request, *, confirm: bool) -> bytes:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
    if content_type != "multipart/form-data":
        raise CsvImportError(_("Choose a CSV file to import."))

    limit = (MAX_ENCODED_BYTES if confirm else MAX_BYTES) + 4096

    async def bounded_stream() -> AsyncGenerator[bytes]:
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise CsvImportError(_("Choose a CSV file that is 1 MiB or smaller."))
            yield chunk

    parser = MultiPartParser(
        request.headers,
        bounded_stream(),
        max_files=0 if confirm else 1,
        max_fields=1 if confirm else 0,
        max_part_size=MAX_ENCODED_BYTES,
    )
    try:
        form = await parser.parse()
    except MultiPartException as exc:
        raise CsvImportError(_("The upload could not be read.")) from exc
    try:
        payload = form.get("csv")
        if confirm and isinstance(payload, str):
            try:
                data = b64decode(payload, validate=True)
            except ValueError as exc:
                raise CsvImportError(_("Upload the file again to preview it.")) from exc
        elif not confirm and isinstance(payload, UploadFile):
            data = await payload.read(MAX_BYTES + 1)
        else:
            raise CsvImportError(_("Choose a CSV file to import."))
    finally:
        await form.close()

    if len(data) > MAX_BYTES:
        raise CsvImportError(_("Choose a CSV file that is 1 MiB or smaller."))
    return data


def _validate_row(
    columns: list[str],
    cells: list[str],
    line: int,
    fields: Sequence[Field | RelationField],
    schema: type[BaseModel],
    *,
    update: bool,
) -> CsvRow:
    if len(cells) != len(columns):
        return CsvRow(
            line, cells, {}, FormErrors(form=_("Expected %(count)s columns.", count=len(columns)))
        )
    raw: dict[str, Any] = {}
    by_name = dict(zip(columns, cells, strict=True))
    for field in fields:
        if field.name not in by_name:
            continue
        cell = by_name[field.name]
        if isinstance(field, Field):
            csv_column_raw(field, cell, raw, created=not update)
        elif cell or update:
            raw[field.name] = cell or None
    values, errors = validate(schema, raw)
    return CsvRow(line, cells, values, errors)


def import_fields_for(
    view: "ModelView[Any]", request: Request, *, update: bool
) -> tuple[Field | RelationField, ...]:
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


def parse_import(
    view: "ModelView[Any]", data: bytes, *, update: bool, request: Request | None = None
) -> tuple[list[str], list[CsvRow]]:
    try:
        source = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CsvImportError(_("Save the CSV file as UTF-8 and upload it again.")) from exc
    reader = csv.reader(io.StringIO(source, newline=""), strict=True)
    try:
        columns = next(reader, [])
        if not columns:
            raise CsvImportError(_("The CSV file needs a header row."))
        if len(set(columns)) != len(columns):
            raise CsvImportError(_("The header contains duplicate columns."))
        fields = (
            (*view.import_key_fields, *view.import_update_fields) if update else view.import_fields
        )
        if request is not None:
            fields = import_fields_for(view, request, update=update)
        if set(columns).difference(f.name for f in fields):
            raise CsvImportError(
                _("The header contains unknown columns. Use the template's field names.")
            )
        if update:
            required = [name for name in view.import_match_fields if name not in columns]
            if not required and set(columns) == set(view.import_match_fields):
                raise CsvImportError(_("Include at least one column to update."))
            schema = build_schema(
                view._source, [f for f in fields if f.name in columns], custom_widgets=False
            )
        else:
            schema = view.import_schema
            if request is not None and view.field_permissions:
                mapped_fields = tuple(
                    f for f in view.writable_fields if isinstance(f, (Field, RelationField))
                )
                schema = build_schema(
                    view._source,
                    view._form_fields_for(request, mapped_fields, created=True),
                    custom_widgets=False,
                )
            required = [
                name
                for name, info in schema.model_fields.items()
                if info.is_required() and name not in columns
            ]
        if required:
            raise CsvImportError(
                _("Missing required columns: %(columns)s.", columns=", ".join(required))
            )

        rows: list[CsvRow] = []
        while True:
            line = reader.line_num + 1
            cells = next(reader, None)
            if cells is None:
                break
            if not cells:
                continue
            if len(rows) >= MAX_ROWS:
                raise CsvImportError(_("Import up to %(limit)s records at a time.", limit=MAX_ROWS))
            rows.append(_validate_row(columns, cells, line, fields, schema, update=update))
    except csv.Error as exc:
        raise CsvImportError(
            _("The CSV could not be read near line %(line)s.", line=reader.line_num)
        ) from exc
    if not rows:
        raise CsvImportError(_("Add at least one record below the header."))
    return columns, rows


async def update_target(
    request: Request,
    session: Database,
    view: "ModelView[Any]",
    row: CsvRow,
    seen: set[str],
    *,
    confirm: bool,
) -> Any:
    if any(not view._query_field_allowed(name) for name in view.import_match_fields):
        raise FormError(_("No accessible record matches this row."))
    stmt = view.get_query(request)
    if isinstance(session, AsyncConnection):
        table = view._source
        columns = table.c
        stmt = stmt.where(
            *(
                columns[name] == column_value(columns[name].type, row.values[name])
                for name in view.import_match_fields
            )
        )
        if confirm and (view.prevent_stale_writes or view._dynamic_field_permissions):
            stmt = await lock_edit_query(
                session, table, stmt, require_supported=view.prevent_stale_writes
            )
        matches = await view_rows(session, view, stmt.limit(2))
    else:
        columns = inspect(view.model, raiseerr=True).columns
        stmt = stmt.where(
            *(
                getattr(view.model, name) == column_value(columns[name].type, row.values[name])
                for name in view.import_match_fields
            )
        )
        if confirm and view._dynamic_field_permissions:
            stmt = await lock_edit_query(session, view.model, stmt, require_supported=False)
        elif confirm:
            stmt = stmt.with_for_update(of=view.model)
        else:
            fields = [f for f in view.import_update_fields if f.name in row.values]
            stmt = with_relations(stmt, view.model, fields)
        matches = (await session.scalars(stmt)).unique().fetchmany(2)
    if not matches:
        raise FormError(_("No accessible record matches this row."))
    if len(matches) > 1:
        raise FormError(_("More than one record matches this row."))
    obj = matches[0]
    if not view._record_operation_allowed(request, "edit", obj):
        raise FormError(_("You don't have permission to edit this record."))
    pk = view.pk_of(obj)
    if pk in seen:
        raise FormError(_("This record is already listed in the CSV."))
    seen.add(pk)
    return obj


def current_update_values(view: "ModelView[Any]", row: CsvRow, obj: Any) -> dict[str, Any]:
    current = {}
    for field in view.import_update_fields:
        if field.name not in row.values:
            continue
        value = view._record_value(obj, field.name)
        if value is not None:
            if isinstance(field, RelationField):
                value = pk_string_for(field.target, value)
            elif isinstance(value, enum.Enum):
                value = value.value
            elif field.kind == "json":
                value = json.dumps(value, ensure_ascii=False, default=str)
            elif isinstance(value, bool):
                value = "true" if value else "false"
        current[field.name] = value
    return current
