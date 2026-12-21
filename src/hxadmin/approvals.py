from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal, cast

from sqlalchemy import JSON, Column, DateTime, Index, Integer, MetaData, String, Table, Text, select
from sqlalchemy.engine import CursorResult, RowMapping

from hxadmin.deps import Database

type ApprovalDecision = Literal["approved", "rejected"]

APPROVAL_PAGE_SIZE = 25


def request_baseline(entry: RowMapping) -> tuple[Mapping[str, Any], int | None, str | None]:
    # Existing requests store a field map. A reversal also carries its source audit ID.
    baseline = entry.baseline
    if isinstance(baseline, list):
        return baseline[1], baseline[0], baseline[2]
    return baseline, None, None


def define_approval_table(
    metadata: MetaData, *, name: str = "hxadmin_approval", schema: str | None = None
) -> Table:
    """Add the change request table to application metadata, without issuing DDL."""
    return Table(
        name,
        metadata,
        Column("id", Integer, primary_key=True),
        Column("view_identity", String(255), nullable=False),
        Column("record_key", Text, nullable=False),
        Column("requester_id", Text, nullable=False),
        Column("requested_at", DateTime(timezone=True), nullable=False),
        Column("reason", Text, nullable=False),
        Column("baseline", JSON, nullable=False),
        Column("values", JSON, nullable=False),
        Column("audit_revision", Integer, nullable=False),
        Column("state", String(8), nullable=False),
        Column("reviewer_id", Text),
        Column("reviewed_at", DateTime(timezone=True)),
        Index(f"ix_{name}_queue", "view_identity", "state", "id"),
        schema=schema,
    )


class ChangeRequests:
    def __init__(self, table: Table, audit_table: Table) -> None:
        self.table = table
        c = table.c
        audit = audit_table.c
        # A recorded deletion or creation ends this use of the primary key.
        self.current_records = (
            ~select(audit.id)
            .where(
                audit.view_identity == c.view_identity,
                audit.record_key == c.record_key,
                audit.id > c.audit_revision,
                audit.operation.in_(("create", "delete")),
            )
            .exists()
        )

    async def submit(
        self,
        session: Database,
        *,
        identity: str,
        key: str,
        requester_id: str,
        reason: str,
        baseline: Mapping[str, Any],
        values: Mapping[str, Any],
        audit_revision: int,
        reversal_id: int | None = None,
        reversal_token: str | None = None,
    ) -> int:
        result = await session.execute(
            self.table.insert().values(
                view_identity=identity,
                record_key=key,
                requester_id=requester_id,
                requested_at=datetime.now(UTC),
                reason=reason,
                baseline=dict(baseline)
                if reversal_id is None
                else [reversal_id, dict(baseline), reversal_token],
                values=dict(values),
                audit_revision=audit_revision,
                state="pending",
            )
        )
        inserted_key = cast(CursorResult[Any], result).inserted_primary_key
        if inserted_key is None:
            raise RuntimeError("The change request insert did not return a primary key")
        return int(inserted_key[0])

    async def get(self, session: Database, identity: str, request_id: int) -> RowMapping | None:
        c = self.table.c
        statement = select(self.table).where(
            c.view_identity == identity, c.id == request_id, self.current_records
        )
        return (await session.execute(statement)).mappings().one_or_none()

    async def page(
        self, session: Database, identity: str, *, before: int | None, pending: bool
    ) -> Sequence[RowMapping]:
        c = self.table.c
        statement = select(self.table).where(c.view_identity == identity, self.current_records)
        if pending:
            statement = statement.where(c.state == "pending")
        if before is not None:
            statement = statement.where(c.id < before)
        return (
            (await session.execute(statement.order_by(c.id.desc()).limit(APPROVAL_PAGE_SIZE)))
            .mappings()
            .all()
        )

    async def decide(
        self,
        session: Database,
        request_id: int,
        reviewer_id: str,
        decision: ApprovalDecision,
    ) -> bool:
        c = self.table.c
        result = await session.execute(
            self.table.update()
            .where(
                c.id == request_id,
                c.state == "pending",
                c.requester_id != reviewer_id,
                self.current_records,
            )
            .values(state=decision, reviewer_id=reviewer_id, reviewed_at=datetime.now(UTC))
        )
        return cast(CursorResult[Any], result).rowcount == 1

    async def mark_stale(self, session: Database, request_id: int) -> None:
        await session.execute(
            self.table.update().where(self.table.c.id == request_id).values(state="stale")
        )
