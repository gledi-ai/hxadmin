import json
from collections.abc import Sequence
from hashlib import sha256
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, inspect
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError
from starlette.datastructures import FormData

from hxadmin.audit import snapshot
from hxadmin.fields import Field, FileField, FormControl, RelationField

if TYPE_CHECKING:
    from hxadmin.views import ModelView


BASELINE_INPUT = "_hx_edit_baseline"


def edit_baseline(view: "ModelView[Any]", obj: Any, fields: Sequence[FormControl]) -> str:
    names: list[str] = []
    for field in fields:
        if isinstance(field, Field) and not field.readonly and field.kind != "other":
            names.append(field.name)
        elif isinstance(field, RelationField):
            names.extend(field.fk_columns)
        elif isinstance(field, FileField):
            names.append(field.name)
    mapper = inspect(view.model)
    if mapper.version_id_col is not None:
        names.append(mapper.get_property_by_column(mapper.version_id_col).key)
    values = snapshot(obj, tuple(dict.fromkeys(names)))
    payload = json.dumps([view.identity, view.pk_of(obj), values], sort_keys=True)
    return sha256(payload.encode()).hexdigest()


def baseline_matches(form: FormData, baseline: str) -> bool:
    return form.getlist(BASELINE_INPUT) == [baseline]


async def lock_edit_query(
    session: AsyncSession, model: type[Any], stmt: Select[Any]
) -> Select[Any]:
    bind = session.get_bind(mapper=model)
    if bind.dialect.name == "sqlite" and bind.dialect.driver == "aiosqlite":
        connection = await session.connection(bind_arguments={"mapper": model})
        raw = await connection.get_raw_connection()
        driver = raw.driver_connection
        if driver is None:
            raise RuntimeError("Stale edit protection requires an active SQLite connection.")
        if not driver.in_transaction:
            # In legacy mode SQLite has no database transaction after a SELECT.
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
    elif bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update(of=model)
    else:
        raise RuntimeError("Stale edit protection requires PostgreSQL or SQLite with aiosqlite.")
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
