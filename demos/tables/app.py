from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

from fastapi import FastAPI, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import Connection, Select, event, func, inspect, select, text
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request

from demos.audit import upgrade_audit_table
from demos.tables.auth import DEMO_EMAIL, DEMO_PASSWORD, authenticate, current_user
from demos.tables.models import ExchangeRate, Product, StockMove, Warehouse
from demos.tables.seed import seed
from demos.tables.tables import exchange_rates, metadata, products
from hxadmin import (
    ActionResult,
    BadgeTone,
    Chart,
    ChoiceContext,
    CollectionField,
    Dashboard,
    DataTable,
    ExtraField,
    Field,
    FieldAccess,
    FieldChoice,
    FieldChoices,
    FieldOperation,
    FieldPermission,
    HxAdmin,
    ListField,
    MetricCard,
    ModelView,
    ReportContext,
    TableView,
    action,
    define_audit_table,
)

DB_PATH = Path(__file__).parent / "demo.db"
engine = create_async_engine(f"sqlite+aiosqlite:///{DB_PATH}")
sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
audit_table = define_audit_table(metadata)


@event.listens_for(engine.sync_engine, "connect")
def enforce_foreign_keys(connection: Any, _: Any) -> None:
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def movement_total(ctx: ReportContext) -> Select[Any]:
    moves = ctx.scope("stockmove", "quantity")
    return select(func.coalesce(func.sum(moves.c.quantity), 0))


def movement_history(ctx: ReportContext) -> Select:
    moves = ctx.scope("stockmove", "moved_on", "quantity")
    return (
        select(moves.c.moved_on.label("label"), func.sum(moves.c.quantity).label("value"))
        .group_by(moves.c.moved_on)
        .order_by(moves.c.moved_on)
    )


def recent_moves(ctx: ReportContext) -> Select[Any]:
    moves = ctx.scope("stockmove", "id", "moved_on", "kind", "quantity")
    return select(moves).order_by(moves.c.moved_on.desc(), moves.c.id.desc()).limit(10)


inventory_dashboard = Dashboard(
    (
        MetricCard("Net stock movement", movement_total, icon="package", span=6),
        MetricCard(
            "Stock movements",
            lambda ctx: select(func.count()).select_from(ctx.scope("stockmove")),
            icon="arrow-left-right",
            span=6,
            href="/stockmove/",
        ),
        Chart("Daily net movement", movement_history, kind="line"),
        DataTable(
            "Recent stock movements",
            recent_moves,
            columns={"moved_on": "Date", "kind": "Kind", "quantity": "Quantity"},
            span=6,
        ),
    ),
    include_model_cards=True,
)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with sessionmaker() as session:
        yield session


def _upgrade_tables_schema(conn: Connection) -> None:
    existing = {column["name"] for column in inspect(conn).get_columns("products")}
    if "specs" not in existing:
        conn.execute(text("ALTER TABLE products ADD COLUMN specs JSON"))


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
        await conn.run_sync(upgrade_audit_table)
        await conn.run_sync(_upgrade_tables_schema)
    async with sessionmaker() as session:
        await seed(session)
    yield
    await engine.dispose()


app = FastAPI(title="Inventory demo (Core tables)", lifespan=lifespan)
# Both demos run on 127.0.0.1, and cookies ignore the port, so each needs its own cookie name.
app.add_middleware(
    SessionMiddleware,
    secret_key="demo-only-not-a-secret",  # noqa: S106
    session_cookie="hxadmin_demo_tables_session",
    https_only=False,
)
admin = HxAdmin(
    app,
    session=get_session,
    auth=current_user,
    title="Inventory admin",
    login_url="/login",
    logout_url="/logout",
    audit_table=audit_table,
    audit_actor=lambda user: user["email"],
    dashboard=inventory_dashboard,
)
LOGIN_NOTE = f"Demo account: {DEMO_EMAIL}, password {DEMO_PASSWORD!r}."


@app.get("/login", response_model=None)
async def login_form(request: Request) -> HTMLResponse | RedirectResponse:
    if "user" in request.session:
        return RedirectResponse("/admin/", status_code=status.HTTP_303_SEE_OTHER)
    return admin.render_login(request, note=LOGIN_NOTE)


@app.post("/login", response_model=None)
async def login(request: Request) -> HTMLResponse | RedirectResponse:
    form = await request.form()
    email = str(form.get("username", "")).strip()
    if not authenticate(email, str(form.get("password", ""))):
        return admin.render_login(
            request,
            error="Wrong e-mail or password.",
            username=email,
            note=LOGIN_NOTE,
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    request.session.clear()
    request.session["user"] = email
    return RedirectResponse("/admin/", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/logout")
async def logout(request: Request) -> RedirectResponse:
    request.session.clear()
    return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)


@admin.register
class WarehouseView(ModelView[Warehouse]):
    model = Warehouse
    delete_preview = True
    category = "Inventory"
    icon = "warehouse"
    searchable = ("name", "city")

    def display(self, obj: Warehouse) -> str:
        return obj.name


@dataclass(frozen=True)
class ProductRecord:
    sku: str
    name: str
    price: Decimal
    currency: str
    specs: dict[str, Any] | None = None


PRODUCT_SPECS_FIELD = CollectionField(
    "specs",
    label="Specifications",
    fields=(
        Field("warranty_months", "int", label="Warranty (months)", default=12),
        ListField("tags", Field("tag", "str", required=True), help_text="Catalog tags."),
    ),
)


def price_access(
    request: Request, operation: FieldOperation, obj: ProductRecord | Product | None
) -> FieldAccess:
    if obj is not None and obj.price >= Decimal("100"):
        return FieldAccess.READ_ONLY
    return FieldAccess.EDITABLE


@admin.register
class ProductView(ModelView[Product]):
    model = Product
    delete_preview = True
    field_permissions: ClassVar[Mapping[str, FieldPermission[Product]]] = {
        "sku": {"edit": FieldAccess.READ_ONLY},
        "price": {"edit": price_access},
    }
    list_editable = ("price",)
    form_fields = ("sku", "name", "price", "currency", PRODUCT_SPECS_FIELD)
    category = "Inventory"
    icon = "package"
    searchable = ("sku", "name")
    default_sort = ("sku", "asc")
    export_formats = ("csv", "xlsx")
    import_formats = ("csv", "xlsx")
    import_columns = ("sku", "name", "price", "currency")
    import_match_fields = ("sku",)
    import_update_columns = ("name", "price")
    import_upsert = True

    def display(self, obj: Product) -> str:
        return obj.name


@admin.register
class StockMoveView(ModelView[StockMove]):
    model = StockMove
    can_bulk_delete = True
    prevent_stale_writes = True
    audit_fields = ("product_id", "warehouse_id", "kind", "quantity", "moved_on")
    can_restore = True
    can_reverse = True
    name = "Stock move"
    category = "Inventory"
    icon = "arrow-left-right"
    list_columns = ("id", "product", "warehouse", "kind", "quantity", "moved_on")
    list_relation_links = ("product", "warehouse")
    default_sort = ("moved_on", "desc")
    list_filters = ("kind", "warehouse_id", "moved_on")
    import_formats = ("csv", "xlsx")
    import_columns = ("product", "warehouse", "kind", "quantity", "moved_on")
    import_relation_keys: ClassVar[Mapping[str, str]] = {"product": "sku", "warehouse": "name"}
    badges: ClassVar[Mapping[str, Mapping[str, BadgeTone]]] = {
        "kind": {"receipt": "success", "shipment": "accent", "adjustment": "warning"}
    }

    @action(
        "reschedule",
        icon="calendar",
        audit=True,
        confirm="Change the date of this stock movement?",
        fields=(ExtraField("moved_on", "date", label="Movement date", required=True),),
    )
    async def reschedule(
        self, request: Request, session: AsyncSession, obj: StockMove, *, moved_on: date
    ) -> ActionResult:
        obj.moved_on = moved_on
        return ActionResult.message(f"Stock movement rescheduled to {moved_on}.")


@admin.register
class ExchangeRateView(ModelView[ExchangeRate]):
    model = ExchangeRate
    name = "Exchange rate"
    category = "Reference"
    icon = "coins"
    default_sort = ("currency", "asc")


admin.add_dashboard("/reports", inventory_dashboard, title="Stock reports", icon="chart-column")


# A native Core view of the same product table uses a request-scoped connection.
async def get_connection() -> AsyncIterator[AsyncConnection]:
    async with engine.connect() as connection:
        yield connection


def catalog_by_currency(ctx: ReportContext) -> Select:
    rows = ctx.scope("products", "currency")
    return select(rows.c.currency.label("label"), func.count().label("value")).group_by(
        rows.c.currency
    )


def catalog_rows(ctx: ReportContext) -> Select[Any]:
    rows = ctx.scope("products", "sku", "name", "price", "currency")
    return select(rows).order_by(rows.c.sku).limit(10)


core_admin = HxAdmin(
    app,
    connection=get_connection,
    auth=current_user,
    prefix="/core-admin",
    title="Core inventory admin",
    login_url="/login",
    logout_url="/logout",
    audit_table=audit_table,
    audit_actor=lambda user: user["email"],
    dashboard=Dashboard(
        (
            MetricCard(
                "Products",
                lambda ctx: select(func.count()).select_from(ctx.scope("products")),
                icon="package",
                href="/products/",
                span=6,
            ),
            Chart("Products by currency", catalog_by_currency),
            DataTable(
                "Product catalog",
                catalog_rows,
                columns={"sku": "SKU", "name": "Name", "price": "Price", "currency": "Currency"},
            ),
        ),
    ),
)


async def available_currencies(
    ctx: ChoiceContext[ProductRecord],
) -> Sequence[tuple[str, str]]:
    codes = (
        (
            await ctx.database.execute(
                select(exchange_rates.c.currency).order_by(exchange_rates.c.currency)
            )
        )
        .scalars()
        .all()
    )
    return [("EUR", "EUR (base)"), *((code, code) for code in codes)]


@core_admin.register
class CoreProductView(TableView[ProductRecord]):
    table = products
    can_bulk_delete = True
    name = "Product"
    name_plural = "Products"
    icon = "package"
    list_columns = ("sku", "name", "price", "currency")
    form_fields = ("sku", "name", "price", "currency", PRODUCT_SPECS_FIELD)
    searchable = ("sku", "name")
    list_editable = ("price", "currency")
    field_permissions: ClassVar[Mapping[str, FieldPermission[ProductRecord]]] = {
        "sku": {"edit": FieldAccess.READ_ONLY},
        "price": {"edit": price_access},
    }
    field_choices: ClassVar[Mapping[str, FieldChoice[ProductRecord]]] = {
        "currency": FieldChoices(choices=available_currencies),
    }
    export_formats = ("csv", "xlsx")
    import_formats = ("csv", "xlsx")
    import_columns = ("sku", "name", "price", "currency")
    import_match_fields = ("sku",)
    import_update_columns = ("name", "price")
    import_upsert = True
    audit_fields = ("name", "price", "currency", "specs")
    can_restore = True
    can_reverse = True

    def map_row(self, row: Mapping[str, Any]) -> ProductRecord:
        return ProductRecord(row["sku"], row["name"], row["price"], row["currency"], row["specs"])

    def display(self, obj: ProductRecord) -> str:
        return obj.name
