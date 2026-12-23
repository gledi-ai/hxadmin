from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from hxadmin import (
    ExtraField,
    FileField,
    FormError,
    HxAdmin,
    LocalFileStorage,
    ModelView,
    define_audit_table,
)
from tests.conftest import AppFactory, Base, Invoice, Post, PostStatus, User, allow_all
from tests.test_detail import seed
from tests.test_import import confirm, preview
from tests.test_inlines import marker
from tests.test_uploads import Document, Folder

if TYPE_CHECKING:
    from hxadmin import WriteProposal


POST_IMPORT = "/admin/post/_import"
HX = {"HX-Request": "true"}


@dataclass
class PolicyCalls:
    proposals: list[tuple[PostStatus | None, WriteProposal]] = field(default_factory=list)
    parents: list[tuple[str, int | None, Mapping[str, object]]] = field(default_factory=list)
    saves: list[str] = field(default_factory=list)


@pytest.fixture
def policy_admin(factory: AppFactory) -> Iterator[tuple[TestClient, PolicyCalls]]:
    async def seed_rows(session: AsyncSession) -> None:
        await seed(session)
        await session.flush()
        session.add_all(
            [Post(title="Second post", author_id=1), Invoice(customer="Acme", total=100)]
        )

    audit_table = define_audit_table(Base.metadata)
    app = factory.app(seed=seed_rows)
    calls = PolicyCalls()
    admin = HxAdmin(
        app,
        session=factory.get_session,
        auth=allow_all,
        audit_table=audit_table,
        audit_actor=lambda user: user["name"],
    )

    @admin.register
    class UserView(ModelView[User]):
        model = User
        related_create = ("posts",)

    @admin.register
    class PostView(ModelView[Post]):
        model = Post
        form_fields = (
            "title",
            "author",
            "status",
            "body",
            "published_at",
            "tags",
            ExtraField("reason", "str"),
        )
        list_editable = ("status",)
        import_columns = ("title", "author", "status", "body")
        import_match_fields = ("id",)
        import_update_columns = ("title", "status", "author", "body")
        audit_fields = ("title", "status", "author_id")

        def validate_write(
            self, request: Request, obj: Post | None, proposal: WriteProposal
        ) -> None:
            calls.proposals.append((obj.status if obj is not None else None, proposal))
            if proposal.parent is not None:
                parent = proposal.parent.record
                assert isinstance(parent, User)
                calls.parents.append(
                    (proposal.parent.relationship, parent.id, proposal.parent.values)
                )
            if request.headers.get("X-Block-Publication") and (
                proposal.values.get("status") is PostStatus.published
            ):
                raise FormError("Only managers may publish posts.", field="status")
            title = request.headers.get("X-Blocked-Title")
            if title is not None and proposal.values.get("title") == title:
                raise FormError("This title is reserved.", field="title")

        async def on_save(
            self, request: Request, session: AsyncSession, obj: Post, *, created: bool
        ) -> None:
            calls.saves.append(obj.title)

    @admin.register
    class InvoiceView(ModelView[Invoice]):
        model = Invoice
        list_editable = ("paid",)

        def validate_write(
            self, request: Request, obj: Invoice | None, proposal: WriteProposal
        ) -> None:
            if obj is not None and proposal.values.get("paid") is True:
                raise FormError("Mark payment in accounting.", field="paid")

    try:
        with TestClient(app) as client:
            yield client, calls
    finally:
        Base.metadata.remove(audit_table)


def test_policy_gets_normalized_create_values(
    policy_admin: tuple[TestClient, PolicyCalls],
) -> None:
    from hxadmin import WriteProposal

    client, calls = policy_admin
    saved = client.post(
        "/admin/post/new",
        data={
            "id": "99",
            "title": " A new post ",
            "author": "1",
            "status": "published",
            "tags": ["1", "1"],
            "published_at": "",
            "reason": " editorial review ",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert saved.headers["location"] == "/admin/post/3"
    [(current_status, proposal)] = calls.proposals
    assert isinstance(proposal, WriteProposal)
    assert current_status is None
    assert proposal.values["status"] is PostStatus.published
    assert proposal.values["title"] == "A new post"
    assert proposal.values["author"] == "1"
    assert proposal.values["tags"] == ("1",)
    assert proposal.values["published_at"] is None
    assert "id" not in proposal.values
    assert "score" not in proposal.values
    assert proposal.extra == {"reason": "editorial review"}
    assert not proposal.files
    assert proposal.parent is None
    assert calls.saves == ["A new post"]


def test_policy_rejects_same_change_from_form_and_list_cell(
    policy_admin: tuple[TestClient, PolicyCalls],
) -> None:
    client, calls = policy_admin
    headers = {"X-Block-Publication": "1", **HX}
    form = client.post(
        "/admin/post/1/edit",
        data={"title": "Hello", "author": "1", "status": "published"},
        headers=headers,
    )
    cell = client.post("/admin/post/1/_edit/status", data={"value": "published"}, headers=headers)
    for result in (form, cell):
        assert result.status_code == 422
        assert "Only managers may publish posts." in result.text
    assert [current for current, _ in calls.proposals] == [PostStatus.draft, PostStatus.draft]
    assert all(proposal.values["status"] is PostStatus.published for _, proposal in calls.proposals)
    assert calls.proposals[1][1].values == {"status": PostStatus.published}
    assert not calls.proposals[1][1].extra
    assert calls.saves == []
    assert "No changes recorded" in client.get("/admin/post/_history/1").text

    saved = client.post(
        "/admin/post/1/_edit/status", data={"value": "published"}, follow_redirects=False
    )
    assert saved.status_code == 303
    assert '"published"' in client.get("/admin/post/_history/1").text


def test_related_create_uses_server_supplied_parent_in_the_policy(
    policy_admin: tuple[TestClient, PolicyCalls],
) -> None:
    client, calls = policy_admin
    related = "/admin/user/_related/1/posts/new"
    rejected = client.post(
        related,
        data={"title": "Related post", "author": "2"},
        headers={"X-Blocked-Title": "Related post"},
    )
    assert rejected.status_code == 422
    assert "This title is reserved." in rejected.text
    assert calls.parents == [("posts", 1, {})]
    assert "author" not in calls.proposals[0][1].values
    assert calls.saves == []
    assert client.get("/admin/post/3").status_code == 404

    saved = client.post(
        related, data={"title": "Related post", "author": "2"}, follow_redirects=False
    )
    assert saved.status_code == 303
    history = client.get("/admin/post/_history/3").text
    assert '"Related post"' in history
    assert "<span>1</span>" in history


def test_csv_create_preview_reports_policy_denial_and_normalizes_proposal(
    policy_admin: tuple[TestClient, PolicyCalls],
) -> None:
    client, calls = policy_admin
    data = b"title,author,status\nNew post,1,published\n"
    denied = preview(client, POST_IMPORT, data, **{"X-Block-Publication": "1"})
    assert denied.status_code == 422
    assert "Only managers may publish posts." in denied.text
    assert f'action="{POST_IMPORT}/confirm"' not in denied.text
    assert calls.saves == []
    [(current, proposal)] = calls.proposals
    assert current is None
    assert proposal.values["status"] is PostStatus.published
    assert proposal.values["author"] == "1"
    assert "body" not in proposal.values
    assert not proposal.extra

    permitted = preview(client, POST_IMPORT, data)
    assert permitted.status_code == 200
    assert calls.saves == []
    assert confirm(client, POST_IMPORT, permitted.text).status_code == 303
    assert calls.saves == ["New post"]
    assert '"New post"' in client.get("/admin/post/_history/3").text


def test_csv_confirm_revalidates_later_row_and_rolls_back_earlier_history(
    policy_admin: tuple[TestClient, PolicyCalls],
) -> None:
    client, calls = policy_admin
    data = b"id,title\n1,First change\n2,Second change\n"
    permitted = preview(client, POST_IMPORT, data, update=True)
    assert permitted.status_code == 200
    assert [proposal.values for _, proposal in calls.proposals] == [
        {"title": "First change"},
        {"title": "Second change"},
    ]
    assert calls.saves == []

    denied = confirm(
        client,
        POST_IMPORT,
        permitted.text,
        update=True,
        **{"X-Blocked-Title": "Second change"},
    )
    assert denied.status_code == 422
    assert "This title is reserved." in denied.text
    assert "No records were updated." in denied.text
    assert calls.saves == ["First change"]
    assert "Hello" in client.get("/admin/post/1").text
    assert "Second post" in client.get("/admin/post/2").text
    for pk in (1, 2):
        assert "No changes recorded" in client.get(f"/admin/post/_history/{pk}").text
    blocked_preview = preview(
        client, POST_IMPORT, data, update=True, **{"X-Blocked-Title": "Second change"}
    )
    assert blocked_preview.status_code == 422
    assert "Current: Second post" in blocked_preview.text
    assert "Submitted: Second change" in blocked_preview.text
    assert "This title is reserved." in blocked_preview.text


def test_policy_applies_to_core_table_models(policy_admin: tuple[TestClient, PolicyCalls]) -> None:
    client, _ = policy_admin
    denied = client.post("/admin/invoice/1/_edit/paid", data={"value": "true"}, headers=HX)
    assert denied.status_code == 422
    assert "Mark payment in accounting." in denied.text
    saved = client.post(
        "/admin/invoice/1/_edit/paid", data={"value": "false"}, follow_redirects=False
    )
    assert saved.status_code == 303


def test_child_policy_checks_file_intent_before_parent_save_hooks_or_storage(
    factory: AppFactory, tmp_path: Path
) -> None:
    app = factory.app()
    stored_files: list[str] = []

    class RecordingStorage(LocalFileStorage):
        async def save(self, filename: str, content: bytes) -> str:
            stored_files.append(filename)
            return await super().save(filename, content)

    storage = RecordingStorage(tmp_path)
    calls: list[str] = []
    parent_contexts: list[tuple[int | None, Mapping[str, object]]] = []
    file_intents: list[Mapping[str, str]] = []
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all)

    @admin.register
    class FolderView(ModelView[Folder]):
        model = Folder
        form_inlines = ("documents",)

        async def on_save(
            self, request: Request, session: AsyncSession, obj: Folder, *, created: bool
        ) -> None:
            calls.append(obj.name)

    @admin.register
    class DocumentView(ModelView[Document]):
        model = Document
        form_fields = ("title", "folder", FileField("attachment", storage))

        def validate_write(
            self, request: Request, obj: Document | None, proposal: WriteProposal
        ) -> None:
            assert proposal.parent is not None
            assert proposal.parent.relationship == "documents"
            parent = proposal.parent.record
            assert parent is None or isinstance(parent, Folder)
            parent_contexts.append(
                (parent.id if parent is not None else None, proposal.parent.values)
            )
            file_intents.append(proposal.files)
            if request.headers.get("X-Deny-File") and proposal.files:
                raise FormError("Attachments are restricted.", field="attachment")

    with TestClient(app) as client:
        new = marker(client.get("/admin/folder/_inline/documents/new", headers=HX).text, "new")
        fields = {"name": "Project", new: "new", f"{new}.title": "Notes"}
        upload = {f"{new}.attachment": ("notes.txt", b"notes")}
        denied = client.post(
            "/admin/folder/new", data=fields, files=upload, headers={"X-Deny-File": "1"}
        )
        assert denied.status_code == 422
        assert "Attachments are restricted." in denied.text
        assert parent_contexts == [(None, {"name": "Project"})]
        assert file_intents == [{"attachment": "upload"}]
        assert stored_files == []
        assert list(tmp_path.iterdir()) == []
        assert calls == []
        assert client.get("/admin/folder/1").status_code == 404

        assert (
            client.post(
                "/admin/folder/new", data=fields, files=upload, follow_redirects=False
            ).status_code
            == 303
        )
        assert calls == ["Project"]
        edit = "/admin/folder/1/edit"
        existing = marker(client.get(edit).text, "edit:1")
        changes = {"name": "Changed", existing: "edit:1", f"{existing}.title": "Edited"}
        replacement = {f"{existing}.attachment": ("updated.txt", b"updated")}
        denied_replace = client.post(
            edit, data=changes, files=replacement, headers={"X-Deny-File": "1"}
        )
        assert denied_replace.status_code == 422
        assert file_intents[-1] == {"attachment": "replace"}
        denied_remove = client.post(
            edit,
            data={**changes, f"{existing}._hx_remove.attachment": "on"},
            headers={"X-Deny-File": "1"},
        )
        assert denied_remove.status_code == 422
        assert parent_contexts[-1] == (1, {"name": "Changed"})
        assert file_intents[-1] == {"attachment": "remove"}
        assert calls == ["Project"]
        assert stored_files == ["notes.txt"]
        assert client.get("/admin/document/1/_file/attachment").content == b"notes"
        assert sorted(path.name for path in tmp_path.glob("*/*")) == ["notes.txt"]
