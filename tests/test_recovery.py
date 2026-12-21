import re
from collections.abc import AsyncIterator, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Date,
    Enum,
    Integer,
    MetaData,
    Numeric,
    Select,
    String,
    Table,
    select,
    text,
)
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from starlette.requests import Request

from hxadmin import (
    ActionResult,
    FieldAccess,
    FieldPermission,
    FormError,
    HxAdmin,
    ModelOperation,
    ModelView,
    RecordOperation,
    TableView,
    WriteProposal,
    action,
    define_approval_table,
    define_audit_table,
)
from tests.conftest import AppFactory, Base, Post, PostStatus, User
from tests.test_core_tables import baseline as edit_baseline


def token(client: TestClient, url: str, **headers: str) -> str:
    preview = client.get(url, headers=headers)
    assert preview.status_code == 200, preview.text
    assert preview.headers["Cache-Control"] == "no-store"
    match = re.search(r'name="_baseline" value="([a-f0-9]+)"', preview.text)
    assert match is not None
    return match[1]


def confirm(client: TestClient, url: str, baseline: str, **headers: str) -> int:
    return client.post(
        url, data={"_baseline": baseline}, headers=headers, follow_redirects=False
    ).status_code


@pytest.fixture
def recovery_client(factory: AppFactory, tmp_path: Path) -> Iterator[TestClient]:
    factory.engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'recovery.db'}")
    factory.sessionmaker = async_sessionmaker(factory.engine, expire_on_commit=False)
    audit = define_audit_table(Base.metadata)
    approval = define_approval_table(Base.metadata)

    async def seed(session: AsyncSession) -> None:
        session.add_all([User(id=1, email="ada@x.io"), User(id=2, email="bob@x.io")])
        session.add(Post(id=1, title="Original", body="Untracked body", score=3.5, author_id=1))

    app = factory.app(seed=seed)

    def auth(request: Request) -> str:
        return request.headers.get("x-actor", "operator")

    admin = HxAdmin(
        app,
        prefix="/recovery",
        session=factory.get_session,
        auth=auth,
        audit_table=audit,
        audit_actor=str,
        approval_table=approval,
    )

    @admin.register
    class UserView(ModelView[User]):
        model = User

        def get_query(self, request: Request) -> Select[User]:
            return (
                super().get_query(request).where(User.id != 1)
                if "x-deny-related" in request.headers
                else super().get_query(request)
            )

    @admin.register
    class PostView(ModelView[Post]):
        model = Post
        audit_fields = ("title", "status", "author_id")
        approval_fields = ("status",)
        can_restore = True
        can_reverse = True
        list_editable = ("title",)
        field_permissions: ClassVar[Mapping[str, FieldPermission[Post]]] = {
            "body": {
                "view": lambda request, operation, obj: (
                    FieldAccess.HIDDEN if "x-hide-body" in request.headers else FieldAccess.EDITABLE
                )
            },
            "title": {
                "edit": lambda request, operation, obj: (
                    FieldAccess.READ_ONLY
                    if "x-readonly" in request.headers
                    else FieldAccess.EDITABLE
                )
            },
        }

        def get_query(self, request: Request) -> Select[Post]:
            return (
                super().get_query(request).where(Post.id != 1)
                if "x-out-of-scope" in request.headers
                else super().get_query(request)
            )

        def is_restore_allowed(self, request: Request, values: Mapping[str, Any]) -> bool:
            return (
                "x-out-of-scope" not in request.headers and "x-deny-restore" not in request.headers
            )

        def is_reverse_allowed(self, request: Request, obj: Post) -> bool:
            return "x-deny-reverse" not in request.headers

        def is_operation_allowed(self, request: Request, operation: ModelOperation) -> bool:
            return operation == "view" or "x-reader" not in request.headers

        def is_history_allowed(self, request: Request) -> bool:
            return "x-deny-history" not in request.headers

        def is_record_operation_allowed(
            self, request: Request, operation: RecordOperation, obj: Post
        ) -> bool:
            return "x-deny-record" not in request.headers

        def is_approval_allowed(self, request: Request, obj: Post) -> bool:
            return request.state.hxadmin_user == "reviewer"

        def validate_write(
            self, request: Request, obj: Post | None, proposal: WriteProposal
        ) -> None:
            if "x-deny-value" in request.headers:
                raise FormError("Value rejected")

        async def on_save(
            self, request: Request, session: AsyncSession, obj: Post, *, created: bool
        ) -> None:
            if "x-fail-save" in request.headers:
                raise FormError("Save rejected")

        @action("publish", audit=True)
        async def publish(self, request: Request, session: AsyncSession, obj: Post) -> ActionResult:
            obj.title = "Published title"
            obj.status = PostStatus.published
            return ActionResult.message("Published")

    try:
        with TestClient(app) as client:
            yield client
    finally:
        Base.metadata.remove(audit)
        Base.metadata.remove(approval)


POST = "/recovery/post/1"
HISTORY = "/recovery/post/_history/1"
RESTORE = "/recovery/post/_restore/1"
DELETED = "/recovery/post/_restore/deleted"
REVERSE = "/recovery/post/_reverse/1"


def test_restore_complete_row_with_original_key_and_audit(recovery_client: TestClient) -> None:
    client = recovery_client
    assert client.post(f"{POST}/delete", follow_redirects=False).status_code == 303
    assert client.get(POST).status_code == 404
    assert RESTORE in client.get(DELETED).text
    preview = client.get(RESTORE)
    assert "Untracked body" in preview.text
    assert "3.5" in preview.text
    baseline = token(client, RESTORE)
    assert confirm(client, RESTORE, baseline, **{"x-fail-save": "1"}) == 422
    assert client.get(POST).status_code == 404
    assert confirm(client, RESTORE, baseline) == 303
    assert "Untracked body" in client.get(POST).text
    history = client.get(HISTORY).text
    assert "Restored" in history
    assert "Audit entry" in history
    assert RESTORE not in client.get(DELETED).text
    assert confirm(client, RESTORE, baseline) == 409


def test_competing_restores_apply_once(recovery_client: TestClient) -> None:
    client = recovery_client
    assert client.post(f"{POST}/delete", follow_redirects=False).status_code == 303
    baseline = token(client, RESTORE)
    barrier = Barrier(2)

    def restore(_: int) -> int:
        barrier.wait(timeout=5)
        return confirm(client, RESTORE, baseline)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(restore, range(2))) == [303, 409]
    assert client.get(HISTORY).text.count("<strong>Restored</strong>") == 1


def test_legacy_partial_deletion_and_disabled_views(
    recovery_client: TestClient, factory: AppFactory
) -> None:
    client = recovery_client

    async def legacy_delete() -> None:
        async with factory.sessionmaker() as session:
            obj = await session.get(Post, 1)
            assert obj is not None
            await session.delete(obj)
            audit = Base.metadata.tables["hxadmin_audit"]
            await session.execute(
                audit.insert().values(
                    occurred_at=datetime.now(UTC),
                    actor_id="old",
                    view_identity="post",
                    record_key="1",
                    operation="delete",
                    changes={"title": {"before": "Original", "after": None}},
                )
            )
            await session.commit()

    assert client.portal is not None
    client.portal.call(legacy_delete)
    assert RESTORE not in client.get(DELETED).text
    assert client.get(RESTORE).status_code == 409
    assert "Deleted records" not in client.get("/recovery/user/").text
    assert client.get("/recovery/user/_restore/deleted").status_code == 404
    assert client.get("/recovery/user/_reverse/1").status_code == 404


def test_restore_permissions_and_reused_key(
    recovery_client: TestClient, factory: AppFactory
) -> None:
    client = recovery_client
    assert client.post(f"{POST}/delete", follow_redirects=False).status_code == 303
    baseline = token(client, RESTORE)
    for header in ("x-deny-restore", "x-out-of-scope", "x-reader", "x-deny-history", "x-hide-body"):
        assert RESTORE not in client.get(DELETED, headers={header: "1"}).text
        assert client.get(RESTORE, headers={header: "1"}).status_code == 403
        assert confirm(client, RESTORE, baseline, **{header: "1"}) == 403
    assert confirm(client, RESTORE, baseline, **{"x-deny-related": "1"}) == 422

    async def reuse() -> None:
        async with factory.sessionmaker() as session:
            session.add(Post(id=1, title="Different record", author_id=1))
            await session.commit()

    assert client.portal is not None
    client.portal.call(reuse)
    assert confirm(client, RESTORE, baseline) == 409
    assert "Different record" in client.get(POST).text


def test_reverse_diff_detects_unaudited_changes_and_rolls_back(
    recovery_client: TestClient, factory: AppFactory
) -> None:
    client = recovery_client
    assert (
        client.post(
            f"{POST}/_edit/title", data={"value": "Edited"}, follow_redirects=False
        ).status_code
        == 303
    )
    assert REVERSE in client.get(HISTORY).text
    baseline = token(client, REVERSE)
    assert "Original" in client.get(REVERSE).text
    assert "Edited" in client.get(REVERSE).text
    assert "Edited" in client.get(POST).text
    for header in ("x-reader", "x-deny-history", "x-deny-record", "x-readonly", "x-deny-reverse"):
        assert REVERSE not in client.get(HISTORY, headers={header: "1"}).text
        assert confirm(client, REVERSE, baseline, **{header: "1"}) in (403, 409)
    assert confirm(client, REVERSE, baseline, **{"x-deny-value": "1"}) == 422
    assert confirm(client, REVERSE, baseline, **{"x-fail-save": "1"}) == 422

    async def outside_edit() -> None:
        async with factory.sessionmaker() as session:
            obj = await session.get(Post, 1)
            assert obj is not None
            obj.body = "Changed outside audit"
            await session.commit()

    assert client.portal is not None
    client.portal.call(outside_edit)
    assert confirm(client, REVERSE, baseline) == 409
    assert confirm(client, REVERSE, token(client, REVERSE)) == 303
    assert "Original" in client.get(POST).text
    assert "Changed outside audit" in client.get(POST).text
    assert "Reversed" in client.get(HISTORY).text
    assert confirm(client, REVERSE, baseline) == 409


def test_reverse_foreign_key_respects_related_record_scope(
    recovery_client: TestClient, factory: AppFactory
) -> None:
    client = recovery_client
    response = client.post(
        f"{POST}/edit",
        data={"title": "Original", "body": "Untracked body", "score": "3.5", "author": "2"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    baseline = token(client, REVERSE)
    assert confirm(client, REVERSE, baseline, **{"x-deny-related": "1"}) == 422
    assert confirm(client, REVERSE, baseline) == 303

    async def read() -> None:
        async with factory.sessionmaker() as session:
            obj = await session.get(Post, 1)
            assert obj is not None
            assert obj.author_id == 1

    assert client.portal is not None
    client.portal.call(read)


def test_mixed_reversal_requires_approval(recovery_client: TestClient) -> None:
    client = recovery_client
    assert client.post(f"{POST}/action/publish", follow_redirects=False).status_code == 303
    page = client.get(REVERSE)
    assert "Submit for approval" in page.text
    response = client.post(
        REVERSE,
        data={"_baseline": token(client, REVERSE), "_reason": "Undo publication"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    review = response.headers["location"]
    assert "/_approvals/requests/" in review
    assert "Published title" in client.get(POST).text
    assert "Original" in client.get(review).text
    assert client.post(f"{review}/approved").status_code == 403
    assert (
        client.post(
            f"{review}/approved", headers={"x-actor": "reviewer"}, follow_redirects=False
        ).status_code
        == 303
    )
    assert "Original" in client.get(POST).text
    assert "Reversed" in client.get(HISTORY).text


def test_approval_reversal_checks_preview_baseline_again(
    recovery_client: TestClient, factory: AppFactory
) -> None:
    client = recovery_client
    assert client.post(f"{POST}/action/publish", follow_redirects=False).status_code == 303
    response = client.post(
        REVERSE,
        data={"_baseline": token(client, REVERSE), "_reason": "Undo publication"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    review = response.headers["location"]
    assert (
        client.get(review, headers={"x-actor": "reviewer", "x-deny-history": "1"}).status_code
        == 403
    )

    async def outside_edit() -> None:
        async with factory.sessionmaker() as session:
            obj = await session.get(Post, 1)
            assert obj is not None
            obj.body = "Changed outside audit"
            await session.commit()

    assert client.portal is not None
    client.portal.call(outside_edit)
    reviewer = {"x-actor": "reviewer"}
    assert client.post(f"{review}/approved", headers=reviewer).status_code == 409
    assert "Stale" in client.get(review, headers=reviewer).text
    assert "Published title" in client.get(POST).text
    assert "Reversed" not in client.get(HISTORY).text


@pytest.mark.parametrize("restoring", [True, False])
def test_recovery_rolls_back_when_audit_insert_fails(
    recovery_client: TestClient, factory: AppFactory, restoring: bool
) -> None:
    client = recovery_client
    if restoring:
        assert client.post(f"{POST}/delete", follow_redirects=False).status_code == 303
        url = RESTORE
    else:
        assert (
            client.post(
                f"{POST}/_edit/title", data={"value": "Edited"}, follow_redirects=False
            ).status_code
            == 303
        )
        url = REVERSE

    async def block_audit() -> None:
        async with factory.engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TRIGGER block_audit BEFORE INSERT ON hxadmin_audit "
                    "BEGIN SELECT RAISE(ABORT, 'blocked'); END"
                )
            )

    assert client.portal is not None
    client.portal.call(block_audit)
    assert confirm(client, url, token(client, url)) == 409
    if restoring:
        assert client.get(POST).status_code == 404
        assert RESTORE in client.get(DELETED).text
    else:
        assert "Edited" in client.get(POST).text
        assert "Reversed" not in client.get(HISTORY).text


def test_core_restore_and_reverse_typed_values(factory: AppFactory) -> None:
    metadata = MetaData()
    stock = Table(
        "stock",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("day", Date, primary_key=True),
        Column("name", String(30), nullable=False),
        Column("amount", Numeric(10, 2), nullable=False),
        Column("status", Enum(PostStatus), nullable=False),
        Column("payload", JSON, nullable=False),
        Column("optional", Boolean, nullable=True),
        Column("json_null", JSON, nullable=False),
    )
    audit = define_audit_table(metadata)
    approvals = define_approval_table(metadata)
    app = factory.app()

    async def connection() -> AsyncIterator[AsyncConnection]:
        async with factory.engine.connect() as conn:
            yield conn

    def auth(request: Request) -> str:
        return request.headers.get("x-actor", "operator")

    admin = HxAdmin(
        app,
        connection=connection,
        audit_table=audit,
        audit_actor=str,
        auth=auth,
        approval_table=approvals,
    )

    @admin.register
    class StockView(TableView):
        table = stock
        audit_fields = ("amount", "status", "payload")
        approval_fields = ("status",)
        can_restore = True
        can_reverse = True
        list_editable = ("amount",)

        def is_approval_allowed(self, request: Request, obj: SimpleNamespace) -> bool:
            return request.state.hxadmin_user == "reviewer"

        @action("publish", audit=True)
        async def publish(
            self, request: Request, connection: AsyncConnection, obj: SimpleNamespace
        ) -> ActionResult:
            await connection.execute(
                stock.update()
                .where(stock.c.id == obj.id, stock.c.day == obj.day)
                .values(status=PostStatus.published, amount=Decimal("42.00"), payload={"n": 1.0})
            )
            return ActionResult.message("Published")

    async def seed() -> None:
        async with factory.engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
            await conn.execute(
                stock.insert().values(
                    id=7,
                    day=date(2026, 1, 2),
                    name="Inventory",
                    amount=Decimal("12.34"),
                    status=PostStatus.draft,
                    payload={"n": 1},
                    optional=None,
                    json_null=None,
                )
            )

    with TestClient(app) as client:
        assert client.portal is not None
        client.portal.call(seed)
        path = "/admin/stock/7;2026-01-02"
        editor = f"{path}/_edit/amount"
        assert (
            client.post(
                editor,
                data={
                    "value": "22.00",
                    "_hx_edit_baseline": edit_baseline(
                        client.get(editor, headers={"HX-Request": "true"}).text
                    ),
                },
                follow_redirects=False,
            ).status_code
            == 303
        )
        reverse = "/admin/stock/_reverse/1"
        assert confirm(client, reverse, token(client, reverse)) == 303
        assert client.post(f"{path}/delete", follow_redirects=False).status_code == 303
        restore = "/admin/stock/_restore/3"
        assert "Inventory" in client.get(restore).text
        assert confirm(client, restore, token(client, restore)) == 303
        assert client.get(reverse).status_code == 409
        assert client.post(f"{path}/action/publish", follow_redirects=False).status_code == 303
        reverse_publish = "/admin/stock/_reverse/5"
        response = client.post(
            reverse_publish,
            data={"_baseline": token(client, reverse_publish), "_reason": "Undo publication"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        review = response.headers["location"]
        assert (
            client.post(
                f"{review}/approved", headers={"x-actor": "reviewer"}, follow_redirects=False
            ).status_code
            == 303
        )

        async def read() -> None:
            async with factory.engine.connect() as conn:
                row = (await conn.execute(select(stock))).mappings().one()
                assert row.amount == Decimal("12.34")
                assert row.day == date(2026, 1, 2)
                assert row.status is PostStatus.draft
                assert row.name == "Inventory"
                assert type(row.payload["n"]) is int
                assert row.payload == {"n": 1}
                assert row.optional is None
                assert row.json_null is None

        client.portal.call(read)
