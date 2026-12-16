import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, cast
from uuid import uuid4

from sqlalchemy import (
    Column,
    ColumnElement,
    CursorResult,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    select,
)
from starlette.datastructures import QueryParams
from starlette.requests import Request

from hxadmin.deps import Database
from hxadmin.list_presets import ResolvedPreset

SAVED_PREFIX = "saved-"
_DEFAULT_SLOT = "default"
LABEL_MAX = 100


def define_saved_views_table(
    metadata: MetaData, *, name: str = "hxadmin_saved_view", schema: str | None = None
) -> Table:
    """Add the personal list views table to application metadata."""
    return Table(
        name,
        metadata,
        Column("id", String(32), primary_key=True),
        Column("owner", String(255), nullable=False),
        Column("view_identity", String(255), nullable=False),
        Column("label", String(LABEL_MAX), nullable=False),
        Column("query", Text, nullable=False),
        Column("default_slot", String(32), nullable=False),
        UniqueConstraint("owner", "view_identity", "label", name=f"uq_{name}_label"),
        UniqueConstraint("owner", "view_identity", "default_slot", name=f"uq_{name}_default"),
        schema=schema,
    )


@dataclass(frozen=True, slots=True)
class SavedView:
    preset: ResolvedPreset
    is_default: bool


class SavedViews:
    def __init__(self, table: Table, owner: Callable[[Request], str | None]) -> None:
        self.table = table
        self._owner = owner

    def owner(self, request: Request) -> str | None:
        owner = self._owner(request)
        if owner is not None and (
            not isinstance(owner, str) or not owner.strip() or len(owner) > 255
        ):
            raise ValueError("saved_view_owner must return None or a string of 1 to 255 characters")
        return owner

    def _scope(self, owner: str, identity: str) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
        columns = self.table.c
        return columns.owner == owner, columns.view_identity == identity

    async def list(self, database: Database, owner: str, identity: str) -> dict[str, SavedView]:
        columns = self.table.c
        stmt = (
            select(columns.id, columns.label, columns.query, columns.default_slot)
            .where(*self._scope(owner, identity))
            .order_by(columns.label, columns.id)
        )
        result = await database.execute(stmt)
        return {
            SAVED_PREFIX + row.id: SavedView(
                ResolvedPreset(SAVED_PREFIX + row.id, row.label, QueryParams(row.query)),
                row.default_slot == _DEFAULT_SLOT,
            )
            for row in result
        }

    async def create(
        self, database: Database, owner: str, identity: str, label: str, query: str
    ) -> str:
        key = uuid4().hex
        await database.execute(
            self.table.insert().values(
                id=key,
                owner=owner,
                view_identity=identity,
                label=label,
                query=query,
                default_slot=key,
            )
        )
        return SAVED_PREFIX + key

    async def change(
        self,
        database: Database,
        owner: str,
        identity: str,
        key: str,
        operation: str,
        values: Mapping[str, str],
    ) -> bool:
        if not re.fullmatch(rf"{SAVED_PREFIX}[a-f0-9]{{32}}", key):
            return False
        table = self.table
        scope = self._scope(owner, identity)
        target = (*scope, table.c.id == key.removeprefix(SAVED_PREFIX))
        if operation == "delete":
            stmt = table.delete().where(*target)
        elif operation == "default":
            await database.execute(
                table.update()
                .where(*scope, table.c.default_slot == _DEFAULT_SLOT)
                .values(default_slot=table.c.id)
            )
            stmt = table.update().where(*target).values(default_slot=_DEFAULT_SLOT)
        elif operation == "clear-default":
            stmt = table.update().where(*target).values(default_slot=table.c.id)
        else:
            stmt = table.update().where(*target).values(**values)
        result = cast(CursorResult[Any], await database.execute(stmt))
        return result.rowcount != 0
