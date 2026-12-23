import enum
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel
from sqlalchemy import Table, inspect, select
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request

from hxadmin.deps import Database
from hxadmin.fields import Field, RelationField, derive_fields
from hxadmin.forms import build_schema, column_value, validate
from hxadmin.pk import pk_string_for

if TYPE_CHECKING:
    from hxadmin.admin import HxAdmin
    from hxadmin.views import ModelView

_KEY_KINDS = {"str", "text", "int", "uuid", "enum"}


@dataclass(frozen=True, slots=True)
class RelationLookup:
    source: type[Any] | Table
    key: str
    schema: type[BaseModel]
    foreign_key: str | None = None


def relation_lookups(view: "ModelView[Any]") -> dict[str, RelationLookup]:
    fields = {f.name: f for f in (*view.import_fields, *view.import_update_fields)}
    lookups = {}
    for name, key in view.import_relation_keys.items():
        import_field = fields.get(name)
        foreign_key = None
        if isinstance(import_field, RelationField):
            source = import_field.target
        elif isinstance(import_field, Field) and isinstance(view._source, Table):
            keys = view._source.c[name].foreign_keys
            if len(keys) != 1:
                raise ValueError(f"{type(view).__name__}: {name!r} must have one foreign key")
            fk = next(iter(keys))
            if fk.constraint is None or len(fk.constraint.elements) != 1:
                raise ValueError(
                    f"{type(view).__name__}: {name!r} needs a single-column foreign key"
                )
            source = fk.column.table
            foreign_key = fk.column.key
        else:
            raise ValueError(f"{type(view).__name__}: {name!r} must be an imported relationship")
        target_field = derive_fields(source).get(key)
        if not isinstance(target_field, Field) or target_field.kind not in _KEY_KINDS:
            raise ValueError(
                f"{type(view).__name__}: {key!r} must be a supported related key column"
            )
        schema = build_schema(source, [replace(target_field, readonly=False, required=True)])
        lookups[name] = RelationLookup(source, key, schema, foreign_key)
    return lookups


async def lookup_value(
    admin: "HxAdmin", request: Request, session: Database, lookup: RelationLookup, cell: str
) -> Any:
    values, errors = validate(lookup.schema, {lookup.key: cell})
    if errors:
        raise LookupError
    target = admin.view_for(lookup.source)
    if target is not None and (
        not target.is_accessible(request) or not target._query_field_allowed(lookup.key)
    ):
        raise LookupError
    stmt = target.get_query(request) if target is not None else select(lookup.source)
    if isinstance(lookup.source, Table):
        if not isinstance(session, AsyncConnection) or lookup.foreign_key is None:
            raise RuntimeError("Table lookup requires a Core connection and foreign key")
        column = lookup.source.c[lookup.key]
        stmt = stmt.where(column == column_value(column.type, values[lookup.key]))
        matches = (await session.execute(stmt.limit(2))).mappings().fetchmany(2)
        if len(matches) != 1:
            raise LookupError
        value = matches[0][lookup.source.c[lookup.foreign_key]]
        return value.value if isinstance(value, enum.Enum) else value
    if isinstance(session, AsyncConnection):
        raise RuntimeError("Relationship lookup requires an ORM session")
    column = inspect(lookup.source, raiseerr=True).columns[lookup.key]
    stmt = stmt.where(
        getattr(lookup.source, lookup.key) == column_value(column.type, values[lookup.key])
    )
    matches = (await session.scalars(stmt)).unique().fetchmany(2)
    if len(matches) != 1:
        raise LookupError
    return pk_string_for(lookup.source, matches[0])
