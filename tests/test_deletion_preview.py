import re
from collections.abc import AsyncGenerator, AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from typing import ClassVar

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import Column, ForeignKey, Integer, MetaData, Select, String, Table, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, selectinload
from starlette.requests import Request

from hxadmin import (
    FieldAccess,
    FieldPermission,
    HxAdmin,
    ListPreset,
    ModelView,
    TableView,
    define_audit_table,
)
from tests.conftest import AppFactory, Post, Tag, Vote, allow_all, make_engine
from tests.test_detail import seed


def baseline(html: str) -> str:
    match = re.search(r'name="_baseline" value="([a-f0-9]+)"', html)
    assert match is not None, html
    return match[1]


def bulk_preview(client: TestClient, pks: list[str], **headers: str) -> str:
    response = client.post("/admin/parent/_delete", data={"pks": pks}, headers=headers)
    assert response.status_code == 200, response.text
    return response.text


def confirm(client: TestClient, url: str, token: str, **data: object) -> int:
    return client.post(
        url, data={"_baseline": token, "_confirm": "1", **data}, follow_redirects=False
    ).status_code


class Base(DeclarativeBase):
    pass


class Parent(Base):
    __tablename__ = "parents"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str]
    orm_children: Mapped[list["OrmChild"]] = relationship(cascade="all, delete-orphan")
    db_children: Mapped[list["DbChild"]] = relationship(cascade="all, delete", passive_deletes=True)
    nullable_children: Mapped[list["OrmNullableChild"]] = relationship()
    passive_children: Mapped[list["PassiveChild"]] = relationship(
        back_populates="parent", cascade="all, delete", passive_deletes=True
    )


class OrmChild(Base):
    __tablename__ = "orm_children"

    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int] = mapped_column(ForeignKey("parents.id"))
    title: Mapped[str]


class DbChild(Base):
    __tablename__ = "db_children"

    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int] = mapped_column(ForeignKey("parents.id", ondelete="CASCADE"))
    title: Mapped[str]


class Grandchild(Base):
    __tablename__ = "grandchildren"

    id: Mapped[int] = mapped_column(primary_key=True)
    child_id: Mapped[int] = mapped_column(ForeignKey("db_children.id", ondelete="CASCADE"))
    title: Mapped[str]


class NullableChild(Base):
    __tablename__ = "nullable_children"

    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("parents.id", ondelete="SET NULL"))
    title: Mapped[str]


class OrmNullableChild(Base):
    __tablename__ = "orm_nullable_children"

    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("parents.id", ondelete="CASCADE"))
    title: Mapped[str]


class ProtectedChild(Base):
    __tablename__ = "protected_children"

    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int] = mapped_column(ForeignKey("parents.id", ondelete="RESTRICT"))
    title: Mapped[str]


class DefaultChild(Base):
    __tablename__ = "default_children"

    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int] = mapped_column(
        ForeignKey("parents.id", ondelete="SET DEFAULT"), server_default="4"
    )
    title: Mapped[str]


class PassiveChild(Base):
    __tablename__ = "passive_children"

    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("parents.id", ondelete="SET NULL"))
    parent: Mapped[Parent | None] = relationship(back_populates="passive_children")
    title: Mapped[str]


audit_table = define_audit_table(Base.metadata)


@pytest.fixture
def deletion_client() -> Iterator[tuple[TestClient, list[int]]]:
    engine = make_engine()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    hooks: list[int] = []

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add_all(
                [
                    Parent(
                        id=1,
                        title="First parent",
                        orm_children=[OrmChild(id=1, title="ORM child")],
                        db_children=[DbChild(id=1, title="Database child")],
                        nullable_children=[OrmNullableChild(id=1, title="ORM nullable record")],
                        passive_children=[PassiveChild(id=1, title="Passive record")],
                    ),
                    Parent(id=2, title="Second parent"),
                    Parent(id=3, title="Third parent"),
                    Parent(id=4, title="Fourth parent"),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    Grandchild(id=1, child_id=1, title="Grandchild record"),
                    NullableChild(id=1, parent_id=1, title="Nullable record"),
                    ProtectedChild(id=1, parent_id=2, title="Protected record"),
                    DefaultChild(id=1, parent_id=1, title="Default record"),
                ]
            )
        yield
        await engine.dispose()

    async def get_session() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    app = FastAPI(lifespan=lifespan)
    admin = HxAdmin(
        app,
        session=get_session,
        auth=allow_all,
        audit_table=audit_table,
        audit_actor=lambda _: "operator",
    )

    @admin.register
    class ParentView(ModelView[Parent]):
        model = Parent
        can_bulk_delete = True
        searchable = ("title",)
        list_filters = ("id",)
        list_presets = (ListPreset("last-two", "Last two", filters={"id.min": "3"}),)
        page_size = 1
        page_size_options = (1, 5)
        audit_fields = ("title",)
        can_restore = True

        def get_query(self, request: Request) -> Select[Parent]:
            stmt = super().get_query(request)
            return stmt.where(Parent.id != 4) if "x-hide-root" in request.headers else stmt

        def is_restore_allowed(self, request: Request, values: Mapping[str, object]) -> bool:
            return True

        def is_record_operation_allowed(
            self, request: Request, operation: str, obj: Parent
        ) -> bool:
            return operation != "delete" or not ("x-deny-root" in request.headers and obj.id == 4)

        def is_operation_allowed(self, request: Request, operation: str) -> bool:
            return operation != "delete" or "x-reader" not in request.headers

        async def on_delete(self, request: Request, session: AsyncSession, obj: Parent) -> None:
            hooks.append(obj.id)
            if "x-commit-hook" in request.headers:
                await session.commit()
            if obj.id == 4 and "x-fail-hook" in request.headers:
                raise HTTPException(409, "Delete hook refused")

    @admin.register
    class OrmChildView(ModelView[OrmChild]):
        model = OrmChild

        def is_record_operation_allowed(
            self, request: Request, operation: str, obj: OrmChild
        ) -> bool:
            return operation != "delete" or "x-deny-cascade" not in request.headers

    @admin.register
    class DbChildView(ModelView[DbChild]):
        model = DbChild
        field_permissions: ClassVar[Mapping[str, FieldPermission[DbChild]]] = {
            "title": {"view": FieldAccess.HIDDEN}
        }

        def get_query(self, request: Request) -> Select[DbChild]:
            stmt = super().get_query(request)
            return stmt.where(DbChild.id != 1) if "x-hide-cascade" in request.headers else stmt

    @admin.register
    class GrandchildView(ModelView[Grandchild]):
        model = Grandchild

    @admin.register
    class NullableChildView(ModelView[NullableChild]):
        model = NullableChild
        field_permissions: ClassVar[Mapping[str, FieldPermission[NullableChild]]] = {
            "parent_id": {
                "edit": lambda request, _operation, _obj: (
                    FieldAccess.READ_ONLY
                    if "x-deny-update" in request.headers
                    else FieldAccess.EDITABLE
                )
            }
        }

    @admin.register
    class OrmNullableChildView(ModelView[OrmNullableChild]):
        model = OrmNullableChild

    @admin.register
    class ProtectedChildView(ModelView[ProtectedChild]):
        model = ProtectedChild

    @admin.register
    class DefaultChildView(ModelView[DefaultChild]):
        model = DefaultChild

    @admin.register
    class PassiveChildView(ModelView[PassiveChild]):
        model = PassiveChild
        can_delete = False

        def get_query(self, request: Request) -> Select[PassiveChild]:
            stmt = super().get_query(request)
            if "x-load-passive" in request.headers:
                stmt = stmt.options(
                    selectinload(PassiveChild.parent).selectinload(Parent.passive_children)
                )
            return stmt

    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, hooks


def test_single_preview_cascades_updates_and_restores_explicit_target(
    deletion_client: tuple[TestClient, list[int]],
) -> None:
    client, hooks = deletion_client
    url = "/admin/parent/1/delete"
    preview = client.get(url)
    assert preview.status_code == 200
    assert "First parent" in preview.text
    assert "ORM child" in preview.text
    assert "Grandchild record" in preview.text
    assert "Nullable record" in preview.text
    assert "ORM nullable record" in preview.text
    assert "ORM delete cascade" in preview.text
    assert "Database delete cascade" in preview.text
    assert "Clear foreign key" in preview.text
    assert "Database sets foreign key to null" in preview.text
    assert "Database sets foreign key to its default" in preview.text
    assert "Some relationship effects could not be determined" in preview.text
    assert "Database child" not in preview.text
    assert "Related records to delete" in preview.text
    assert "Related records to update" in preview.text
    assert hooks == []
    assert client.post(url, follow_redirects=False).status_code == 409
    assert confirm(client, url, baseline(preview.text)) == 303
    assert hooks == [1]
    assert client.get("/admin/parent/1").status_code == 404
    assert client.get("/admin/ormchild/1").status_code == 404
    assert client.get("/admin/dbchild/1").status_code == 404
    assert client.get("/admin/grandchild/1").status_code == 404
    assert client.get("/admin/nullablechild/1").status_code == 200
    assert client.get("/admin/ormnullablechild/1").status_code == 200
    assert client.get("/admin/defaultchild/1").status_code == 200
    assert client.get("/admin/passivechild/1").status_code == 200
    deleted = client.get("/admin/parent/_restore/deleted").text
    assert "First parent" in deleted
    restore = client.get("/admin/parent/_restore/1")
    assert restore.status_code == 200
    assert confirm(client, "/admin/parent/_restore/1", baseline(restore.text)) == 303
    assert client.get("/admin/parent/1").status_code == 200
    assert client.get("/admin/ormchild/1").status_code == 404


def test_blockers_and_permission_denials(deletion_client: tuple[TestClient, list[int]]) -> None:
    client, hooks = deletion_client
    blocked = client.get("/admin/parent/2/delete")
    assert blocked.status_code == 200
    assert "Blocking records" in blocked.text
    assert "Protected record" in blocked.text
    assert 'name="_baseline"' not in blocked.text
    for header in ("x-hide-cascade", "x-deny-cascade", "x-deny-update", "x-load-passive"):
        preview = client.get("/admin/parent/1/delete", headers={header: "1"})
        assert preview.status_code == 200
        assert "restricted by your permissions" in preview.text
        assert 'name="_baseline"' not in preview.text
        assert "Database child" not in preview.text
    assert client.get("/admin/parent/1/delete", headers={"x-reader": "1"}).status_code == 403
    assert (
        client.post(
            "/admin/parent/_delete", data={"pks": ["3", "4"]}, headers={"x-deny-root": "1"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/admin/parent/_delete", data={"pks": ["3", "4"]}, headers={"x-hide-root": "1"}
        ).status_code
        == 404
    )
    assert hooks == []


def test_bulk_preview_stale_and_atomic(deletion_client: tuple[TestClient, list[int]]) -> None:
    client, hooks = deletion_client
    url = "/admin/parent/_delete"
    token = baseline(bulk_preview(client, ["3", "4", "3"]))
    assert confirm(client, url, token, pks=["3"]) == 409
    response = client.post(
        url,
        data={"_baseline": token, "_confirm": "1", "pks": ["3", "4"]},
        headers={"x-fail-hook": "1"},
    )
    assert response.status_code == 409
    assert client.get("/admin/parent/3").status_code == 200
    assert client.get("/admin/parent/4").status_code == 200
    assert "Third parent" not in client.get("/admin/parent/_restore/deleted").text
    response = client.post(
        url,
        data={"_baseline": token, "_confirm": "1", "pks": ["3", "4"]},
        headers={"x-commit-hook": "1"},
    )
    assert response.status_code == 500
    assert client.get("/admin/parent/3").status_code == 200
    assert confirm(client, url, token, pks=["3", "4"]) == 303
    assert client.get("/admin/parent/3").status_code == 404
    assert client.get("/admin/parent/4").status_code == 404
    assert hooks[-2:] == [3, 4]


def test_stale_values_and_permission_changes(
    deletion_client: tuple[TestClient, list[int]],
) -> None:
    client, hooks = deletion_client
    url = "/admin/parent/1/delete"
    token = baseline(client.get(url).text)
    denied = client.post(url, data={"_baseline": token}, headers={"x-hide-cascade": "1"})
    assert denied.status_code == 409
    assert client.get("/admin/parent/1").status_code == 200
    assert (
        client.post(
            "/admin/grandchild/1/edit",
            data={"child": "1", "child_id": "1", "title": "Changed grandchild"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert confirm(client, url, token) == 409
    assert hooks == []


def test_all_matching_preset_and_french_preview(
    deletion_client: tuple[TestClient, list[int]],
) -> None:
    client, _ = deletion_client
    listing = client.get("/admin/parent/?preset=last-two").text
    assert "Select all 2 matching rows" in listing
    assert "Delete selected" in listing
    assert 'href="/admin/parent/3/delete' in listing
    reader = client.get("/admin/parent/?preset=last-two", headers={"x-reader": "1"}).text
    assert "Delete selected" not in reader
    url = "/admin/parent/_delete"
    payload = {"_all_matching": "1", "_list": "preset=last-two&page=2"}
    preview = client.post(url, data=payload, headers={"Accept-Language": "fr"})
    assert preview.status_code == 200
    assert "Vérifier la suppression" in preview.text
    assert "Third parent" in preview.text
    assert "Fourth parent" in preview.text
    assert "First parent" not in preview.text
    response = client.post(
        url,
        data={**payload, "_confirm": "1", "_baseline": baseline(preview.text)},
        headers={"Accept-Language": "fr"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/parent/?preset=last-two&page=2"
    assert client.get("/admin/parent/3").status_code == 404
    assert client.get("/admin/parent/4").status_code == 404
    assert client.get("/admin/parent/1").status_code == 200


def test_all_matching_membership_and_related_drift(
    deletion_client: tuple[TestClient, list[int]],
) -> None:
    client, hooks = deletion_client
    listing = client.get("/admin/parent/?q=parent").text
    assert "Delete selected" in listing
    assert "Select all 4 matching rows" in listing
    assert "data-matching-scope=" in listing

    url = "/admin/parent/_delete?_list=q%3DFirst"
    preview = client.post(url, data={"_all_matching": "1"})
    assert preview.status_code == 200
    token = baseline(preview.text)
    assert client.post("/admin/grandchild/1/delete", follow_redirects=False).status_code == 303
    assert confirm(client, url, token, _all_matching="1") == 409
    assert hooks == []
    token = baseline(client.post(url, data={"_all_matching": "1"}).text)
    assert confirm(client, url, token, _all_matching="1") == 303
    assert client.get("/admin/parent/1").status_code == 404
    assert client.get("/admin/parent/2").status_code == 200

    url = "/admin/parent/_delete?_list=q%3Dparent"
    # Remove the protected row so all matching roots can be previewed.
    assert client.post("/admin/protectedchild/1/delete", follow_redirects=False).status_code == 303
    assert client.post("/admin/defaultchild/1/delete", follow_redirects=False).status_code == 303
    token = baseline(client.post(url, data={"_all_matching": "1"}).text)
    assert (
        client.post(
            "/admin/parent/new", data={"title": "New parent"}, follow_redirects=False
        ).status_code
        == 303
    )
    assert confirm(client, url, token, _all_matching="1") == 409
    assert client.get("/admin/parent/3").status_code == 200
    token = baseline(client.post(url, data={"_all_matching": "1"}).text)
    assert confirm(client, url, token, _all_matching="1") == 303
    assert "No parents match these filters" in client.get("/admin/parent/?q=parent").text


def test_orm_secondary_cleanup(factory: AppFactory) -> None:
    app = factory.app(seed=seed)
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all)

    @admin.register
    class PostView(ModelView[Post]):
        model = Post
        delete_preview = True

    @admin.register
    class VoteView(ModelView[Vote]):
        model = Vote

    @admin.register
    class TagView(ModelView[Tag]):
        model = Tag

    with TestClient(app) as client:
        assert client.post("/admin/vote/2;1/delete", follow_redirects=False).status_code == 303
        preview = client.get("/admin/post/1/delete")
        assert "Relationship links to remove" in preview.text
        assert "post_tags" in preview.text
        assert confirm(client, "/admin/post/1/delete", baseline(preview.text)) == 303
        assert client.get("/admin/tag/1").status_code == 200


def test_core_bulk_delete_and_self_references() -> None:
    metadata = MetaData()
    nodes = Table(
        "nodes",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("title", String, nullable=False),
        Column("parent_id", ForeignKey("nodes.id", ondelete="CASCADE")),
    )
    audit = define_audit_table(metadata)
    engine = make_engine()
    hooks: list[int] = []

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        async with engine.begin() as connection:
            await connection.run_sync(metadata.create_all)
            await connection.execute(
                nodes.insert(),
                [
                    {"id": 1, "title": "Parent", "parent_id": None},
                    {"id": 2, "title": "Child", "parent_id": 1},
                    {"id": 3, "title": "Other", "parent_id": None},
                    {"id": 4, "title": "Other two", "parent_id": None},
                ],
            )
        yield
        await engine.dispose()

    async def connection() -> AsyncIterator[AsyncConnection]:
        async with engine.connect() as conn:
            yield conn

    app = FastAPI(lifespan=lifespan)
    admin = HxAdmin(
        app,
        connection=connection,
        auth=allow_all,
        audit_table=audit,
        audit_actor=lambda _: "operator",
    )

    @admin.register
    class Nodes(TableView[dict[str, object]]):
        table = nodes
        can_bulk_delete = True
        searchable = ("title",)
        audit_fields = ("title",)
        can_restore = True

        def map_row(self, row: Mapping[str, object]) -> dict[str, object]:
            return dict(row)

        async def on_table_delete(
            self, request: Request, connection: AsyncConnection, obj: dict[str, object]
        ) -> None:
            hooks.append(int(str(obj["id"])))
            if obj["id"] == 1 and "x-fail-hook" in request.headers:
                raise HTTPException(409, "Rejected")

    url = "/admin/nodes/_delete"
    with TestClient(app) as client:
        preview = client.post(url, data={"pks": ["1", "2"]})
        assert preview.status_code == 200
        token = baseline(preview.text)
        response = client.post(
            url,
            data={"pks": ["1", "2"], "_confirm": "1", "_baseline": token},
            headers={"x-fail-hook": "1"},
        )
        assert response.status_code == 409
        assert client.get("/admin/nodes/2").status_code == 200
        assert confirm(client, url, token, pks=["1", "2"]) == 303
        assert hooks == [2, 1, 2, 1]
        assert client.get("/admin/nodes/1").status_code == 404
        assert client.get("/admin/nodes/2").status_code == 404
        assert client.get("/admin/nodes/3").status_code == 200
        deleted = client.get("/admin/nodes/_restore/deleted")
        assert "Parent" in deleted.text
        assert "Child" in deleted.text
        payload = {"_all_matching": "1", "_list": "q=Other"}
        preview = client.post(url, data=payload)
        assert preview.status_code == 200
        assert "2 records selected for deletion." in preview.text
        assert confirm(client, url, baseline(preview.text), **payload) == 303
        assert client.get("/admin/nodes/3").status_code == 404
        assert client.get("/admin/nodes/4").status_code == 404


def test_database_only_constraints_and_unregistered_cascades() -> None:
    metadata = MetaData()
    parents = Table(
        "live_parents",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("region", String, primary_key=True),
        Column("title", String, nullable=False),
    )
    children = Table(
        "live_children",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("parent_id", Integer, nullable=False),
        Column("parent_region", String, nullable=False),
        Column("title", String, nullable=False),
    )
    engine = make_engine()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        async with engine.begin() as connection:
            await connection.run_sync(parents.create)
            await connection.exec_driver_sql(
                "CREATE TABLE live_children (id INTEGER PRIMARY KEY, parent_id INTEGER NOT NULL, "
                "parent_region TEXT NOT NULL, title TEXT NOT NULL, FOREIGN KEY "
                "(parent_id, parent_region) REFERENCES live_parents(id, region) ON DELETE CASCADE)"
            )
            await connection.exec_driver_sql(
                "CREATE TABLE live_grandchildren (id INTEGER PRIMARY KEY, "
                "child_id INTEGER NOT NULL "
                "REFERENCES live_children ON DELETE CASCADE)"
            )
            await connection.execute(
                parents.insert().values(id=1, region="west", title="Live parent")
            )
            await connection.execute(
                children.insert().values(
                    id=1, parent_id=1, parent_region="west", title="Live child"
                )
            )
            await connection.exec_driver_sql("INSERT INTO live_grandchildren VALUES (1, 1)")
        yield
        await engine.dispose()

    async def connection() -> AsyncIterator[AsyncConnection]:
        async with engine.connect() as conn:
            yield conn

    app = FastAPI(lifespan=lifespan)

    @app.get("/remaining")
    async def remaining() -> int:
        async with engine.connect() as conn:
            return int(await conn.scalar(text("SELECT count(*) FROM live_grandchildren")) or 0)

    admin = HxAdmin(app, connection=connection, auth=allow_all)

    @admin.register
    class ParentView(TableView):
        table = parents
        delete_preview = True

    @admin.register
    class ChildView(TableView):
        table = children

        def is_accessible(self, request: Request) -> bool:
            return "x-hidden" not in request.headers

    with TestClient(app) as client:
        url = "/admin/live_parents/1;west/delete"
        hidden = client.get(url, headers={"x-hidden": "1"})
        assert hidden.status_code == 200
        assert "Live child" not in hidden.text
        assert 'name="_baseline"' not in hidden.text
        preview = client.get(url)
        assert preview.status_code == 200
        assert "Live child" in preview.text
        assert "live_grandchildren" in preview.text
        assert client.get("/remaining").json() == 1
        assert confirm(client, url, baseline(preview.text)) == 303
        assert client.get("/admin/live_children/1").status_code == 404
        assert client.get("/remaining").json() == 0
