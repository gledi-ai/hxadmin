import re
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from pathlib import Path
from sqlite3 import connect
from threading import Barrier
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import URL, Column, Integer, String, Table, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from starlette.requests import Request

from hxadmin import HxAdmin, ModelView, define_audit_table

RECORD = "/admin/record/1"
EDIT = f"{RECORD}/edit"
CELL = f"{RECORD}/_edit/title"
BASELINE = "_hx_edit_baseline"
HTMX = {"HX-Request": "true"}


@pytest.fixture
def editor(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[tuple[TestClient, Path]]:
    class Base(DeclarativeBase):
        pass

    mode, transactional = getattr(request, "param", ("declarative", False))
    mapped_model: type[Any]
    if mode == "declarative":

        class Record(Base):
            __tablename__ = "record"

            id: Mapped[int] = mapped_column(primary_key=True)
            title: Mapped[str]
            state: Mapped[str]

        mapped_model = Record
    else:
        version_columns = (
            [Column("revision", Integer, nullable=False)] if mode == "versioned" else []
        )
        table = Table(
            "record",
            Base.metadata,
            Column("id", Integer, primary_key=True),
            Column("title", String, nullable=False),
            Column("state", String, nullable=False),
            *version_columns,
        )
        if mode == "table":

            class TableRecord(Base):
                __table__ = table

            mapped_model = TableRecord
        else:

            class ManualRecord:
                pass

            Base.registry.map_imperatively(
                ManualRecord,
                table,
                version_id_col=table.c.revision if mode == "versioned" else None,
            )
            mapped_model = ManualRecord

    path = tmp_path / "edits.db"
    engine = create_async_engine(
        URL.create("sqlite+aiosqlite", database=str(path)),
        connect_args={"autocommit": False} if transactional else {},
    )
    sessions = async_sessionmaker(engine)
    audit_table = define_audit_table(Base.metadata)

    async def get_session() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            await session.execute(
                insert(mapped_model),
                [{"id": i, "title": "Original", "state": "open"} for i in (1, 2)],
            )
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(lifespan=lifespan)
    admin = HxAdmin(
        app, session=get_session, auth=lambda: "staff", audit_table=audit_table, audit_actor=str
    )

    @admin.register
    class RecordView(ModelView[Any]):
        model = mapped_model
        identity = "record"
        prevent_stale_writes = True
        list_editable = ("title",)
        audit_fields = ("title", "state")

        def is_record_operation_allowed(self, request: Request, operation: str, obj: Any) -> bool:
            return request.headers.get("X-Deny-Edit") != "true"

    with TestClient(app, follow_redirects=False) as client:
        yield client, path


def baseline(html: str) -> str:
    matched = re.search(rf'name="{BASELINE}" value="([0-9a-f]{{64}})"', html)
    assert matched is not None
    return matched[1]


@pytest.mark.parametrize(
    "editor",
    [("declarative", False), ("table", False), ("imperative", False), ("versioned", True)],
    indirect=True,
)
def test_conflict_preserves_draft_and_requires_review(editor: tuple[TestClient, Path]) -> None:
    client, _ = editor
    first = client.get(EDIT).text
    second = client.get(EDIT).text
    assert 'name="revision"' not in first
    assert (
        client.post(
            EDIT, data={BASELINE: baseline(first), "title": "Newer title", "state": "open"}
        ).status_code
        == 303
    )

    rejected = client.post(
        EDIT, data={BASELINE: baseline(second), "title": "Original", "state": "done"}, headers=HTMX
    )
    assert rejected.status_code == 409
    assert "Current saved values" in rejected.text
    assert "Newer title" in rejected.text
    assert 'value="Original"' in rejected.text
    assert 'value="done"' in rejected.text
    assert "Save reviewed changes" in rejected.text
    assert baseline(rejected.text) != baseline(second)
    assert 'value="open"' in client.get(EDIT).text
    assert "done" not in client.get("/admin/record/_history/1", headers=HTMX).text

    assert (
        client.post(
            EDIT, data={BASELINE: baseline(rejected.text), "title": "Newer title", "state": "done"}
        ).status_code
        == 303
    )
    assert 'value="done"' in client.get(EDIT).text


def test_list_cell_detects_direct_sql_update(editor: tuple[TestClient, Path]) -> None:
    client, path = editor
    shown = client.get(CELL, headers=HTMX)
    with closing(connect(path)) as connection, connection:
        connection.execute("UPDATE record SET title = ? WHERE id = 1", ("Updated by API",))

    rejected = client.post(
        CELL, data={BASELINE: baseline(shown.text), "value": "My draft"}, headers=HTMX
    )
    assert rejected.status_code == 409
    assert "Updated by API" in rejected.text
    assert 'value="My draft"' in rejected.text
    assert "Save reviewed changes" in rejected.text
    assert 'value="Updated by API"' in client.get(CELL, headers=HTMX).text
    assert (
        client.post(
            CELL, data={BASELINE: baseline(rejected.text), "value": "My draft"}, headers=HTMX
        ).status_code
        == 200
    )


def test_missing_or_other_records_baseline_conflicts(editor: tuple[TestClient, Path]) -> None:
    client, _ = editor
    payload = {"title": "Changed title", "state": "done"}
    assert client.post(EDIT, data=payload).status_code == 409
    other = client.get("/admin/record/2/edit").text
    payload[BASELINE] = baseline(other)
    assert client.post(EDIT, data=payload).status_code == 409
    denied = client.post(EDIT, data=payload, headers={"X-Deny-Edit": "true"})
    assert denied.status_code == 403
    assert "Current saved values" not in denied.text
    assert 'value="Original"' in client.get(EDIT).text


def test_validation_error_retains_original_baseline(editor: tuple[TestClient, Path]) -> None:
    client, _ = editor
    token = baseline(client.get(EDIT).text)
    invalid = client.post(EDIT, data={BASELINE: token, "title": "", "state": "done"})
    assert invalid.status_code == 422
    assert baseline(invalid.text) == token
    assert (
        client.post(
            EDIT, data={BASELINE: token, "title": "Corrected title", "state": "done"}
        ).status_code
        == 303
    )


@pytest.mark.parametrize(
    "editor",
    [("declarative", False), ("declarative", True)],
    indirect=True,
    ids=["legacy", "PEP-249"],
)
def test_simultaneous_saves_commit_once(editor: tuple[TestClient, Path]) -> None:
    client, path = editor
    token = baseline(client.get(EDIT).text)
    barrier = Barrier(2)

    def submit(title: str) -> int:
        barrier.wait(timeout=5)
        return client.post(
            EDIT, data={BASELINE: token, "title": title, "state": "open"}
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(submit, ("Title A", "Title B"))) == [303, 409]
    with closing(connect(path)) as connection:
        assert connection.execute("SELECT count(*) FROM hxadmin_audit").fetchone() == (1,)
