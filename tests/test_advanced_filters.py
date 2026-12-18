import json
from collections.abc import AsyncIterator, Sequence
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from starlette.requests import Request

from hxadmin import (
    ActionResult,
    CustomFilter,
    FilterGroup,
    FilterRule,
    HxAdmin,
    ListPreset,
    ModelView,
    TableView,
    action,
    define_saved_views_table,
)
from tests.conftest import AppFactory, Base, Post, User, allow_all
from tests.js import needs_node, run_layout_js
from tests.test_filters import seed

HX = {"HX-Request": "true"}


def advanced(*rules: FilterRule | FilterGroup) -> str:
    return FilterGroup("and", rules).json()


class PostView(ModelView[Post]):
    model = Post
    list_columns = ("title", "status", "score", "author")
    list_filters = ("title", "score", "status", "published_at", "author")
    custom_filters = (
        CustomFilter(
            "my_posts",
            "Assigned to me",
            lambda request: Post.author_id == int(request.headers.get("X-Author", "2")),
        ),
    )
    export_formats = ("csv",)
    export_columns = ("title",)
    page_size = 1
    page_size_options = (1, 25)

    @action("rename", bulk=True, all_matching=True)
    async def rename(
        self, request: Request, session: AsyncSession, batches: AsyncIterator[Sequence[Post]]
    ) -> ActionResult:
        async for batch in batches:
            for post in batch:
                post.title += " reviewed"
        return ActionResult.message("Reviewed")


def build(factory: AppFactory, *, scoped: bool = False) -> TestClient:
    app = factory.app(seed=seed)
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all)
    admin.register(PostView)

    @admin.register
    class UserView(ModelView[User]):
        model = User

        def get_query(self, request: Request) -> Select[User]:
            stmt = super().get_query(request)
            return stmt.where(User.active.is_(True)) if scoped else stmt

    return TestClient(app)


def test_nested_groups_share_membership_across_paging_export_and_bulk(factory: AppFactory) -> None:
    tree = advanced(
        FilterRule("score", "gte", "2"),
        FilterGroup(
            "or", (FilterRule("status", "eq", "published"), FilterRule("published_at", "empty"))
        ),
        FilterRule("my_posts", "matches"),
    )
    params = {"advanced": tree}
    with build(factory) as client:
        page = client.get("/admin/post/", params=params)
        assert page.status_code == 200
        assert "Showing 1\N{EN DASH}1 of 2" in page.text
        assert "Select all 2 matching rows" in page.text
        assert 'name="advanced"' in page.text
        second = client.get("/admin/post/", params={**params, "page": "2"}, headers=HX)
        assert "Showing 2\N{EN DASH}2 of 2" in second.text
        assert 'id="advanced-filters" hx-swap-oob="true"' in second.text
        assert "Gamma 100%" in second.text
        export = client.get("/admin/post/_export/csv", params=params)
        assert export.content.decode("utf-8-sig") == "Title\r\nBeta\r\nGamma 100%\r\n"
        assert (
            client.get(
                "/admin/post/_export/csv", params=params, headers={"X-Author": "1"}
            ).content.decode("utf-8-sig")
            == "Title\r\n"
        )
        response = client.post(
            "/admin/post/action/rename",
            data={"_all_matching": "1", "_list": urlencode(params)},
            headers=HX,
        )
        assert response.status_code == 200
        assert client.get("/admin/post/_export/csv").content.decode("utf-8-sig") == (
            "Title\r\nAlpha\r\nBeta reviewed\r\nGamma 100% reviewed\r\n"
        )


@pytest.mark.parametrize(
    ("rule", "titles"),
    [
        (FilterRule("title", "contains", "%"), ["Gamma 100%"]),
        (FilterRule("title", "not_contains", "%"), ["Alpha", "Beta"]),
        (FilterRule("title", "eq", "ALPHA"), ["Alpha"]),
        (FilterRule("title", "ne", "ALPHA"), ["Beta", "Gamma 100%"]),
        (FilterRule("title", "starts_with", "be"), ["Beta"]),
        (FilterRule("title", "ends_with", "TA"), ["Beta"]),
        (FilterRule("score", "gt", "1"), ["Beta", "Gamma 100%"]),
        (FilterRule("score", "lt", "2.5"), ["Alpha"]),
        (FilterRule("score", "lte", "2.5"), ["Alpha", "Beta"]),
        (FilterRule("score", "eq", "2.5"), ["Beta"]),
        (FilterRule("score", "ne", "2.5"), ["Alpha", "Gamma 100%"]),
        (FilterRule("status", "ne", "published"), ["Beta"]),
        (FilterRule("published_at", "not_empty"), ["Alpha", "Gamma 100%"]),
        (FilterRule("published_at", "gte", "2026-02-01"), ["Gamma 100%"]),
        (FilterRule("author", "eq", "2"), ["Beta", "Gamma 100%"]),
        (FilterRule("author", "ne", "2"), ["Alpha"]),
    ],
)
def test_operators(factory: AppFactory, rule: FilterRule, titles: list[str]) -> None:
    with build(factory) as client:
        response = client.get("/admin/post/_export/csv", params={"advanced": advanced(rule)})
        assert response.status_code == 200
        assert response.content.decode("utf-8-sig").splitlines() == ["Title", *titles]


def test_advanced_relation_filters_respect_target_scope_and_legacy_filters(
    factory: AppFactory,
) -> None:
    with build(factory, scoped=True) as client:
        query = {"advanced": advanced(FilterRule("author", "eq", "2"))}
        assert client.get("/admin/post/_export/csv", params=query).content.decode("utf-8-sig") == (
            "Title\r\n"
        )
        query = {"advanced": advanced(FilterRule("author", "ne", "2"))}
        assert client.get("/admin/post/_export/csv", params=query).content.decode("utf-8-sig") == (
            "Title\r\nAlpha\r\n"
        )
        query = {"advanced": advanced(FilterRule("author", "eq", "1")), "f.status": "draft"}
        assert client.get("/admin/post/_export/csv", params=query).content.decode("utf-8-sig") == (
            "Title\r\n"
        )
        page = client.get(
            "/admin/post/", params={"advanced": advanced(FilterRule("author", "eq", "1"))}
        )
        assert 'name="advanced"' in page.text
        assert 'name="f.author" value="1" checked' not in page.text


def test_inaccessible_relation_and_duplicate_state_are_rejected(factory: AppFactory) -> None:
    app = factory.app(seed=seed)
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all)
    admin.register(PostView)

    @admin.register
    class HiddenUsers(ModelView[User]):
        model = User

        def is_accessible(self, request: Request) -> bool:
            return False

    with TestClient(app) as client:
        assert (
            client.get(
                "/admin/post/", params={"advanced": advanced(FilterRule("author", "eq", "1"))}
            ).status_code
            == 400
        )
        assert (
            client.get(
                "/admin/post/_export/csv",
                params=[
                    ("advanced", advanced(FilterRule("title", "eq", "Beta"))),
                    ("advanced", ""),
                ],
            ).status_code
            == 400
        )


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        '{"logic":"and","rules":[]}',
        '{"logic":"xor","rules":[{}]}',
        advanced(FilterRule("body", "contains", "a")),
        advanced(FilterRule("status", "contains", "draft")),
        advanced(FilterRule("score", "gt", "nan")),
        advanced(FilterRule("author", "eq", "bad")),
        advanced(FilterRule("published_at", "empty", "2026-01-01")),
        advanced(FilterRule("my_posts", "matches", "yes")),
        advanced(*[FilterRule("title", "eq", "x")] * 33),
        advanced(FilterRule("title", "contains", "x" * 201)),
        advanced(*[FilterRule("title", "contains", "é" * 200)] * 15),
    ],
)
def test_invalid_filter_fails_closed_for_lists_exports_and_actions(
    factory: AppFactory, raw: str
) -> None:
    with build(factory) as client:
        params = {"advanced": raw}
        assert client.get("/admin/post/", params=params).status_code == 400
        assert client.get("/admin/post/_export/csv", params=params).status_code == 400
        action = client.post(
            "/admin/post/action/rename",
            data={"_all_matching": "1", "_list": urlencode(params)},
            headers=HX,
        )
        assert action.status_code == 400
        assert client.get("/admin/post/_export/csv").content.decode("utf-8-sig") == (
            "Title\r\nAlpha\r\nBeta\r\nGamma 100%\r\n"
        )


def test_advanced_presets_personal_views_and_core_scope(factory: AppFactory) -> None:
    app = factory.app(seed=seed)
    table = Base.metadata.tables["posts"]
    saved_table = define_saved_views_table(Base.metadata, name="advanced_filter_saved_views")

    async def connection() -> AsyncIterator[AsyncConnection]:
        async with factory.engine.connect() as conn:
            yield conn

    admin = HxAdmin(
        app,
        connection=connection,
        auth=allow_all,
        saved_views_table=saved_table,
        saved_view_owner=lambda _: "ada",
    )

    @admin.register
    class Posts(TableView):
        table = Base.metadata.tables["posts"]
        list_filters = ("score", "title")
        list_columns = export_columns = ("title",)
        custom_filters = (CustomFilter("above_one", "Above one", lambda _: table.c.score > 1),)
        list_presets = (
            ListPreset(
                "higher",
                "Higher scores",
                advanced=FilterGroup("and", (FilterRule("above_one", "matches"),)),
            ),
        )
        export_formats = ("csv",)

        def get_query(self, request: Request) -> Select:
            return select(table).where(table.c.title != "Gamma 100%")

        @action("rename", bulk=True, all_matching=True)
        async def rename(
            self, request: Request, conn: AsyncConnection, batches: AsyncIterator[Sequence]
        ) -> ActionResult:
            async for batch in batches:
                for row in batch:
                    await conn.execute(
                        table.update()
                        .where(table.c.id == row.id)
                        .values(title=row.title + " reviewed")
                    )
            return ActionResult.message("Reviewed")

    try:
        with TestClient(app) as client:
            export = "/admin/posts/_export/csv"
            assert client.get(export, params={"preset": "higher"}).content.decode("utf-8-sig") == (
                "Title\r\nBeta\r\n"
            )
            query = urlencode({"advanced": advanced(FilterRule("score", "lt", "2"))})
            created = client.post(
                "/admin/posts/_saved-views",
                data={"operation": "create", "label": "Lower scores", "query": query},
                follow_redirects=False,
            )
            assert created.status_code == 303
            assert "Alpha" in client.get(created.headers["location"]).text
            preset = created.headers["location"].split("?", 1)[1]
            assert (
                client.get(f"{export}?{preset}").content.decode("utf-8-sig") == "Title\r\nAlpha\r\n"
            )
            response = client.post(
                "/admin/posts/action/rename",
                data={"_all_matching": "1", "_list": preset},
                headers=HX,
            )
            assert response.status_code == 200
            assert client.get(export).content.decode("utf-8-sig") == (
                "Title\r\nAlpha reviewed\r\nBeta\r\n"
            )
    finally:
        Base.metadata.remove(saved_table)


@needs_node
def test_builder_serializes_nested_draft_and_restores_applied_state(factory: AppFactory) -> None:
    with build(factory) as client:
        html = client.get("/admin/post/").text
    probe = """
    const fields = [{ name: "title", operators: [{ name: "contains", input: true }] }];
    const builder = factories.advancedFilters(fields, "", {}, "/admin/post/", [4, 32, 4096]);
    const requests = [];
    builder.$refs = { applied: { value: "" } };
    builder.$el = { closest: () => ({
      requestSubmit() { requests.push(builder.$refs.applied.value); }
    }) };
    builder.begin();
    builder.addRule(builder.root);
    builder.root.rules[0].value = "Alpha";
    builder.addGroup(builder.root);
    const group = builder.root.rules[1];
    group.logic = "or";
    const invalid = builder.valid;
    group.rules[0].value = "Beta";
    builder.addRule(group);
    group.rules[1].value = "Gamma";
    builder.apply();
    builder.cancel();
    console.log(JSON.stringify([invalid, requests, builder.$refs.applied.value]));
    """
    invalid, requests, restored = run_layout_js(html, probe)
    assert not invalid
    assert json.loads(requests[0]) == json.loads(
        advanced(
            FilterRule("title", "contains", "Alpha"),
            FilterGroup(
                "or",
                (FilterRule("title", "contains", "Beta"), FilterRule("title", "contains", "Gamma")),
            ),
        )
    )
    assert restored == ""
