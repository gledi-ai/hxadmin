import json
from collections.abc import Sequence
from hashlib import sha256
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import Select, Table, inspect
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.orm.exc import StaleDataError
from starlette.datastructures import FormData

from hxadmin.deps import Database
from hxadmin.fields import CollectionField, Field, FileField, FormControl, ListField, RelationField

if TYPE_CHECKING:
    from hxadmin.views import ModelView


BASELINE_INPUT = "_hx_edit_baseline"


def edit_baseline(view: "ModelView[Any]", obj: Any, fields: Sequence[FormControl]) -> str:
    names: list[str] = []
    for field in fields:
        if field.readonly:
            continue
        if (isinstance(field, Field) and field.kind != "other") or isinstance(
            field, (CollectionField, ListField)
        ):
            names.append(field.name)
        elif isinstance(field, RelationField):
            names.extend(field.fk_columns)
        elif isinstance(field, FileField):
            names.append(field.name)
    if not isinstance(view._source, Table):
        mapper = inspect(view.model)
        if mapper.version_id_col is not None:
            names.append(mapper.get_property_by_column(mapper.version_id_col).key)
    values = view._record_snapshot(obj, tuple(dict.fromkeys(names)))
    payload = json.dumps([view.identity, view.pk_of(obj), values], sort_keys=True)
    return sha256(payload.encode()).hexdigest()


def baseline_matches(form: FormData, baseline: str) -> bool:
    return form.getlist(BASELINE_INPUT) == [baseline]


async def lock_edit_query(
    session: Database,
    model: type[Any] | Table,
    stmt: Select[Any],
    *,
    require_supported: bool = True,
) -> Select[Any]:
    dialect = (
        session.dialect
        if isinstance(session, AsyncConnection)
        else session.get_bind(mapper=cast(type[Any], model)).dialect
    )
    if dialect.name == "sqlite" and dialect.driver == "aiosqlite":
        connection = (
            session
            if isinstance(session, AsyncConnection)
            else await session.connection(bind_arguments={"mapper": model})
        )
        raw = await connection.get_raw_connection()
        driver = raw.driver_connection
        if driver is None:
            raise RuntimeError("Stale edit protection requires an active SQLite connection.")
        if not driver.in_transaction:
            # In legacy mode SQLite has no database transaction after a SELECT.
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
    elif dialect.name == "postgresql":
        stmt = stmt.with_for_update(of=model)
    elif require_supported:
        raise RuntimeError("Stale edit protection requires PostgreSQL or SQLite with aiosqlite.")
    else:
        stmt = stmt.with_for_update()
    return stmt.execution_options(populate_existing=True)


def concurrent_write(exc: Exception) -> bool:
    if isinstance(exc, StaleDataError):
        return True
    if not isinstance(exc, DBAPIError):
        return False
    orig = exc.orig
    sqlite_code = getattr(orig, "sqlite_errorcode", 0) & 0xFF
    return sqlite_code in {SQLITE_BUSY, SQLITE_LOCKED} or (
        getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    ) in {"40001", "40P01"}
