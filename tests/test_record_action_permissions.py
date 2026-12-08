from collections.abc import Iterator, Sequence

import pytest
from fastapi import FastAPI, status
from fastapi.testclient import TestClient
from sqlalchemy import Select, Table
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from hxadmin import ActionResult, HxAdmin, ModelView, action, define_audit_table
from tests.conftest import AppFactory, Base, User, allow_all
from tests.test_action_routes import HX, is_active, seed_users, toast_of


@pytest.fixture
def audit_table() -> Iterator[Table]:
    table = define_audit_table(Base.metadata)
    yield table
    Base.metadata.remove(table)


def build(factory: AppFactory, audit_table: Table, calls: list[tuple[int, ...]]) -> FastAPI:
    app = factory.app(seed=seed_users)
    admin = HxAdmin(
        app,
        session=factory.get_session,
        auth=allow_all,
        audit_table=audit_table,
        audit_actor=lambda _: "operator",
    )

    @admin.register
    class UserView(ModelView[User]):
        model = User
        audit_fields = ("active",)

        def get_query(self, request: Request) -> Select[User]:
            return super().get_query(request).where(User.email != "cy@x.io")

        def is_record_action_allowed(self, request: Request, name: str, obj: User) -> bool:
            return obj.active

        @action("deactivate", audit=True)
        async def deactivate(
            self, request: Request, session: AsyncSession, obj: User
        ) -> ActionResult:
            calls.append((obj.id,))
            obj.active = False
            return ActionResult.message("Deactivated user")

        @action("deactivate_many", bulk=True, audit=True)
        async def deactivate_many(
            self, request: Request, session: AsyncSession, objs: Sequence[User]
        ) -> ActionResult:
            calls.append(tuple(obj.id for obj in objs))
            for obj in objs:
                obj.active = False
            return ActionResult.message(f"Deactivated: {len(objs)}")

        @action("download", method="GET")
        async def download(
            self, request: Request, session: AsyncSession, obj: User
        ) -> ActionResult:
            return ActionResult.response(PlainTextResponse(obj.email))

    return app


def test_record_action_permissions_filter_both_list_layouts_and_detail(
    factory: AppFactory, audit_table: Table
) -> None:
    with TestClient(build(factory, audit_table, [])) as client:
        listing = client.get("/admin/user/").text
        partial = client.get("/admin/user/", headers=HX).text
        allowed_detail = client.get("/admin/user/1").text
        denied_detail = client.get("/admin/user/2").text

    for html in (listing, partial):
        assert html.count('hx-post="/admin/user/1/action/deactivate"') == 2
        assert html.count('href="/admin/user/1/action/download?_from=list"') == 2
        assert "/admin/user/2/action/" not in html
        assert 'hx-post="/admin/user/action/deactivate_many"' in html
    assert 'hx-post="/admin/user/1/action/deactivate"' in allowed_detail
    assert 'href="/admin/user/1/action/download"' in allowed_detail
    assert "/admin/user/2/action/" not in denied_detail


def test_record_action_permissions_gate_get_and_post_and_recheck_current_state(
    factory: AppFactory, audit_table: Table
) -> None:
    calls: list[tuple[int, ...]] = []
    url = "/admin/user/1/action/deactivate"
    with TestClient(build(factory, audit_table, calls)) as client:
        assert url in client.get("/admin/user/1").text
        allowed = client.get("/admin/user/1/action/download")
        assert allowed.status_code == status.HTTP_200_OK
        assert allowed.text == "ada@x.io"
        assert client.get("/admin/user/2/action/download").status_code == status.HTTP_403_FORBIDDEN
        assert client.get("/admin/user/3/action/download").status_code == status.HTTP_404_NOT_FOUND

        first = client.post(url, headers=HX)
        assert first.status_code == status.HTTP_200_OK
        assert url not in first.text
        second = client.post(url, headers=HX)
        assert second.status_code == status.HTTP_403_FORBIDDEN
        assert second.headers["HX-Reswap"] == "none"
        assert toast_of(second)["level"] == "error"
        assert client.post(url, follow_redirects=False).status_code == status.HTTP_403_FORBIDDEN
        history = client.get("/admin/user/_history/1")
        assert history.status_code == status.HTTP_200_OK
        assert history.text.count("<strong>Deactivate</strong>") == 1

    assert calls == [(1,)]


def test_bulk_record_action_denial_leaves_all_targets_and_audit_history_unchanged(
    factory: AppFactory, audit_table: Table
) -> None:
    calls: list[tuple[int, ...]] = []
    url = "/admin/user/action/deactivate_many"
    with TestClient(build(factory, audit_table, calls)) as client:
        denied = client.post(url, data={"pks": ["1", "2", "1"]}, headers=HX)
        assert denied.status_code == status.HTTP_403_FORBIDDEN
        assert calls == []
        assert is_active(client, 1)
        for pk in (1, 2):
            history = client.get(f"/admin/user/_history/{pk}")
            assert "No changes recorded" in history.text

        allowed = client.post(url, data={"pks": ["1", "1", "3", "99"]}, headers=HX)
        assert allowed.status_code == status.HTTP_200_OK
        assert toast_of(allowed)["message"] == "Deactivated: 1"
        assert not is_active(client, 1)
        assert "Deactivate many" in client.get("/admin/user/_history/1").text

    assert calls == [(1,)]
