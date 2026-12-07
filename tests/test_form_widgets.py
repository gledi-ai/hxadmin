import re
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import JSON, ForeignKey
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column, relationship
from starlette.requests import Request

from hxadmin import ExtraField, Field, FormWidget, HxAdmin, ModelView
from tests.conftest import AppFactory, Base, User, allow_all
from tests.test_import import confirm, preview


class Article(Base):
    __tablename__ = "widget_articles"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str]
    labels: Mapped[list[str]] = mapped_column(JSON)
    notes: Mapped[list["ArticleNote"]] = relationship(back_populates="article")


class ArticleNote(Base):
    __tablename__ = "widget_article_notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    text: Mapped[str]
    labels: Mapped[list[str]] = mapped_column(JSON)
    article_id: Mapped[int] = mapped_column(ForeignKey("widget_articles.id"))
    article: Mapped[Article] = relationship(back_populates="notes")


def parse_labels(raw: str) -> list[str]:
    if "[" in raw:
        raise ValueError("Enter comma-separated labels.")
    return [label.strip() for label in raw.split(",") if label.strip()]


def validate_labels(labels: list[str]) -> None:
    if len(labels) != len(set(labels)):
        raise ValueError("Each label must be unique.")


@pytest.fixture
def labels_widget(tmp_path: Path) -> FormWidget:
    (tmp_path / "labels.html").write_text(
        '<input data-label-editor id="{{ control_id }}" name="{{ control_name }}" '
        "value=\"{{ value if value is string else (value or [])|join(', ') }}\" "
        '{% if error %}aria-invalid="true" aria-describedby="{{ error_id }}"{% endif %}>'
    )
    return FormWidget("labels.html", parse=parse_labels, validate=validate_labels)


@pytest.fixture
def widget_client(
    factory: AppFactory, tmp_path: Path, labels_widget: FormWidget
) -> Iterator[TestClient]:
    app = factory.app()
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all, templates_dir=tmp_path)

    @admin.register
    class ArticleView(ModelView[Article]):
        model = Article
        form_fields = ("title", Field("labels", "json", widget=labels_widget))
        form_inlines = ("notes",)
        import_columns = ("title", "labels")
        import_match_fields = ("title",)
        import_update_columns = ("labels",)

    @admin.register
    class NoteView(ModelView[ArticleNote]):
        model = ArticleNote
        form_fields = ("text", "article", Field("labels", "json", widget=labels_widget))

    with TestClient(app) as client:
        yield client


def test_custom_widget_parses_validates_and_redisplays(widget_client: TestClient) -> None:
    client = widget_client
    form = client.get("/admin/article/new").text
    assert '<label for="f-labels"' in form
    assert 'data-label-editor id="f-labels" name="labels" value=""' in form

    for labels, message in [
        ("[alpha]", "Enter comma-separated labels."),
        ("alpha, alpha", "Each label must be unique."),
    ]:
        response = client.post("/admin/article/new", data={"title": "Story", "labels": labels})
        assert response.status_code == 422
        assert f'value="{labels}"' in response.text
        assert 'aria-describedby="f-labels-error"' in response.text
        assert message in response.text
    saved = client.post("/admin/article/new", data={"title": "Story", "labels": "alpha,beta"})
    assert saved.url.path == "/admin/article/1"

    form = client.get("/admin/article/1/edit").text
    assert 'name="labels" value="alpha, beta"' in form
    saved = client.post("/admin/article/1/edit", data={"title": "Story", "labels": "gamma,delta"})
    assert saved.url.path == "/admin/article/1"
    assert 'name="labels" value="gamma, delta"' in client.get("/admin/article/1/edit").text


def test_custom_widget_reuses_the_same_template_and_parser_in_an_inline(
    widget_client: TestClient,
) -> None:
    client = widget_client
    row = client.get("/admin/article/_inline/notes/new", headers={"HX-Request": "true"}).text
    match = re.search(r'name="(_hx_inline\.[\w.]+)" value="new"', row)
    assert match is not None
    marker = match[1]
    assert f'data-label-editor id="f-{marker}.labels" name="{marker}.labels"' in row

    data = {
        "title": "Story",
        "labels": "parent",
        marker: "new",
        f"{marker}.text": "First note",
        f"{marker}.labels": "child,child",
    }
    rejected = client.post("/admin/article/new", data=data)
    assert rejected.status_code == 422
    assert f'name="{marker}.labels" value="child,child"' in rejected.text
    assert f'aria-describedby="f-{marker}.labels-error"' in rejected.text
    assert "Each label must be unique." in rejected.text

    data[f"{marker}.labels"] = "first,second"
    saved = client.post("/admin/article/new", data=data)
    assert saved.url.path == "/admin/article/1"
    assert 'name="labels" value="first, second"' in client.get("/admin/articlenote/1/edit").text


def test_csv_import_uses_column_format_even_with_a_custom_widget(
    widget_client: TestClient,
) -> None:
    client = widget_client
    path = "/admin/article/_import"
    uploaded = preview(client, path, b'title,labels\nStory,"[""alpha""]"\n')
    assert uploaded.status_code == 200
    assert confirm(client, path, uploaded.text).status_code == 303

    uploaded = preview(client, path, b'title,labels\nStory,"[""beta""]"\n', update=True)
    assert uploaded.status_code == 200
    assert confirm(client, path, uploaded.text, update=True).status_code == 303
    assert 'name="labels" value="beta"' in client.get("/admin/article/1/edit").text


def test_custom_widget_defaults_and_typed_values_on_form_only_fields(
    factory: AppFactory, tmp_path: Path, labels_widget: FormWidget
) -> None:
    app = factory.app()
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all, templates_dir=tmp_path)
    submitted: list[Mapping[str, object]] = []

    @admin.register
    class UserView(ModelView[User]):
        model = User
        form_fields = (
            "email",
            ExtraField("labels", "json", widget=labels_widget, required=True),
            ExtraField("optional_labels", "json", widget=labels_widget),
        )

        async def on_save_form(
            self,
            request: Request,
            session: AsyncSession,
            obj: User,
            *,
            created: bool,
            extra: Mapping[str, object],
        ) -> None:
            submitted.append(extra)

    with TestClient(app) as client:
        data = {"email": "jules@example.com"}
        rejected = client.post("/admin/user/new", data=data)
        assert rejected.status_code == 422
        assert "This field is required." in rejected.text
        saved = client.post("/admin/user/new", data={**data, "labels": "one,two"})
        assert saved.url.path == "/admin/user/1"
    assert submitted == [{"labels": ["one", "two"], "optional_labels": None}]
