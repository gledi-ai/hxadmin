from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, ClassVar, cast

from fastapi import status
from sqlalchemy import ColumnElement, Select, Table, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.exceptions import HTTPException
from starlette.requests import Request

from hxadmin.audit import guard_commit
from hxadmin.forms import FormError, column_value
from hxadmin.i18n import gettext as _
from hxadmin.pk import pk_clauses_for, table_pk_string
from hxadmin.uploads import FileChanges, PreparedFile
from hxadmin.views import ModelView
from hxadmin.write_policy import WriteProposal


@dataclass(frozen=True, slots=True)
class TableRecord[T]:
    _values: dict[str, Any]
    _mapped: T

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_mapped"), name)


class TableView[T = SimpleNamespace](ModelView[T]):
    """An admin view of a Core table using an application-defined row mapper."""

    table: ClassVar[Table]
    prevent_stale_writes: ClassVar[bool] = True

    @classmethod
    def _set_names(cls) -> None:
        if not hasattr(cls, "table"):
            return
        if "table" in cls.__dict__:
            if not isinstance(cls.table, Table):
                raise TypeError(f"{cls.__name__}: table must be a SQLAlchemy Table")
            cls.name = cls.__dict__.get("name", cls.table.name.replace("_", " ").capitalize())
            cls.name_plural = cls.__dict__.get("name_plural", f"{cls.name}s")
            cls.identity = cls.__dict__.get("identity", cls.table.name)
        else:
            cls.name = cls.__dict__.get("name", cls.name)
            cls.name_plural = cls.__dict__.get("name_plural", cls.name_plural)
            cls.identity = cls.__dict__.get("identity", cls.identity)

    def __init__(self) -> None:
        owner = type(self).__name__
        if not hasattr(self, "table") or not len(self.table.primary_key):
            raise ValueError(f"{owner}: TableView requires a table with a primary key")
        for option in (
            "form_inlines",
            "list_relation_links",
            "related_create",
        ):
            if getattr(self, option):
                raise ValueError(f"{owner}: {option} requires ModelView")
        for name in ("on_save", "on_save_form", "on_delete"):
            if getattr(type(self), name) is not getattr(ModelView, name):
                raise ValueError(f"{owner}: {name} requires ModelView")
        super().__init__()

    @property
    def _source(self) -> Table:
        return self.table

    def get_query(self, request: Request) -> Select[Any]:
        """Select the table's columns, optionally narrowed to records visible to the request."""
        return select(self.table)

    def is_restore_allowed(self, request: Request, values: Mapping[str, Any]) -> bool:
        return type(self).get_query is TableView.get_query

    def map_row(self, row: Mapping[str, Any]) -> T:
        """Map persisted values by column key to the object received by application hooks."""
        return cast(T, SimpleNamespace(**row))

    def _from_row(self, row: RowMapping) -> TableRecord[T]:
        values = {key: row[column] for key, column in self.table.c.items()}
        column_names = {column.name for column in self.table.c}
        projected = {
            name: value
            for name, value in row.items()
            if isinstance(name, str) and name not in column_names
        }
        return TableRecord(values, self.map_row(deepcopy({**projected, **values})))

    def _mapped_record(self, obj: TableRecord[T] | None) -> Any:
        return obj._mapped if obj is not None else None

    def _record_value(self, obj: TableRecord[T], name: str) -> Any:
        return obj._values[name]

    def _record_label(self, obj: TableRecord[T]) -> str:
        mapped = obj._mapped
        if type(self).display is ModelView.display and type(mapped).__str__ is object.__str__:
            return f"{self.name} {self.pk_of(obj)}"
        return self.display(mapped)

    def pk_of(self, obj: Any) -> str:
        return table_pk_string(self.table, obj._values)

    def pk_clauses(self, pk: str) -> list[ColumnElement[bool]]:
        return pk_clauses_for(self.table, pk)

    def _column_values(self, values: Mapping[str, Any]) -> dict[str, Any]:
        return {
            name: column_value(self.table.c[name].type, value) for name, value in values.items()
        }

    async def on_table_save(
        self,
        request: Request,
        connection: AsyncConnection,
        obj: T,
        *,
        created: bool,
        extra: Mapping[str, object],
    ) -> None:
        """Run after the row's SQL write and before the transaction commits."""
        return None

    async def on_table_delete(self, request: Request, connection: AsyncConnection, obj: T) -> None:
        """Run before the row's DELETE in the same transaction."""
        return None

    async def _save_row(
        self,
        request: Request,
        connection: AsyncConnection,
        obj: TableRecord[T] | None,
        proposal: WriteProposal,
        *,
        uploads: Sequence[PreparedFile] = (),
        files: FileChanges | None = None,
    ) -> TableRecord[T]:
        self.validate_write(request, self._mapped_record(obj), proposal)
        attachments = await files.store_for_table(self.table, uploads) if files is not None else {}
        values = {**proposal.values, **attachments}
        if obj is None:
            saved = await self._insert(connection, request, values)
            pk = self.pk_of(saved)
        else:
            pk = self.pk_of(obj)
            if not await self._update(connection, request, pk, values, uploads):
                if uploads:
                    raise FormError(
                        _("This file changed. Reload the form and try again."),
                        field=uploads[0].field.name,
                    )
                raise HTTPException(status.HTTP_404_NOT_FOUND)
            saved = await self._load(connection, request, pk)
        if type(self).on_table_save is not TableView.on_table_save:
            transaction = connection.get_transaction()
            with guard_commit(connection, operation="a table save"):
                await self.on_table_save(
                    request, connection, saved._mapped, created=obj is None, extra=proposal.extra
                )
                if connection.get_transaction() is not transaction:
                    raise RuntimeError("Leave transaction control for table writes to hxadmin")
            saved = await self._load(connection, request, pk)
        for name, key in attachments.items():
            if self._record_value(saved, name) != key:
                raise FormError(_("This file changed. Reload the form and try again."), field=name)
        return saved

    async def _load(self, connection: AsyncConnection, request: Request, pk: str) -> TableRecord[T]:
        statement = self.get_query(request).where(*self.pk_clauses(pk))
        row = (await connection.execute(statement)).mappings().first()
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        return self._from_row(row)

    async def _insert(
        self, connection: AsyncConnection, request: Request, values: Mapping[str, Any]
    ) -> TableRecord[T]:
        result = await connection.execute(self.table.insert().values(dict(values)))
        keys = result.inserted_primary_key
        if keys is None or any(value is None for value in keys):
            raise RuntimeError("The database did not return the inserted primary key")
        clauses = [
            column == value for column, value in zip(self.table.primary_key, keys, strict=True)
        ]
        statement = self.get_query(request).where(*clauses)
        row = (await connection.execute(statement)).mappings().first()
        if row is None:
            raise HTTPException(status.HTTP_403_FORBIDDEN)
        return self._from_row(row)

    def _write_scope(self, request: Request, pk: str) -> list[ColumnElement[bool]]:
        clauses = self.pk_clauses(pk)
        scoped = self.get_query(request).where(*clauses).subquery()
        return [*clauses, select(1).select_from(scoped).exists()]

    async def _update(
        self,
        connection: AsyncConnection,
        request: Request,
        pk: str,
        values: Mapping[str, Any],
        uploads: Sequence[PreparedFile],
    ) -> bool:
        if not values:
            return True
        compare = [self.table.c[change.field.name] == change.previous for change in uploads]
        statement = (
            self.table.update()
            .where(*self._write_scope(request, pk), *compare)
            .values(dict(values))
        )
        result = await connection.execute(statement)
        return result.rowcount == 1

    async def _delete(
        self, connection: AsyncConnection, request: Request, obj: TableRecord[T]
    ) -> bool:
        pk = self.pk_of(obj)
        await self._before_delete(connection, request, obj)
        return await self._delete_row(connection, request, pk)

    async def _before_delete(
        self, connection: AsyncConnection, request: Request, obj: TableRecord[T]
    ) -> None:
        transaction = connection.get_transaction()
        with guard_commit(connection, operation="a table delete"):
            await self.on_table_delete(request, connection, obj._mapped)
            if connection.get_transaction() is not transaction:
                raise RuntimeError("Leave transaction control for table deletes to hxadmin")

    async def _delete_row(self, connection: AsyncConnection, request: Request, pk: str) -> bool:
        statement = self.table.delete().where(*self._write_scope(request, pk))
        result = await connection.execute(statement)
        return result.rowcount == 1
