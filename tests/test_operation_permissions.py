from collections.abc import Callable

import pytest
from fastapi import FastAPI, status
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from hxadmin import HxAdmin, ModelOperation, ModelView, RecordOperation
from tests.conftest import AppFactory, Post, PostStatus, User
from tests.test_detail import seed
from tests.test_import import POST_IMPORT, confirm, preview

type MakeClient = Callable[[FastAPI], TestClient]

STAFF = {"X-Test-Role": "staff"}
EDITOR = {"X-Test-Role": "editor"}
LIST_ONLY = {"X-Test-Role": "list-only"}
ADMIN = {"X-Test-Role": "admin"}


def build(factory: AppFactory) -> FastAPI:
    def auth(request: Request) -> str:
        return request.headers["X-Test-Role"]

    app = factory.app(seed=seed)
    admin = HxAdmin(app, session=factory.get_session, auth=auth)

    @admin.register
    class PostView(ModelView[Post]):
        model = Post
        searchable = ("title",)
        export_formats = ("csv",)

        def is_operation_allowed(self, request: Request, operation: ModelOperation) -> bool:
            role = request.state.hxadmin_user
            return (
                role == "admin"
                or (role == "editor" and operation in {"view", "edit"})
                or (role == "staff" and operation == "view")
            )

    @admin.register
    class UserView(ModelView[User]):
        model = User
        can_create = False

    return app


def test_read_only_staff_can_browse_but_cannot_use_writes_or_export(
    factory: AppFactory, make_client: MakeClient
) -> None:
    with make_client(build(factory)) as client:
        listing = client.get("/admin/post/", headers=STAFF)
        fragment = client.get("/admin/post/", headers={**STAFF, "HX-Request": "true"})
        detail = client.get("/admin/post/1", headers=STAFF)
        assert listing.status_code == detail.status_code == status.HTTP_200_OK
        assert 'href="/admin/post/1"' in listing.text
        for response in (listing, fragment, detail):
            assert "/admin/post/new" not in response.text
            assert "/admin/post/1/edit" not in response.text
            assert "/admin/post/1/delete" not in response.text
            assert "/admin/post/_export/csv" not in response.text
            assert 'name="pks"' not in response.text

        for method, path in (
            ("GET", "/new"),
            ("POST", "/new"),
            ("GET", "/1/edit"),
            ("POST", "/1/edit"),
            ("POST", "/1/delete"),
            ("GET", "/_lookup/author"),
            ("GET", "/_export/csv"),
            ("GET", "/_export/csv?pks=1"),
        ):
            response = client.request(method, f"/admin/post{path}", headers=STAFF)
            assert response.status_code == status.HTTP_403_FORBIDDEN

        assert client.get("/admin/post/_export/xlsx", headers=STAFF).status_code == 404
        assert client.get("/admin/post/_export/csv", headers=ADMIN).status_code == 200
        assert "/admin/post/_export/csv" in client.get("/admin/post/", headers=ADMIN).text
        assert client.get("/admin/user/new", headers=ADMIN).status_code == 403


def test_editor_can_save_without_create_permission(
    factory: AppFactory, make_client: MakeClient
) -> None:
    with make_client(build(factory)) as client:
        form = client.get("/admin/post/1/edit", headers=EDITOR)
        assert form.status_code == status.HTTP_200_OK
        assert 'value="another"' not in form.text

        saved = client.post(
            "/admin/post/1/edit",
            data={
                "title": "Edited",
                "status": "draft",
                "score": "0",
                "author": "1",
                "_then": "another",
            },
            headers=EDITOR,
            follow_redirects=False,
        )
        assert saved.status_code == status.HTTP_303_SEE_OTHER
        assert saved.headers["Location"] == "/admin/post/1"
        assert "Edited" in client.get("/admin/post/1", headers=EDITOR).text


def test_detail_permission_covers_links_and_related_tabs(
    factory: AppFactory, make_client: MakeClient
) -> None:
    with make_client(build(factory)) as client:
        listing = client.get("/admin/post/", headers=LIST_ONLY)
        palette = client.get("/admin/_palette?q=Hello", headers=LIST_ONLY)
        assert "Hello" in listing.text
        assert "Hello" in palette.text
        for response in (listing, palette):
            assert 'href="/admin/post/1"' not in response.text
        for path in ("/admin/post/1", "/admin/post/_related/1/tags"):
            assert client.get(path, headers=LIST_ONLY).status_code == 403
            assert client.get(path, headers=STAFF).status_code == 200


@pytest.fixture
def record_permission_app(factory: AppFactory) -> FastAPI:
    async def seed_posts(session: AsyncSession) -> None:
        author = User(email="author@example.com")
        session.add_all(
            [
                Post(title="Draft one", author=author),
                Post(title="Draft two", author=author),
                Post(title="Published", author=author, status=PostStatus.published),
            ]
        )

    def auth(request: Request) -> str:
        return request.headers.get("X-Test-Role", "editor")

    app = factory.app(seed=seed_posts)
    admin = HxAdmin(app, session=factory.get_session, auth=auth)

    @admin.register
    class UserView(ModelView[User]):
        model = User
        form_fields = ("email",)
        form_inlines = ("posts",)

    @admin.register
    class PostView(ModelView[Post]):
        model = Post
        form_fields = ("title", "status", "author")
        list_editable = ("title",)
        import_match_fields = ("id",)
        import_update_columns = ("title",)

        def is_operation_allowed(self, request: Request, operation: ModelOperation) -> bool:
            return request.state.hxadmin_user != "staff" or operation == "view"

        def is_record_operation_allowed(
            self, request: Request, operation: RecordOperation, obj: Post
        ) -> bool:
            return request.state.hxadmin_user == "admin" or (
                obj.status == PostStatus.draft and (operation == "edit" or obj.id == 2)
            )

    return app


def test_record_permissions_on_list_detail_and_direct_requests(
    record_permission_app: FastAPI, make_client: MakeClient
) -> None:
    with make_client(record_permission_app) as client:
        listing = client.get("/admin/post/").text
        assert 'href="/admin/post/3"' in listing
        assert listing.count('hx-get="/admin/post/1/_edit/title?') == 2
        assert "/admin/post/3/_edit/title" not in listing
        for pk, allowed_operations in ((1, {"edit"}), (2, {"edit", "delete"}), (3, set())):
            base = f"/admin/post/{pk}"
            detail = client.get(base)
            assert detail.status_code == 200
            for suffix in ("edit", "delete"):
                assert (f"{base}/{suffix}" in listing) == (suffix in allowed_operations)
                assert (f"{base}/{suffix}" in detail.text) == (suffix in allowed_operations)
        for method, suffix in (
            ("GET", "edit"),
            ("POST", "edit"),
            ("GET", "_edit/title"),
            ("POST", "_edit/title"),
            ("POST", "delete"),
        ):
            assert client.request(method, f"/admin/post/3/{suffix}").status_code == 403
        assert client.get("/admin/post/1/edit", headers=STAFF).status_code == 403
        assert client.post("/admin/post/1/delete").status_code == 403
        assert client.get("/admin/post/3/edit", headers=ADMIN).status_code == 200
        assert client.get("/admin/post/999/edit").status_code == 404
        assert (
            client.post(
                "/admin/post/1/_edit/title", data={"value": "Updated"}, follow_redirects=False
            ).status_code
            == 303
        )
        assert client.post("/admin/post/2/delete", follow_redirects=False).status_code == 303
        assert client.get("/admin/post/2").status_code == 404


def test_record_permission_blocks_inline_child_edit(
    record_permission_app: FastAPI, make_client: MakeClient
) -> None:
    with make_client(record_permission_app) as client:
        url = "/admin/user/1/edit"
        form = client.get(url)
        assert "Published" in form.text
        assert 'value="edit:1"' in form.text
        assert 'value="edit:3"' not in form.text
        forged_marker = "_hx_inline.0." + "1" * 32
        response = client.post(
            url,
            data={
                "email": "changed@example.com",
                forged_marker: "edit:3",
                f"{forged_marker}.title": "Rejected",
            },
        )
        assert response.status_code == 403
        assert "author@example.com" in client.get("/admin/user/1").text
        assert "Published" in client.get("/admin/post/3").text


def test_record_permission_rechecked_on_csv_confirmation(
    record_permission_app: FastAPI, make_client: MakeClient
) -> None:
    with make_client(record_permission_app) as client:
        rejected = preview(client, POST_IMPORT, b"id,title\n3,Rejected\n", update=True)
        assert rejected.status_code == 422
        assert "permission to edit this record" in rejected.text
        assert "Current: Published" not in rejected.text

        accepted = preview(client, POST_IMPORT, b"id,title\n1,First\n2,Second\n", update=True)
        assert accepted.status_code == 200
        published = client.post(
            "/admin/post/2/edit",
            data={"title": "Draft two", "status": "published", "author": "1"},
            follow_redirects=False,
        )
        assert published.status_code == 303
        result = confirm(client, POST_IMPORT, accepted.text, update=True)
        assert result.status_code == 422
        assert "permission to edit this record" in result.text
        assert "No records were updated." in result.text
        assert "Draft one" in client.get("/admin/post/1").text
        assert "Draft two" in client.get("/admin/post/2").text
