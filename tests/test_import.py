import re
from base64 import b64encode
from collections.abc import AsyncIterator, Iterator, Mapping
from datetime import UTC, datetime
from io import BytesIO
from typing import Any, ClassVar, cast
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Select, Table
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from starlette.requests import Request
from xlsxwriter import Workbook

from hxadmin import (
    ExtraField,
    FieldAccess,
    FieldPermission,
    FormError,
    HxAdmin,
    ModelOperation,
    ModelView,
    TableView,
    WriteProposal,
    define_audit_table,
)
from hxadmin.export import xlsx_bytes
from tests.conftest import AppFactory, Base, Group, Post, User, Vote, allow_all
from tests.test_detail import seed

POST_IMPORT = "/admin/post/_import"
USER_IMPORT = "/admin/user/_import"


@pytest.fixture
def audit_table() -> Iterator[Table]:
    table = define_audit_table(Base.metadata)
    yield table
    Base.metadata.remove(table)


def build(
    factory: AppFactory,
    audit_table: Table,
    *,
    match_posts_by_status: bool = False,
    advanced: bool = False,
) -> FastAPI:
    app = factory.app(seed=seed)

    def auth(request: Request) -> str:
        return request.headers.get("X-Actor", "operator")

    admin = HxAdmin(
        app, session=factory.get_session, auth=auth, audit_table=audit_table, audit_actor=str
    )

    @admin.register
    class UserView(ModelView[User]):
        model = User
        import_columns = ("email", "active")
        import_formats = ("csv", "xlsx") if advanced else ("csv",)
        import_upsert = advanced
        import_match_fields = ("email",)
        import_update_columns = ("active",)
        audit_fields = ("email", "active")

        def is_operation_allowed(self, request: Request, operation: ModelOperation) -> bool:
            return operation != "edit" or request.state.hxadmin_user != "reader"

        def get_query(self, request: Request) -> Select[User]:
            stmt = super().get_query(request)
            return stmt.where(User.active.is_(True)) if request.headers.get("X-Scope") else stmt

        async def on_save(
            self, request: Request, session: AsyncSession, obj: User, *, created: bool
        ) -> None:
            if advanced and obj.email == "reject@x.io":
                raise FormError("User rejected by save hook.", field="email")

    @admin.register
    class PostView(ModelView[Post]):
        model = Post
        form_fields = (
            "title",
            "author",
            "status",
            "body",
            "published_at",
            ExtraField("reason", "str", required=True),
        )
        import_columns = (
            ("title", "author", "status", "body", "published_at")
            if advanced
            else ("title", "author", "status", "body")
        )
        import_formats = ("csv", "xlsx") if advanced else ("csv",)
        import_relation_keys: ClassVar[Mapping[str, str]] = {"author": "email"} if advanced else {}
        import_match_fields = ("status",) if match_posts_by_status else ("id",)
        import_update_columns = ("title", "author", "body")
        audit_fields = ("title", "author_id")

        def is_operation_allowed(self, request: Request, operation: ModelOperation) -> bool:
            return operation != "create" or request.state.hxadmin_user != "reader"

        async def on_save(
            self, request: Request, session: AsyncSession, obj: Post, *, created: bool
        ) -> None:
            if obj.title == "Rejected":
                raise FormError("Title rejected by the save hook.", field="title")
            if obj.title == "Early commit":
                await session.commit()
            obj.title = obj.title.upper()

    @admin.register
    class VoteView(ModelView[Vote]):
        model = Vote
        import_match_fields = ("user_id", "post_id")
        import_update_columns = ("value",)

    return app


def preview(client: TestClient, base: str, data: bytes, *, update: bool = False, **headers: str):
    mode = "?update=true" if update else ""
    return client.post(
        f"{base}/upload{mode}", files={"csv": ("records.csv", data)}, headers=headers
    )


def payload(html: str) -> str:
    match = re.search(r'type="hidden" name="csv" value="([^"]+)"', html)
    assert match is not None
    return match[1]


def confirm(client: TestClient, base: str, html: str, *, update: bool = False, **headers: str):
    mode = "?update=true" if update else ""
    return client.post(
        f"{base}/confirm{mode}",
        files={"csv": (None, payload(html))},
        headers=headers,
        follow_redirects=False,
    )


def test_preview_and_commit_with_audit(factory: AppFactory, audit_table: Table) -> None:
    with TestClient(build(factory, audit_table)) as client:
        assert "Import CSV" in client.get("/admin/post/").text
        assert "Download template" in client.get(f"{POST_IMPORT}/upload").text
        template = client.get(f"{POST_IMPORT}/template")
        assert template.content.decode("utf-8-sig") == "title,author,status,body\r\n"
        assert "attachment" in template.headers["content-disposition"]

        response = preview(
            client, POST_IMPORT, b'author,title,body\r\n1,First,"a,b\r\nc"\r\n1,Second,\r\n'
        )
        assert response.status_code == 200
        assert "Import 2 records" in response.text
        assert "First" in response.text
        assert response.headers["cache-control"] == "no-store"
        assert "FIRST" not in client.get("/admin/post/").text
        assert client.get("/admin/post/2").status_code == 404

        result = confirm(client, POST_IMPORT, response.text)
        assert result.status_code == 303
        assert result.headers["location"] == "/admin/post/"
        assert "Imported 2 records." in client.get(result.headers["location"]).text
        assert "FIRST" in client.get("/admin/post/2").text
        assert "SECOND" in client.get("/admin/post/3").text
        history = client.get("/admin/post/_history/2").text
        assert '"FIRST"' in history
        assert "by operator" in history


def test_preview_reports_row_errors_and_limits(factory: AppFactory, audit_table: Table) -> None:
    with TestClient(build(factory, audit_table)) as client:
        invalid = preview(
            client, POST_IMPORT, b"title,author,status\nGood,1,invalid\nMissing,999,draft\nTwo,1\n"
        )
        assert invalid.status_code == 422
        assert "Unknown selection." in invalid.text
        assert "Expected 3 columns." in invalid.text
        assert "published" in invalid.text
        assert f'action="{POST_IMPORT}/confirm"' not in invalid.text
        assert client.get("/admin/post/2").status_code == 404
        for data, message in [
            (b"title,title,author", "duplicate columns"),
            (b"title,author,extra", "unknown columns"),
            (b"title", "Missing required columns"),
            (b'title,author\n"unclosed,1', "could not be read"),
            (b"title,author\n\xff", "UTF-8"),
            (b"title,author\n", "at least one record"),
            (b"title,author\n" + b"Post,1\n" * 501, "up to 500 records"),
            (b"x" * (1024 * 1024 + 4097), "1 MiB or smaller"),
        ]:
            response = preview(client, POST_IMPORT, data)
            assert response.status_code == 422
            assert message in response.text


def test_import_permissions_and_scope_are_checked_again(
    factory: AppFactory, audit_table: Table
) -> None:
    with TestClient(build(factory, audit_table)) as client:
        reader = {"X-Actor": "reader"}
        assert "Import CSV" not in client.get("/admin/post/", headers=reader).text
        for path in ("upload", "template"):
            assert client.get(f"{POST_IMPORT}/{path}", headers=reader).status_code == 403
        data = b"title,author\nFirst,1\nSecond,2\n"
        assert preview(client, POST_IMPORT, data, **reader).status_code == 403
        restricted = preview(client, POST_IMPORT, data, **{"X-Scope": "active"})
        assert restricted.status_code == 422
        assert "Unknown selection." in restricted.text
        accepted = preview(client, POST_IMPORT, data)
        assert confirm(client, POST_IMPORT, accepted.text, **reader).status_code == 403
        response = confirm(client, POST_IMPORT, accepted.text, **{"X-Scope": "active"})
        assert response.status_code == 422
        assert "Unknown selection." in response.text
        assert client.get("/admin/post/2").status_code == 404


def test_conflicts_and_save_hooks_roll_back_batch(factory: AppFactory, audit_table: Table) -> None:
    with TestClient(build(factory, audit_table)) as client:
        users = preview(
            client, USER_IMPORT, b"email,active\nnew@example.com,false\nada@x.io,true\n"
        )
        assert users.status_code == 200
        response = confirm(client, USER_IMPORT, users.text)
        assert response.status_code == 422
        assert "conflicts with existing data" in response.text
        assert client.get("/admin/user/3").status_code == 404

        posts = preview(client, POST_IMPORT, b"title,author\nFirst,1\nRejected,1\n")
        assert posts.status_code == 200
        response = confirm(client, POST_IMPORT, posts.text)
        assert response.status_code == 422
        assert "Title rejected by the save hook." in response.text
        assert client.get("/admin/post/2").status_code == 404

        accepted = preview(client, USER_IMPORT, b"email,active\nnew@example.com,false\n")
        assert confirm(client, USER_IMPORT, accepted.text).status_code == 303
        history = client.get("/admin/user/_history/3").text
        assert "new@example.com" in history
        assert "false" in history


def test_hook_cannot_commit_early(factory: AppFactory, audit_table: Table) -> None:
    with TestClient(build(factory, audit_table)) as client:
        posts = preview(client, POST_IMPORT, b"title,author\nFirst,1\nEarly commit,1\n")
        with pytest.raises(RuntimeError, match="Leave the commit of a CSV import"):
            confirm(client, POST_IMPORT, posts.text)
        assert client.get("/admin/post/2").status_code == 404
        # Syntactically invalid rows must be caught before any save hooks run.
        data = b"title,author,status\nEarly commit,1,draft\nInvalid,1,unknown\n"
        invalid = client.post(
            f"{POST_IMPORT}/confirm", files={"csv": (None, b64encode(data).decode())}
        )
        assert invalid.status_code == 422
        assert client.get("/admin/post/2").status_code == 404


def test_import_configuration_rejects_invalid_columns() -> None:
    class MissingAuthor(ModelView[Post]):
        model = Post
        import_columns = ("title",)

    class ReadonlyColumn(ModelView[Post]):
        model = Post
        import_columns = ("title", "author", "id")

    class Collections(ModelView[Post]):
        model = Post
        import_columns = ("title", "author", "tags")

    with pytest.raises(ValueError, match="must include 'author'"):
        MissingAuthor()
    with pytest.raises(ValueError, match="'id' is not a writable create field"):
        ReadonlyColumn()
    with pytest.raises(ValueError, match="'tags' must be a writable many-to-one relationship"):
        Collections()


def test_csv_update_previews_and_audits_existing_records(
    factory: AppFactory, audit_table: Table
) -> None:
    with TestClient(build(factory, audit_table)) as client:
        assert "Update from CSV" in client.get("/admin/post/").text
        template = client.get(f"{POST_IMPORT}/template?update=true")
        assert template.content.decode("utf-8-sig") == "id,title,author,body\r\n"

        result = preview(client, POST_IMPORT, b"id,title,author\n1,Changed,2\n", update=True)
        assert result.status_code == 200
        assert "Current: Hello" in result.text
        assert "Submitted: Changed" in result.text
        assert "Current: 1" in result.text
        assert "Submitted: 2" in result.text
        assert f'action="{POST_IMPORT}/confirm?update=true"' in result.text
        assert "Hello" in client.get("/admin/post/1").text
        assert confirm(client, POST_IMPORT, result.text, update=True).status_code == 303
        assert "Updated 1 record." in client.get("/admin/post/").text
        assert "CHANGED" in client.get("/admin/post/1").text
        assert client.get("/admin/post/2").status_code == 404

        history = client.get("/admin/post/_history/1").text
        assert '"Hello"' in history
        assert '"CHANGED"' in history
        assert "by operator" in history

        scoped = preview(
            client, POST_IMPORT, b"id,author\n1,1\n", update=True, **{"X-Scope": "active"}
        )
        assert scoped.status_code == 200
        assert "Current: Unavailable" in scoped.text
        assert "Current: 2" not in scoped.text

        votes = "/admin/vote/_import"
        assert client.get(f"{votes}/upload").status_code == 403
        result = preview(client, votes, b"post_id,value,user_id\n1,9,2\n", update=True)
        assert result.status_code == 200
        assert "Current: 5" in result.text
        assert confirm(client, votes, result.text, update=True).status_code == 303
        result = preview(client, votes, b"user_id,post_id,value\n2,1,10\n", update=True)
        assert "Current: 9" in result.text


def test_csv_update_rechecks_edit_permission_and_scope(
    factory: AppFactory, audit_table: Table
) -> None:
    with TestClient(build(factory, audit_table)) as client:
        reader = {"X-Actor": "reader"}
        scope = {"X-Scope": "active"}
        listing = client.get("/admin/user/", headers=reader).text
        assert "Update from CSV" not in listing
        assert "Import CSV" in listing
        for path in ("upload", "template"):
            assert (
                client.get(f"{USER_IMPORT}/{path}?update=true", headers=reader).status_code == 403
            )

        data = b"email,active\nada@x.io,false\nbob@x.io,true\n"
        assert preview(client, USER_IMPORT, data, update=True, **reader).status_code == 403
        restricted = preview(client, USER_IMPORT, data, update=True, **scope)
        assert restricted.status_code == 422
        assert "No accessible record matches this row." in restricted.text
        accepted = preview(client, USER_IMPORT, data, update=True)
        assert accepted.status_code == 200
        assert confirm(client, USER_IMPORT, accepted.text, update=True, **reader).status_code == 403
        rejected = confirm(client, USER_IMPORT, accepted.text, update=True, **scope)
        assert rejected.status_code == 422
        assert "No records were updated." in rejected.text
        # The earlier row was rolled back when the second target failed its scope check.
        assert "Current: true" in preview(client, USER_IMPORT, data, update=True, **scope).text


def test_csv_update_rejects_ambiguous_and_duplicate_matches(
    factory: AppFactory, audit_table: Table
) -> None:
    with TestClient(build(factory, audit_table, match_posts_by_status=True)) as client:
        initial = preview(
            client, POST_IMPORT, b"status,title\ndraft,first\ndraft,second\n", update=True
        )
        assert initial.status_code == 422
        assert "This record is already listed in the CSV." in initial.text

        create = preview(client, POST_IMPORT, b"title,author\nSecond,1\n")
        assert confirm(client, POST_IMPORT, create.text).status_code == 303
        multiple = preview(client, POST_IMPORT, b"status,title\ndraft,first\n", update=True)
        assert multiple.status_code == 422
        assert "More than one record matches this row." in multiple.text
        assert f'action="{POST_IMPORT}/confirm?update=true"' not in multiple.text


def test_csv_update_rolls_back_on_save_hook_error(factory: AppFactory, audit_table: Table) -> None:
    with TestClient(build(factory, audit_table)) as client:
        create = preview(client, POST_IMPORT, b"title,author\nSecond,1\n")
        assert confirm(client, POST_IMPORT, create.text).status_code == 303
        changes = preview(client, POST_IMPORT, b"id,title\n1,First\n2,Rejected\n", update=True)
        assert changes.status_code == 200
        result = confirm(client, POST_IMPORT, changes.text, update=True)
        assert result.status_code == 422
        assert "Title rejected by the save hook." in result.text
        assert "Hello" in client.get("/admin/post/1").text
        assert "FIRST" not in client.get("/admin/post/_history/1").text


def mapped_preview(
    client: TestClient,
    base: str,
    filename: str,
    data: bytes,
    mapping: list[str],
    *,
    mode: str = "",
    headers: dict[str, str] | None = None,
):
    upload = client.post(
        f"{base}/upload{mode}",
        files={"csv": (filename, data), "map_columns": (None, "1")},
        headers=headers,
    )
    assert upload.status_code == 200
    assert "Map uploaded columns" in upload.text
    return client.post(
        f"{base}/map{mode}",
        files=[
            ("csv", (None, payload(upload.text))),
            *(("mapping", (None, name)) for name in mapping),
        ],
        headers=headers,
    )


def confirm_mapped(
    client: TestClient,
    base: str,
    html: str,
    *,
    mode: str = "",
    headers: dict[str, str] | None = None,
):
    mapping = re.findall(r'type="hidden" name="mapping" value="([^"]*)"', html)
    return client.post(
        f"{base}/confirm{mode}",
        files=[("csv", (None, payload(html))), *(("mapping", (None, name)) for name in mapping)],
        headers=headers,
        follow_redirects=False,
    )


def test_mapped_excel_create_and_natural_keys(factory: AppFactory, audit_table: Table) -> None:
    with TestClient(build(factory, audit_table, advanced=True)) as client:
        assert "Import data" in client.get("/admin/post/").text
        form = client.get(f"{POST_IMPORT}/upload").text
        assert ".xlsx" in form
        assert "author: look up by email" in form
        template = client.get(f"{POST_IMPORT}/template?format=xlsx")
        assert template.status_code == 200
        assert template.content.startswith(b"PK")
        data = xlsx_bytes(
            "Posts",
            ["Headline", "Writer email", "Published", "Unused"],
            [
                ["New article", "ada@x.io", datetime(2026, 3, 4, 12, 30, tzinfo=UTC), "ignore me"],
                ["Second article", "bob@x.io", None, "ignore this too"],
            ],
        )
        mapping = ["title", "author", "published_at", ""]
        result = mapped_preview(client, POST_IMPORT, "posts.xlsx", data, mapping)
        assert result.status_code == 200
        assert "New article" in result.text
        assert "2026-03-04 12:30:00" in result.text
        assert "ignore me" not in result.text
        assert client.get("/admin/post/2").status_code == 404
        denied = confirm_mapped(client, POST_IMPORT, result.text, headers={"X-Scope": "active"})
        assert denied.status_code == 422
        assert "No unique accessible related record" in denied.text
        assert client.get("/admin/post/2").status_code == 404
        assert confirm_mapped(client, POST_IMPORT, result.text).status_code == 303
        assert "NEW ARTICLE" in client.get("/admin/post/2").text
        assert "SECOND ARTICLE" in client.get("/admin/post/3").text
        assert '"NEW ARTICLE"' in client.get("/admin/post/_history/2").text
        update = xlsx_bytes("Posts", ["Record", "Writer"], [[2, "bob@x.io"]])
        result = mapped_preview(
            client, POST_IMPORT, "updates.xlsx", update, ["id", "author"], mode="?update=true"
        )
        assert result.status_code == 200
        assert "Current: 1" in result.text
        assert "Submitted: bob@x.io" in result.text
        assert (
            confirm_mapped(client, POST_IMPORT, result.text, mode="?update=true").status_code == 303
        )
        assert "bob@x.io" in client.get("/admin/post/2").text
        duplicates = xlsx_bytes("Posts", ["id", "title"], [[2, "First"], [2, "Second"]])
        result = client.post(
            f"{POST_IMPORT}/upload?update=true", files={"csv": ("posts.xlsx", duplicates)}
        )
        assert result.status_code == 422
        assert "This record is already listed in the file." in result.text


def test_mapping_and_excel_validation_errors(factory: AppFactory, audit_table: Table) -> None:
    with TestClient(build(factory, audit_table, advanced=True)) as client:
        data = b"Headline,Writer,Extra\nNew,ada@x.io,ignored\n"
        for mapping, message in [
            (["title", "title", ""], "Map each field at most once"),
            (["title", "", ""], "Missing required columns"),
            (["title", "author", "id"], "unknown columns"),
            (["title", "author"], "Map each uploaded column"),
        ]:
            result = mapped_preview(client, POST_IMPORT, "posts.csv", data, mapping)
            assert result.status_code == 422
            assert message in result.text
        valid = mapped_preview(client, POST_IMPORT, "posts.csv", data, ["title", "author", ""])
        assert valid.status_code == 200
        assert (
            confirm_mapped(
                client, POST_IMPORT, valid.text, headers={"X-Actor": "reader"}
            ).status_code
            == 403
        )
        forged = client.post(
            f"{POST_IMPORT}/confirm",
            files=[
                ("csv", (None, payload(valid.text))),
                ("mapping", (None, "title")),
                ("mapping", (None, "author")),
                ("mapping", (None, "id")),
            ],
        )
        assert forged.status_code == 422
        assert client.get("/admin/post/2").status_code == 404

        buffer = BytesIO()
        workbook = Workbook(buffer, {"in_memory": True})
        sheet = workbook.add_worksheet()
        sheet.write_row(0, 0, ["title", "author"])
        sheet.write_formula(1, 0, "=1+1")
        sheet.write_string(1, 1, "ada@x.io")
        workbook.close()
        result = client.post(
            f"{POST_IMPORT}/upload", files={"csv": ("posts.xlsx", buffer.getvalue())}
        )
        assert result.status_code == 422
        assert "Excel formula or error" in result.text
        invalid = client.post(
            f"{POST_IMPORT}/upload", files={"csv": ("broken.xlsx", b"not a workbook")}
        )
        assert invalid.status_code == 422
        assert "workbook could not be read" in invalid.text
        oversized = xlsx_bytes("Posts", ["title", "author"], [["Article", "ada@x.io"]] * 501)
        result = client.post(f"{POST_IMPORT}/upload", files={"csv": ("posts.xlsx", oversized)})
        assert result.status_code == 422
        assert "up to 500 records" in result.text
        expanded = BytesIO()
        with ZipFile(expanded, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("xl/sharedStrings.xml", b"x" * (17 * 1024 * 1024))
        result = client.post(
            f"{POST_IMPORT}/upload", files={"csv": ("posts.xlsx", expanded.getvalue())}
        )
        assert result.status_code == 422
        assert "workbook is too large" in result.text


def test_combined_import_rechecks_scope_and_rolls_back(
    factory: AppFactory, audit_table: Table
) -> None:
    with TestClient(build(factory, audit_table, advanced=True)) as client:
        mode = "?upsert=true"
        assert "Create or update" in client.get("/admin/user/").text
        assert (
            client.get(f"{USER_IMPORT}/template{mode}").content.decode("utf-8-sig")
            == "email,active\r\n"
        )
        data = xlsx_bytes(
            "Users", ["Email address", "Enabled"], [["ada@x.io", False], ["new@x.io", True]]
        )
        accepted = mapped_preview(
            client, USER_IMPORT, "users.xlsx", data, ["email", "active"], mode=mode
        )
        assert accepted.status_code == 200
        assert "Current: true" in accepted.text
        assert ">Update</td>" in accepted.text
        assert ">Create</td>" in accepted.text
        assert (
            confirm_mapped(
                client, USER_IMPORT, accepted.text, mode=mode, headers={"X-Actor": "reader"}
            ).status_code
            == 403
        )
        assert confirm_mapped(client, USER_IMPORT, accepted.text, mode=mode).status_code == 303
        assert "new@x.io" in client.get("/admin/user/3").text
        assert "<span>false</span>" in client.get("/admin/user/_history/1").text
        assert '"new@x.io"' in client.get("/admin/user/_history/3").text
        scoped = client.post(
            f"{USER_IMPORT}/upload{mode}",
            files={"csv": ("users.csv", b"email,active\nbob@x.io,true\n")},
        )
        assert scoped.status_code == 200
        denied = confirm_mapped(
            client, USER_IMPORT, scoped.text, mode=mode, headers={"X-Scope": "active"}
        )
        assert denied.status_code == 422
        assert "No accessible record matches" in denied.text
        assert client.get("/admin/user/4").status_code == 404
        for content, message in [
            (b"email,active\nbob@x.io,true\n", "No accessible record matches"),
            (b"email,active\nnew2@x.io,true\nnew2@x.io,false\n", "match key is already listed"),
        ]:
            result = client.post(
                f"{USER_IMPORT}/upload{mode}",
                files={"csv": ("users.csv", content)},
                headers={"X-Scope": "active"},
            )
            assert result.status_code == 422
            assert message in result.text
        rejected = client.post(
            f"{USER_IMPORT}/upload{mode}",
            files={"csv": ("users.csv", b"email,active\nnew@x.io,false\nreject@x.io,true\n")},
        )
        assert rejected.status_code == 200
        assert (
            "User rejected by save hook"
            in confirm_mapped(client, USER_IMPORT, rejected.text, mode=mode).text
        )
        assert client.get("/admin/user/4").status_code == 404
        unchanged = client.post(
            f"{USER_IMPORT}/upload{mode}",
            files={"csv": ("users.csv", b"email,active\nnew@x.io,true\n")},
        )
        assert "Current: true" in unchanged.text


def test_core_advanced_import(factory: AppFactory, audit_table: Table) -> None:
    app = factory.app(seed=seed)
    users = cast(Table, User.__table__)
    posts = cast(Table, Post.__table__)

    async def connection() -> AsyncIterator[AsyncConnection]:
        async with factory.engine.connect() as conn:
            yield conn

    def auth(request: Request) -> str:
        return request.headers.get("X-Actor", "operator")

    admin = HxAdmin(app, connection=connection, auth=auth, audit_table=audit_table, audit_actor=str)

    @admin.register
    class Users(TableView):
        table = users
        import_formats = ("csv", "xlsx")
        import_columns = ("email", "active")
        import_match_fields = ("email",)
        import_update_columns = ("active",)
        import_upsert = True
        audit_fields = ("email", "active")

        def get_query(self, request: Request) -> Select[Any]:
            stmt = super().get_query(request)
            return stmt.where(users.c.active.is_(True)) if request.headers.get("X-Scope") else stmt

        def validate_write(self, request: Request, obj: Any, proposal: WriteProposal) -> None:
            if request.headers.get("X-Reject") and proposal.values.get("email") == "new@x.io":
                raise FormError("Blocked user.", field="email")

    @admin.register
    class Posts(TableView):
        table = posts
        import_formats = ("csv", "xlsx")
        import_columns = ("title", "author_id", "published_at")
        import_relation_keys: ClassVar[Mapping[str, str]] = {"author_id": "email"}
        audit_fields = ("title", "author_id")

    with TestClient(app) as client:
        mode = "?upsert=true"
        base = "/admin/users/_import"
        data = xlsx_bytes("Users", ["Email", "Active"], [["ada@x.io", False], ["new@x.io", True]])
        result = mapped_preview(client, base, "users.xlsx", data, ["email", "active"], mode=mode)
        assert result.status_code == 200
        denied = confirm_mapped(client, base, result.text, mode=mode, headers={"X-Reject": "1"})
        assert denied.status_code == 422
        assert "Blocked user." in denied.text
        assert "No changes recorded" in client.get("/admin/users/_history/1").text
        assert client.get("/admin/users/3").status_code == 404
        assert confirm_mapped(client, base, result.text, mode=mode).status_code == 303
        base = "/admin/posts/_import"
        result = mapped_preview(
            client,
            base,
            "posts.csv",
            b"Article,Writer\nCore article,new@x.io\n",
            ["title", "author_id"],
        )
        assert result.status_code == 200
        assert confirm_mapped(client, base, result.text).status_code == 303
        assert "Core article" in client.get("/admin/posts/2").text
        assert "Core article" in client.get("/admin/posts/_history/2").text
        invalid = preview(
            client, base, b"title,author_id\nDenied,bob@x.io\n", **{"X-Scope": "active"}
        )
        assert invalid.status_code == 422
        assert "No unique accessible related record" in invalid.text


@pytest.mark.parametrize("hide_key", [False, True])
def test_natural_key_lookup_rejects_ambiguous_or_hidden_columns(
    factory: AppFactory, hide_key: bool
) -> None:
    async def seed_groups(session: AsyncSession) -> None:
        await seed(session)
        session.add(Group(name="unique" if hide_key else "staff"))

    app = factory.app(seed=seed_groups)
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all)

    @admin.register
    class Groups(ModelView[Group]):
        model = Group
        field_permissions: ClassVar[Mapping[str, FieldPermission[Group]]] = (
            {"name": FieldAccess.HIDDEN} if hide_key else {}
        )

    @admin.register
    class Users(ModelView[User]):
        model = User
        import_columns = ("email", "group")
        import_relation_keys: ClassVar[Mapping[str, str]] = {"group": "name"}

    with TestClient(app) as client:
        key = "unique" if hide_key else "staff"
        data = f"email,group\nnew@x.io,{key}\n".encode()
        result = preview(client, USER_IMPORT, data)
        assert result.status_code == 422
        assert "No unique accessible related record" in result.text
        assert client.get("/admin/user/3").status_code == 404


def test_advanced_import_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    class InvalidRelatedKey(ModelView[Post]):
        model = Post
        import_columns = ("title", "author")
        import_relation_keys: ClassVar[Mapping[str, str]] = {"author": "made_up"}

    class InvalidUpsert(ModelView[Post]):
        model = Post
        import_columns = ("title", "author")
        import_match_fields = ("id",)
        import_update_columns = ("title",)
        import_upsert = True

    class ExcelUsers(ModelView[User]):
        model = User
        import_columns = ("email",)
        import_formats = ("csv", "xlsx")

    with pytest.raises(ValueError, match="supported related key column"):
        InvalidRelatedKey()
    with pytest.raises(ValueError, match="writable create match columns"):
        InvalidUpsert()
    monkeypatch.setattr("hxadmin.import_files.find_spec", lambda _: None)
    with pytest.raises(ImportError, match=r"hxadmin\[xlsx\]"):
        ExcelUsers()
