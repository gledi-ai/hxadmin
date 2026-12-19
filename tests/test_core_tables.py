import re
from base64 import b64encode
from collections.abc import AsyncGenerator, AsyncIterator, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from sqlite3 import connect
from threading import Barrier
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import (
    URL,
    Boolean,
    Column,
    Date,
    DateTime,
    Enum,
    Float,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    Select,
    String,
    Table,
    Time,
    TypeDecorator,
    select,
)
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from starlette.requests import Request

from hxadmin import (
    ActionResult,
    ExtraField,
    FileField,
    FormError,
    HxAdmin,
    LocalFileStorage,
    TableView,
    WriteProposal,
    action,
    define_approval_table,
    define_audit_table,
)
from tests.conftest import AppFactory, PostStatus, allow_all


@dataclass(frozen=True)
class Product:
    sku: int
    title: str
    quantity: int
    warehouse: int


@dataclass(frozen=True)
class Staff:
    account: int
    name: str


@pytest.fixture
def core_admin(tmp_path: Path) -> Iterator[tuple[TestClient, Path]]:
    database = tmp_path / "products.db"
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=str(database)))
    products = Table(
        "products",
        MetaData(),
        Column("product_id", Integer, key="id", primary_key=True),
        Column("account", Integer, nullable=False, server_default="1"),
        Column("name", String(32), nullable=False, unique=True),
        Column("stock", Integer, nullable=False, server_default="5"),
        Column("status", String(12), nullable=False, server_default="active"),
        Column("attachment", String(200)),
        Column("note", String(200)),
    )
    labels = Table(
        "labels",
        products.metadata,
        Column("day", Date, primary_key=True),
        Column("code", String(120), primary_key=True),
        Column("label", String(20), nullable=False),
    )
    storage = LocalFileStorage(tmp_path / "uploads")
    audit_table = define_audit_table(products.metadata)
    approval_table = define_approval_table(products.metadata)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        async with engine.begin() as conn:
            await conn.run_sync(products.metadata.create_all)
            await conn.execute(
                products.insert(),
                [
                    {"account": 1, "name": "Apples", "stock": 3},
                    {"account": 1, "name": "Pears", "stock": 7},
                    {"account": 2, "name": "Oranges", "stock": 12},
                ],
            )
            await conn.execute(
                labels.insert().values(
                    day=date(2026, 12, 10), code="west;\u03b1/#?", label="Grocery"
                )
            )
        yield
        await engine.dispose()

    async def connection() -> AsyncIterator[AsyncConnection]:
        async with engine.connect() as conn:
            yield conn

    def auth(request: Request) -> Staff:
        if request.headers.get("x-account") != "1":
            raise HTTPException(401)
        return Staff(1, request.headers.get("x-operator", "Ada"))

    app = FastAPI(lifespan=lifespan)
    admin = HxAdmin(
        app,
        connection=connection,
        auth=auth,
        audit_table=audit_table,
        audit_actor=lambda staff: staff.name,
        approval_table=approval_table,
    )

    @admin.register
    class Products(TableView[Product]):
        table = products
        form_fields = (
            "name",
            "stock",
            "status",
            FileField("attachment", storage),
            ExtraField("notification", "str"),
        )
        searchable = ("name",)
        list_columns = ("id", "account", "name", "stock")
        list_filters = ("stock",)
        list_editable = ("stock",)
        export_formats = ("csv",)
        audit_fields = ("name", "stock", "status")
        approval_fields = ("status",)
        import_columns = ("name", "stock")
        import_match_fields = ("id",)
        import_update_columns = ("stock",)

        def get_query(self, request: Request) -> Select[Any]:
            stmt = select(self.table, self.table.c.account.label("warehouse")).where(
                self.table.c.account == request.state.hxadmin_user.account
            )
            if hidden := request.headers.get("X-Exclude-Name"):
                stmt = stmt.where(self.table.c.name != hidden)
            return stmt

        def map_row(self, row: Mapping[str, Any]) -> Product:
            return Product(
                sku=row["id"], title=row["name"], quantity=row["stock"], warehouse=row["warehouse"]
            )

        def display(self, obj: Product) -> str:
            return f"{obj.title} in stock"

        def format_name(self, obj: Product) -> str:
            return obj.title.upper()

        def is_record_operation_allowed(
            self, request: Request, operation: str, obj: Product
        ) -> bool:
            return operation != "delete" or obj.quantity < 7

        def is_approval_allowed(self, request: Request, obj: Product) -> bool:
            return request.state.hxadmin_user.name == "Benoit" and obj.sku == 1

        async def on_table_save(
            self,
            request: Request,
            connection: AsyncConnection,
            obj: Product,
            *,
            created: bool,
            extra: Mapping[str, object],
        ) -> None:
            if extra.get("notification"):
                await connection.execute(
                    self.table.update()
                    .where(self.table.c.id == obj.sku)
                    .values(note=extra["notification"])
                )

        def validate_write(
            self, request: Request, obj: Product | None, proposal: WriteProposal
        ) -> None:
            stock = proposal.values.get("stock")
            if isinstance(stock, int) and stock < 0:
                raise FormError("Stock must be positive.", field="stock")

        @action("restock", audit=True)
        async def restock(
            self, request: Request, conn: AsyncConnection, obj: Product
        ) -> ActionResult:
            await conn.execute(
                self.table.update().where(self.table.c.id == obj.sku).values(stock=obj.quantity + 1)
            )
            return ActionResult.message("Restocked")

        @action("restock-matching", bulk=True, audit=True, all_matching=True)
        async def restock_matching(
            self, request: Request, conn: AsyncConnection, batches: AsyncIterator[Sequence[Product]]
        ) -> ActionResult:
            async for batch in batches:
                for product in batch:
                    await self.restock(request, conn, product)
            return ActionResult.message("Restocked matching products")

        @action("set-stock", audit=True, fields=(ExtraField("stock", "int", required=True),))
        async def set_stock(
            self, request: Request, conn: AsyncConnection, obj: Product, *, stock: int
        ) -> ActionResult:
            await conn.execute(
                self.table.update().where(self.table.c.id == obj.sku).values(stock=stock)
            )
            if stock < 0:
                raise FormError("Stock must be positive.", field="stock")
            return ActionResult.message("Stock updated")

        @action(
            "adjust-stock",
            bulk=True,
            all_matching=True,
            audit=True,
            fields=(ExtraField("amount", "int", required=True),),
        )
        async def adjust_stock(
            self,
            request: Request,
            conn: AsyncConnection,
            batches: AsyncIterator[Sequence[Product]],
            *,
            amount: int,
        ) -> ActionResult:
            async for batch in batches:
                for product in batch:
                    await self.set_stock(request, conn, product, stock=product.quantity + amount)
            return ActionResult.message("Adjusted stock")

    @admin.register
    class Labels(TableView):
        table = labels

    with TestClient(app, headers={"X-Account": "1"}, follow_redirects=False) as client:
        yield client, database


def baseline(html: str) -> str:
    match = re.search(r'name="_hx_edit_baseline" value="([^"]+)"', html)
    assert match
    return match[1]


def test_core_reads_use_scope_and_application_mapping(core_admin: tuple[TestClient, Path]) -> None:
    client, _ = core_admin
    assert client.get("/admin/products/", headers={"X-Account": "2"}).status_code == 401
    assert client.get("/admin/").status_code == 200
    listing = client.get("/admin/products/?sort=stock&dir=desc")
    assert listing.status_code == 200
    assert listing.text.index("PEARS") < listing.text.index("APPLES")
    assert "ORANGES" not in listing.text
    results = client.get("/admin/products/?q=pear&f.stock.min=5")
    assert results.status_code == 200
    assert "PEARS" in results.text
    assert "APPLES" not in results.text
    assert "Apples in stock" in client.get("/admin/_palette?q=apple").text
    assert "Apples in stock" in client.get("/admin/products/1").text
    assert client.get("/admin/products/3").status_code == 404
    assert client.get("/admin/products/invalid").status_code == 404
    export = client.get("/admin/products/_export/csv?pks=2&pks=3&pks=1")
    assert export.status_code == 200
    assert export.content.decode("utf-8-sig").splitlines() == [
        "Id,Account,Name,Stock",
        "2,1,PEARS,7",
        "1,1,APPLES,3",
    ]


def test_core_create_validate_and_delete(core_admin: tuple[TestClient, Path]) -> None:
    client, _ = core_admin
    create = "/admin/products/new"
    assert client.get(create).status_code == 200
    invalid = client.post(create, data={"name": "Melons", "stock": "-1"})
    assert invalid.status_code == 422
    assert "Stock must be positive." in invalid.text
    assert client.post(create, data={"name": "Apples"}).status_code == 422
    saved = client.post(create, data={"name": "Melons", "account": "2"})
    assert saved.status_code == 303
    location = saved.headers["location"]
    assert location == "/admin/products/4"
    assert "Melons in stock" in client.get(location).text
    assert client.post("/admin/products/2/delete").status_code == 403
    assert client.post("/admin/products/3/delete").status_code == 404
    assert client.post(f"{location}/delete").status_code == 303
    assert client.get(location).status_code == 404


def test_core_stale_edit_preserves_draft(core_admin: tuple[TestClient, Path]) -> None:
    client, database = core_admin
    edit = "/admin/products/1/edit"
    submitted = baseline(client.get(edit).text)
    with closing(connect(database)) as conn, conn:
        conn.execute("UPDATE products SET name = 'Fresh apples' WHERE product_id = 1")
    conflict = client.post(
        edit, data={"name": "Apples", "stock": "6", "_hx_edit_baseline": submitted}
    )
    assert conflict.status_code == 409
    assert "Fresh apples" in conflict.text
    assert 'value="Apples"' in conflict.text
    assert 'value="6"' in conflict.text
    saved = client.post(
        edit,
        data={
            "name": "Fresh apples",
            "stock": "6",
            "id": "2",
            "_hx_edit_baseline": baseline(conflict.text),
        },
    )
    assert saved.status_code == 303
    with closing(connect(database)) as conn:
        assert conn.execute(
            "SELECT product_id, name, stock FROM products WHERE account = 1 ORDER BY product_id"
        ).fetchall() == [(1, "Fresh apples", 6), (2, "Pears", 7)]


def test_core_concurrent_edits_commit_once(core_admin: tuple[TestClient, Path]) -> None:
    client, database = core_admin
    edit = "/admin/products/1/edit"
    browser_baseline = baseline(client.get(edit).text)
    starting = Barrier(2)

    def save(name: str) -> tuple[str, int]:
        starting.wait(timeout=5)
        response = client.post(
            edit, data={"name": name, "stock": "3", "_hx_edit_baseline": browser_baseline}
        )
        return name, response.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(pool.map(save, ["Green apples", "Red apples"]))
    assert sorted(results.values()) == [303, 409]
    with closing(connect(database)) as conn:
        row = conn.execute("SELECT name FROM products WHERE product_id = 1").fetchone()
    assert row is not None
    assert results[row[0]] == 303


def test_core_list_edit_and_action_audit(core_admin: tuple[TestClient, Path]) -> None:
    client, _ = core_admin
    editor = "/admin/products/1/_edit/stock"
    headers = {"HX-Request": "true"}
    token = baseline(client.get(editor, headers=headers).text)
    assert client.post("/admin/products/1/action/restock").status_code == 303
    conflict = client.post(editor, headers=headers, data={"value": "8", "_hx_edit_baseline": token})
    assert conflict.status_code == 409
    assert 'value="8"' in conflict.text
    assert (
        client.post(
            editor, data={"value": "8", "_hx_edit_baseline": baseline(conflict.text)}
        ).status_code
        == 303
    )
    history = client.get("/admin/products/_history/1")
    assert history.status_code == 200
    assert "Restock" in history.text or "restock" in history.text
    assert "Ada" in history.text


def test_core_matching_action_audits_only_authorized_matches(
    core_admin: tuple[TestClient, Path],
) -> None:
    client, database = core_admin
    response = client.post(
        "/admin/products/action/restock-matching",
        data={"_all_matching": "1", "_list": "f.stock.min=5"},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    assert "Restocked matching products" in response.headers["HX-Trigger"]
    with closing(connect(database)) as conn:
        assert conn.execute("select stock from products order by product_id").fetchall() == [
            (3,),
            (8,),
            (12,),
        ]
    history = client.get("/admin/products/_history/2").text
    assert "<strong>Restock matching</strong>" in history
    assert "No changes recorded" in client.get("/admin/products/_history/1").text


def test_core_parameterized_actions_use_mapped_rows_and_connection(
    core_admin: tuple[TestClient, Path],
) -> None:
    client, database = core_admin
    headers = {"HX-Request": "true"}
    row = "/admin/products/1/action/set-stock"
    opened = client.post(row, data={"_action_form": "1"}, headers=headers)
    assert opened.status_code == 200
    assert 'name="action.stock"' in opened.text
    invalid = client.post(row, data={"action.stock": "-1"}, headers=headers)
    assert invalid.status_code == 422
    assert "Stock must be positive." in invalid.text
    assert "No changes recorded" in client.get("/admin/products/_history/1").text
    assert client.post(row, data={"action.stock": "5"}, headers=headers).status_code == 200
    assert "<strong>Set stock</strong>" in client.get("/admin/products/_history/1").text

    bulk = "/admin/products/action/adjust-stock"
    data = {"_all_matching": "1", "_list": "f.stock.min=5"}
    opened = client.post(bulk, data={**data, "_action_form": "1"}, headers=headers)
    assert opened.status_code == 200
    assert "on all 2 matching rows?" in opened.text
    assert (
        client.post(bulk, data={**data, "action.amount": "2"}, headers=headers).status_code == 200
    )
    assert (
        client.post(bulk, data={"pks": "1", "action.amount": "1"}, headers=headers).status_code
        == 200
    )
    with closing(connect(database)) as conn:
        assert conn.execute("select stock from products order by product_id").fetchall() == [
            (8,),
            (9,),
            (12,),
        ]
    assert "<strong>Adjust stock</strong>" in client.get("/admin/products/_history/2").text


def test_core_approvals_use_persisted_values(core_admin: tuple[TestClient, Path]) -> None:
    client, database = core_admin
    form = "/admin/products/1/_request-change"
    match = re.search(r'name="_baseline" value="([^"]+)"', client.get(form).text)
    assert match
    submitted = client.post(
        form, data={"_baseline": match[1], "_reason": "Seasonal stock", "status": "archived"}
    )
    assert submitted.status_code == 303
    approve = submitted.headers["location"] + "/approved"
    assert client.post(approve).status_code == 403
    reviewer = {"X-Operator": "Benoit"}
    assert "Apples" in client.get("/admin/products/_approvals/queue", headers=reviewer).text
    assert client.post(approve, headers=reviewer).status_code == 303
    with closing(connect(database)) as conn:
        assert conn.execute("SELECT status FROM products WHERE product_id = 1").fetchone() == (
            "archived",
        )


def test_core_csv_import_commits_or_rolls_back_the_set(core_admin: tuple[TestClient, Path]) -> None:
    client, database = core_admin
    confirm = "/admin/products/_import/confirm"
    assert (
        client.post(
            confirm, files={"csv": (None, b64encode(b"name,stock\nPlums,10\nApples,2\n").decode())}
        ).status_code
        == 422
    )
    with closing(connect(database)) as conn:
        assert conn.execute("SELECT count(*) FROM products WHERE name = 'Plums'").fetchone() == (0,)

    assert (
        client.post(
            confirm, files={"csv": (None, b64encode(b"name,stock\nPlums,10\n").decode())}
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"{confirm}?update=true",
            files={"csv": (None, b64encode(b"id,stock\n1,20\n3,30\n").decode())},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"{confirm}?update=true", files={"csv": (None, b64encode(b"id,stock\n1,20\n").decode())}
        ).status_code
        == 303
    )
    with closing(connect(database)) as conn:
        assert conn.execute("SELECT stock FROM products WHERE product_id = 1").fetchone() == (20,)
        assert conn.execute("SELECT stock FROM products WHERE product_id = 3").fetchone() == (12,)


def test_core_upload_rolls_back_stored_file_and_runs_save_hook(
    core_admin: tuple[TestClient, Path],
) -> None:
    client, database = core_admin
    edit = "/admin/products/1/edit"
    download = "/admin/products/1/_file/attachment"
    saved = client.post(
        edit,
        data={
            "name": "Apples",
            "stock": "3",
            "notification": "notify receiving",
            "_hx_edit_baseline": baseline(client.get(edit).text),
        },
        files={"attachment": ("receipt.txt", b"initial")},
    )
    assert saved.status_code == 303
    assert client.get(download).content == b"initial"
    with closing(connect(database)) as conn:
        assert conn.execute("SELECT note FROM products WHERE product_id = 1").fetchone() == (
            "notify receiving",
        )

    failed = client.post(
        edit,
        data={
            "name": "Pears",
            "stock": "3",
            "_hx_edit_baseline": baseline(client.get(edit).text),
        },
        files={"attachment": ("replacement.txt", b"discard")},
    )
    assert failed.status_code == 422
    assert client.get(download).content == b"initial"
    assert [p.name for p in (database.parent / "uploads").glob("*/*")] == ["receipt.txt"]

    removed = client.post(
        edit,
        data={
            "name": "Apples",
            "stock": "3",
            "_hx_remove.attachment": "on",
            "_hx_edit_baseline": baseline(client.get(edit).text),
        },
    )
    assert removed.status_code == 303
    assert client.get(download).status_code == 404
    assert not list((database.parent / "uploads").glob("*/*"))


def test_core_writes_that_leave_the_query_scope_roll_back(
    core_admin: tuple[TestClient, Path],
) -> None:
    client, _ = core_admin
    hidden = {"X-Exclude-Name": "Hidden"}
    created = client.post(
        "/admin/products/new", data={"name": "Hidden", "stock": "10"}, headers=hidden
    )
    assert created.status_code == 403
    edit = "/admin/products/1/edit"
    form = client.get(edit, headers=hidden)
    saved = client.post(
        edit,
        data={"name": "Hidden", "stock": "10", "_hx_edit_baseline": baseline(form.text)},
        headers=hidden,
    )
    assert saved.status_code == 404
    assert "Apples" in client.get("/admin/products/1").text

    pending = b64encode(b"name,stock\nPineapples,5\nHidden,10\n").decode()
    imported = client.post(
        "/admin/products/_import/confirm", headers=hidden, files={"csv": (None, pending)}
    )
    assert imported.status_code == 422
    assert "No accessible record matches this row" in imported.text
    csv_export = client.get("/admin/products/_export/csv").content.decode("utf-8-sig")
    assert "APPLES" in csv_export
    assert "HIDDEN" not in csv_export
    assert "PINEAPPLES" not in csv_export


def test_core_composite_key_round_trips_through_record_routes(
    core_admin: tuple[TestClient, Path],
) -> None:
    client, _ = core_admin
    listing = client.get("/admin/labels/")
    match = re.search(r'href="(/admin/labels/2026-12-10;[^"]+)"', listing.text)
    assert match
    detail = match[1]
    assert "Grocery" in client.get(detail).text
    edit = f"{detail}/edit"
    assert (
        client.post(
            edit, data={"label": "Produce", "_hx_edit_baseline": baseline(client.get(edit).text)}
        ).status_code
        == 303
    )
    assert "Produce" in client.get(detail).text
    assert client.post(f"{detail}/delete").status_code == 303
    assert client.get(detail).status_code == 404


def test_core_record_links_decode_typed_keys_and_reject_malformed_components(
    factory: AppFactory,
) -> None:
    class DomainCode(TypeDecorator[str]):
        impl = String(30)
        cache_ok = True

    class LegacyCode(DomainCode):
        cache_ok = True

        @property
        def python_type(self) -> type[str]:
            raise NotImplementedError

    keys = Table(
        "typed_keys",
        MetaData(),
        Column("kind", Enum(PostStatus), primary_key=True),
        Column("binary_id", LargeBinary(), primary_key=True),
        Column("active", Boolean(), primary_key=True),
        Column("decimal_id", Numeric(5, 2), primary_key=True),
        Column("float_id", Float(), primary_key=True),
        Column("recorded_at", DateTime(), primary_key=True),
        Column("starts_at", Time(), primary_key=True),
        Column("reference", DomainCode(), primary_key=True),
        Column("legacy_reference", LegacyCode(), primary_key=True),
        Column("title", String(30), nullable=False),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        async with factory.engine.begin() as connection:
            await connection.run_sync(keys.metadata.create_all)
            await connection.execute(
                keys.insert().values(
                    kind=PostStatus.published,
                    binary_id=b"\x00\xff",
                    active=False,
                    decimal_id=Decimal("1.25"),
                    float_id=2.5,
                    recorded_at=datetime.fromisoformat("2026-12-16T14:30:00"),
                    starts_at=time(9, 15),
                    reference="new",
                    legacy_reference="legacy",
                    title="Typed record",
                )
            )
        yield
        await factory.engine.dispose()

    async def connection() -> AsyncIterator[AsyncConnection]:
        async with factory.engine.connect() as conn:
            yield conn

    app = FastAPI(lifespan=lifespan)
    admin = HxAdmin(app, connection=connection, auth=allow_all)

    @admin.register
    class Keys(TableView):
        table = keys
        list_columns = ("title",)
        export_formats = ("csv",)

    with TestClient(app) as client:
        listing = client.get("/admin/typed_keys/")
        detail = re.search(
            r'href="(/admin/typed_keys/[^"]+)"[^>]*>\s*Typed record</a>', listing.text
        )
        assert detail is not None
        path = detail[1]
        parts = path.rsplit("/", 1)[1].split(";")
        assert parts[:5] == ["published", "00ff", "False", "1.25", "2.5"]
        assert parts[-2:] == ["~bmV3", "legacy"]
        assert "Typed record" in client.get(path).text
        for index, invalid in enumerate(
            ("UNKNOWN", "bad-hex", "truthy", "bad-decimal", "inf", "tomorrow", "25:00", "~!")
        ):
            malformed = ";".join([*parts[:index], invalid, *parts[index + 1 :]])
            assert client.get(f"/admin/typed_keys/{malformed}").status_code == 404
        export = client.get("/admin/typed_keys/_export/csv", params={"pks": ";".join(parts)})
        assert export.content.decode("utf-8-sig") == "Title\r\nTyped record\r\n"
