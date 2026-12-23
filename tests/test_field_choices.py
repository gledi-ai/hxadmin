from __future__ import annotations

import json
import re
from base64 import b64encode
from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, ClassVar, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    Select,
    String,
    Table,
    false,
    select,
)
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from starlette.requests import Request

from hxadmin import (
    ActionResult,
    ChoiceContext,
    ExtraField,
    Field,
    FieldAccess,
    FieldChoice,
    FieldChoices,
    FieldOperation,
    FieldPermission,
    FormWidget,
    ForwardConst,
    ForwardField,
    HxAdmin,
    ModelView,
    RelationChoices,
    RelationField,
    TableView,
    action,
    define_approval_table,
    define_audit_table,
)
from tests.conftest import (
    AppFactory,
    Base,
    Group,
    Post,
    PostStatus,
    Tag,
    User,
    allow_all,
)
from tests.js import needs_node, run_layout_js
from tests.test_inlines import marker

HX = {"HX-Request": "true"}


# ---------------------------------------------------------------------------
# 1. Declarative API and registration validation
# ---------------------------------------------------------------------------


def test_forward_and_choice_spec_validation() -> None:
    with pytest.raises(ValueError, match="non-empty field name"):
        ForwardField("")
    with pytest.raises(ValueError, match="non-empty string"):
        ForwardField("project", "")
    with pytest.raises(ValueError, match="non-empty string"):
        ForwardConst("", 1)
    with pytest.raises(TypeError, match="sequence"):
        FieldChoices(choices=lambda _: (), forward=cast(Any, "project"))
    with pytest.raises(TypeError, match="Invalid forward spec"):
        FieldChoices(choices=lambda _: (), forward=(cast(Any, 123),))
    with pytest.raises(ValueError, match="Duplicate forwarded key"):
        FieldChoices(choices=lambda _: (), forward=("a", ForwardField("b", "a")))
    with pytest.raises(TypeError, match="callable"):
        FieldChoices(choices=cast(Any, "not-callable"))
    with pytest.raises(TypeError, match="callable"):
        FieldChoices(choices=lambda _: (), searchable=True, resolve=cast(Any, 42))
    with pytest.raises(ValueError, match="searchable=True"):
        FieldChoices(choices=lambda _: (), resolve=lambda _ctx, _keys: {})
    with pytest.raises(TypeError, match="callable"):
        RelationChoices(query=cast(Any, None))
    assert ForwardField("project").target == "project"
    assert ForwardField("src", "dst").target == "dst"


def test_view_registration_rejects_invalid_field_choices_and_cycles(factory: AppFactory) -> None:
    def dummy_choices(_ctx: ChoiceContext[Any]) -> list[tuple[str, str]]:
        return [("a", "A")]

    def dummy_query(_ctx: ChoiceContext[Any], q: Select[Any]) -> Select[Any]:
        return q

    def register_post(**attrs: Any) -> None:
        app = factory.app()
        admin = HxAdmin(app, session=factory.get_session, auth=allow_all)
        cls = type("BadPostView", (ModelView,), {"model": Post, **attrs})
        admin.register(cls)

    with pytest.raises(ValueError, match="not a form field"):
        register_post(field_choices={"missing": FieldChoices(choices=dummy_choices)})

    with pytest.raises(ValueError, match="use RelationChoices"):
        register_post(field_choices={"author": FieldChoices(choices=dummy_choices)})

    with pytest.raises(ValueError, match="must be a relationship field"):
        register_post(field_choices={"title": RelationChoices(query=dummy_query)})

    with pytest.raises(ValueError, match="cannot forward itself"):
        register_post(
            field_choices={"title": FieldChoices(choices=dummy_choices, forward=("title",))}
        )

    with pytest.raises(ValueError, match="unknown forwarded field"):
        register_post(
            field_choices={"title": FieldChoices(choices=dummy_choices, forward=("nope",))}
        )

    with pytest.raises(ValueError, match="forward relationship 'author' instead"):
        register_post(
            field_choices={"title": FieldChoices(choices=dummy_choices, forward=("author_id",))}
        )

    with pytest.raises(ValueError, match="cyclic field dependency"):
        register_post(
            field_choices={
                "title": FieldChoices(choices=dummy_choices, forward=("body",)),
                "body": FieldChoices(choices=dummy_choices, forward=("title",)),
            }
        )

    with pytest.raises(ValueError, match="cyclic field dependency"):
        register_post(
            field_choices={
                "title": FieldChoices(choices=dummy_choices, forward=("status",)),
                "body": FieldChoices(choices=dummy_choices, forward=("title",)),
                "status": FieldChoices(choices=dummy_choices, forward=("body",)),
            }
        )

    with pytest.raises(ValueError, match="writable scalar list column"):
        register_post(
            list_columns=("title",),
            list_editable=("title",),
            field_choices={"title": FieldChoices(choices=dummy_choices, searchable=True)},
        )

    with pytest.raises(ValueError, match="password or custom widget"):
        register_post(
            form_fields=("title", Field("body", "text", widget=FormWidget("w.html"))),
            field_choices={"body": FieldChoices(choices=dummy_choices)},
        )

    # TableView restrictions
    tbl = Table(
        "items",
        MetaData(),
        Column("id", Integer, primary_key=True),
        Column("code", String(20), nullable=False),
    )

    async def conn_dep() -> AsyncIterator[AsyncConnection]:
        async with factory.engine.connect() as conn:
            yield conn

    app = FastAPI()
    core_admin = HxAdmin(app, connection=conn_dep, auth=allow_all)
    with pytest.raises(ValueError, match=r"from_parent forwarding.*requires ModelView"):

        @core_admin.register
        class BadCoreView(TableView):
            table = tbl
            field_choices: ClassVar[Mapping[str, FieldChoice[Any]]] = {
                "code": FieldChoices(
                    choices=dummy_choices, forward=(ForwardField("x", from_parent=True),)
                )
            }

    with pytest.raises(ValueError, match="RelationField requires ModelView"):

        @core_admin.register
        class BadCoreAction(TableView):
            table = tbl

            @action("pick", fields=(RelationField("user", "User", User),))
            async def pick(
                self, request: Request, conn: AsyncConnection, obj: Any, *, user: User | None
            ) -> ActionResult:
                return ActionResult.message("ok")


def test_action_field_choices_validation() -> None:
    def dummy(_ctx: ChoiceContext[Any]) -> list[tuple[str, str]]:
        return [("a", "A")]

    with pytest.raises(ValueError, match="field_choices requires fields"):
        action("empty", field_choices={"a": FieldChoices(choices=dummy)})

    with pytest.raises(ValueError, match="from_parent forwarding"):
        action(
            "bad-parent",
            fields=(ExtraField("a", "str"),),
            field_choices={
                "a": FieldChoices(choices=dummy, forward=(ForwardField("x", from_parent=True),))
            },
        )

    with pytest.raises(ValueError, match="cyclic field dependency"):
        action(
            "cycle",
            fields=(ExtraField("a", "str"), ExtraField("b", "str")),
            field_choices={
                "a": FieldChoices(choices=dummy, forward=("b",)),
                "b": FieldChoices(choices=dummy, forward=("a",)),
            },
        )


# ---------------------------------------------------------------------------
# 2. Dependent relationship pickers, query scoping, permissions & cascades
# ---------------------------------------------------------------------------


def _build_orm_app(factory: AppFactory) -> FastAPI:
    async def seed(session: AsyncSession) -> None:
        eng = Group(name="Engineering")
        ops = Group(name="Operations")
        secret = Group(name="Secret")
        ada = User(email="ada@eng.io", active=True, group=eng)
        bob = User(email="bob@eng.io", active=False, group=eng)
        cy = User(email="cy@ops.io", active=True, group=ops)
        dan = User(email="dan@secret.io", active=True, group=secret)
        t_eng = Tag(name="eng-tag")
        t_ops = Tag(name="ops-tag")
        session.add_all(
            [
                eng,
                ops,
                secret,
                ada,
                bob,
                cy,
                dan,
                t_eng,
                t_ops,
                Post(
                    title="Initial",
                    body="alpha",
                    status=PostStatus.draft,
                    score=1.0,
                    author=ada,
                    tags=[t_eng],
                ),
            ]
        )

    def role(request: Request) -> dict[str, Any]:
        return {
            "role": request.headers.get("X-Role", "admin"),
            "name": request.headers.get("X-User", "admin"),
        }

    app = factory.app(seed=seed)
    admin = HxAdmin(app, session=factory.get_session, auth=role)

    @admin.register
    class GroupView(ModelView[Group]):
        model = Group
        searchable = ("name",)

        def get_query(self, request: Request) -> Select[Group]:
            stmt = super().get_query(request)
            if request.state.hxadmin_user["role"] != "admin":
                return stmt.where(Group.name != "Secret")
            return stmt

    @admin.register
    class UserView(ModelView[User]):
        model = User
        searchable = ("email",)

        def get_query(self, request: Request) -> Select[User]:
            stmt = super().get_query(request)
            # Non-admins only see active users.
            if request.state.hxadmin_user["role"] != "admin":
                return stmt.where(User.active.is_(True))
            return stmt

    @admin.register
    class TagView(ModelView[Tag]):
        model = Tag
        searchable = ("name",)

    def group_authors(ctx: ChoiceContext[Post], query: Select[User]) -> Select[User]:
        # Intentionally start from a fresh select(User) to prove hxadmin intersects
        # with UserView.get_query(request) and never widens scope!
        group_id = ctx.forwarded.get("group_key")
        if group_id is None:
            return select(User).where(false())
        return select(User).where(User.group_id == int(group_id))

    def author_tags(ctx: ChoiceContext[Post], query: Select[Tag]) -> Select[Tag]:
        author_id = ctx.forwarded.get("author")
        if author_id is None:
            return query.where(false())
        if int(author_id) in (1, 2):
            return query.where(Tag.name == "eng-tag")
        return query.where(Tag.name == "ops-tag")

    def allowed_statuses(ctx: ChoiceContext[Post]) -> Sequence[tuple[str, str]]:
        tag = ctx.forwarded.get("mode_tag")
        assert tag == "post-status"
        if ctx.user["role"] != "admin":
            return ((PostStatus.draft.value, "Draft"),)
        return (
            (PostStatus.draft.value, "Draft"),
            (PostStatus.published.value, "Published"),
        )

    def allowed_bodies(ctx: ChoiceContext[Post]) -> Sequence[tuple[str, str]]:
        status_val = ctx.forwarded.get("status")
        if status_val == PostStatus.published.value:
            return (("pub-a", "Published A"), ("pub-b", "Published B"))
        return (("alpha", "Draft Alpha"), ("beta", "Draft Beta"))

    def status_access(request: Request, operation: FieldOperation, obj: Post | None) -> FieldAccess:
        if request.headers.get("X-Lock-Status") == "1":
            return FieldAccess.READ_ONLY
        if request.headers.get("X-Hide-Status") == "1":
            return FieldAccess.HIDDEN
        return FieldAccess.EDITABLE

    def body_access(request: Request, operation: FieldOperation, obj: Post | None) -> FieldAccess:
        if request.headers.get("X-Hide-Body") == "1":
            return FieldAccess.HIDDEN
        return FieldAccess.EDITABLE

    @admin.register
    class PostView(ModelView[Post]):
        model = Post
        form_fields = (
            "title",
            ExtraField("team_group", "int", label="Team group"),
            "author",
            "tags",
            "status",
            "score",
            "body",
            ExtraField("note_code", "enum", label="Note code"),
        )
        list_columns = ("title", "status", "score", "body")
        list_editable = ("status", "score")
        import_columns = ("title", "status", "body", "author")
        import_match_fields = ("id",)
        import_update_columns = ("status", "body")
        field_permissions: ClassVar[Mapping[str, FieldPermission[Post]]] = {
            "status": status_access,
            "body": body_access,
        }
        field_choices: ClassVar[Mapping[str, FieldChoice[Post]]] = {
            "team_group": FieldChoices(
                choices=lambda ctx: (
                    ((1, "Engineering"), (2, "Operations"), (3, "Secret"))
                    if ctx.user["role"] == "admin"
                    else ((1, "Engineering"), (2, "Operations"))
                ),
            ),
            "author": RelationChoices(
                query=group_authors,
                forward=(ForwardField("team_group", "group_key"),),
            ),
            "tags": RelationChoices(
                query=author_tags,
                forward=("author",),
            ),
            "status": FieldChoices(
                choices=allowed_statuses,
                forward=(ForwardConst("mode_tag", "post-status"),),
            ),
            "score": FieldChoices(
                choices=lambda ctx: (
                    (("10.0", "Ten"), ("20.0", "Twenty"))
                    if ctx.forwarded.get("status") == PostStatus.published.value
                    else (("1.0", "One"), ("2.0", "Two"))
                ),
                forward=("status",),
            ),
            "body": FieldChoices(
                choices=allowed_bodies,
                forward=("status",),
            ),
            "note_code": FieldChoices(
                choices=lambda ctx: (
                    (("n1", "Note One"), ("n2", "Note Two"))
                    if ctx.forwarded.get("body") == "alpha"
                    else (("n3", "Note Three"),)
                ),
                forward=("body",),
                searchable=True,
            ),
        }

        @action(
            "reassign",
            label="Reassign",
            fields=(
                RelationField("group", "Group", Group, required=True),
                RelationField("author", "Author", User, required=True),
                ExtraField("reason", "enum", required=True),
            ),
            field_choices={
                "author": RelationChoices(
                    query=lambda ctx, q: (
                        q.where(User.group_id == int(ctx.forwarded["group"]))
                        if ctx.forwarded.get("group")
                        else q.where(false())
                    ),
                    forward=("group",),
                ),
                "reason": FieldChoices(
                    choices=lambda ctx: (
                        (("ops-shift", "Ops shift"),)
                        if ctx.forwarded.get("group") == "2"
                        else (("eng-review", "Eng review"),)
                    ),
                    forward=("group",),
                ),
            },
        )
        async def reassign(
            self,
            request: Request,
            session: AsyncSession,
            obj: Post,
            *,
            group: Group,
            author: User,
            reason: str,
        ) -> ActionResult:
            obj.author = author
            return ActionResult.message(f"Assigned to {author.email} in {group.name} ({reason})")

        def is_record_action_allowed(self, request: Request, name: str, obj: Post) -> bool:
            return request.headers.get("X-Deny-Action") != "1"

    return app


def test_dependent_relation_lookup_scope_intersection_and_validation(factory: AppFactory) -> None:
    app = _build_orm_app(factory)
    with TestClient(app, follow_redirects=False) as client:
        # Admin sees both active & inactive members of group 1 (ada + bob), not cy (group 2).
        r = client.get(
            "/admin/post/_lookup/author",
            params={"forward": json.dumps({"team_group": "1"})},
        )
        assert r.status_code == 200
        assert r.headers["Cache-Control"] == "private, no-store"
        assert "ada@eng.io" in r.text
        assert "bob@eng.io" in r.text
        assert "cy@ops.io" not in r.text

        # Non-admin: even though group_authors returned a fresh select(User), UserView.get_query
        # intersection MUST still hide inactive bob@eng.io!
        r_user = client.get(
            "/admin/post/_lookup/author",
            params={"forward": json.dumps({"team_group": "1"})},
            headers={"X-Role": "editor"},
        )
        assert r_user.status_code == 200
        assert "ada@eng.io" in r_user.text
        assert "bob@eng.io" not in r_user.text

        # Non-admin cannot forge team_group=3 (Secret) which is not in their allowed FieldChoices!
        r_secret = client.get(
            "/admin/post/_lookup/author",
            params={"forward": json.dumps({"team_group": "3"})},
            headers={"X-Role": "editor"},
        )
        assert r_secret.status_code == 200
        assert "dan@secret.io" not in r_secret.text
        assert "No matches" in r_secret.text

        # _field-options validates selected chips for dependent relation
        opts = client.get(
            "/admin/post/_field-options/author",
            params=[
                ("forward", json.dumps({"team_group": "2"})),
                ("selected", "1"),
                ("selected", "3"),
            ],
        )
        assert opts.status_code == 200
        assert opts.json() == {"options": [], "valid_selected": [["3", "cy@ops.io"]]}

        # Cascading create: invalid author for team_group=1 rejected server-side
        bad_author = client.post(
            "/admin/post/new",
            data={
                "title": "Mismatch",
                "team_group": "1",
                "author": "3",  # cy is in group 2!
                "tags": ["1"],
                "status": "draft",
                "body": "alpha",
                "note_code": "n1",
            },
        )
        assert bad_author.status_code == 422
        assert "Choose a valid option." in bad_author.text

        # Cascading create: valid author (1), invalid tag (2 belongs to ops) rejected
        bad_tag = client.post(
            "/admin/post/new",
            data={
                "title": "Mismatch Tag",
                "team_group": "1",
                "author": "1",
                "tags": ["2"],
                "status": "draft",
                "body": "alpha",
                "note_code": "n1",
            },
        )
        assert bad_tag.status_code == 422
        assert "Choose a valid option." in bad_tag.text

        # Cascading scalar create: status=published with draft body=alpha rejected
        bad_body = client.post(
            "/admin/post/new",
            data={
                "title": "Mismatch Body",
                "team_group": "1",
                "author": "1",
                "tags": ["1"],
                "status": "published",
                "body": "alpha",
                "note_code": "n3",
            },
        )
        assert bad_body.status_code == 422
        assert "Choose a valid option." in bad_body.text

        # Searchable ExtraField lookup + validation
        s_lookup = client.get(
            "/admin/post/_lookup/note_code",
            params={"forward": json.dumps({"status": "draft", "body": "alpha"}), "q": "Two"},
        )
        assert s_lookup.status_code == 200
        assert "Note Two" in s_lookup.text
        assert "Note One" not in s_lookup.text

        bad_note = client.post(
            "/admin/post/new",
            data={
                "title": "Mismatch Note",
                "team_group": "1",
                "author": "1",
                "tags": ["1"],
                "status": "draft",
                "body": "alpha",
                "note_code": "n3",  # only allowed when body != alpha
            },
        )
        assert bad_note.status_code == 422
        assert "Choose a valid option." in bad_note.text

        # Valid full cascade succeeds!
        ok = client.post(
            "/admin/post/new",
            data={
                "title": "Valid Cascade",
                "team_group": "1",
                "author": "1",
                "tags": ["1"],
                "status": "published",
                "score": "10.0",
                "body": "pub-a",
                "note_code": "n3",
            },
        )
        assert ok.status_code == 303


def test_field_permissions_and_non_editable_controlling_fields(factory: AppFactory) -> None:
    app = _build_orm_app(factory)
    with TestClient(app, follow_redirects=False) as client:
        # Hidden dependent field returns 403 on _field-options
        assert (
            client.get(
                "/admin/post/_field-options/body",
                params={"record_pk": "1"},
                headers={"X-Hide-Body": "1"},
            ).status_code
            == 403
        )

        # Controlling field `status` is READ_ONLY (persisted status on Post 1 is "draft"):
        # Attempting to forge forward={"status": "published"} MUST be ignored and use "draft"!
        opts = client.get(
            "/admin/post/_field-options/body",
            params={"record_pk": "1", "forward": json.dumps({"status": "published"})},
            headers={"X-Lock-Status": "1"},
        )
        assert opts.status_code == 200
        assert opts.json()["options"] == [["alpha", "Draft Alpha"], ["beta", "Draft Beta"]]

        # Same when controlling field `status` is HIDDEN!
        opts_hidden = client.get(
            "/admin/post/_field-options/body",
            params={"record_pk": "1", "forward": json.dumps({"status": "published"})},
            headers={"X-Hide-Status": "1"},
        )
        assert opts_hidden.status_code == 200
        assert opts_hidden.json()["options"] == [["alpha", "Draft Alpha"], ["beta", "Draft Beta"]]

        # And forging status=published + body=pub-a on edit when status is read-only MUST fail!
        forged = client.post(
            "/admin/post/1/edit",
            data={
                "title": "Initial",
                "team_group": "1",
                "author": "1",
                "tags": ["1"],
                "status": "published",
                "score": "1.0",
                "body": "pub-a",
                "note_code": "n3",
            },
            headers={"X-Lock-Status": "1"},
        )
        assert forged.status_code == 422
        assert "Choose a valid option." in forged.text


def test_list_edit_enforces_field_choices_and_dependent_invalidation(factory: AppFactory) -> None:
    app = _build_orm_app(factory)
    with TestClient(app, follow_redirects=False) as client:
        # GET list-cell editor for score renders dynamic select choices for draft post 1
        cell = client.get("/admin/post/1/_edit/score", headers=HX)
        assert cell.status_code == 200
        assert "One" in cell.text
        assert "Two" in cell.text
        assert "Ten" not in cell.text

        # Invalid choice in list-cell edit is rejected
        bad = client.post("/admin/post/1/_edit/score", data={"value": "10.0"}, headers=HX)
        assert bad.status_code == 422
        assert "Choose a valid option." in bad.text

        # Valid choice in list-cell edit succeeds
        good = client.post("/admin/post/1/_edit/score", data={"value": "2.0"}, headers=HX)
        assert good.status_code == 200

        # Changing `status` to `published` via list-cell edit while `score` is 2.0
        # (and `body` is "alpha") MUST be rejected because dependent fields become invalid!
        invalid_parent = client.post(
            "/admin/post/1/_edit/status", data={"value": "published"}, headers=HX
        )
        assert invalid_parent.status_code == 422
        assert "Another field depends on this value" in invalid_parent.text


def test_action_form_dependent_relation_pickers_and_choices(factory: AppFactory) -> None:
    app = _build_orm_app(factory)
    with TestClient(app, follow_redirects=False) as client:
        # Opening row action dialog includes dependent metadata and lookup URLs
        opened = client.post(
            "/admin/post/1/action/reassign",
            data={"_action_form": "1", "_from": "detail"},
            headers=HX,
        )
        assert opened.status_code == 200
        assert "/admin/post/_action-lookup/reassign/group?record_pk=1" in opened.text
        assert "/admin/post/_action-lookup/reassign/author?record_pk=1" in opened.text
        assert "/admin/post/_action-options/reassign/author?record_pk=1" in opened.text
        assert "/admin/post/_action-options/reassign/reason?record_pk=1" in opened.text

        # Action lookup requires record_pk for row action and enforces record action permission
        assert client.get("/admin/post/_action-lookup/reassign/author").status_code == 400
        assert (
            client.get(
                "/admin/post/_action-lookup/reassign/author",
                params={"record_pk": "1"},
                headers={"X-Deny-Action": "1"},
            ).status_code
            == 403
        )

        # Action lookup filters by forwarded group AND respects target view scope!
        # Non-admin forwarding group=3 (Secret, out of GroupView.get_query) gets stripped.
        probe_secret = client.get(
            "/admin/post/_action-lookup/reassign/author",
            params={"record_pk": "1", "forward": json.dumps({"group": "3"})},
            headers={"X-Role": "editor"},
        )
        assert probe_secret.status_code == 200
        assert "dan@secret.io" not in probe_secret.text

        # Valid group=2 shows cy@ops.io
        ops_lookup = client.get(
            "/admin/post/_action-lookup/reassign/author",
            params={"record_pk": "1", "forward": json.dumps({"group": "2"})},
        )
        assert ops_lookup.status_code == 200
        assert "cy@ops.io" in ops_lookup.text
        assert "ada@eng.io" not in ops_lookup.text

        # Action options for dependent reason
        reason_opts = client.get(
            "/admin/post/_action-options/reassign/reason",
            params={"record_pk": "1", "forward": json.dumps({"group": "2"})},
        )
        assert reason_opts.status_code == 200
        assert reason_opts.json()["options"] == [["ops-shift", "Ops shift"]]

        # Submitting mismatched author for group=2 rejected with 422
        bad = client.post(
            "/admin/post/1/action/reassign",
            data={"action.group": "2", "action.author": "1", "action.reason": "ops-shift"},
            headers=HX,
        )
        assert bad.status_code == 422
        assert "Choose a valid option." in bad.text

        # Submitting valid group=2, author=3, reason=ops-shift succeeds and passes ORM instances!
        ok = client.post(
            "/admin/post/1/action/reassign",
            data={"action.group": "2", "action.author": "3", "action.reason": "ops-shift"},
            headers=HX,
        )
        assert ok.status_code == 200
        assert "Assigned to cy@ops.io in Operations (ops-shift)" in ok.headers["HX-Trigger"]


def test_csv_import_and_update_enforce_field_choices(factory: AppFactory) -> None:
    app = _build_orm_app(factory)
    with TestClient(app, follow_redirects=False) as client:
        # CSV update preview rejects body="pub-a" for status="draft"
        bad_csv = b"id,status,body\n1,draft,pub-a\n"
        prev = client.post(
            "/admin/post/_import/upload?update=true",
            files={"csv": ("update.csv", bad_csv, "text/csv")},
        )
        assert prev.status_code == 422
        assert "Choose a valid option." in prev.text

        # Confirm also rejects and rolls back
        conf_bad = client.post(
            "/admin/post/_import/confirm?update=true",
            files={"csv": (None, b64encode(bad_csv).decode())},
        )
        assert conf_bad.status_code == 422
        assert "Choose a valid option." in conf_bad.text

        # Valid CSV update succeeds
        good_csv = b"id,status,body\n1,published,pub-a\n"
        conf_ok = client.post(
            "/admin/post/_import/confirm?update=true",
            files={"csv": (None, b64encode(good_csv).decode())},
        )
        assert conf_ok.status_code == 303


# ---------------------------------------------------------------------------
# 3. Inline forms, parent-bound forwarding, from_parent=True, related_create
# ---------------------------------------------------------------------------


def test_inlines_and_related_create_parent_forwarding(factory: AppFactory) -> None:
    async def seed(session: AsyncSession) -> None:
        ada = User(email="ada@x.io", active=True)
        bob = User(email="bob@x.io", active=False)
        session.add_all(
            [
                ada,
                bob,
                Post(title="Ada post", body="active-only", author=ada),
                Post(title="Bob post", body="inactive-only", author=bob),
            ]
        )

    app = factory.app(seed=seed)
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all)

    def inline_body_choices(ctx: ChoiceContext[Post]) -> Sequence[tuple[str, str]]:
        # Uses both automatic parent-bound `author` AND `from_parent=True` `parent_active`!
        author_pk = ctx.forwarded.get("author")
        active = ctx.forwarded.get("parent_active")
        if active is False:
            return (("inactive-only", "Inactive only"),)
        if author_pk == "1" or active is True:
            return (("active-only", "Active only"), ("active-extra", "Active extra"))
        return (("fallback", "Fallback"),)

    @admin.register
    class UserView(ModelView[User]):
        model = User
        form_fields = ("email", "active")
        form_inlines = ("posts",)
        related_create = ("posts",)

    @admin.register
    class PostView(ModelView[Post]):
        model = Post
        form_fields = ("title", "author", "body")
        field_choices: ClassVar[Mapping[str, FieldChoice[Post]]] = {
            "body": FieldChoices(
                choices=inline_body_choices,
                forward=("author", ForwardField("active", "parent_active", from_parent=True)),
            ),
        }

    with TestClient(app, follow_redirects=False) as client:
        # 1. Related create under active user 1 gets parent-bound author="1"
        rel_form = client.get("/admin/user/_related/1/posts/new")
        assert rel_form.status_code == 200
        assert "Active only" in rel_form.text
        assert "Inactive only" not in rel_form.text

        bad_rel = client.post(
            "/admin/user/_related/1/posts/new",
            data={"title": "Bad", "body": "inactive-only"},
        )
        assert bad_rel.status_code == 422
        assert "Choose a valid option." in bad_rel.text

        ok_rel = client.post(
            "/admin/user/_related/1/posts/new",
            data={"title": "Good", "body": "active-extra"},
        )
        assert ok_rel.status_code == 303

        # 2. Inline form on User 1 edit includes parent-forward attribute & dep config
        edit_html = client.get("/admin/user/1/edit").text
        assert 'data-inline-parent-forward="1"' in edit_html
        assert "/admin/user/_inline/posts/new?record_pk=1" in edit_html
        assert "parent_identity=user" in edit_html
        assert "parent_rel=posts" in edit_html
        assert "parent_pk=1" in edit_html

        # 3. Adding a new inline draft while toggling parent active=false via parent_forward
        draft = client.get(
            "/admin/user/_inline/posts/new",
            params={"record_pk": "1", "parent_forward": json.dumps({"active": False})},
        )
        assert draft.status_code == 200
        assert "Inactive only" in draft.text
        assert "Active only" not in draft.text

        # 4. Parent edit toggling active=false with inline body="active-only"
        # MUST reject because inline validates against parent's proposed `active=False`!
        m = marker(edit_html, "edit:1")
        rejected = client.post(
            "/admin/user/1/edit",
            data={
                "email": "ada@x.io",
                # unchecked active -> False
                m: "edit:1",
                f"{m}.title": "Ada post",
                f"{m}.body": "active-only",
            },
        )
        assert rejected.status_code == 422
        assert "Choose a valid option." in rejected.text

        # Submitting matching body="inactive-only" with parent active=False succeeds!
        accepted = client.post(
            "/admin/user/1/edit",
            data={
                "email": "ada@x.io",
                m: "edit:1",
                f"{m}.title": "Ada post",
                f"{m}.body": "inactive-only",
            },
        )
        assert accepted.status_code == 303


# ---------------------------------------------------------------------------
# 4. TableView (Core tables + AsyncConnection): dynamic choices, searchable,
#    approvals, recovery & action forms
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CoreItem:
    id: int
    region: str
    warehouse: str
    tier: str


def test_table_view_contextual_choices_searchable_approvals_and_actions(
    factory: AppFactory,
) -> None:
    meta = MetaData()
    warehouses = Table(
        "wh",
        meta,
        Column("code", String(16), primary_key=True),
        Column("region", String(16), nullable=False),
        Column("label", String(64), nullable=False),
    )
    items = Table(
        "items",
        meta,
        Column("id", Integer, primary_key=True),
        Column("region", String(16), nullable=False, default="eu"),
        Column("warehouse", String(16), nullable=False),
        Column("tier", String(16), nullable=False, default="standard"),
    )
    audit_table = define_audit_table(meta)
    approval_table = define_approval_table(meta)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        async with factory.engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                warehouses.insert(),
                [
                    {"code": "eu-1", "region": "eu", "label": "Oslo Hub"},
                    {"code": "eu-2", "region": "eu", "label": "Lisbon Hub"},
                    {"code": "us-1", "region": "us", "label": "Newark Hub"},
                ],
            )
            await conn.execute(
                items.insert(),
                [{"region": "eu", "warehouse": "eu-1", "tier": "standard"}],
            )
        yield
        await factory.engine.dispose()

    async def get_conn() -> AsyncIterator[AsyncConnection]:
        async with factory.engine.connect() as conn:
            yield conn

    def auth(request: Request) -> dict[str, str]:
        return {
            "name": request.headers.get("X-User", "ada"),
            "tier_lock": request.headers.get("X-Tier-Lock", ""),
        }

    app = FastAPI(lifespan=lifespan)
    admin = HxAdmin(
        app,
        connection=get_conn,
        auth=auth,
        audit_table=audit_table,
        audit_actor=lambda u: u["name"],
        approval_table=approval_table,
    )

    async def search_warehouses(ctx: ChoiceContext[CoreItem]) -> Sequence[tuple[str, str]]:
        region = ctx.forwarded.get("region")
        if not region:
            return ()
        stmt = select(warehouses.c.code, warehouses.c.label).where(warehouses.c.region == region)
        if ctx.search:
            stmt = stmt.where(warehouses.c.label.ilike(f"%{ctx.search}%"))
        rows = (await ctx.database.execute(stmt.order_by(warehouses.c.code))).all()
        return [(r.code, r.label) for r in rows]

    async def resolve_warehouses(
        ctx: ChoiceContext[CoreItem], keys: Sequence[str]
    ) -> Mapping[str, str]:
        region = ctx.forwarded.get("region")
        if not region or not keys:
            return {}
        stmt = select(warehouses.c.code, warehouses.c.label).where(
            warehouses.c.region == region, warehouses.c.code.in_(list(keys))
        )
        rows = (await ctx.database.execute(stmt)).all()
        return {r.code: r.label for r in rows}

    def allowed_tiers(ctx: ChoiceContext[CoreItem]) -> Sequence[tuple[str, str]]:
        if ctx.user["tier_lock"] == "standard":
            return (("standard", "Standard"),)
        return (("standard", "Standard"), ("priority", "Priority"))

    @admin.register
    class CoreItemView(TableView[CoreItem]):
        table = items
        audit_fields = ("region", "warehouse", "tier")
        approval_fields = ("tier",)
        can_reverse = True
        list_columns = ("id", "region", "warehouse", "tier")
        field_choices: ClassVar[Mapping[str, FieldChoice[CoreItem]]] = {
            "region": FieldChoices(choices=lambda _: (("eu", "Europe"), ("us", "United States"))),
            "warehouse": FieldChoices(
                choices=search_warehouses,
                forward=("region",),
                searchable=True,
                resolve=resolve_warehouses,
            ),
            "tier": FieldChoices(choices=allowed_tiers),
        }

        def map_row(self, row: Mapping[str, Any]) -> CoreItem:
            return CoreItem(row["id"], row["region"], row["warehouse"], row["tier"])

        def is_approval_allowed(self, request: Request, obj: CoreItem) -> bool:
            return request.state.hxadmin_user["name"] == "reviewer"

        @action(
            "relocate",
            fields=(
                ExtraField("region", "str", required=True),
                ExtraField("warehouse", "str", required=True),
            ),
            field_choices={
                "region": FieldChoices(
                    choices=lambda _: (("eu", "Europe"), ("us", "United States"))
                ),
                "warehouse": FieldChoices(
                    choices=search_warehouses,
                    forward=("region",),
                    searchable=True,
                    resolve=resolve_warehouses,
                ),
            },
        )
        async def relocate(
            self,
            request: Request,
            conn: AsyncConnection,
            obj: CoreItem,
            *,
            region: str,
            warehouse: str,
        ) -> ActionResult:
            await conn.execute(
                self.table.update()
                .where(self.table.c.id == obj.id)
                .values(region=region, warehouse=warehouse)
            )
            return ActionResult.message(f"Relocated to {region}/{warehouse}")

    with TestClient(app, follow_redirects=False) as client:
        # 1. Searchable FieldChoices on TableView via AsyncConnection
        lookup = client.get(
            "/admin/items/_lookup/warehouse",
            params={"forward": json.dumps({"region": "eu"}), "q": "Lisbon"},
        )
        assert lookup.status_code == 200
        assert "Lisbon Hub" in lookup.text
        assert "Oslo Hub" not in lookup.text
        assert "Newark Hub" not in lookup.text

        # _field-options validates selected key via custom resolve()
        opts = client.get(
            "/admin/items/_field-options/warehouse",
            params=[
                ("forward", json.dumps({"region": "us"})),
                ("selected", "eu-1"),
                ("selected", "us-1"),
            ],
        )
        assert opts.status_code == 200
        assert opts.json() == {"options": [], "valid_selected": [["us-1", "Newark Hub"]]}

        # 2. Create enforces searchable dependent FieldChoices
        bad_create = client.post(
            "/admin/items/new",
            data={"region": "eu", "warehouse": "us-1", "tier": "standard"},
        )
        assert bad_create.status_code == 422
        assert "Choose a valid option." in bad_create.text

        ok_create = client.post(
            "/admin/items/new",
            data={"region": "us", "warehouse": "us-1", "tier": "priority"},
        )
        assert ok_create.status_code == 303

        # 3. Edit page renders resolved chip label for searchable FieldChoices
        edit = client.get("/admin/items/2/edit")
        assert edit.status_code == 200
        assert "Newark Hub" in edit.text

        # 4. TableView action form enforces dependent searchable FieldChoices
        bad_act = client.post(
            "/admin/items/1/action/relocate",
            data={"action.region": "us", "action.warehouse": "eu-1"},
            headers=HX,
        )
        assert bad_act.status_code == 422
        ok_act = client.post(
            "/admin/items/1/action/relocate",
            data={"action.region": "us", "action.warehouse": "us-1"},
            headers=HX,
        )
        assert ok_act.status_code == 200
        assert "Relocated to us/us-1" in ok_act.headers["HX-Trigger"]

        # 5. Approval form & decision enforce FieldChoices (even if rule tightens before approval!)
        req_form = client.get("/admin/items/1/_request-change")
        assert req_form.status_code == 200
        token = re.search(r'name="_baseline" value="([^"]+)"', req_form.text)
        assert token is not None
        submitted = client.post(
            "/admin/items/1/_request-change",
            data={"_baseline": token[1], "_reason": "Upgrade tier", "tier": "priority"},
        )
        assert submitted.status_code == 303
        approve_url = submitted.headers["location"] + "/approved"

        # If reviewer's context no longer allows "priority", approval is rejected with 409!
        blocked = client.post(
            approve_url,
            headers={"X-User": "reviewer", "X-Tier-Lock": "standard"},
        )
        assert blocked.status_code == 409

        # When allowed, approval succeeds!
        approved = client.post(approve_url, headers={"X-User": "reviewer"})
        assert approved.status_code == 303


# ---------------------------------------------------------------------------
# 5. Client-side JS cascading, invalidation, aborting & inline isolation
# ---------------------------------------------------------------------------


@needs_node
def test_js_cascading_invalidation_abort_and_inline_isolation(factory: AppFactory) -> None:
    app = _build_orm_app(factory)
    with TestClient(app) as client:
        html = client.get("/admin/post/new").text

    probe = """
    function makeOption(val, label) {
      return { value: val, textContent: label };
    }
    function makeSelect(name, initial) {
      return {
        tagName: "SELECT",
        name,
        value: initial,
        disabled: false,
        options: [],
        replaceChildren(...nodes) { this.options = nodes; },
      };
    }
    function makeCombobox(name, multiple, initial) {
      const comp = factories.combobox(name, multiple, initial);
      comp.$el = {
        dispatched: [],
        dispatchEvent(evt) { this.dispatched.push(evt.type); },
        querySelector(sel) {
          if (sel === ".combobox-options") return comp._optsEl;
          if (sel === 'input[role="combobox"]') return comp._inputEl;
          return null;
        },
      };
      comp._optsEl = { innerHTML: "stale" };
      comp._inputEl = {
        events: [],
        dispatchEvent(evt) { this.events.push(evt.type); },
      };
      comp.$nextTick = (fn) => fn();
      return comp;
    }
    function makeWrapper(field, prefix, dep, { select, combobox } = {}) {
      const box = combobox ? { _hxCombobox: combobox } : null;
      return {
        dataset: Object.assign(
          { field, fieldPrefix: prefix },
          dep ? { fieldDep: JSON.stringify(dep) } : {}
        ),
        querySelector(sel) {
          if (sel === ".combobox") return box;
          if (sel === "select") return select || null;
          return null;
        },
        querySelectorAll(sel) {
          if (sel === "[name]" && select) return [select];
          return [];
        },
      };
    }
    document.createElement = (tag) => ({ tagName: tag.toUpperCase(), value: "", textContent: "" });

    // Build a form with 3-level cascade: country -> region (select) -> city (combobox)
    // Plus two inline rows (rowA with from_parent: true on country, rowB isolated)
    const countrySel = makeSelect("country", "US");
    const regionSel = makeSelect("region", "idf");
    const cityBox = makeCombobox("city", true, [
      { pk: "75", label: "Paris" },
      { pk: "100", label: "KeepMe" },
    ]);
    const inlineACity = makeCombobox(
      "_hx_inline.0.aaa.city", false, [{ pk: "75", label: "Paris" }]
    );
    const inlineBSelect = makeSelect("_hx_inline.0.bbb.sub", "old");

    const wrappers = [
      makeWrapper("country", "", null, { select: countrySel }),
      makeWrapper(
        "region",
        "",
        {
          url: "/admin/x/_field-options/region",
          forward: [{ source: "country", key: "country", parent: false }],
          kind: "select",
          required: true,
          multiple: false,
        },
        { select: regionSel }
      ),
      makeWrapper(
        "city",
        "",
        {
          url: "/admin/x/_field-options/city",
          forward: [
            { source: "country", key: "country", parent: false },
            { source: "region", key: "region", parent: false },
          ],
          kind: "combobox",
          required: false,
          multiple: true,
        },
        { combobox: cityBox }
      ),
      makeWrapper(
        "city",
        "_hx_inline.0.aaa.",
        {
          url: "/admin/x/_field-options/city?parent_identity=p&parent_rel=r",
          forward: [{ source: "country", key: "country", parent: true }],
          kind: "combobox",
          required: false,
          multiple: false,
        },
        { combobox: inlineACity }
      ),
      makeWrapper(
        "sub",
        "_hx_inline.0.bbb.",
        {
          url: "/admin/x/_field-options/sub",
          forward: [{ source: "local_ctrl", key: "local_ctrl", parent: false }],
          kind: "select",
          required: false,
          multiple: false,
        },
        { select: inlineBSelect }
      ),
    ];
    const form = {
      querySelectorAll(sel) {
        if (sel === "[data-field]") return wrappers;
        return [];
      },
    };

    const requests = [];
    async function mockFetch(url) {
      requests.push(url);
      if (url.includes("/region")) {
        return {
          ok: true,
          async json() {
            return { options: [["ca", "California"], ["ny", "New York"]], valid_selected: [] };
          },
        };
      }
      if (url.includes("parent_identity=p")) {
        return { ok: true, async json() { return { options: [], valid_selected: [] }; } };
      }
      if (url.includes("/city")) {
        return {
          ok: true,
          async json() {
            return { options: [], valid_selected: [["100", "KeepMe"]] };
          },
        };
      }
      throw new Error("unexpected url " + url);
    }

    (async () => {
      await window.hxadminDependencies.handleFieldChange(form, "", "country", mockFetch);

      // Verify combobox pick notifies change and maybeLoad works once until invalidated
      cityBox.maybeLoad();
      cityBox.maybeLoad();
      const loadCountBefore = cityBox._inputEl.events.length;
      cityBox.invalidateOptions();
      cityBox.maybeLoad();
      const loadCountAfter = cityBox._inputEl.events.length;
      cityBox.pick("200", "Austin");

      // Verify htmx:config:request injects forward and parent_forward
      const body = new FormData();
      const comboboxInput = {
        matches: (s) => s === 'input[role="combobox"]',
        closest: (s) => (s === "[data-field-dep]" ? wrappers[3] : form),
      };
      fire("htmx:config:request", {
        detail: { ctx: { sourceElement: comboboxInput, request: { method: "GET", body } } },
      });

      console.log(JSON.stringify({
        requests,
        regionValue: regionSel.value,
        regionOptions: regionSel.options.map((o) => [o.value, o.textContent]),
        citySelected: cityBox.selected,
        cityOptsCleared: cityBox._optsEl.innerHTML === "",
        inlineACitySelected: inlineACity.selected,
        inlineBUnchanged: inlineBSelect.value === "old",
        loadCounts: [loadCountBefore, loadCountAfter],
        pickNotified: cityBox.$el.dispatched.includes("change"),
        htmxParentForward: body.get("parent_forward"),
      }));
    })();
    """
    result = run_layout_js(html, probe)
    # 1. Strict topological order: region fetched first, THEN city receives cleared region=null!
    assert len(result["requests"]) == 3
    assert "/region?" in result["requests"][0]
    assert "/city?" in result["requests"][1]
    assert (
        '"region":null' in result["requests"][1] or "%22region%22%3Anull" in result["requests"][1]
    )
    assert "parent_identity=p" in result["requests"][2]
    # 2. Invalidated region cleared to "" with blank placeholder + new options
    assert result["regionValue"] == ""
    assert result["regionOptions"] == [["", "—"], ["ca", "California"], ["ny", "New York"]]
    # 3. City pruned invalidated "75" (Paris), kept "100" (KeepMe), then picked "200" (Austin)
    assert result["citySelected"] == [
        {"pk": "100", "label": "KeepMe"},
        {"pk": "200", "label": "Austin"},
    ]
    assert result["cityOptsCleared"] is True
    # 4. Inline row A cleared via from_parent=true; inline row B completely untouched!
    assert result["inlineACitySelected"] == []
    assert result["inlineBUnchanged"] is True
    # 5. Combobox lazy load fires once until invalidated, and pick notifies change
    assert result["loadCounts"] == [1, 2]
    assert result["pickNotified"] is True
    # 6. htmx:config:request attached parent_forward for inline combobox
    assert json.loads(result["htmxParentForward"]) == {"country": "US"}


# ---------------------------------------------------------------------------
# 6. Demo smoke tests (ORM demo + Core Tables demo)
# ---------------------------------------------------------------------------


def test_orm_demo_dependent_assignee_and_contextual_choices() -> None:
    pytest.importorskip("demos.orm")
    from demos.orm import app as demo
    from demos.orm.auth import DEMO_PASSWORD

    with TestClient(demo.app, follow_redirects=False) as client:
        # Sign in as Ada (full access)
        login = client.post(
            "/login", data={"username": "ada@example.com", "password": DEMO_PASSWORD}
        )
        assert login.status_code == 303

        # Website (project 1) members are Ada & Grace, not Linus
        r1 = client.get(
            "/admin/task/_lookup/assignee",
            params={"forward": json.dumps({"project": "1"})},
        )
        assert r1.status_code == 200
        assert "Ada Lovelace" in r1.text
        assert "Grace Hopper" in r1.text
        assert "Linus Torvalds" not in r1.text

        # Kernel (project 2) members are Linus & Ada, not Grace
        r2 = client.get(
            "/admin/task/_lookup/assignee",
            params={"forward": json.dumps({"project": "2"})},
        )
        assert r2.status_code == 200
        assert "Linus Torvalds" in r2.text
        assert "Grace Hopper" not in r2.text

        # Status=done restricts priority choices to 1..3
        prio = client.get(
            "/admin/task/_field-options/priority",
            params={"forward": json.dumps({"status": "done"})},
        )
        assert prio.status_code == 200
        assert [k for k, _ in prio.json()["options"]] == ["1", "2", "3"]

        # Creating a task on Website (1) assigned to Linus (not a member!) is rejected!
        # Find Linus's id from Kernel lookup
        m = re.search(r'pick\("(\d+)", "Linus Torvalds"\)', r2.text)
        assert m is not None
        linus_id = m[1]
        bad_task = client.post(
            "/admin/task/new",
            data={
                "title": "Invalid assignment",
                "project": "1",
                "assignee": linus_id,
                "status": "todo",
                "priority": "3",
            },
        )
        assert bad_task.status_code == 422
        assert "Choose a valid option." in bad_task.text


def test_tables_demo_core_dynamic_currency_choices() -> None:
    pytest.importorskip("demos.tables")
    from demos.tables import app as demo
    from demos.tables.auth import DEMO_EMAIL, DEMO_PASSWORD

    with TestClient(demo.app, follow_redirects=False) as client:
        login = client.post("/login", data={"username": DEMO_EMAIL, "password": DEMO_PASSWORD})
        assert login.status_code == 303

        form = client.get("/core-admin/products/new")
        assert form.status_code == 200
        assert "EUR (base)" in form.text
        assert "CHF" in form.text
        assert "USD" in form.text

        bad = client.post(
            "/core-admin/products/new",
            data={"sku": "BAD-99", "name": "Bad Currency", "price": "10.00", "currency": "ZZZ"},
        )
        assert bad.status_code == 422
        assert "Choose a valid option." in bad.text


def test_malformed_forward_payload_and_inaccessible_target(factory: AppFactory) -> None:
    app = _build_orm_app(factory)
    with TestClient(app) as client:
        assert (
            client.get("/admin/post/_lookup/author", params={"forward": "{not-json"}).status_code
            == 400
        )
        assert (
            client.get("/admin/post/_lookup/author", params={"forward": "[1, 2]"}).status_code
            == 400
        )
        assert (
            client.get(
                "/admin/post/_field-options/body", params={"forward": "x" * 9000}
            ).status_code
            == 400
        )
        assert client.get("/admin/post/_field-options/nonexistent").status_code == 404
        assert (
            client.get(
                "/admin/post/_action-options/reassign/nonexistent", params={"record_pk": "1"}
            ).status_code
            == 404
        )


@needs_node
def test_js_stale_inflight_response_does_not_overwrite_newer_options(
    factory: AppFactory,
) -> None:
    app = _build_orm_app(factory)
    with TestClient(app) as client:
        html = client.get("/admin/post/new").text

    probe = """
    document.createElement = (tag) => ({ tagName: tag.toUpperCase(), value: "", textContent: "" });
    const ctrl = { tagName: "SELECT", name: "a", value: "first", disabled: false };
    const depSel = {
      tagName: "SELECT", name: "b", value: "", disabled: false, options: [],
      replaceChildren(...nodes) { this.options = nodes; },
    };
    const wrappers = [
      {
        dataset: { field: "a", fieldPrefix: "" },
        querySelector: () => null,
        querySelectorAll: () => [ctrl],
      },
      {
        dataset: {
          field: "b",
          fieldPrefix: "",
          fieldDep: JSON.stringify({
            url: "/admin/x/_field-options/b",
            forward: [{ source: "a", key: "a", parent: false }],
            kind: "select",
            required: false,
            multiple: false,
          }),
        },
        querySelector: (sel) => (sel === "select" ? depSel : null),
        querySelectorAll: () => [depSel],
      },
    ];
    const form = { querySelectorAll: () => wrappers };

    let resolveFirst;
    let firstAborted = false;
    function mockFetch(url, opts) {
      if (url.includes("first")) {
        opts.signal.addEventListener("abort", () => { firstAborted = true; });
        return new Promise((res) => { resolveFirst = res; });
      }
      return Promise.resolve({
        ok: true,
        async json() { return { options: [["new", "New"]], valid_selected: [] }; },
      });
    }

    (async () => {
      const p1 = window.hxadminDependencies.handleFieldChange(form, "", "a", mockFetch);
      ctrl.value = "second";
      const p2 = window.hxadminDependencies.handleFieldChange(form, "", "a", mockFetch);
      await p2;
      resolveFirst({
        ok: true,
        async json() { return { options: [["stale", "Stale"]], valid_selected: [] }; },
      });
      await p1;
      console.log(JSON.stringify({
        firstAborted,
        finalOptions: depSel.options.map((o) => [o.value, o.textContent]),
      }));
    })();
    """
    result = run_layout_js(html, probe)
    assert result["firstAborted"] is True
    assert result["finalOptions"] == [["", "—"], ["new", "New"]]


def test_audit_recovery_enforces_field_choices(factory: AppFactory) -> None:
    async def seed(session: AsyncSession) -> None:
        user = User(email="ada@x.io")
        session.add_all(
            [user, Post(title="One", body="alpha", status=PostStatus.draft, author=user)]
        )

    def auth(request: Request) -> dict[str, bool]:
        return {"restrict": request.headers.get("X-Restrict") == "1"}

    audit_table = define_audit_table(Base.metadata)
    app = factory.app(seed=seed)
    admin = HxAdmin(
        app,
        session=factory.get_session,
        auth=auth,
        audit_table=audit_table,
        audit_actor=lambda _: "ada",
    )

    @admin.register
    class PostView(ModelView[Post]):
        model = Post
        audit_fields = ("body",)
        can_reverse = True
        field_choices: ClassVar[Mapping[str, FieldChoice[Post]]] = {
            "body": FieldChoices(
                choices=lambda ctx: (
                    (("beta", "Beta"),)
                    if ctx.user["restrict"]
                    else (("alpha", "Alpha"), ("beta", "Beta"))
                )
            )
        }

    try:
        with TestClient(app, follow_redirects=False) as client:
            # Edit body from alpha -> beta (creates audit entry #1)
            resp = client.post(
                "/admin/post/1/edit",
                data={
                    "title": "One",
                    "body": "beta",
                    "status": "draft",
                    "score": "0",
                    "author": "1",
                },
            )
            assert resp.status_code == 303
            history = client.get("/admin/post/_history/1").text
            m = re.search(r"/admin/post/_reverse/(\d+)", history)
            assert m is not None
            entry_id = m[1]
            # With X-Restrict=1 ("alpha" no longer allowed), reversing back to "alpha" is blocked!
            preview = client.get(f"/admin/post/_reverse/{entry_id}", headers={"X-Restrict": "1"})
            assert preview.status_code == 422
            # Without restriction, reverse preview succeeds!
            ok_preview = client.get(f"/admin/post/_reverse/{entry_id}")
            assert ok_preview.status_code == 200
    finally:
        Base.metadata.remove(audit_table)
