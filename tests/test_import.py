import re
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Select, Table
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from hxadmin import ExtraField, FormError, HxAdmin, ModelOperation, ModelView, define_audit_table
from tests.conftest import AppFactory, Base, Post, User, Vote
from tests.test_detail import seed

POST_IMPORT = "/admin/post/_import"
USER_IMPORT = "/admin/user/_import"


@pytest.fixture
def audit_table() -> Iterator[Table]:
    table = define_audit_table(Base.metadata)
    yield table
    Base.metadata.remove(table)


def build(
    factory: AppFactory, audit_table: Table, *, match_posts_by_status: bool = False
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
        import_match_fields = ("email",)
        import_update_columns = ("active",)
        audit_fields = ("email", "active")

        def is_operation_allowed(self, request: Request, operation: ModelOperation) -> bool:
            return operation != "edit" or request.state.hxadmin_user != "reader"

        def get_query(self, request: Request) -> Select[User]:
            stmt = super().get_query(request)
            return stmt.where(User.active.is_(True)) if request.headers.get("X-Scope") else stmt

    @admin.register
    class PostView(ModelView[Post]):
        model = Post
        form_fields = (
            "title",
            "author",
            "status",
            "body",
            ExtraField("reason", "str", required=True),
        )
        import_columns = ("title", "author", "status", "body")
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
