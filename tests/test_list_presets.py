import re
from collections.abc import AsyncIterator
from html import unescape

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request

from hxadmin import HxAdmin, ListPreset, ModelView, TableView, define_saved_views_table
from tests.conftest import AppFactory, Base, Post, allow_all
from tests.html import tag
from tests.test_filters import seed


class PostView(ModelView[Post]):
    model = Post
    list_columns = ("title", "status")
    list_filters = ("status", "score")
    searchable = ("title",)
    export_formats = ("csv",)
    list_presets = (ListPreset("published", "Published posts", filters={"status": "published"}),)
    default_list_preset = "published"


def test_configured_preset_defaults_can_be_refined_and_exported(factory: AppFactory) -> None:
    app = factory.app(seed=seed)
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all)
    admin.register(PostView)
    with TestClient(app) as client:
        default = client.get("/admin/post/")
        assert default.status_code == 200
        assert "Published posts" in default.text
        assert "Alpha" in default.text
        assert "Beta" not in default.text
        assert "/admin/post/?preset=all" in default.text
        assert "Beta" in client.get("/admin/post/?preset=all").text
        assert "Beta" in client.get("/admin/post/?q=Beta").text
        cleared = client.get("/admin/post/?preset=published&preset_state=1")
        assert "Beta" in cleared.text

        url = "/admin/post/?preset=published&f.score.min=3"
        refined = client.get(url)
        assert "Gamma 100%" in refined.text
        assert "Alpha" not in refined.text
        assert "Beta" not in refined.text
        listing = client.get("/admin/post/_export/csv?preset=published&f.score.min=3")
        assert listing.content.decode("utf-8-sig") == "Title,Status\r\nGamma 100%,published\r\n"
        partial = client.get(url, headers={"HX-Request": "true"})
        assert 'name="preset" value="published"' in partial.text
        assert 'id="list-presets"' in partial.text
        assert "preset=published&amp;preset_state=1&amp;f.status=published" in partial.text


def test_preset_retains_search_order_and_page_size_through_paging(factory: AppFactory) -> None:
    class FocusedPostView(PostView):
        page_size_options = (1, 25)
        list_presets = (
            ListPreset(
                "published",
                "Published posts",
                filters={"status": "published"},
                search="100%",
                sort=("title", "desc"),
                page_size=1,
            ),
        )

    app = factory.app(seed=seed)
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all)
    admin.register(FocusedPostView)
    with TestClient(app) as client:
        default = client.get("/admin/post/")
        assert "Gamma 100%" in default.text
        assert "Alpha" not in default.text
        assert 'value="100%"' in tag(default.text, 'id="list-q"')

        listing = client.get("/admin/post/?preset=published&q=a")
        assert "Showing 1\N{EN DASH}1 of 2" in listing.text
        assert "Gamma 100%" in listing.text
        assert "Alpha" not in listing.text
        next_page = re.search(r'href="([^"]+)"', tag(listing.text, 'aria-label="Next page"'))
        assert next_page is not None
        second = client.get(unescape(next_page[1]), headers={"HX-Request": "true"})
        assert "Showing 2\N{EN DASH}2 of 2" in second.text
        assert "Alpha" in second.text
        assert "Gamma 100%" not in second.text
        assert "Beta" not in second.text
        export = client.get("/admin/post/_export/csv?preset=published&q=a")
        assert export.content.decode("utf-8-sig") == (
            "Title,Status\r\nGamma 100%,published\r\nAlpha,published\r\n"
        )


def test_preset_survives_record_navigation_and_edit(factory: AppFactory) -> None:
    app = factory.app(seed=seed)
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all)
    admin.register(PostView)
    query = "preset=all&preset_state=1&f.status=draft"
    with TestClient(app) as client:
        listing = client.get(f"/admin/post/?{query}")
        links = re.findall(r'href="([^"]+)"[^>]*>Beta</a>', listing.text)
        assert links
        assert links[0].startswith("/admin/post/2?")
        detail = client.get(unescape(links[0]))
        assert 'href="/admin/post/?preset=all&amp;preset_state=1&amp;f.status=draft' in detail.text
        edit_links = re.findall(r'href="(/admin/post/2/edit[^"]*)"', detail.text)
        edit_page = client.get(unescape(edit_links[0]))
        post_urls = re.findall(
            r'<form data-model-form method="post" action="([^"]+)"', edit_page.text
        )
        saved = client.post(
            unescape(post_urls[0]),
            data={"title": "Updated draft", "status": "draft", "score": "2.5", "author": "2"},
            follow_redirects=False,
        )
        assert saved.status_code == 303
        assert "_list=" in saved.headers["location"]


def test_operator_can_manage_personal_views_and_share_the_list_state(factory: AppFactory) -> None:
    table = define_saved_views_table(Base.metadata)
    app = factory.app(seed=seed)
    admin = HxAdmin(
        app,
        session=factory.get_session,
        auth=allow_all,
        saved_views_table=table,
        saved_view_owner=lambda request: request.headers.get("X-Operator", "ada"),
    )
    admin.register(PostView)
    actions = "/admin/post/_saved-views"
    other = {"X-Operator": "bob"}
    with TestClient(app) as client:
        saved = client.post(
            actions,
            data={"operation": "create", "label": "My drafts", "query": "f.status=draft"},
            follow_redirects=False,
        )
        assert saved.status_code == 303
        location = saved.headers["location"]
        key = location.split("preset=")[1]
        assert key.startswith("saved-")
        listing = client.get(location)
        assert "My drafts" in listing.text
        assert "Beta" in listing.text
        assert "Alpha" not in listing.text
        assert client.get(location, headers=other).status_code == 404
        share_url = re.findall(r'href="([^"]+)"[^>]*>\s*Shareable link', listing.text)
        shared = client.get(unescape(share_url[0]), headers=other)
        assert shared.status_code == 200
        assert "Beta" in shared.text
        assert "My drafts" not in shared.text
        unauthorized = client.post(actions, data={"operation": "delete", "key": key}, headers=other)
        assert unauthorized.status_code == 404

        renamed = client.post(actions, data={"operation": "rename", "key": key, "label": "Triage"})
        assert "Triage" in renamed.text
        assert "My drafts" not in renamed.text
        updated = client.post(actions, data={"operation": "update", "key": key, "query": "q=Gamma"})
        assert "Gamma 100%" in updated.text
        assert "Beta" not in updated.text
        exported = client.get(f"/admin/post/_export/csv?preset={key}")
        assert exported.content.decode("utf-8-sig") == "Title,Status\r\nGamma 100%,published\r\n"
        client.post(actions, data={"operation": "default", "key": key})
        assert "Alpha" not in client.get("/admin/post/").text
        assert "Alpha" in client.get("/admin/post/", headers=other).text
        client.post(actions, data={"operation": "clear-default", "key": key})
        assert "Alpha" in client.get("/admin/post/").text
        client.post(actions, data={"operation": "default", "key": key})
        deleted = client.post(actions, data={"operation": "delete", "key": key})
        assert "Alpha" in deleted.text
        assert "Triage" not in deleted.text
        assert client.get(location).status_code == 404


def test_rejected_default_change_preserves_both_operators_defaults(factory: AppFactory) -> None:
    app = factory.app(seed=seed)
    admin = HxAdmin(
        app,
        session=factory.get_session,
        auth=allow_all,
        saved_views_table=define_saved_views_table(Base.metadata, name="test_view_defaults"),
        saved_view_owner=lambda request: request.headers.get("X-Operator"),
    )
    admin.register(PostView)
    actions = "/admin/post/_saved-views"
    export = "/admin/post/_export/csv"
    ada = {"X-Operator": "ada"}
    bob = {"X-Operator": "bob"}
    with TestClient(app) as client:
        keys = {}
        for operator, title in ((ada, "Beta"), (bob, "Gamma")):
            response = client.post(
                actions,
                data={"operation": "create", "label": title, "query": f"q={title}"},
                headers=operator,
                follow_redirects=False,
            )
            assert response.status_code == 303
            key = response.headers["location"].split("preset=")[1]
            keys[title] = key
            assert (
                client.post(
                    actions,
                    data={"operation": "default", "key": key},
                    headers=operator,
                    follow_redirects=False,
                ).status_code
                == 303
            )

        rejected = client.post(
            actions, data={"operation": "default", "key": keys["Gamma"]}, headers=ada
        )
        assert rejected.status_code == 404
        assert (
            client.get(
                export, params={"preset": keys["Gamma"], "preset_state": "1"}, headers=ada
            ).status_code
            == 404
        )
        assert client.get(export, headers=ada).content.decode("utf-8-sig") == (
            "Title,Status\r\nBeta,draft\r\n"
        )
        assert client.get(export, headers=bob).content.decode("utf-8-sig") == (
            "Title,Status\r\nGamma 100%,published\r\n"
        )


@pytest.mark.parametrize(
    ("data", "status"),
    [
        ({"label": "Drafts", "query": "q=Beta"}, 400),
        ({"operation": "create", "label": " ", "query": "q=Beta"}, 422),
        ({"operation": "create", "label": "Drafts"}, 422),
    ],
)
def test_invalid_saved_view_submissions_do_not_create_a_view(
    factory: AppFactory, data: dict[str, str], status: int
) -> None:
    app = factory.app(seed=seed)
    table = define_saved_views_table(Base.metadata, name="test_view_validation")
    admin = HxAdmin(
        app,
        session=factory.get_session,
        auth=allow_all,
        saved_views_table=table,
        saved_view_owner=lambda _: "ada",
    )
    admin.register(PostView)
    try:
        with TestClient(app) as client:
            response = client.post("/admin/post/_saved-views", data=data)
            assert response.status_code == status
            assert "Drafts" not in client.get("/admin/post/").text
    finally:
        Base.metadata.remove(table)


def test_core_saved_presets_respect_scope_and_replace_the_personal_default(
    factory: AppFactory,
) -> None:
    app = factory.app(seed=seed)
    posts = Base.metadata.tables["posts"]
    saved_views = define_saved_views_table(Base.metadata, name="test_core_saved_views")

    async def connection() -> AsyncIterator[AsyncConnection]:
        async with factory.engine.connect() as connection:
            yield connection

    admin = HxAdmin(
        app,
        connection=connection,
        auth=allow_all,
        saved_views_table=saved_views,
        saved_view_owner=lambda request: request.headers.get("X-Operator"),
    )

    @admin.register
    class Posts(TableView[Post]):
        table = posts
        identity = "post"
        list_columns = ("title",)
        searchable = ("title",)
        list_filters = ("score",)
        list_presets = (ListPreset("high-scores", "High scores", filters={"score.min": "3"}),)
        export_formats = ("csv",)

        def get_query(self, request: Request) -> Select:
            return super().get_query(request).where(posts.c.title != "Gamma 100%")

    actions = "/admin/post/_saved-views"
    operator = {"X-Operator": "ada"}
    with TestClient(app) as client:
        assert "Saved views" not in client.get("/admin/post/").text
        assert client.post(actions, data={"operation": "delete"}).status_code == 403
        assert "Gamma 100%" not in client.get("/admin/post/?preset=high-scores").text
        alpha, beta = [
            client.post(
                actions,
                data={"operation": "create", "label": name, "query": f"q={name}"},
                headers=operator,
                follow_redirects=False,
            )
            .headers["location"]
            .split("preset=")[1]
            for name in ("Alpha", "Beta")
        ]
        for key in (alpha, beta):
            assert (
                client.post(
                    actions, data={"operation": "default", "key": key}, headers=operator
                ).status_code
                == 200
            )
        duplicate = client.post(
            actions,
            data={"operation": "rename", "key": alpha, "label": "Beta"},
            headers=operator,
        )
        assert duplicate.status_code == 409
        default = client.get("/admin/post/_export/csv", headers=operator)
        assert default.content.decode("utf-8-sig") == "Title\r\nBeta\r\n"


@pytest.mark.parametrize(
    ("preset", "message"),
    [
        (ListPreset("all", "Reserved"), "invalid or duplicate list preset key"),
        (ListPreset("bad", "Bad filters", filters={"status": "missing"}), "invalid filter"),
        (ListPreset("bad", "Bad sort", sort=("other", "asc")), "invalid sort"),
        (ListPreset("bad", "Bad size", page_size=12), "invalid page size"),
        (ListPreset("bad", " ", filters={"status": "draft"}), "needs a label"),
        (ListPreset("bad", "Bad search", search=" "), "invalid search"),
    ],
)
def test_invalid_preset_configuration_fails_at_registration(
    factory: AppFactory, preset: ListPreset, message: str
) -> None:
    class InvalidPostView(PostView):
        list_presets = (preset,)
        default_list_preset = None

    app = factory.app()
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all)
    with pytest.raises(ValueError, match=message):
        admin.register(InvalidPostView)
