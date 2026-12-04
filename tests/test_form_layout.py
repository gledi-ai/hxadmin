from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from hxadmin import (
    ExtraField,
    Field,
    FileField,
    FormLayout,
    FormRow,
    FormSection,
    FormTab,
    FormTabs,
    HxAdmin,
    LocalFileStorage,
    ModelView,
)
from tests.conftest import AppFactory, Post, User, allow_all, make_engine
from tests.html import tag
from tests.test_detail import seed
from tests.test_inlines import marker

HX = {"HX-Request": "true"}


def test_orm_demo_renders_project_and_task_layouts(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("itsdangerous")
    pytest.importorskip("demos.orm")
    from demos.orm import app as demo
    from demos.orm import db
    from demos.orm.auth import DEMO_PASSWORD

    engine = make_engine()
    sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "sessionmaker", sessionmaker)
    monkeypatch.setattr(demo, "engine", engine)
    monkeypatch.setattr(demo, "sessionmaker", sessionmaker)
    with TestClient(demo.app) as client:
        login = client.post(
            "/login",
            data={"username": "ada@example.com", "password": DEMO_PASSWORD},
            follow_redirects=False,
        )
        assert login.status_code == 303
        project = client.get("/admin/project/1/edit")
        assert project.status_code == 200
        assert 'aria-label="Project settings"' in project.text
        assert "Add task" in project.text
        task = client.get("/admin/task/1/edit")
        assert task.status_code == 200
        assert "Schedule" in task.text
        assert " open" not in tag(task.text, '<details class="rounded-lg')
        assert 'name="due_date"' in task.text


def build_app(factory: AppFactory, storage: Path) -> FastAPI:
    app = factory.app(seed=seed)
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all)

    @admin.register
    class UserView(ModelView[User]):
        model = User
        form_fields = ("email", "active")
        form_inlines = ("posts",)
        related_create = ("posts",)
        form_layout = (
            FormTabs(
                "User settings", (FormTab("Account", ("email",)), FormTab("Posts", ("posts",)))
            ),
        )

    @admin.register
    class PostView(ModelView[Post]):
        model = Post
        form_fields = (
            "title",
            "author",
            "score",
            "status",
            Field("published_at", "datetime"),
            FileField("body", LocalFileStorage(storage)),
            ExtraField("note", "str", required=True),
        )
        form_layout = (
            FormTabs(
                "Post settings",
                (
                    FormTab("Overview", (FormRow(("title", "author")),)),
                    FormTab("Attachment", (FormSection("File and note", ("body", "note"), True),)),
                    FormTab("Options", (FormRow(("score", "status", "published_at")),)),
                ),
            ),
        )
        edit_form_layout = (FormSection("Edit post", ("title", "score"), False),)

    return app


def test_layout_preserves_values_and_opens_invalid_panels(
    factory: AppFactory, tmp_path: Path
) -> None:
    with TestClient(build_app(factory, tmp_path)) as client:
        form = client.get("/admin/post/new").text
        assert 'data-initial-tab="0"' in form
        assert 'style="--hx-form-columns: 2"' in form
        assert " open" not in tag(form, '<details class="rounded-lg')
        response = client.post(
            "/admin/post/new",
            headers=HX,
            data={"title": "Keep this title", "author": "1", "note": "", "score": "bad"},
            files={"body": ("notes.txt", b"Draft notes")},
        )
        assert response.status_code == 422
        assert "<html" not in response.text
        assert 'data-initial-tab="1"' in response.text
        assert " open" in tag(response.text, '<details class="rounded-lg')
        assert 'aria-invalid="true"' in tag(response.text, 'name="score"')
        assert 'value="Keep this title"' in response.text
        assert 'value="bad"' in response.text
        assert 'enctype="multipart/form-data"' in response.text

        edit = client.get("/admin/post/1/edit").text
        assert "Edit post" in edit
        assert 'data-initial-tab="' not in edit
        assert 'id="f-author"' in edit
        assert 'name="body"' in edit


def test_inline_and_related_forms_resolve_the_child_layout(
    factory: AppFactory, tmp_path: Path
) -> None:
    with TestClient(build_app(factory, tmp_path)) as client:
        form = client.get("/admin/user/1/edit").text
        posts_panel = 'data-form-tab-heading class="text-sm font-semibold">Posts'
        assert form.index(posts_panel) < form.index("Add post") < form.index('name="active"')
        existing = marker(form, "edit:1")
        assert f'name="{existing}.title"' in form
        assert f'id="f-{existing}.author"' not in form
        inline = client.get("/admin/user/_inline/posts/new", headers=HX).text
        draft = marker(inline, "new")
        assert f'name="{draft}.title"' in inline
        assert f'id="f-{draft}.author"' not in inline
        assert 'style="--hx-form-columns: 1"' in inline
        related = client.get("/admin/user/_related/1/posts/new", headers=HX).text
        assert 'name="title"' in related
        assert 'id="f-author"' not in related
        assert 'aria-label="Post settings"' in related

        response = client.post(
            "/admin/user/1/edit",
            headers=HX,
            data={"email": "ada@x.io", draft: "new", f"{draft}.title": "Child title"},
        )
        assert response.status_code == 422
        assert 'aria-label="User settings"' in response.text
        assert response.text.count('data-initial-tab="1"') == 2
        assert f'name="{draft}.title"' in response.text
        assert 'value="Child title"' in response.text


@pytest.mark.parametrize(
    ("layout", "message"),
    [
        (("unknown",), "is not a field or inline"),
        (("email", FormSection("Account", ("email",))), "placed more than once"),
        ((FormRow(()),), "FormRow requires field names"),
        ((FormSection("", ("email",)),), "FormSection requires a label and items"),
        ((FormTabs("Settings", (FormTab("Empty", ()),)),), "each FormTab requires a label"),
    ],
)
def test_invalid_layout_fails_at_registration(layout: FormLayout, message: str) -> None:
    class UserView(ModelView[User]):
        model = User
        form_layout = layout

    with pytest.raises(ValueError, match=message):
        UserView()
