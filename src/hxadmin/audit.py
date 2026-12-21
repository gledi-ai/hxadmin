import json
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from fastapi.encoders import jsonable_encoder
from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    event,
    func,
    select,
)
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from hxadmin.deps import Database

type AuditOperation = Literal["create", "update", "delete"]
type Snapshot = dict[str, Any]

HISTORY_PAGE_SIZE = 25


def define_audit_table(
    metadata: MetaData, *, name: str = "hxadmin_audit", schema: str | None = None
) -> Table:
    """Add hxadmin's audit table to application metadata, without issuing DDL."""
    return Table(
        name,
        metadata,
        Column("id", Integer, primary_key=True),
        Column("occurred_at", DateTime(timezone=True), nullable=False),
        Column("actor_id", Text, nullable=False),
        Column("view_identity", Text, nullable=False),
        Column("record_key", Text, nullable=False),
        Column("operation", String(6), nullable=False),
        Column("action_name", Text),
        Column("changes", JSON, nullable=False),
        Index(f"ix_{name}_record", "view_identity", "record_key", "id"),
        schema=schema,
    )


def snapshot(obj: Any, names: Sequence[str]) -> Snapshot:
    # Encoding now makes a detached copy of mutable values and preserves decimal precision.
    return encode_values({name: getattr(obj, name) for name in names})


def encode_values(values: Mapping[str, Any]) -> Snapshot:
    return jsonable_encoder(dict(values), custom_encoder={Decimal: str})


def same_value(previous: Any, current: Any) -> bool:
    return json.dumps(previous, sort_keys=True) == json.dumps(current, sort_keys=True)


@contextmanager
def guard_commit(session: Database, *, operation: str) -> Generator[None]:
    def before_commit(_: Any) -> None:
        raise RuntimeError(f"Leave the commit of {operation} to hxadmin")

    if isinstance(session, AsyncConnection):
        target, event_name = session.sync_connection, "commit"
    else:
        target, event_name = session.sync_session, "before_commit"
    event.listen(target, event_name, before_commit)
    try:
        yield
    finally:
        event.remove(target, event_name, before_commit)


class AuditLog:
    def __init__(self, table: Table, actor: Callable[[Any], str]) -> None:
        self.table = table
        self.actor = actor

    def actor_id(self, user: Any) -> str:
        actor_id = self.actor(user)
        if not isinstance(actor_id, str) or not actor_id.strip():
            raise ValueError("audit_actor must return a non-empty string")
        return actor_id

    async def revision(self, session: Database, identity: str, key: str) -> int:
        c = self.table.c
        statement = select(func.max(c.id)).where(c.view_identity == identity, c.record_key == key)
        return (await session.scalar(statement)) or 0

    async def record(
        self,
        session: Database,
        *,
        actor_id: str,
        identity: str,
        key: str,
        operation: AuditOperation,
        before: Snapshot,
        after: Snapshot,
        action_name: str | None = None,
    ) -> None:
        changes = {}
        for name in before or after:
            previous, current = before.get(name), after.get(name)
            if operation != "update" or not same_value(previous, current):
                changes[name] = {"before": previous, "after": current}
        if changes:
            await session.execute(
                self.table.insert().values(
                    occurred_at=datetime.now(UTC),
                    actor_id=actor_id,
                    view_identity=identity,
                    record_key=key,
                    operation=operation,
                    action_name=action_name,
                    changes=changes,
                )
            )

    async def history(
        self, session: Database, identity: str, key: str, *, before: int | None
    ) -> Sequence[RowMapping]:
        c = self.table.c
        record = (c.view_identity == identity, c.record_key == key)
        # A recorded create or delete marks the start or end of one use of this key.
        boundary = (
            select(func.coalesce(func.max(c.id), 0))
            .where(*record, c.operation.in_(("create", "delete")))
            .scalar_subquery()
        )
        stmt = (
            select(c.id, c.occurred_at, c.actor_id, c.operation, c.action_name, c.changes)
            .where(*record, c.id >= boundary, c.operation != "delete")
            .order_by(c.id.desc())
            .limit(HISTORY_PAGE_SIZE + 1)
        )
        if before is not None:
            stmt = stmt.where(c.id < before)
        return (await session.execute(stmt)).mappings().all()

    async def entry(
        self, session: Database, identity: str, entry_id: int, *, lock: bool = False
    ) -> RowMapping | None:
        c = self.table.c
        stmt = select(self.table).where(c.view_identity == identity, c.id == entry_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await session.execute(stmt)).mappings().one_or_none()

    async def boundary(self, session: Database, identity: str, key: str) -> int:
        c = self.table.c
        stmt = select(func.max(c.id)).where(
            c.view_identity == identity, c.record_key == key, c.operation.in_(("create", "delete"))
        )
        return (await session.scalar(stmt)) or 0

    async def deleted(
        self, session: Database, identity: str, *, before: int | None
    ) -> Sequence[RowMapping]:
        c = self.table.c
        newer = self.table.alias()
        # Only the most recent lifecycle event for a key can be recovered.
        stmt = select(self.table).where(
            c.view_identity == identity,
            c.operation == "delete",
            ~select(newer.c.id)
            .where(
                newer.c.view_identity == c.view_identity,
                newer.c.record_key == c.record_key,
                newer.c.id > c.id,
            )
            .exists(),
        )
        if before is not None:
            stmt = stmt.where(c.id < before)
        return (
            (await session.execute(stmt.order_by(c.id.desc()).limit(HISTORY_PAGE_SIZE)))
            .mappings()
            .all()
        )
