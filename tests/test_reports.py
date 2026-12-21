from collections.abc import AsyncIterator, Callable, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Annotated, ClassVar

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import Select, func, literal, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from starlette.requests import Request

from hxadmin import (
    Chart,
    Dashboard,
    DataTable,
    FieldAccess,
    FieldOperation,
    FieldPermission,
    HxAdmin,
    MetricCard,
    ModelView,
    Page,
    ReportContext,
    TableView,
)
from tests.conftest import AppFactory, User, allow_all, invoices
from tests.test_dashboard import card_count
from tests.test_detail import seed

type MakeClient = Callable[[FastAPI], TestClient]


def main(html: str) -> str:
    return html.split('<main id="main"', 1)[1].split("</main>", 1)[0]


def users_count(ctx: ReportContext) -> Select:
    return select(func.count()).select_from(ctx.scope("user"))


def user_ids(ctx: ReportContext) -> Select:
    users = ctx.scope("user", "id")
    return select(users.c.id).order_by(users.c.id)


def test_scoped_dashboard_resolves_each_request(
    factory: AppFactory, make_client: MakeClient
) -> None:
    calls: list[str] = []
    manager_calls: list[str] = []

    async def metric(ctx: ReportContext) -> int | None:
        calls.append(ctx.user)
        return await ctx.database.scalar(users_count(ctx))

    async def manager_metric(ctx: ReportContext) -> int:
        manager_calls.append(ctx.user)
        return 9

    def auth(request: Request) -> str:
        return request.headers["X-Role"]

    def active_chart(ctx: ReportContext) -> Select:
        users = ctx.scope("user", "active")
        return select(users.c.active.label("label"), func.count().label("value")).group_by(
            users.c.active
        )

    def emails(ctx: ReportContext) -> Select:
        users = ctx.scope("user", "email")
        return select(users.c.email)

    def groups(ctx: ReportContext) -> Select:
        users = ctx.scope("user", "group_id")
        return select(users.c.group_id)

    def group_access(_: Request, operation: FieldOperation, obj: User | None) -> FieldAccess:
        return (
            FieldAccess.HIDDEN if operation == "view" and obj is not None else FieldAccess.EDITABLE
        )

    app = factory.app(seed=seed)
    admin = HxAdmin(
        app,
        session=factory.get_session,
        auth=auth,
        dashboard=Dashboard(
            (
                MetricCard("Visible users", metric, icon="users"),
                Chart("Active breakdown", active_chart),
                DataTable("User IDs", user_ids, columns={"id": "User ID"}),
                DataTable("Private emails", emails, columns={"email": "Email"}),
                DataTable("Private groups", groups, columns={"group_id": "Group"}),
                MetricCard(
                    "Manager only",
                    manager_metric,
                    permission=lambda r: r.state.hxadmin_user == "manager",
                ),
            ),
        ),
    )

    @admin.register
    class UserView(ModelView[User]):
        model = User
        field_permissions: ClassVar[Mapping[str, FieldPermission[User]]] = {
            "email": FieldAccess.HIDDEN,
            "group": group_access,
        }

        def is_accessible(self, request: Request) -> bool:
            return request.state.hxadmin_user != "denied"

        def is_operation_allowed(self, request: Request, operation: str) -> bool:
            return request.state.hxadmin_user != "restricted"

        def get_query(self, request: Request) -> Select:
            stmt = super().get_query(request)
            return stmt.where(User.active) if request.state.hxadmin_user == "staff" else stmt

    with make_client(app) as client:
        staff = client.get("/admin/", headers={"X-Role": "staff"})
        manager = client.get("/admin/", headers={"X-Role": "manager"})
        denied = client.get("/admin/", headers={"X-Role": "denied"})
        restricted = client.get("/admin/", headers={"X-Role": "restricted"})
    assert calls == ["staff", "manager", "denied", "restricted"]
    assert manager_calls == ["manager"]
    for response in (staff, manager, denied, restricted):
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "private, no-store"
        assert "Private emails" not in main(response.text)
        assert "Private groups" not in main(response.text)
        assert "ada@x.io" not in main(response.text)
        assert "bob@x.io" not in main(response.text)
    assert ">1</p>" in main(staff.text)
    assert ">2</p>" in main(manager.text)
    assert '<td class="px-4 py-2">1</td>' in main(staff.text)
    assert '<td class="px-4 py-2">2</td>' not in main(staff.text)
    assert '<td class="px-4 py-2">2</td>' in main(manager.text)
    assert 'data-report-chart="bar"' in main(staff.text)
    assert "Manager only" not in main(staff.text)
    assert "Manager only" in main(manager.text)
    for response in (denied, restricted):
        assert "Visible users" not in main(response.text)
        assert "Active breakdown" not in main(response.text)
        assert "User IDs" not in main(response.text)


def test_reports_share_shell_and_localization(
    factory: AppFactory, make_client: MakeClient, tmp_path: Path
) -> None:
    async def series(_: ReportContext) -> list[dict[str, object]]:
        return [{"label": "<script>bad</script>", "value": -2}, {"label": "Tomorrow", "value": 4}]

    async def empty(_: ReportContext) -> list[dict[str, object]]:
        return []

    async def amount(_: ReportContext) -> Decimal:
        return Decimal("1234.50")

    app = factory.app(seed=seed)
    report = Dashboard(
        (
            MetricCard("Amount", amount, span=3),
            MetricCard("Zero", select(literal(0)), span=3, href="/user/"),
            MetricCard("Missing value", select(literal(None)), span=3),
            Chart("Trend", series, kind="line"),
            Chart("Movement", series),
            Chart(
                "Zero chart",
                select(literal("Zero").label("label"), literal(0).label("value")).union_all(
                    select(literal("Also zero"), literal(0))
                ),
            ),
            DataTable(
                "Rows",
                select(literal("<img src=x>").label("name"), literal(None).label("note")),
                columns={"name": "Name", "note": "Note"},
            ),
            DataTable("Empty", empty, columns={"name": "Name"}),
            Chart("Empty chart", empty),
        ),
        include_model_cards=True,
    )
    admin = HxAdmin(
        app, session=factory.get_session, auth=allow_all, dashboard=report, templates_dir=tmp_path
    )

    @admin.register
    class UserView(ModelView[User]):
        model = User

    admin.add_dashboard(
        "/reports", report, title="Reports", category="Operations", icon="chart-column"
    )
    (tmp_path / "embed.html").write_text(
        '{% extends "hxadmin/page.html" %}'
        '{% from "hxadmin/components/report.html" import dashboard %}'
        "{% block body %}<p>Custom content</p>{{ dashboard(widgets) }}{% endblock %}"
    )

    @admin.page("/custom", title="Custom")
    async def custom(
        request: Request, session: Annotated[AsyncSession, Depends(factory.get_session)]
    ) -> Page:
        return Page("embed.html", {"widgets": await report.load(admin, request, session)})

    with make_client(app) as client:
        home = client.get("/admin/")
        reporting = client.get("/admin/reports", headers={"Accept-Language": "fr"})
        embedded = client.get("/admin/custom")
        wrong_method = client.post("/admin/reports")
        css = client.get("/admin/static/hxadmin.css").text
    assert home.status_code == reporting.status_code == embedded.status_code == 200
    assert card_count(main(home.text), "/admin/user/") == "2"
    assert card_count(main(reporting.text), "/admin/user/") is None
    assert "<title>Reports · HxAdmin</title>" in reporting.text
    assert 'href="/admin/reports"' in home.text
    assert reporting.headers["Content-Language"] == "fr"
    assert "1\u202f234,50" in main(reporting.text)
    assert 'href="/admin/user/"' in main(reporting.text)
    assert "Valeurs du graphique" in main(reporting.text)
    assert main(reporting.text).count("Aucun résultat") == 2
    assert "Custom content" in main(embedded.text)
    assert embedded.headers["Cache-Control"] == "private, no-store"
    assert wrong_method.status_code == 405
    for response in (home, reporting, embedded):
        html = main(response.text)
        assert 'data-report-chart="line"' in html
        assert 'data-report-chart="bar"' in html
        assert "width: 0.0%" in html
        assert 'points="4.0,' in html
        assert "&lt;script&gt;bad&lt;/script&gt;" in html
        assert "&lt;img src=x&gt;" in html
        assert "<img src=x>" not in html
        assert ">0</p>" in html
        assert "--hx-report-span: 3" in html
    assert "@container" in css
    assert "--hx-report-span" in css


def test_reports_require_auth_before_providers(
    factory: AppFactory, make_client: MakeClient
) -> None:
    async def provider(_: ReportContext) -> int:
        pytest.fail("unauthenticated provider called")

    def deny() -> None:
        raise HTTPException(401)

    app = factory.app()
    report = Dashboard((MetricCard("Sensitive", provider),))
    admin = HxAdmin(
        app, session=factory.get_session, auth=deny, login_url="/login", dashboard=report
    )
    admin.add_dashboard("/reports", report, title="Reports")
    with make_client(app) as client:
        for path in ("/admin/", "/admin/reports"):
            native = client.get(path, follow_redirects=False)
            hx = client.get(path, headers={"HX-Request": "true"})
            assert native.status_code == 303
            assert native.headers["location"] == "/login"
            assert hx.headers["HX-Redirect"] == "/login"


def test_report_query_failure_isolated_from_orm_user_and_other_widgets(
    factory: AppFactory, make_client: MakeClient, caplog: pytest.LogCaptureFixture
) -> None:
    async def auth(session: Annotated[AsyncSession, Depends(factory.get_session)]) -> User:
        user = await session.get(User, 1)
        assert user is not None
        return user

    async def broken(_: ReportContext) -> int:
        raise RuntimeError("secret failure text")

    app = factory.app(seed=seed)
    HxAdmin(
        app,
        session=factory.get_session,
        auth=auth,
        dashboard=Dashboard(
            (
                MetricCard("Bad SQL", select(func.unavailable_report_function())),
                MetricCard("Bad provider", broken),
                MetricCard("Working", select(func.count()).select_from(User)),
            )
        ),
    )
    with make_client(app) as client:
        response = client.get("/admin/")
    assert response.status_code == 200
    assert "ada@x.io" in response.text
    assert main(response.text).count("Something went wrong.") == 2
    assert "secret failure text" not in response.text
    assert "Bad SQL" in caplog.text
    assert "Bad provider" in caplog.text
    assert ">2</p>" in main(response.text)


def test_core_dashboard_uses_registered_table_scope(
    factory: AppFactory, make_client: MakeClient
) -> None:
    async def insert(session: AsyncSession) -> None:
        await session.execute(
            invoices.insert(),
            [
                {"customer": "visible", "total": 10, "paid": True},
                {"customer": "hidden", "total": 90, "paid": False},
            ],
        )

    async def connection() -> AsyncIterator[AsyncConnection]:
        async with factory.engine.connect() as conn:
            yield conn

    def totals(ctx: ReportContext) -> Select:
        rows = ctx.scope("invoices", "total")
        return select(func.sum(rows.c.total))

    def customers(ctx: ReportContext) -> Select:
        rows = ctx.scope("invoices", "customer", "total")
        return select(rows.c.customer, rows.c.total)

    app = factory.app(seed=insert)
    admin = HxAdmin(
        app,
        connection=connection,
        auth=allow_all,
        dashboard=Dashboard(
            (
                MetricCard("Paid total", totals),
                DataTable(
                    "Paid invoices", customers, columns={"customer": "Customer", "total": "Total"}
                ),
            )
        ),
    )

    @admin.register
    class InvoiceView(TableView):
        table = invoices

        def get_query(self, request: Request) -> Select:
            return super().get_query(request).where(invoices.c.paid)

    with make_client(app) as client:
        response = client.get("/admin/")
    assert response.status_code == 200
    html = main(response.text)
    assert ">10</p>" in html
    assert ">visible</td>" in html
    assert ">hidden</td>" not in html


def test_invalid_widget_configuration() -> None:
    with pytest.raises(ValueError, match="span"):
        MetricCard("Bad", select(literal(1)), span=0)
    with pytest.raises(ValueError, match="column"):
        DataTable("Bad", select(literal(1)), columns={})
