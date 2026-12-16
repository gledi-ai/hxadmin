import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import URL, Select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

from hxadmin import (
    FormError,
    HxAdmin,
    ModelView,
    RecordOperation,
    WriteProposal,
    define_approval_table,
    define_audit_table,
)
from tests.conftest import AppFactory, Base, Post, PostStatus, User, Vote
from tests.test_detail import seed
from tests.test_import import confirm, preview
from tests.test_inlines import marker

POST = "/admin/post/1"
QUEUE = "/admin/post/_approvals/queue"
REQUEST = f"{POST}/_request-change"
IMPORT = "/admin/post/_import"
REQUESTER = {"X-Actor": "requester"}
REVIEWER = {"X-Actor": "reviewer"}


@pytest.fixture
def approval_client(
    factory: AppFactory, tmp_path: Path, request: pytest.FixtureRequest
) -> Iterator[TestClient]:
    factory.engine = create_async_engine(
        URL.create("sqlite+aiosqlite", database=str(tmp_path / "approval.db")),
        connect_args={"autocommit": False} if getattr(request, "param", False) else {},
    )
    factory.sessionmaker = async_sessionmaker(factory.engine, expire_on_commit=True)
    audit = define_audit_table(Base.metadata)
    approvals = define_approval_table(Base.metadata)
    app = factory.app(seed=seed)

    def user(request: Request) -> dict[str, str]:
        return {"name": request.headers.get("X-Actor", "requester")}

    admin = HxAdmin(
        app,
        session=factory.get_session,
        auth=user,
        audit_table=audit,
        audit_actor=lambda actor: actor["name"],
        approval_table=approvals,
    )

    @admin.register
    class UserView(ModelView[User]):
        model = User
        form_inlines = ("posts",)

    @admin.register
    class PostView(ModelView[Post]):
        model = Post
        approval_fields = ("status", "published_at")
        audit_fields = ("status", "published_at", "title")
        list_editable = ("status", "title")
        import_match_fields = ("id",)
        import_update_columns = ("status", "title")

        def is_accessible(self, request: Request) -> bool:
            return "X-Deny-View" not in request.headers

        def is_record_operation_allowed(
            self, request: Request, operation: RecordOperation, obj: Post
        ) -> bool:
            return operation != "edit" or "X-Deny-Record" not in request.headers

        def get_query(self, request: Request) -> Select[Post]:
            stmt = super().get_query(request)
            return stmt.where(Post.id < 0) if request.headers.get("X-Out-Of-Scope") else stmt

        def is_approval_allowed(self, request: Request, obj: Post) -> bool:
            return request.state.hxadmin_user["name"] in {"reviewer", "another-reviewer"}

        def validate_write(
            self, request: Request, obj: Post | None, proposal: WriteProposal
        ) -> None:
            if request.headers.get("X-Block-Form"):
                raise FormError("The publication window has closed.")
            if (
                request.headers.get("X-Block")
                and proposal.values.get("status") is PostStatus.published
            ):
                raise FormError("Publication is blocked.", field="status")

        async def on_save(
            self, request: Request, session: AsyncSession, obj: Post, *, created: bool
        ) -> None:
            if request.headers.get("X-Rewrite"):
                obj.status = PostStatus.draft

    @admin.register
    class VoteView(ModelView[Vote]):
        model = Vote
        approval_fields = ("value",)
        audit_fields = ("value",)

        def is_approval_allowed(self, request: Request, obj: Vote) -> bool:
            return request.state.hxadmin_user["name"] == "reviewer"

    try:
        with TestClient(app) as client:
            yield client
    finally:
        Base.metadata.remove(approvals)
        Base.metadata.remove(audit)


def baseline(client: TestClient, url: str = REQUEST) -> str:
    form = client.get(url, headers=REQUESTER)
    assert form.status_code == 200
    match = re.search(r'name="_baseline" value="([a-f0-9]+)"', form.text)
    assert match is not None
    return match[1]


def submit(client: TestClient, *, reason: str = "Ready to publish") -> str:
    response = client.post(
        REQUEST,
        data={"status": "published", "_reason": reason, "_baseline": baseline(client)},
        headers=REQUESTER,
        follow_redirects=False,
    )
    assert response.status_code == 303
    return response.headers["location"]


def publish(client: TestClient, review: str, **headers: str) -> int:
    response = client.post(
        f"{review}/approved", headers={**REVIEWER, **headers}, follow_redirects=False
    )
    return response.status_code


def test_request_and_approval_write_and_audit_once(approval_client: TestClient) -> None:
    client = approval_client
    assert "Change requests" in client.get("/admin/post/").text
    assert "Request a change" in client.get(POST).text
    review = submit(client, reason="<b>Ready</b>")
    assert 'value="draft" selected' in client.get(f"{POST}/edit").text
    assert "No changes recorded" in client.get("/admin/post/_history/1").text
    assert review in client.get(QUEUE, headers=REVIEWER).text
    page = client.get(review, headers=REVIEWER)
    assert ">draft</td>" in page.text
    assert ">published</td>" in page.text
    assert "&lt;b&gt;Ready&lt;/b&gt;" in page.text
    assert "Approve and apply" in page.text
    assert "Approve and apply" not in client.get(review, headers=REQUESTER).text
    assert client.post(f"{review}/approved", headers=REQUESTER).status_code == 403

    assert publish(client, review) == 303
    assert publish(client, review) == 409
    assert 'value="published" selected' in client.get(f"{POST}/edit").text
    approved = client.get(review, headers=REQUESTER).text
    assert "Approved" in approved
    assert "Reviewed by" in approved
    assert review not in client.get(QUEUE, headers=REVIEWER).text
    assert review in client.get(f"{QUEUE}?all_requests=1", headers=REQUESTER).text
    history = client.get("/admin/post/_history/1").text
    assert history.count("by reviewer") == 1
    assert '"published"' in history


def test_other_operators_cannot_read_or_review_and_scope_is_rechecked(
    approval_client: TestClient,
) -> None:
    client = approval_client
    review = submit(client)
    outsider = {"X-Actor": "outsider"}
    assert review not in client.get(QUEUE, headers=outsider).text
    assert client.get(review, headers=outsider).status_code == 404
    assert client.post(f"{review}/rejected", headers=outsider).status_code == 404
    scoped_out = {**REVIEWER, "X-Out-Of-Scope": "1"}
    assert review not in client.get(QUEUE, headers=scoped_out).text
    assert client.get(review, headers=scoped_out).status_code == 404
    assert client.post(f"{review}/approved", headers=scoped_out).status_code == 404

    rejected = client.post(f"{review}/rejected", headers=REVIEWER, follow_redirects=False)
    assert rejected.status_code == 303
    assert "Rejected" in client.get(review, headers=REQUESTER).text
    assert publish(client, review) == 409
    assert "No changes recorded" in client.get("/admin/post/_history/1").text


def test_validation_and_failed_application_leave_request_pending(
    approval_client: TestClient,
) -> None:
    client = approval_client
    token = baseline(client)
    invalid = client.post(REQUEST, data={"status": "incorrect", "_baseline": token})
    assert invalid.status_code == 422
    assert "Enter a reason" in invalid.text
    assert (
        client.post(
            REQUEST,
            data={"status": "published", "_reason": "Request", "_baseline": token},
            headers={**REQUESTER, "X-Block": "1"},
        ).status_code
        == 422
    )
    assert "No pending requests" in client.get(QUEUE, headers=REVIEWER).text
    review = submit(client)
    assert publish(client, review, **{"X-Block": "1"}) == 409
    assert publish(client, review, **{"X-Rewrite": "1"}) == 409
    assert "Pending" in client.get(review, headers=REVIEWER).text
    assert "No changes recorded" in client.get("/admin/post/_history/1").text
    assert publish(client, review) == 303


def test_approval_requests_respect_record_permissions_and_reject_no_op_changes(
    approval_client: TestClient,
) -> None:
    client = approval_client
    assert client.get("/admin/user/_approvals/queue").status_code == 404
    assert client.get(QUEUE, headers={"X-Deny-View": "1"}).status_code == 403
    denied = {"X-Deny-Record": "1", **REQUESTER}
    assert client.get(REQUEST, headers=denied).status_code == 403
    token = baseline(client)
    no_change = client.post(
        REQUEST, data={"status": "draft", "_reason": "Review", "_baseline": token}
    )
    assert no_change.status_code == 422
    assert "Change at least one value" in no_change.text
    rejected = client.post(
        REQUEST,
        data={"status": "published", "_reason": "Review", "_baseline": token},
        headers={"X-Block-Form": "1"},
    )
    assert rejected.status_code == 422
    assert "The publication window has closed." in rejected.text
    assert "No pending requests" in client.get(QUEUE).text
    submitted = submit(client)
    assert client.get(submitted, headers=denied).status_code == 403
    queue = client.get(QUEUE, headers=denied)
    assert "No pending requests" in queue.text
    assert submitted not in queue.text


def test_approval_history_paginates_and_preserves_the_status_filter(
    approval_client: TestClient,
) -> None:
    client = approval_client
    token = baseline(client)
    reviews = []
    for i in range(26):
        request = client.post(
            REQUEST,
            data={"status": "published", "_reason": f"Review {i + 1}", "_baseline": token},
            headers=REQUESTER,
            follow_redirects=False,
        )
        assert request.status_code == 303
        reviews.append(request.headers["location"])
    response = client.post(f"{reviews[0]}/rejected", headers=REVIEWER, follow_redirects=False)
    assert response.status_code == 303
    pending = client.get(QUEUE, headers=REVIEWER)
    assert f'href="{reviews[0]}"' not in pending.text
    assert "Older requests" not in pending.text

    history = client.get(f"{QUEUE}?all_requests=1", headers=REVIEWER)
    assert f'href="{reviews[-1]}"' in history.text
    older = re.search(r'href="([^"]*before=[^"]+)"', history.text)
    assert older is not None
    final_page = client.get(unescape(older[1]), headers=REVIEWER)
    assert f'href="{reviews[0]}"' in final_page.text
    assert "Rejected" in final_page.text
    assert "Older requests" not in final_page.text


def test_stale_forms_and_stale_requests_require_a_fresh_review(approval_client: TestClient) -> None:
    client = approval_client
    token = baseline(client)
    review = submit(client)
    saved = client.post(
        f"{POST}/edit",
        data={"title": "New Title", "author": "1", "score": "0"},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert (
        client.post(
            REQUEST, data={"status": "published", "_reason": "Request", "_baseline": token}
        ).status_code
        == 409
    )
    assert publish(client, review) == 409
    assert "Stale" in client.get(review, headers=REQUESTER).text
    assert 'value="draft" selected' in client.get(f"{POST}/edit").text
    assert publish(client, submit(client)) == 303


def test_protected_fields_cannot_be_written_through_generated_edits(
    approval_client: TestClient,
) -> None:
    client = approval_client
    saved = client.post(
        f"{POST}/edit",
        data={"title": "Ordinary edit", "author": "1", "status": "published", "score": "0"},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert client.post(f"{POST}/_edit/status", data={"value": "published"}).status_code == 404

    parent = "/admin/user/1/edit"
    row = marker(client.get(parent).text, "edit:1")
    inline = client.post(
        parent,
        data={
            "email": "ada@x.io",
            "active": "on",
            row: "edit:1",
            f"{row}.title": "Inline edit",
            f"{row}.status": "published",
            f"{row}.score": "0",
        },
        follow_redirects=False,
    )
    assert inline.status_code == 303
    assert 'value="Inline edit"' in client.get(f"{POST}/edit").text
    template = client.get(f"{IMPORT}/template?update=true").content.decode("utf-8-sig")
    assert template.strip() == "id,title"
    denied_csv = preview(client, IMPORT, b"id,status\n1,published\n", update=True)
    assert denied_csv.status_code == 422
    csv = preview(client, IMPORT, b"id,title\n1,CSV edit\n", update=True)
    assert confirm(client, IMPORT, csv.text, update=True).status_code == 303
    form = client.get(f"{POST}/edit").text
    assert 'value="draft" selected' in form
    assert 'value="CSV edit"' in form


@pytest.mark.parametrize("approval_client", [False, True], indirect=True, ids=["legacy", "PEP-249"])
def test_simultaneous_reviewers_apply_once(approval_client: TestClient) -> None:
    client = approval_client
    review = submit(client)
    start = Barrier(2)

    def decide(actor: str) -> int:
        start.wait(timeout=5)
        return publish(client, review, **{"X-Actor": actor})

    with ThreadPoolExecutor(max_workers=2) as workers:
        statuses = sorted(workers.map(decide, ("reviewer", "another-reviewer")))
    assert statuses == [303, 409]
    history = client.get("/admin/post/_history/1").text
    assert history.count('"published"') == 1


def test_competing_requests_cannot_apply_the_same_baseline(approval_client: TestClient) -> None:
    client = approval_client
    first = submit(client, reason="First request")
    second = submit(client, reason="Second request")
    assert publish(client, first) == 303
    assert publish(client, second) == 409
    assert "Stale" in client.get(second).text


def test_requests_for_a_deleted_record_stay_hidden_if_key_is_reused(
    approval_client: TestClient,
) -> None:
    client = approval_client
    review = submit(client)
    assert client.post(f"{POST}/delete", follow_redirects=False).status_code == 303
    recreated = client.post(
        "/admin/post/new",
        data={"title": "Replacement", "author": "1", "status": "draft"},
        follow_redirects=False,
    )
    assert recreated.status_code == 303
    assert recreated.headers["location"] == POST
    assert review not in client.get(QUEUE, headers=REVIEWER).text
    assert client.get(review, headers=REVIEWER).status_code == 404


def test_composite_primary_key(approval_client: TestClient) -> None:
    client = approval_client
    request_url = "/admin/vote/2;1/_request-change"
    created = client.post(
        request_url,
        data={
            "value": "7",
            "_reason": "Correct the score",
            "_baseline": baseline(client, request_url),
        },
        headers=REQUESTER,
        follow_redirects=False,
    )
    assert created.status_code == 303
    assert publish(client, created.headers["location"]) == 303
    assert 'value="7"' in client.get("/admin/vote/2;1/edit").text
