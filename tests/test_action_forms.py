from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Select, Table
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from hxadmin import ActionResult, ExtraField, FormError, FormWidget, HxAdmin, ModelView, action
from tests.conftest import AppFactory, User, allow_all
from tests.test_action_routes import HX, is_active, seed_users, toast_of
from tests.test_audit import audit_table as audit_table


@pytest.fixture
def client(factory: AppFactory, tmp_path: Path, audit_table: Table) -> Iterator[TestClient]:
    (tmp_path / "reason.html").write_text(
        '<textarea id="{{ control_id }}" name="{{ control_name }}">{{ value or "" }}</textarea>'
    )

    def validate_reason(value: str) -> None:
        if len(value) < 3:
            raise ValueError("Enter a longer reason.")

    widget = FormWidget("reason.html", parse=str.strip, validate=validate_reason)
    app = factory.app(seed=seed_users)
    admin = HxAdmin(
        app,
        session=factory.get_session,
        auth=allow_all,
        templates_dir=tmp_path,
        audit_table=audit_table,
        audit_actor=lambda user: user["name"],
    )

    @admin.register
    class Users(ModelView[User]):
        model = User
        audit_fields = ("email", "active")
        list_filters = ("active",)
        page_size = 1
        page_size_options = (1,)

        def get_query(self, request: Request) -> Select[User]:
            stmt = super().get_query(request)
            return stmt.where(User.id != 3) if request.headers.get("X-Scoped") else stmt

        def is_action_allowed(self, request: Request, name: str) -> bool:
            return not request.headers.get("X-Deny-Action")

        def is_record_action_allowed(self, request: Request, name: str, obj: User) -> bool:
            return request.headers.get("X-Deny-Record") != str(obj.id)

        @action(
            "update",
            audit=True,
            confirm="Apply these changes?",
            fields=(
                ExtraField("reason", "str", required=True, widget=widget),
                ExtraField("amount", "decimal", required=True),
                ExtraField("scheduled", "date", required=True),
                ExtraField(
                    "mode", "enum", required=True, choices=(("now", "Now"), ("later", "Later"))
                ),
                ExtraField("active", "bool"),
                ExtraField("note", "text"),
            ),
        )
        async def update(
            self,
            request: Request,
            session: AsyncSession,
            obj: User,
            *,
            reason: str,
            amount: Decimal,
            scheduled: date,
            mode: str,
            active: bool,
            note: str | None,
        ) -> ActionResult:
            obj.active = active
            await session.flush()
            if amount <= 0:
                raise FormError("Amount must be positive.", field="amount")
            assert isinstance(amount, Decimal)
            assert isinstance(scheduled, date)
            assert reason == "Schedule change"
            assert note is None
            return ActionResult.message(f"Updated {obj.email} for {amount} on {scheduled} ({mode})")

        @action("prefix", bulk=True, fields=(ExtraField("prefix", "str", required=True),))
        async def prefix_users(
            self,
            request: Request,
            session: AsyncSession,
            objs: Sequence[User],
            *,
            prefix: str,
        ) -> ActionResult:
            for obj in objs:
                obj.email = prefix + obj.email
            return ActionResult.message(f"Updated {len(objs)} users")

        @action(
            "activate-matching",
            bulk=True,
            all_matching=True,
            audit=True,
            fields=(ExtraField("prefix", "str", required=True),),
        )
        async def activate_matching(
            self,
            request: Request,
            session: AsyncSession,
            batches: AsyncIterator[Sequence[User]],
            *,
            prefix: str,
        ) -> ActionResult:
            count = 0
            async for batch in batches:
                for obj in batch:
                    obj.active = True
                    obj.email = prefix + obj.email
                    count += 1
                if count > 1 and prefix == "fail-":
                    raise FormError("Choose another prefix.", field="prefix")
            return ActionResult.message(f"Activated {count} users")

    with TestClient(app) as client:
        yield client


ROW = "/admin/user/2/action/update"
VALUES = {
    "action.reason": "Schedule change",
    "action.amount": "12.50",
    "action.scheduled": "2027-01-01",
    "action.mode": "later",
    "action.active": "on",
}


def test_row_dialog_opens_and_validation_preserves_values(client: TestClient) -> None:
    for url in ("/admin/user/", "/admin/user/2"):
        page = client.get(url).text
        assert 'hx-target="#action-dialog"' in page
        assert "_action_form" in page
    opened = client.post(ROW, data={"_action_form": "1", "_from": "detail"}, headers=HX)
    assert opened.status_code == 200
    assert 'role="dialog"' in opened.text
    assert 'hx-target="#detail"' in opened.text
    assert 'name="action.reason"' in opened.text
    assert "Apply these changes?" in opened.text
    assert not is_active(client, 2)

    invalid = client.post(
        ROW,
        data={**VALUES, "action.reason": "x", "action.amount": "oops"},
        headers=HX,
    )
    assert invalid.status_code == 422
    assert invalid.headers["HX-Retarget"] == "#action-dialog"
    assert "Enter a longer reason." in invalid.text
    assert 'value="oops"' in invalid.text
    assert 'aria-invalid="true"' in invalid.text
    assert 'value="2027-01-01"' in invalid.text
    assert 'value="later" selected' in invalid.text
    assert 'value="on" checked' in invalid.text
    assert not is_active(client, 2)
    assert "No changes recorded" in client.get("/admin/user/_history/2").text

    accepted = client.post(ROW, data=VALUES, headers=HX)
    assert accepted.status_code == 200
    assert toast_of(accepted)["message"] == "Updated bob@x.io for 12.50 on 2027-01-01 (later)"
    assert "<dl" in accepted.text
    assert is_active(client, 2)
    assert "<strong>Update</strong>" in client.get("/admin/user/_history/2").text


def test_business_validation_rolls_back_and_native_form_can_retry(client: TestClient) -> None:
    response = client.post(ROW, data={**VALUES, "action.amount": "-1"})
    assert response.status_code == 422
    assert "<html" in response.text
    assert "Amount must be positive." in response.text
    assert 'value="-1"' in response.text
    assert not is_active(client, 2)
    assert "No changes recorded" in client.get("/admin/user/_history/2").text
    assert client.post(ROW, data=VALUES, follow_redirects=False).status_code == 303
    assert is_active(client, 2)


def test_bulk_form_keeps_checked_selection_and_checks_permissions_again(client: TestClient) -> None:
    url = "/admin/user/action/prefix"
    data = {"pks": ["1", "2", "1"]}
    opened = client.post(url, data={**data, "_action_form": "1"}, headers=HX)
    assert opened.status_code == 200
    assert opened.text.count('name="pks" value="1"') == 1
    assert 'name="pks" value="2"' in opened.text
    invalid = client.post(url, data=data, headers=HX)
    assert invalid.status_code == 422
    assert 'name="pks" value="2"' in invalid.text
    assert "This field is required." in invalid.text

    denied = client.post(
        url,
        data={**data, "action.prefix": "new-"},
        headers={**HX, "X-Deny-Record": "2"},
    )
    assert denied.status_code == 403
    assert "new-ada" not in client.get("/admin/user/1").text
    accepted = client.post(url, data={**data, "action.prefix": "new-"}, headers=HX)
    assert accepted.status_code == 200
    assert toast_of(accepted)["message"] == "Updated 2 users"
    assert "new-ada" in client.get("/admin/user/1").text
    assert "new-bob" in client.get("/admin/user/2").text
    assert "new-cy" not in client.get("/admin/user/3").text


def test_all_matching_form_preserves_query_and_rolls_back_batches(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("hxadmin.routes.BULK_BATCH_SIZE", 1)
    url = "/admin/user/action/activate-matching"
    data = {"_all_matching": "1", "_list": "f.active=false&page=2"}
    opened = client.post(url, data={**data, "_action_form": "1"}, headers=HX)
    assert opened.status_code == 200
    assert "on all 2 matching rows?" in opened.text
    assert 'name="_all_matching" value="1"' in opened.text
    assert 'name="_list" value="f.active=false&amp;page=2"' in opened.text
    failed = client.post(url, data={**data, "action.prefix": "fail-"}, headers=HX)
    assert failed.status_code == 422
    assert "Choose another prefix." in failed.text
    assert 'value="fail-"' in failed.text
    assert 'name="_all_matching" value="1"' in failed.text
    assert not is_active(client, 2)
    assert not is_active(client, 3)
    assert "No changes recorded" in client.get("/admin/user/_history/2").text

    accepted = client.post(url, data={**data, "action.prefix": "ok-"}, headers=HX)
    assert accepted.status_code == 200
    assert toast_of(accepted)["message"] == "Activated 2 users"
    assert "ok-bob" in client.get("/admin/user/2").text
    assert "ok-cy" in client.get("/admin/user/3").text
    assert "ok-ada" not in client.get("/admin/user/1").text
    assert "<strong>Activate matching</strong>" in client.get("/admin/user/_history/2").text


def test_action_form_opening_respects_permissions_and_scope(client: TestClient) -> None:
    data = {"_action_form": "1"}
    assert client.post(ROW, data=data, headers={**HX, "X-Deny-Action": "1"}).status_code == 403
    assert client.post(ROW, data=data, headers={**HX, "X-Deny-Record": "2"}).status_code == 403
    assert (
        client.post(
            ROW.replace("/2/", "/3/"), data=data, headers={**HX, "X-Scoped": "1"}
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/admin/user/action/activate-matching",
            data={**data, "_all_matching": "1", "_list": "f.active=false"},
            headers={**HX, "X-Deny-Record": "3"},
        ).status_code
        == 403
    )
    assert not is_active(client, 2)


def test_action_field_declarations_are_checked() -> None:
    field = ExtraField("reason", "str")
    with pytest.raises(ValueError, match="require a POST action"):
        action("bad", method="GET", fields=(field,))
    with pytest.raises(ValueError, match="duplicate field"):
        action("bad", fields=(field, field))
    with pytest.raises(ValueError, match="invalid field name"):
        action("bad", fields=(ExtraField("_private", "str"),))
    with pytest.raises(ValueError, match="requires a supported kind"):
        action("bad", fields=(ExtraField("choice", "enum"),))
    with pytest.raises(TypeError, match="ExtraField instances"):
        action("bad", fields=(cast(Any, "reason"),))

    async def missing(self: object, request: Request, session: AsyncSession, obj: User) -> None:
        pass

    with pytest.raises(TypeError, match="handler must accept its declared fields"):
        action("bad", fields=(field,))(missing)
