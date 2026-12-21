import csv
import io
import re
from base64 import b64encode
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from starlette.requests import Request

from hxadmin import (
    ExtraField,
    FieldAccess,
    FieldOperation,
    FieldPermission,
    FileField,
    HxAdmin,
    LocalFileStorage,
    ModelView,
    TableView,
    WriteProposal,
    define_approval_table,
    define_audit_table,
)
from tests.conftest import AppFactory, Base, Invoice, Post, PostStatus, User, invoices
from tests.html import tag
from tests.test_core_tables import baseline
from tests.test_import import POST_IMPORT, confirm, preview
from tests.test_inlines import marker
from tests.test_uploads import Document

ADMIN = {"X-Role": "admin"}


def role(request: Request) -> str:
    return request.headers.get("X-Role", "editor")


def confidential(request: Request, operation: FieldOperation, obj: Post | None) -> FieldAccess:
    if request.state.hxadmin_user == "admin" or (
        request.state.hxadmin_user == "auditor"
        and obj is not None
        and obj.status == PostStatus.draft
    ):
        return FieldAccess.EDITABLE
    return FieldAccess.HIDDEN


def score_access(request: Request, operation: FieldOperation, obj: Post | None) -> FieldAccess:
    if (
        request.state.hxadmin_user != "admin"
        and obj is not None
        and obj.status == PostStatus.published
    ):
        return FieldAccess.READ_ONLY
    return FieldAccess.EDITABLE


def author_access(request: Request, operation: FieldOperation, obj: Post | None) -> FieldAccess:
    if operation == "edit" and request.state.hxadmin_user != "admin":
        return FieldAccess.READ_ONLY
    return FieldAccess.EDITABLE


@pytest.fixture
def permission_client(factory: AppFactory) -> Iterator[TestClient]:
    async def seed(session: AsyncSession) -> None:
        author = User(email="author@example.com")
        other = User(email="other@example.com")
        session.add_all(
            [
                Post(title="Draft", body="private draft", score=12, author=author),
                Post(
                    title="Published",
                    body="private published",
                    score=34,
                    author=author,
                    status=PostStatus.published,
                ),
                Post(title="Open", score=56, author=other),
            ]
        )

    audit_table = define_audit_table(Base.metadata)
    app = factory.app(seed=seed)
    admin = HxAdmin(
        app, session=factory.get_session, auth=role, audit_table=audit_table, audit_actor=str
    )

    @admin.register
    class UserView(ModelView[User]):
        model = User
        form_fields = ("email",)
        form_inlines = ("posts",)
        related_create = ("posts",)
        field_permissions: ClassVar[Mapping[str, FieldPermission[User]]] = {
            "posts": lambda request, operation, obj: (
                FieldAccess.HIDDEN
                if request.state.hxadmin_user == "limited"
                else FieldAccess.EDITABLE
            ),
        }

    @admin.register
    class DirectUserView(ModelView[User]):
        model = User
        identity = "direct-user"
        form_fields = ("email", "posts")

    @admin.register
    class PostView(ModelView[Post]):
        model = Post
        list_columns = ("title", "body", "score", "status")
        form_fields = (
            "title",
            "body",
            "score",
            "status",
            "author",
            ExtraField("reason", "str", required=True),
        )
        field_permissions: ClassVar[Mapping[str, FieldPermission[Post]]] = {
            "body": confidential,
            "score": {"edit": score_access},
            "author": {"edit": author_access},
            "reason": FieldAccess.HIDDEN,
        }
        list_editable = ("title", "score")
        searchable = ("title", "body")
        list_filters = ("body",)
        export_formats = ("csv", "xlsx")
        import_columns = ("title", "body", "score", "status", "author")
        import_match_fields = ("id",)
        import_update_columns = ("title", "score", "body")
        audit_fields = ("body", "score")

        def validate_write(
            self, request: Request, obj: Post | None, proposal: WriteProposal
        ) -> None:
            assert "reason" not in proposal.extra
            if request.state.hxadmin_user != "admin":
                assert "body" not in proposal.values
                if obj is not None and obj.status == PostStatus.published:
                    assert "score" not in proposal.values

    try:
        with TestClient(app) as client:
            yield client
    finally:
        Base.metadata.remove(audit_table)


def test_visibility_list_detail_search_and_export(permission_client: TestClient) -> None:
    client = permission_client
    for url in ("/admin/post/", "/admin/post/1", "/admin/post/2", "/admin/post/1/edit"):
        response = client.get(url)
        assert response.status_code == 200
        assert "private draft" not in response.text
        assert "private published" not in response.text
    assert "private draft" in client.get("/admin/post/1", headers=ADMIN).text
    assert "private draft" in client.get("/admin/post/", headers=ADMIN).text
    listing = client.get("/admin/post/").text
    assert "/admin/post/1/_edit/score?" in listing
    assert "/admin/post/2/_edit/score" not in listing
    assert "sort=body" not in listing
    # Hidden fields cannot be used as a search oracle or in an advanced filter.
    assert "Draft" not in client.get("/admin/post/?q=private").text
    assert "private draft" not in client.get("/admin/_palette?q=private").text
    assert "Draft" in client.get("/admin/post/?f.body=private").text
    for url in ("/admin/post/_export/csv", "/admin/post/_export/csv?pks=2"):
        response = client.get(url)
        assert response.status_code == 200
        records = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
        assert records
        assert all("Body" not in record for record in records)
    assert b"private draft" in client.get("/admin/post/_export/csv", headers=ADMIN).content
    with ZipFile(io.BytesIO(client.get("/admin/post/_export/xlsx").content)) as archive:
        xml = b"".join(archive.read(name) for name in archive.namelist() if name.endswith(".xml"))
        assert b"private draft" not in xml
        assert b"private published" not in xml
    mixed_role = {"X-Role": "auditor"}
    listing = client.get("/admin/post/", headers=mixed_role).text
    assert "private draft" in listing
    assert "private published" not in listing
    data = client.get("/admin/post/_export/csv", headers=mixed_role).content.decode("utf-8-sig")
    records = {row["Title"]: row for row in csv.DictReader(io.StringIO(data))}
    assert records["Draft"]["Body"] == "private draft"
    assert records["Published"]["Body"] == ""
    # Edit-only rules preserve query operations for readable columns.
    assert "sort=score" in client.get("/admin/post/").text


def test_forged_forms_inline_edits_and_lookup(permission_client: TestClient) -> None:
    client = permission_client
    form = client.get("/admin/post/2/edit").text
    assert 'name="body"' not in form
    assert 'name="reason"' not in form
    assert 'name="score"' in form
    assert "readonly" in form
    assert 'name="author"' not in form
    assert client.get("/admin/post/_lookup/author?record_pk=2").status_code == 403
    assert client.get("/admin/post/_lookup/author?record_pk=2", headers=ADMIN).status_code == 200
    assert client.post("/admin/post/2/_edit/score", data={"value": "100"}).status_code == 403
    assert client.get("/admin/post/2/_edit/score").status_code == 403
    response = client.post(
        "/admin/post/2/edit",
        data={
            "title": "Edited",
            "body": "forged",
            "score": "not a number",
            "status": "published",
            "author": "2",
            "author_id": "2",
            "reason": "forged",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    detail = client.get("/admin/post/2", headers=ADMIN).text
    assert "Edited" in detail
    assert "private published" in detail
    assert ">34.0<" in detail
    assert "author@example.com" in detail
    assert "other@example.com" not in detail
    assert "forged" not in detail
    response = client.post(
        "/admin/post/new",
        data={
            "title": "Created",
            "body": "forged",
            "score": "9",
            "status": "draft",
            "author": "1",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "forged" not in client.get(response.headers["Location"], headers=ADMIN).text
    # One per-row schema for editable and read-only score fields in the same inline group.
    form = client.get("/admin/user/1/edit").text
    draft, published = marker(form, "edit:1"), marker(form, "edit:2")
    response = client.post(
        "/admin/user/1/edit",
        data={
            "email": "author@example.com",
            draft: "edit:1",
            f"{draft}.title": "Draft changed",
            f"{draft}.score": "23",
            f"{draft}.status": "draft",
            published: "edit:2",
            f"{published}.title": "Published changed",
            f"{published}.score": "invalid",
            f"{published}.status": "published",
            f"{published}.body": "forged",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert ">23.0<" in client.get("/admin/post/1", headers=ADMIN).text
    assert ">34.0<" in client.get("/admin/post/2", headers=ADMIN).text


def test_import_rechecks_permissions_and_rolls_back_batch(permission_client: TestClient) -> None:
    client = permission_client
    assert "body" not in client.get(f"{POST_IMPORT}/template").text
    denied = preview(client, POST_IMPORT, b"title,body,author\nNew,forged,1\n")
    assert denied.status_code == 422
    denied = preview(client, POST_IMPORT, b"id,body\n2,forged\n", update=True)
    assert denied.status_code == 422
    assert "private published" not in denied.text
    allowed = preview(client, POST_IMPORT, b"id,score\n1,55\n", update=True)
    assert allowed.status_code == 200
    # Record becomes read-only between preview and confirmation.
    saved = client.post(
        "/admin/post/1/edit",
        data={
            "title": "Draft",
            "body": "private draft",
            "score": "12",
            "status": "published",
            "author": "1",
        },
        headers=ADMIN,
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert confirm(client, POST_IMPORT, allowed.text, update=True).status_code == 422
    # A forged confirmation cannot bypass per-row authorization.
    payload = b64encode(b"id,title,score\n3,forged,99\n2,forged,99\n").decode()
    denied = client.post(f"{POST_IMPORT}/confirm?update=true", files={"csv": (None, payload)})
    assert denied.status_code == 422
    assert "forged" not in client.get("/admin/post/3", headers=ADMIN).text
    assert ">56.0<" in client.get("/admin/post/3", headers=ADMIN).text
    assert ">12.0<" in client.get("/admin/post/1", headers=ADMIN).text
    # Audit history is filtered using the current reader's field permissions.
    update = preview(client, POST_IMPORT, b"id,body\n1,new private body\n", update=True, **ADMIN)
    assert update.status_code == 200
    assert confirm(client, POST_IMPORT, update.text, update=True, **ADMIN).status_code == 303
    assert "new private body" not in client.get("/admin/post/_history/1").text
    assert "new private body" in client.get("/admin/post/_history/1", headers=ADMIN).text


@dataclass(frozen=True)
class InvoiceRecord:
    customer: str
    total: int
    paid: bool


def total_access(
    request: Request, operation: FieldOperation, obj: InvoiceRecord | None
) -> FieldAccess:
    if request.state.hxadmin_user == "admin":
        return FieldAccess.EDITABLE
    return FieldAccess.READ_ONLY if obj is not None and obj.paid else FieldAccess.EDITABLE


def test_table_view_uses_mapped_record_and_rechecks_permissions(factory: AppFactory) -> None:
    async def seed(session: AsyncSession) -> None:
        session.add_all(
            [
                Invoice(customer="Locked", total=123, paid=True),
                Invoice(customer="Open", total=45, paid=False),
            ]
        )

    async def connection() -> AsyncIterator[AsyncConnection]:
        async with factory.engine.connect() as conn:
            yield conn

    app = factory.app(seed=seed)
    admin = HxAdmin(app, connection=connection, auth=role)

    @admin.register
    class InvoiceView(TableView[InvoiceRecord]):
        table = invoices
        list_editable = ("total",)
        field_permissions: ClassVar[Mapping[str, FieldPermission[InvoiceRecord]]] = {
            "total": total_access,
            "paid": FieldAccess.READ_ONLY,
            "customer": lambda request, operation, obj: (
                FieldAccess.HIDDEN
                if request.state.hxadmin_user == "auditor"
                else FieldAccess.EDITABLE
            ),
        }
        export_formats = ("csv",)
        import_match_fields = ("id",)
        import_update_columns = ("total",)

        def map_row(self, row: Mapping[str, object]) -> InvoiceRecord:
            return InvoiceRecord(str(row["customer"]), int(str(row["total"])), bool(row["paid"]))

    with TestClient(app) as client:
        form = client.get("/admin/invoices/1/edit")
        assert form.status_code == 200
        assert client.get("/admin/invoices/1/_edit/total").status_code == 403
        saved = client.post(
            "/admin/invoices/1/edit",
            data={
                "customer": "Renamed",
                "total": "invalid",
                "paid": "",
                "_hx_edit_baseline": baseline(form.text),
            },
            follow_redirects=False,
        )
        assert saved.status_code == 303
        detail = client.get("/admin/invoices/1").text
        assert "Renamed" in detail
        assert ">123<" in detail
        assert (
            client.get(
                "/admin/invoices/1/_edit/total", headers=ADMIN, follow_redirects=False
            ).status_code
            == 303
        )
        denied = preview(client, "/admin/invoices/_import", b"id,total\n2,70\n1,99\n", update=True)
        assert denied.status_code == 422
        assert ">45<" in client.get("/admin/invoices/2").text
        hidden = {"X-Role": "auditor"}
        assert "Renamed" not in client.get("/admin/invoices/", headers=hidden).text
        assert "Renamed" not in client.get("/admin/invoices/1/edit", headers=hidden).text
        assert "Renamed" not in client.get("/admin/invoices/_export/csv", headers=hidden).text
        created = client.post(
            "/admin/invoices/new",
            data={"customer": "Created", "total": "22", "paid": "on"},
            follow_redirects=False,
        )
        assert created.status_code == 303
        form = client.get("/admin/invoices/3/edit").text
        assert 'name="paid"' in form
        assert "checked" not in tag(form, 'name="paid"')


def test_inverse_collection_cannot_change_a_protected_child_foreign_key(
    permission_client: TestClient,
) -> None:
    client = permission_client
    response = client.post(
        "/admin/direct-user/2/edit",
        data={
            "email": "other@example.com",
            "posts": ["1", "3"],
        },
    )
    assert response.status_code == 422
    assert "permission to change this related field" in response.text
    assert "author@example.com" in client.get("/admin/post/1", headers=ADMIN).text


def test_hidden_parent_relationship_blocks_related_and_inline_endpoints(
    permission_client: TestClient,
) -> None:
    client = permission_client
    headers = {"X-Role": "limited"}
    assert "/_related/1/posts" not in client.get("/admin/user/1", headers=headers).text
    assert client.get("/admin/user/_related/1/posts", headers=headers).status_code == 403
    assert client.get("/admin/user/_related/1/posts/new", headers=headers).status_code == 403
    assert (
        client.get("/admin/user/_inline/posts/new?record_pk=1", headers=headers).status_code == 403
    )
    form = client.get("/admin/user/1/edit", headers=headers).text
    assert "_hx_inline" not in form
    draft = marker(client.get("/admin/user/1/edit").text, "edit:1")
    response = client.post(
        "/admin/user/1/edit",
        headers=headers,
        data={
            "email": "author@example.com",
            draft: "edit:1",
            f"{draft}.title": "Forged",
        },
    )
    assert response.status_code == 403
    assert "Forged" not in client.get("/admin/post/1").text


def test_hidden_and_readonly_files_enforce_download_and_upload_permissions(
    factory: AppFactory, tmp_path: Path
) -> None:
    storage = LocalFileStorage(tmp_path)
    app = factory.app()
    admin = HxAdmin(app, session=factory.get_session, auth=role)

    def attachment_access(
        request: Request, operation: FieldOperation, obj: Document | None
    ) -> FieldAccess:
        return {"admin": FieldAccess.EDITABLE, "reader": FieldAccess.READ_ONLY}.get(
            request.state.hxadmin_user, FieldAccess.HIDDEN
        )

    @admin.register
    class DocumentView(ModelView[Document]):
        model = Document
        form_fields = ("title", FileField("attachment", storage))
        field_permissions: ClassVar[Mapping[str, FieldPermission[Document]]] = {
            "attachment": attachment_access
        }

    with TestClient(app) as client:
        created = client.post(
            "/admin/document/new",
            headers=ADMIN,
            data={"title": "Document"},
            files={"attachment": ("secret.txt", b"secret content")},
            follow_redirects=False,
        )
        assert created.status_code == 303
        edit = "/admin/document/1/edit"
        download = "/admin/document/1/_file/attachment"
        assert "secret.txt" not in client.get(edit).text
        assert client.get(download).status_code == 403
        reader = {"X-Role": "reader"}
        form = client.get(edit, headers=reader).text
        assert "secret.txt" in form
        assert 'name="attachment"' not in form
        assert client.get(download, headers=reader).content == b"secret content"
        for headers in ({}, reader):
            saved = client.post(
                edit,
                headers=headers,
                data={"title": "Edited", "_hx_remove.attachment": "on"},
                files={"attachment": ("forged.txt", b"forged")},
                follow_redirects=False,
            )
            assert saved.status_code == 303
            assert client.get(download, headers=ADMIN).content == b"secret content"
        assert [file.name for file in tmp_path.glob("*/*")] == ["secret.txt"]


def test_approval_permissions_rechecked_when_applying(factory: AppFactory) -> None:
    async def seed(session: AsyncSession) -> None:
        session.add(Post(title="Original", score=5, author=User(email="owner@example.com")))

    audit = define_audit_table(Base.metadata)
    approvals = define_approval_table(Base.metadata)
    app = factory.app(seed=seed)
    admin = HxAdmin(
        app,
        session=factory.get_session,
        auth=role,
        audit_table=audit,
        audit_actor=str,
        approval_table=approvals,
    )

    def approval_access(
        request: Request, operation: FieldOperation, obj: Post | None
    ) -> FieldAccess:
        if request.headers.get("X-Field") == "hidden":
            return FieldAccess.HIDDEN
        if request.headers.get("X-Field") == "readonly":
            return FieldAccess.READ_ONLY
        return FieldAccess.EDITABLE

    @admin.register
    class PostView(ModelView[Post]):
        model = Post
        audit_fields = ("score",)
        approval_fields = ("score",)
        field_permissions: ClassVar[Mapping[str, FieldPermission[Post]]] = {
            "score": approval_access
        }

        def is_approval_allowed(self, request: Request, obj: Post) -> bool:
            return request.state.hxadmin_user == "reviewer"

    try:
        with TestClient(app) as client:
            url = "/admin/post/1/_request-change"
            form = client.get(url)
            match = re.search(r'name="_baseline" value="([^"]+)"', form.text)
            assert match is not None
            submitted = client.post(
                url,
                data={"score": "10", "_reason": "Update", "_baseline": match[1]},
                follow_redirects=False,
            )
            assert submitted.status_code == 303
            review_url = submitted.headers["Location"]
            hidden = {"X-Role": "reviewer", "X-Field": "hidden"}
            readonly = {"X-Role": "reviewer", "X-Field": "readonly"}
            assert client.get(url, headers=hidden).status_code == 403
            assert client.get(review_url, headers=hidden).status_code == 403
            assert review_url not in client.get("/admin/post/_approvals/queue", headers=hidden).text
            assert "Approve and apply" not in client.get(review_url, headers=readonly).text
            assert client.post(f"{review_url}/approved", headers=readonly).status_code == 403
            assert ">5.0<" in client.get("/admin/post/1").text
            assert (
                client.post(
                    f"{review_url}/approved", headers={"X-Role": "reviewer"}, follow_redirects=False
                ).status_code
                == 303
            )
            assert ">10.0<" in client.get("/admin/post/1").text
    finally:
        Base.metadata.remove(approvals)
        Base.metadata.remove(audit)


def test_unknown_field_permission_is_rejected() -> None:
    class InvalidView(ModelView[Post]):
        model = Post
        field_permissions = {"missing": FieldAccess.HIDDEN}  # noqa: RUF012

    with pytest.raises(ValueError, match="invalid field permission"):
        InvalidView()
