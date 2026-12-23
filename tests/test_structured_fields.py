from __future__ import annotations

import datetime
import re
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import JSON, Column, ForeignKey, Integer, MetaData, String, Table, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import Mapped, mapped_column, relationship
from starlette.requests import Request

from hxadmin import (
    ActionResult,
    CollectionField,
    ExtraField,
    Field,
    FieldAccess,
    FieldChoice,
    FieldChoices,
    FieldOperation,
    FieldPermission,
    FormError,
    FormRow,
    FormSection,
    FormTab,
    FormTabs,
    FormWidget,
    HxAdmin,
    ListField,
    ModelView,
    TableView,
    WriteProposal,
    action,
    define_audit_table,
)
from hxadmin.concurrency import BASELINE_INPUT
from tests.conftest import AppFactory, Base, allow_all
from tests.js import needs_node, run_layout_js
from tests.test_import import confirm, preview

type MakeClient = Callable[[FastAPI], TestClient]

HX = {"HX-Request": "true"}


class ServiceConfig(Base):
    __tablename__ = "structured_service_configs"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    settings: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    optional_meta: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    tags: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    optional_tags: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    steps: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    raw_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    children: Mapped[list[ServiceRule]] = relationship(back_populates="service")


class ServiceRule(Base):
    __tablename__ = "structured_service_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str]
    matcher: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    service_id: Mapped[int] = mapped_column(ForeignKey("structured_service_configs.id"))
    service: Mapped[ServiceConfig] = relationship(back_populates="children")


core_meta = MetaData()
core_audit = define_audit_table(core_meta)
core_items = Table(
    "structured_core_items",
    core_meta,
    Column("id", Integer, primary_key=True),
    Column("code", String(40), nullable=False),
    Column("spec", JSON, nullable=True),
    Column("tags", JSON, nullable=False),
)


@dataclass(frozen=True)
class CoreItem:
    id: int
    code: str
    spec: dict[str, Any] | None
    tags: list[str]


def _extract_baseline(html: str) -> str:
    match = re.search(rf'name="{BASELINE_INPUT}" value="([^"]+)"', html)
    assert match is not None
    return match.group(1)


# ---------------------------------------------------------------------------
# 1. Configuration & registration validation
# ---------------------------------------------------------------------------


def test_structured_field_declaration_validation() -> None:
    with pytest.raises(ValueError, match="invalid field name"):
        CollectionField("bad.name", fields=(Field("a", "str"),))
    with pytest.raises(ValueError, match="invalid field name"):
        CollectionField("_hx_reserved", fields=(Field("a", "str"),))
    with pytest.raises(ValueError, match="must not be empty"):
        CollectionField("cfg", fields=())
    with pytest.raises(TypeError, match="sequence"):
        CollectionField("cfg", fields=cast(Any, "not-a-sequence"))
    with pytest.raises(TypeError, match="sub-fields must be"):
        CollectionField("cfg", fields=(cast(Any, "a"),))
    with pytest.raises(ValueError, match="duplicate sub-field"):
        CollectionField("cfg", fields=(Field("a", "str"), Field("a", "int")))
    with pytest.raises(ValueError, match="supported kind"):
        CollectionField("cfg", fields=(Field("a", "other"),))
    with pytest.raises(ValueError, match="choices for enums"):
        CollectionField("cfg", fields=(Field("a", "enum"),))
    with pytest.raises(ValueError, match="is not a field"):
        CollectionField("cfg", fields=(Field("a", "str"),), layout=("missing",))
    with pytest.raises(TypeError, match="validator must be callable"):
        CollectionField("cfg", fields=(Field("a", "str"),), validator=cast(Any, "nope"))

    with pytest.raises(ValueError, match="invalid field name"):
        ListField("bad.list", Field("item", "str"))
    with pytest.raises(ValueError, match="cannot be readonly"):
        ListField("items", Field("item", "str", readonly=True))
    with pytest.raises(ValueError, match="min_items"):
        ListField("items", Field("item", "str"), min_items=-1)
    with pytest.raises(ValueError, match="min_items"):
        ListField("items", Field("item", "str"), min_items=cast(Any, True))
    with pytest.raises(ValueError, match="max_items must be a positive"):
        ListField("items", Field("item", "str"), max_items=0)
    with pytest.raises(ValueError, match="greater than or equal to min_items"):
        ListField("items", Field("item", "str"), min_items=3, max_items=2)
    with pytest.raises(TypeError, match="validator must be callable"):
        ListField("items", Field("item", "str"), validator=cast(Any, 123))


def test_view_registration_checks_for_structured_fields(factory: AppFactory) -> None:
    app = factory.app()
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all)

    with pytest.raises(ValueError, match="must use a non-PK JSON column"):

        @admin.register
        class WrongColumnType(ModelView[ServiceConfig]):
            model = ServiceConfig
            form_fields = (CollectionField("name", fields=(Field("a", "str"),)),)

    with pytest.raises(ValueError, match="duplicate structured field"):

        @admin.register
        class DuplicateStructured(ModelView[ServiceConfig]):
            model = ServiceConfig
            form_fields = (
                "name",
                CollectionField("settings", fields=(Field("a", "str"),)),
                CollectionField("settings", fields=(Field("b", "str"),)),
            )

    with pytest.raises(ValueError, match="writable scalar list column"):

        @admin.register
        class EditableListStructured(ModelView[ServiceConfig]):
            model = ServiceConfig
            list_columns = ("name", "tags")
            list_editable = ("tags",)
            form_fields = ("name", ListField("tags", Field("tag", "str")))

    with pytest.raises(ValueError, match="cannot target structured field"):

        @admin.register
        class ChoicesOnStructured(ModelView[ServiceConfig]):
            model = ServiceConfig
            form_fields = ("name", ListField("tags", Field("tag", "str")))
            field_choices: ClassVar[Mapping[str, FieldChoice[ServiceConfig]]] = {
                "tags": FieldChoices(choices=lambda _: [("a", "A")]),
            }

    with pytest.raises(ValueError, match="cannot forward file, structured, or password"):

        @admin.register
        class ForwardStructured(ModelView[ServiceConfig]):
            model = ServiceConfig
            form_fields = ("name", ListField("tags", Field("tag", "str")))
            field_choices: ClassVar[Mapping[str, FieldChoice[ServiceConfig]]] = {
                "name": FieldChoices(choices=lambda _: [("a", "A")], forward=("tags",)),
            }


# ---------------------------------------------------------------------------
# 2. Nested objects, typed fields, custom widgets, layouts, and backward compat
# ---------------------------------------------------------------------------


def test_nested_objects_all_types_custom_widgets_layouts_and_plain_json_compat(
    factory: AppFactory, make_client: MakeClient, tmp_path: Path
) -> None:
    (tmp_path / "csv_tags.html").write_text(
        '<input data-csv-widget id="{{ control_id }}" name="{{ control_name }}" '
        "value=\"{{ value if value is string else (value or [])|join(', ') }}\">"
    )

    def parse_csv(raw: str) -> list[str]:
        return [part.strip() for part in raw.split(",") if part.strip()]

    def validate_csv(items: list[str]) -> None:
        if "forbidden" in items:
            raise ValueError("Forbidden keyword.")

    csv_widget = FormWidget("csv_tags.html", parse=parse_csv, validate=validate_csv)

    def validate_settings(data: dict[str, Any]) -> None:
        if (
            data["min_budget"] is not None
            and data["max_budget"] is not None
            and data["min_budget"] > data["max_budget"]
        ):
            raise ValueError("Minimum budget cannot exceed maximum budget.")

    app = factory.app()
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all, templates_dir=tmp_path)

    @admin.register
    class ServiceView(ModelView[ServiceConfig]):
        model = ServiceConfig
        form_fields = (
            "name",
            CollectionField(
                "settings",
                fields=(
                    Field("host", "str", required=True),
                    Field("port", "int", default=8080),
                    Field("ratio", "float"),
                    Field("min_budget", "decimal"),
                    Field("max_budget", "decimal"),
                    Field("enabled", "bool", default=True),
                    Field("launch_date", "date"),
                    Field("updated_at", "datetime"),
                    Field("cutoff", "time"),
                    Field("uid", "uuid"),
                    Field(
                        "tier",
                        "enum",
                        choices=(("free", "Free"), ("pro", "Pro")),
                        default="pro",
                    ),
                    ExtraField("secret", "str", widget="password"),
                    Field("keywords", "json", widget=csv_widget),
                    CollectionField(
                        "tls",
                        fields=(
                            Field("strict", "bool", default=True),
                            Field("cert_id", "str", required=True),
                        ),
                    ),
                ),
                layout=(
                    FormTabs(
                        "Settings tabs",
                        (
                            FormTab(
                                "General",
                                (
                                    FormRow(("host", "port")),
                                    FormRow(("ratio", "tier")),
                                    FormRow(("min_budget", "max_budget")),
                                    "enabled",
                                    "secret",
                                    "keywords",
                                ),
                            ),
                            FormTab(
                                "Schedule & TLS",
                                (
                                    FormRow(("launch_date", "updated_at", "cutoff")),
                                    "uid",
                                    FormSection("TLS", ("tls",), collapsed=True),
                                ),
                            ),
                        ),
                    ),
                ),
                validator=validate_settings,
            ),
            ListField("tags", Field("tag", "str", required=True)),
            "raw_json",
        )

    uid_str = str(uuid.uuid4())
    with make_client(app) as client:
        # Create page renders defaults, nested layout, and plain JSON textarea for raw_json
        create_html = client.get("/admin/serviceconfig/new").text
        assert 'name="settings.port" value="8080"' in create_html
        assert 'option value="pro" selected' in create_html
        assert 'name="settings.enabled" value="on" checked' in create_html
        assert 'data-csv-widget id="f-settings.keywords" name="settings.keywords"' in create_html
        assert '<textarea id="f-raw_json" name="raw_json"' in create_html

        # Nested validation errors: missing required host, invalid nested cert_id,
        # failing custom widget validator, password stripped on 422, collapsed section opens!
        bad = client.post(
            "/admin/serviceconfig/new",
            data={
                "name": "API",
                "_hx_present.settings": "1",
                "settings.host": "",
                "settings.port": "not-int",
                "settings.secret": "top-secret-pw",
                "settings.keywords": "ok, forbidden",
                "_hx_present.settings.tls": "1",
                "settings.tls.cert_id": "",
                "_hx_present.tags": "1",
                "raw_json": '{"plain": true}',
            },
        )
        assert bad.status_code == 422
        assert "This field is required." in bad.text
        assert "Forbidden keyword." in bad.text
        assert 'name="settings.port" value="not-int"' in bad.text
        assert 'name="settings.keywords" value="ok, forbidden"' in bad.text
        assert "top-secret-pw" not in bad.text
        assert "<details" in bad.text
        assert " open>" in bad.text

        # Collection-level validator gets typed Decimals (10.50 > 2.50 even though "10.50" < "2.50")
        bad_range = client.post(
            "/admin/serviceconfig/new",
            data={
                "name": "API",
                "_hx_present.settings": "1",
                "settings.host": "api.local",
                "settings.port": "443",
                "settings.min_budget": "10.50",
                "settings.max_budget": "2.50",
                "_hx_present.settings.tls": "1",
                "settings.tls.cert_id": "cert-1",
                "_hx_present.tags": "1",
            },
        )
        assert bad_range.status_code == 422
        assert "Minimum budget cannot exceed maximum budget." in bad_range.text

        # Valid submission persists JSON-safe values
        saved = client.post(
            "/admin/serviceconfig/new",
            data={
                "name": "API",
                "_hx_present.settings": "1",
                "settings.host": "  api.local  ",
                "settings.port": "443",
                "settings.ratio": "0.75",
                "settings.min_budget": "2.50",
                "settings.max_budget": "10.50",
                "settings.enabled": "on",
                "settings.launch_date": "2026-10-01",
                "settings.updated_at": "2026-10-01T14:30",
                "settings.cutoff": "09:15",
                "settings.uid": uid_str,
                "settings.tier": "free",
                "settings.secret": "  keep-spaces  ",
                "settings.keywords": "fast, reliable",
                "_hx_present.settings.tls": "1",
                "settings.tls.strict": "on",
                "settings.tls.cert_id": "cert-1",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0", "1"],
                "tags.0": "edge",
                "tags.1": "core",
                "raw_json": '{"plain": [1, 2]}',
            },
            follow_redirects=False,
        )
        assert saved.status_code == 303
        assert saved.headers["location"] == "/admin/serviceconfig/1"

        # Detail view renders structured values and masks password sub-field
        detail = client.get("/admin/serviceconfig/1").text
        assert 'data-structured-detail="collection"' in detail
        assert "api.local" in detail
        assert "cert-1" in detail
        assert "••••••" in detail
        assert "keep-spaces" not in detail
        assert "edge" in detail
        assert "core" in detail

        # Edit form pre-populates stored values and preserves plain raw_json textarea
        edit_html = client.get("/admin/serviceconfig/1/edit").text
        assert 'name="settings.host" value="api.local"' in edit_html
        assert 'name="settings.min_budget" value="2.50"' in edit_html
        assert 'name="settings.launch_date" value="2026-10-01"' in edit_html
        assert 'name="settings.keywords" value="fast, reliable"' in edit_html
        assert 'name="settings.tls.cert_id" value="cert-1"' in edit_html
        assert "&#34;plain&#34;: [" in edit_html

        # Verify stored DB JSON directly before TestClient lifespan tears down tables
        @app.get("/_inspect/{row_id}")
        async def inspect_row(row_id: int) -> dict[str, Any]:
            async with factory.sessionmaker() as session:
                row = await session.get(ServiceConfig, row_id)
                assert row is not None
                return {
                    "settings": row.settings,
                    "tags": row.tags,
                    "raw_json": row.raw_json,
                }

        stored = client.get("/_inspect/1").json()

    assert stored["settings"] == {
        "host": "api.local",
        "port": 443,
        "ratio": 0.75,
        "min_budget": "2.50",
        "max_budget": "10.50",
        "enabled": True,
        "launch_date": "2026-10-01",
        "updated_at": "2026-10-01T14:30:00",
        "cutoff": "09:15:00",
        "uid": uid_str,
        "tier": "free",
        "secret": "  keep-spaces  ",
        "keywords": ["fast", "reliable"],
        "tls": {"strict": True, "cert_id": "cert-1"},
    }
    assert stored["tags"] == ["edge", "core"]
    assert stored["raw_json"] == {"plain": [1, 2]}


# ---------------------------------------------------------------------------
# 3. Repeatable lists: scalar, structured objects, nested lists, reorder, min/max, i18n
# ---------------------------------------------------------------------------


def test_list_field_add_remove_reorder_nested_lists_constraints_and_i18n(
    factory: AppFactory, make_client: MakeClient
) -> None:
    def unique_tags(items: list[str]) -> None:
        if len(items) != len(set(items)):
            raise ValueError("Tags must be unique.")

    app = factory.app()
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all)

    @admin.register
    class ServiceView(ModelView[ServiceConfig]):
        model = ServiceConfig
        form_fields = (
            "name",
            CollectionField(
                "settings",
                fields=(
                    Field("env", "str", default="prod"),
                    ListField(
                        "matrix",
                        ListField("row", Field("cell", "int", required=True), min_items=1),
                    ),
                ),
            ),
            ListField(
                "tags",
                Field("tag", "str", required=True),
                min_items=1,
                max_items=3,
                validator=unique_tags,
            ),
            ListField(
                "steps",
                CollectionField(
                    "step",
                    fields=(
                        Field("title", "str", required=True),
                        Field("done", "bool"),
                        ListField("subtasks", Field("subtask", "str", required=True)),
                    ),
                ),
            ),
        )

    with make_client(app) as client:
        # French localized min_items error
        too_few_fr = client.post(
            "/admin/serviceconfig/new",
            data={
                "name": "Deploy",
                "_hx_present.settings": "1",
                "settings.env": "prod",
                "_hx_present.tags": "1",
            },
            headers={"Accept-Language": "fr"},
        )
        assert too_few_fr.status_code == 422
        assert "Ajoutez au moins 1 élément." in too_few_fr.text

        # max_items error
        too_many = client.post(
            "/admin/serviceconfig/new",
            data={
                "name": "Deploy",
                "_hx_present.settings": "1",
                "settings.env": "prod",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0", "1", "2", "3"],
                "tags.0": "a",
                "tags.1": "b",
                "tags.2": "c",
                "tags.3": "d",
            },
        )
        assert too_many.status_code == 422
        assert "Add at most 3 items." in too_many.text

        # Duplicate validator error
        dup = client.post(
            "/admin/serviceconfig/new",
            data={
                "name": "Deploy",
                "_hx_present.settings": "1",
                "settings.env": "prod",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0", "1"],
                "tags.0": "dup",
                "tags.1": "dup",
            },
        )
        assert dup.status_code == 422
        assert "Tags must be unique." in dup.text

        # Reordered submission with an error on the moved item preserves the NEW order & values!
        reordered_err = client.post(
            "/admin/serviceconfig/new",
            data={
                "name": "Deploy",
                "_hx_present.settings": "1",
                "settings.env": "prod",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["2", "0"],
                "tags.0": "second",
                "tags.2": "first",
                "_hx_present.steps": "1",
                "_hx_order.steps": ["5", "1"],
                "steps.5.title": "Step A",
                "steps.5.done": "on",
                "steps.1.title": "",
            },
        )
        assert reordered_err.status_code == 422
        # Moved items appear in reordered sequence (keys normalized to 0, 1)
        assert 'name="tags.0" value="first"' in reordered_err.text
        assert 'name="tags.1" value="second"' in reordered_err.text
        assert 'name="steps.0.title" value="Step A"' in reordered_err.text
        assert 'name="steps.1.title" value="" aria-invalid="true"' in reordered_err.text

        # Save reordered scalar list, structured objects with nested lists & unchecked checkboxes,
        # and nested 2D array (matrix)
        saved = client.post(
            "/admin/serviceconfig/new",
            data={
                "name": "Deploy",
                "_hx_present.settings": "1",
                "settings.env": "staging",
                "_hx_present.settings.matrix": "1",
                "_hx_order.settings.matrix": ["1", "0"],
                "_hx_order.settings.matrix.1": ["0", "1"],
                "settings.matrix.1.0": "10",
                "settings.matrix.1.1": "20",
                "_hx_order.settings.matrix.0": ["0"],
                "settings.matrix.0.0": "30",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["9", "2"],
                "tags.2": "beta",
                "tags.9": "alpha",
                "_hx_present.steps": "1",
                "_hx_order.steps": ["4", "0"],
                "steps.4.title": "Prepare",
                "steps.4.done": "on",
                "_hx_order.steps.4.subtasks": ["1", "0"],
                "steps.4.subtasks.1": "Check DB",
                "steps.4.subtasks.0": "Backup",
                "steps.0.title": "Release",
            },
            follow_redirects=False,
        )
        assert saved.status_code == 303

        # Fallback submission without _hx_order still parses numeric indices in order
        edited = client.post(
            "/admin/serviceconfig/1/edit",
            data={
                "name": "Deploy",
                "settings.env": "prod",
                "settings.matrix.0.0": "7",
                "tags.1": "two",
                "tags.0": "one",
                "steps.0.title": "Ship",
            },
            follow_redirects=False,
        )
        assert edited.status_code == 303

        @app.get("/_inspect_list")
        async def inspect_list() -> dict[str, Any]:
            async with factory.sessionmaker() as session:
                row = await session.get(ServiceConfig, 1)
                assert row is not None
                return {"settings": row.settings, "tags": row.tags, "steps": row.steps}

        stored = client.get("/_inspect_list").json()

    assert stored["settings"] == {"env": "prod", "matrix": [[7]]}
    assert stored["tags"] == ["one", "two"]
    assert stored["steps"] == [{"title": "Ship", "done": False, "subtasks": []}]


# ---------------------------------------------------------------------------
# 4. Nullability, defaults, existing stored data (unknown keys, readonly sub-fields, malformed)
# ---------------------------------------------------------------------------


def test_nullable_defaults_preserve_unknown_keys_readonly_subfields_and_malformed_data(
    factory: AppFactory, make_client: MakeClient
) -> None:
    created_defaults: list[dict[str, Any]] = []

    def default_meta() -> dict[str, Any]:
        value = {"owner": "ops", "tier": 1}
        created_defaults.append(value)
        return value

    audit_table = define_audit_table(Base.metadata, name="structured_audit_nulls")

    async def seed(session: AsyncSession) -> None:
        session.add_all(
            [
                ServiceConfig(
                    name="Legacy",
                    settings={
                        "host": "legacy.local",
                        "internal_id": "srv-001",
                        "legacy_blob": {"keep": True},
                    },
                    optional_meta=None,
                    tags=["v1"],
                    optional_tags=None,
                    steps=[],
                ),
                ServiceConfig(
                    name="Corrupt",
                    settings=cast(Any, "not-a-dict"),
                    optional_meta=cast(Any, [1, 2, 3]),
                    tags=cast(Any, {"not": "a-list"}),
                    optional_tags=cast(Any, 42),
                ),
            ]
        )
        await session.commit()

    app = factory.app(seed=seed)
    admin = HxAdmin(
        app,
        session=factory.get_session,
        auth=allow_all,
        audit_table=audit_table,
        audit_actor=lambda _: "tester",
    )

    @admin.register
    class ServiceView(ModelView[ServiceConfig]):
        model = ServiceConfig
        audit_fields = ("name", "settings", "optional_meta", "optional_tags", "steps")
        form_fields = (
            "name",
            CollectionField(
                "settings",
                fields=(
                    Field("host", "str", required=True),
                    Field("internal_id", "str", readonly=True, default="auto-id"),
                ),
                preserve_unknown_keys=True,
            ),
            CollectionField(
                "optional_meta",
                fields=(
                    Field("owner", "str", required=True),
                    Field("tier", "int"),
                ),
                default=default_meta,
                preserve_unknown_keys=False,
            ),
            ListField("tags", Field("tag", "str", required=True)),
            ListField("optional_tags", Field("tag", "str", required=True)),
            ListField("steps", CollectionField("step", fields=(Field("title", "str"),))),
        )

    with make_client(app) as client:
        # Callable default evaluated cleanly and detached per request
        new_html = client.get("/admin/serviceconfig/new").text
        assert 'name="optional_meta.owner" value="ops"' in new_html
        assert 'name="optional_meta.tier" value="1"' in new_html
        assert 'name="settings.internal_id" value="auto-id"' in new_html
        assert len(created_defaults) == 1

        # Existing malformed stored data renders edit & detail without crashing!
        assert client.get("/admin/serviceconfig/2/edit").status_code == 200
        corrupt_detail = client.get("/admin/serviceconfig/2").text
        assert "not-a-dict" in corrupt_detail

        # Edit record 1: leave optional_meta=None, optional_tags=None, steps=[] untouched;
        # attempt to tamper readonly internal_id -> ignored, unknown legacy_blob preserved!
        edit_html = client.get("/admin/serviceconfig/1/edit").text
        assert "legacy_blob" not in edit_html
        assert 'name="settings.internal_id" value="srv-001"' in edit_html
        assert 'name="_hx_null.optional_meta" value="1"' in edit_html
        assert 'name="_hx_null.optional_tags" value="1"' in edit_html

        # Failed validation keeps readonly internal_id displayed
        bad_edit = client.post(
            "/admin/serviceconfig/1/edit",
            data={
                "name": "Legacy",
                "_hx_present.settings": "1",
                "settings.host": "",
                "settings.internal_id": "HACKED",
                "_hx_null.optional_meta": "1",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0"],
                "tags.0": "v1",
                "_hx_null.optional_tags": "1",
                "_hx_present.steps": "1",
            },
        )
        assert bad_edit.status_code == 422
        assert 'name="settings.internal_id" value="srv-001"' in bad_edit.text
        assert "HACKED" not in bad_edit.text

        # Tampering _hx_null on non-nullable settings is rejected
        tamper_null = client.post(
            "/admin/serviceconfig/1/edit",
            data={
                "name": "Legacy",
                "_hx_null.settings": "1",
                "_hx_null.optional_meta": "1",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0"],
                "tags.0": "v1",
                "_hx_null.optional_tags": "1",
                "_hx_present.steps": "1",
            },
        )
        assert tamper_null.status_code == 422
        assert "This field is required." in tamper_null.text

        # Valid edit updates host only; untouched nullable fields produce no spurious audit diffs!
        ok = client.post(
            "/admin/serviceconfig/1/edit",
            data={
                "name": "Legacy",
                "_hx_present.settings": "1",
                "settings.host": "new.local",
                "settings.internal_id": "HACKED",
                "_hx_null.optional_meta": "1",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0"],
                "tags.0": "v1",
                "_hx_null.optional_tags": "1",
                "_hx_present.steps": "1",
            },
            follow_redirects=False,
        )
        assert ok.status_code == 303

        # Set optional_meta and optional_tags, then clear them back to None
        set_nullables = client.post(
            "/admin/serviceconfig/1/edit",
            data={
                "name": "Legacy",
                "_hx_present.settings": "1",
                "settings.host": "new.local",
                "_hx_present.optional_meta": "1",
                "optional_meta.owner": "alice",
                "optional_meta.tier": "2",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0"],
                "tags.0": "v1",
                "_hx_present.optional_tags": "1",
                "_hx_order.optional_tags": ["0"],
                "optional_tags.0": "opt-a",
                "_hx_present.steps": "1",
            },
            follow_redirects=False,
        )
        assert set_nullables.status_code == 303

        clear_nullables = client.post(
            "/admin/serviceconfig/1/edit",
            data={
                "name": "Legacy",
                "_hx_present.settings": "1",
                "settings.host": "new.local",
                "_hx_null.optional_meta": "1",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0"],
                "tags.0": "v1",
                "_hx_null.optional_tags": "1",
                "_hx_null.steps": "1",
            },
            follow_redirects=False,
        )
        assert clear_nullables.status_code == 303

        @app.get("/_inspect_nulls")
        async def inspect_nulls() -> dict[str, Any]:
            async with factory.sessionmaker() as session:
                row = await session.get(ServiceConfig, 1)
                assert row is not None
                audits = (
                    (await session.execute(select(audit_table).order_by(audit_table.c.id)))
                    .mappings()
                    .all()
                )
                return {
                    "settings": row.settings,
                    "optional_meta": row.optional_meta,
                    "optional_tags": row.optional_tags,
                    "steps": row.steps,
                    "audits": [dict(a["changes"]) for a in audits],
                }

        stored = client.get("/_inspect_nulls").json()

    assert stored["settings"] == {
        "host": "new.local",
        "internal_id": "srv-001",
        "legacy_blob": {"keep": True},
    }
    assert stored["optional_meta"] is None
    assert stored["optional_tags"] is None
    assert stored["steps"] is None
    audits = stored["audits"]
    # First audit only recorded `settings` (no spurious diffs on optional_meta/optional_tags/steps)
    assert list(audits[0]) == ["settings"]
    assert audits[0]["settings"]["before"]["host"] == "legacy.local"
    assert audits[0]["settings"]["after"]["host"] == "new.local"
    assert audits[0]["settings"]["after"]["legacy_blob"] == {"keep": True}
    # Second audit recorded optional_meta & optional_tags set
    assert set(audits[1]) == {"optional_meta", "optional_tags"}
    # Third audit recorded them cleared back to None
    assert set(audits[2]) == {"optional_meta", "optional_tags", "steps"}
    assert audits[2]["optional_meta"]["after"] is None
    assert audits[2]["optional_tags"]["after"] is None
    assert audits[2]["steps"]["after"] is None


# ---------------------------------------------------------------------------
# 5. Permissions, write validation, stale writes, audit recovery, inlines, CSV import
# ---------------------------------------------------------------------------


def test_permissions_write_policy_stale_writes_recovery_inlines_and_csv(
    factory: AppFactory, make_client: MakeClient
) -> None:
    audit_table = define_audit_table(Base.metadata, name="structured_audit_full")

    async def seed(session: AsyncSession) -> None:
        svc = ServiceConfig(
            name="Billing",
            settings={"host": "billing.local", "port": 8000},
            tags=["finance"],
            optional_meta={"note": "initial"},
        )
        session.add(svc)
        await session.flush()
        session.add(
            ServiceRule(label="Allow", matcher={"path": "/pay", "exact": True}, service=svc)
        )
        await session.commit()

    def auth(request: Request) -> dict[str, str]:
        return {"role": request.headers.get("X-Role", "admin")}

    def settings_access(
        request: Request, operation: FieldOperation, obj: ServiceConfig | None
    ) -> FieldAccess:
        role = request.state.hxadmin_user["role"]
        if role == "hidden":
            return FieldAccess.HIDDEN
        if role == "readonly":
            return FieldAccess.READ_ONLY
        return FieldAccess.EDITABLE

    app = factory.app(seed=seed)
    admin = HxAdmin(
        app,
        session=factory.get_session,
        auth=auth,
        audit_table=audit_table,
        audit_actor=lambda u: u["role"],
    )

    @admin.register
    class ServiceView(ModelView[ServiceConfig]):
        model = ServiceConfig
        prevent_stale_writes = True
        audit_fields = ("name", "settings", "tags")
        can_restore = True
        can_reverse = True
        form_inlines = ("children",)
        import_columns = ("name", "settings", "tags")
        import_match_fields = ("name",)
        import_update_columns = ("settings", "tags")
        field_permissions: ClassVar[Mapping[str, FieldPermission[ServiceConfig]]] = {
            "settings": settings_access,
            "tags": settings_access,
        }
        form_fields = (
            "name",
            CollectionField(
                "settings",
                fields=(
                    Field("host", "str", required=True),
                    Field("port", "int", required=True),
                ),
            ),
            ListField("tags", Field("tag", "str", required=True)),
        )

        def validate_write(
            self, request: Request, obj: ServiceConfig | None, proposal: WriteProposal
        ) -> None:
            settings = proposal.values.get("settings")
            if isinstance(settings, Mapping) and settings.get("port") == 22:
                raise FormError("Port 22 is reserved.", field="settings.port")
            tags = proposal.values.get("tags")
            if isinstance(tags, list) and "blocked" in tags:
                idx = tags.index("blocked")
                raise FormError("Blocked tag is not allowed.", field=f"tags.{idx}")

    @admin.register
    class RuleView(ModelView[ServiceRule]):
        model = ServiceRule
        form_fields = (
            "label",
            "service",
            CollectionField(
                "matcher",
                fields=(
                    Field("path", "str", required=True),
                    Field("exact", "bool"),
                ),
            ),
        )

    with make_client(app) as client:
        # HIDDEN permission omits structured fields and ignores tampered POST
        hidden_form = client.get("/admin/serviceconfig/1/edit", headers={"X-Role": "hidden"}).text
        assert 'data-structured-object="settings"' not in hidden_form
        assert 'data-structured-list="tags"' not in hidden_form
        baseline_hidden = _extract_baseline(hidden_form)
        client.post(
            "/admin/serviceconfig/1/edit",
            headers={"X-Role": "hidden"},
            data={
                BASELINE_INPUT: baseline_hidden,
                "name": "Billing Renamed",
                "_hx_present.settings": "1",
                "settings.host": "hacked",
                "settings.port": "9999",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0"],
                "tags.0": "hacked",
            },
            follow_redirects=False,
        )

        # READ_ONLY renders controls readonly/disabled without add/remove/reorder and ignores POST
        ro_form = client.get(
            "/admin/serviceconfig/1/edit", headers={**HX, "X-Role": "readonly"}
        ).text
        assert 'data-structured-object="settings"' in ro_form
        assert "data-list-add" not in ro_form
        assert "data-list-remove" not in ro_form
        assert "data-list-move-up" not in ro_form
        assert 'name="settings.host" value="billing.local"  readonly' in ro_form

        # validate_write rejects nested paths on both CollectionField and ListField
        edit_form = client.get("/admin/serviceconfig/1/edit").text
        baseline = _extract_baseline(edit_form)
        bad_port = client.post(
            "/admin/serviceconfig/1/edit",
            data={
                BASELINE_INPUT: baseline,
                "name": "Billing Renamed",
                "_hx_present.settings": "1",
                "settings.host": "billing.local",
                "settings.port": "22",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0"],
                "tags.0": "finance",
            },
        )
        assert bad_port.status_code == 422
        assert "Port 22 is reserved." in bad_port.text
        assert 'name="settings.port" value="22" aria-invalid="true"' in bad_port.text

        bad_tag = client.post(
            "/admin/serviceconfig/1/edit",
            data={
                BASELINE_INPUT: baseline,
                "name": "Billing Renamed",
                "_hx_present.settings": "1",
                "settings.host": "billing.local",
                "settings.port": "8000",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0", "1"],
                "tags.0": "finance",
                "tags.1": "blocked",
            },
        )
        assert bad_tag.status_code == 422
        assert "Blocked tag is not allowed." in bad_tag.text
        assert 'name="tags.1" value="blocked" aria-invalid="true"' in bad_tag.text

        # Stale-write protection detects concurrent edit of structured JSON column!
        baseline_tab1 = _extract_baseline(client.get("/admin/serviceconfig/1/edit").text)
        baseline_tab2 = _extract_baseline(client.get("/admin/serviceconfig/1/edit").text)
        save1 = client.post(
            "/admin/serviceconfig/1/edit",
            data={
                BASELINE_INPUT: baseline_tab1,
                "name": "Billing Renamed",
                "_hx_present.settings": "1",
                "settings.host": "billing-v2.local",
                "settings.port": "8443",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0"],
                "tags.0": "finance",
            },
            follow_redirects=False,
        )
        assert save1.status_code == 303

        stale = client.post(
            "/admin/serviceconfig/1/edit",
            data={
                BASELINE_INPUT: baseline_tab2,
                "name": "Billing Renamed",
                "_hx_present.settings": "1",
                "settings.host": "billing-old.local",
                "settings.port": "8000",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0"],
                "tags.0": "finance",
            },
        )
        assert stale.status_code == 409
        assert "billing-v2.local" in stale.text
        assert 'name="settings.host" value="billing-old.local"' in stale.text

        # Inline child row with CollectionField works inside parent form!
        inline_row = client.get("/admin/serviceconfig/_inline/children/new", headers=HX).text
        marker_match = re.search(r'name="(_hx_inline\.[\w.]+)" value="new"', inline_row)
        assert marker_match is not None
        marker = marker_match.group(1)
        assert f'name="{marker}.matcher.path"' in inline_row

        fresh_baseline = _extract_baseline(client.get("/admin/serviceconfig/1/edit").text)
        inline_save = client.post(
            "/admin/serviceconfig/1/edit",
            data={
                BASELINE_INPUT: fresh_baseline,
                "name": "Billing Renamed",
                "_hx_present.settings": "1",
                "settings.host": "billing-v2.local",
                "settings.port": "8443",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0"],
                "tags.0": "finance",
                marker: "new",
                f"{marker}.label": "Refund",
                f"_hx_present.{marker}.matcher": "1",
                f"{marker}.matcher.path": "/refund",
                f"{marker}.matcher.exact": "on",
            },
            follow_redirects=False,
        )
        assert inline_save.status_code == 303

        # Audit reversal reverts structured JSON change back to billing.local:8000!
        history_html = client.get("/admin/serviceconfig/_history/1").text
        rev_match = re.search(r'href="/admin/serviceconfig/_reverse/(\d+)"', history_html)
        assert rev_match is not None
        rev_id = rev_match.group(1)
        preview_rev = client.get(f"/admin/serviceconfig/_reverse/{rev_id}").text
        token_match = re.search(r'name="_baseline" value="([^"]+)"', preview_rev)
        assert token_match is not None
        reversed_resp = client.post(
            f"/admin/serviceconfig/_reverse/{rev_id}",
            data={"_baseline": token_match.group(1)},
            follow_redirects=False,
        )
        assert reversed_resp.status_code == 303
        after_reverse = client.get("/admin/serviceconfig/1/edit").text
        assert 'name="settings.host" value="billing.local"' in after_reverse
        assert 'name="settings.port" value="8000"' in after_reverse

        # CSV import still works with standard JSON strings on models using structured editors!
        csv_bytes = (
            b"name,settings,tags\n"
            b'Search,"{""host"": ""search.local"", ""port"": 9200}","[""idx""]"\n'
        )
        up = preview(client, "/admin/serviceconfig/_import", csv_bytes)
        assert up.status_code == 200
        assert confirm(client, "/admin/serviceconfig/_import", up.text).status_code == 303
        imported_edit = client.get("/admin/serviceconfig/2/edit").text
        assert 'name="settings.host" value="search.local"' in imported_edit
        assert 'name="tags.0" value="idx"' in imported_edit

        @app.get("/_inspect_rules")
        async def inspect_rules() -> list[dict[str, Any]]:
            async with factory.sessionmaker() as session:
                rules = (await session.scalars(select(ServiceRule).order_by(ServiceRule.id))).all()
                return [{"label": r.label, "matcher": r.matcher} for r in rules]

        rules = client.get("/_inspect_rules").json()

    assert rules[-1] == {"label": "Refund", "matcher": {"path": "/refund", "exact": True}}


# ---------------------------------------------------------------------------
# 6. TableView (native Core AsyncConnection)
# ---------------------------------------------------------------------------


def test_table_view_structured_fields_permissions_audit_write_policy_and_stale_writes(
    make_client: MakeClient, tmp_path: Path
) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'core_structured.db'}"
    engine = create_async_engine(db_url)

    async def get_connection() -> AsyncIterator[AsyncConnection]:
        async with engine.connect() as conn:
            yield conn

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        async with engine.begin() as conn:
            await conn.run_sync(core_meta.create_all)
            await conn.execute(
                core_items.insert().values(
                    code="SKU-1",
                    spec={
                        "weight": 500,
                        "serial": "SN-99",
                        "extra_vendor_code": "V-123",
                        "flags": ["fragile"],
                    },
                    tags=["hardware"],
                )
            )
        yield
        await engine.dispose()

    app = FastAPI(lifespan=lifespan)

    def auth(request: Request) -> dict[str, str]:
        return {"role": request.headers.get("X-Role", "admin")}

    admin = HxAdmin(
        app,
        connection=get_connection,
        auth=auth,
        audit_table=core_audit,
        audit_actor=lambda u: u["role"],
    )

    @admin.register
    class CoreItemView(TableView[CoreItem]):
        table = core_items
        audit_fields = ("code", "spec", "tags")
        field_permissions: ClassVar[Mapping[str, FieldPermission[CoreItem]]] = {
            "spec": lambda req, op, obj: (
                FieldAccess.READ_ONLY
                if req.state.hxadmin_user["role"] == "viewer"
                else FieldAccess.EDITABLE
            ),
        }
        form_fields = (
            "code",
            CollectionField(
                "spec",
                fields=(
                    Field("weight", "int", required=True),
                    Field("serial", "str", readonly=True),
                    ListField("flags", Field("flag", "str", required=True)),
                ),
                preserve_unknown_keys=True,
            ),
            ListField("tags", Field("tag", "str", required=True), min_items=1),
        )

        def map_row(self, row: Mapping[str, Any]) -> CoreItem:
            return CoreItem(row["id"], row["code"], row["spec"], row["tags"])

        def validate_write(
            self, request: Request, obj: CoreItem | None, proposal: WriteProposal
        ) -> None:
            spec = proposal.values.get("spec")
            if (
                isinstance(spec, Mapping)
                and isinstance(spec.get("weight"), int)
                and spec["weight"] > 10000
            ):
                raise FormError("Weight exceeds limit.", field="spec.weight")

        @action(
            "bulk_tag",
            label="Bulk tag",
            bulk=True,
            audit=True,
            fields=(ListField("tags", Field("tag", "str", required=True), required=True),),
        )
        async def bulk_tag(
            self,
            request: Request,
            connection: AsyncConnection,
            objs: Sequence[CoreItem],
            *,
            tags: list[str],
        ) -> ActionResult:
            for item in objs:
                merged = list(dict.fromkeys([*item.tags, *tags]))
                await connection.execute(
                    update(core_items).where(core_items.c.id == item.id).values(tags=merged)
                )
            return ActionResult.message(f"Tagged {len(objs)} item(s).")

    with make_client(app) as client:
        # Read-only permission on TableView
        ro = client.get("/admin/structured_core_items/1/edit", headers={"X-Role": "viewer"}).text
        assert 'name="spec.weight" value="500"  readonly' in ro
        assert "data-object-clear" not in ro

        # Edit preserves unknown keys & readonly sub-field and enforces validate_write
        edit_html = client.get("/admin/structured_core_items/1/edit").text
        assert "extra_vendor_code" not in edit_html
        baseline = _extract_baseline(edit_html)

        bad_weight = client.post(
            "/admin/structured_core_items/1/edit",
            data={
                BASELINE_INPUT: baseline,
                "code": "SKU-1",
                "_hx_present.spec": "1",
                "spec.weight": "50000",
                "_hx_present.spec.flags": "1",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0"],
                "tags.0": "hardware",
            },
        )
        assert bad_weight.status_code == 422
        assert "Weight exceeds limit." in bad_weight.text
        assert 'name="spec.serial" value="SN-99"' in bad_weight.text

        # Stale-write protection on TableView structured column
        baseline2 = _extract_baseline(client.get("/admin/structured_core_items/1/edit").text)
        ok = client.post(
            "/admin/structured_core_items/1/edit",
            data={
                BASELINE_INPUT: baseline,
                "code": "SKU-1",
                "_hx_present.spec": "1",
                "spec.weight": "650",
                "spec.serial": "TAMPERED",
                "_hx_present.spec.flags": "1",
                "_hx_order.spec.flags": ["1", "0"],
                "spec.flags.1": "insured",
                "spec.flags.0": "fragile",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0"],
                "tags.0": "hardware",
            },
            follow_redirects=False,
        )
        assert ok.status_code == 303

        stale = client.post(
            "/admin/structured_core_items/1/edit",
            data={
                BASELINE_INPUT: baseline2,
                "code": "SKU-1",
                "_hx_present.spec": "1",
                "spec.weight": "700",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0"],
                "tags.0": "hardware",
            },
        )
        assert stale.status_code == 409
        assert "650" in stale.text

        # Create a new TableView record with null spec
        created = client.post(
            "/admin/structured_core_items/new",
            data={
                "code": "SKU-2",
                "_hx_null.spec": "1",
                "_hx_present.tags": "1",
                "_hx_order.tags": ["0", "1"],
                "tags.0": "cable",
                "tags.1": "usb",
            },
            follow_redirects=False,
        )
        assert created.status_code == 303

        # Bulk action with ListField on TableView
        opened = client.post(
            "/admin/structured_core_items/action/bulk_tag",
            data={"pks": ["1", "2"], "_action_form": "1"},
            headers=HX,
        )
        assert opened.status_code == 200
        assert 'data-structured-list="action.tags"' in opened.text

        ran = client.post(
            "/admin/structured_core_items/action/bulk_tag",
            data={
                "pks": ["1", "2"],
                "_hx_present.action.tags": "1",
                "_hx_order.action.tags": ["0"],
                "action.tags.0": "promo",
            },
            headers=HX,
        )
        assert ran.status_code == 200

        # Detail view renders structured fields
        detail = client.get("/admin/structured_core_items/1").text
        assert "650" in detail
        assert "insured" in detail
        assert "promo" in detail

        @app.get("/_inspect_core")
        async def inspect_core() -> list[dict[str, Any]]:
            async with engine.connect() as conn:
                rows = (
                    (await conn.execute(select(core_items).order_by(core_items.c.id)))
                    .mappings()
                    .all()
                )
                return [dict(r) for r in rows]

        rows = client.get("/_inspect_core").json()

    assert rows[0]["spec"] == {
        "weight": 650,
        "serial": "SN-99",
        "extra_vendor_code": "V-123",
        "flags": ["insured", "fragile"],
    }
    assert rows[0]["tags"] == ["hardware", "promo"]
    assert rows[1]["spec"] is None
    assert rows[1]["tags"] == ["cable", "usb", "promo"]


# ---------------------------------------------------------------------------
# 7. Action forms with CollectionField and ListField (ModelView)
# ---------------------------------------------------------------------------


def test_action_forms_with_structured_collection_and_list_fields(
    factory: AppFactory, make_client: MakeClient
) -> None:
    received: list[dict[str, Any]] = []

    async def seed(session: AsyncSession) -> None:
        session.add(ServiceConfig(name="Edge", settings={"host": "edge"}, tags=["a"]))
        await session.commit()

    app = factory.app()
    app = factory.app(seed=seed)
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all)

    @admin.register
    class ServiceView(ModelView[ServiceConfig]):
        model = ServiceConfig

        @action(
            "configure_rollout",
            label="Configure rollout",
            fields=(
                CollectionField(
                    "rollout",
                    fields=(
                        Field("start_date", "date", required=True),
                        Field("canary_pct", "int", default=10, required=True),
                        ExtraField("token", "str", widget="password"),
                    ),
                    default={"canary_pct": 25},
                ),
                ListField(
                    "targets",
                    CollectionField(
                        "target",
                        fields=(
                            Field("region", "str", required=True),
                            Field("weight", "int", required=True),
                        ),
                    ),
                    required=True,
                ),
            ),
        )
        async def configure_rollout(
            self,
            request: Request,
            session: AsyncSession,
            obj: ServiceConfig,
            *,
            rollout: dict[str, Any],
            targets: list[dict[str, Any]],
        ) -> ActionResult:
            if sum(t["weight"] for t in targets) != 100:
                raise FormError("Weights must sum to 100.", field="targets.0.weight")
            received.append({"rollout": rollout, "targets": targets})
            obj.settings = {
                "start_date": rollout["start_date"].isoformat(),
                "canary_pct": rollout["canary_pct"],
                "targets": targets,
            }
            return ActionResult.message("Rollout configured.")

    with make_client(app) as client:
        # Open modal renders configured default canary_pct=25
        opened = client.post(
            "/admin/serviceconfig/1/action/configure_rollout",
            data={"_action_form": "1", "_from": "detail"},
            headers=HX,
        )
        assert opened.status_code == 200
        assert 'name="action.rollout.canary_pct" value="25"' in opened.text
        assert 'data-structured-list="action.targets"' in opened.text

        # Validation error preserves submitted values and strips password sub-field
        bad = client.post(
            "/admin/serviceconfig/1/action/configure_rollout",
            data={
                "_from": "detail",
                "_hx_present.action.rollout": "1",
                "action.rollout.start_date": "",
                "action.rollout.canary_pct": "50",
                "action.rollout.token": "secret-tok",
                "_hx_present.action.targets": "1",
            },
            headers=HX,
        )
        assert bad.status_code == 422
        assert 'name="action.rollout.canary_pct" value="50"' in bad.text
        assert "secret-tok" not in bad.text
        assert "This field is required." in bad.text

        # Handler FormError attaches to nested action field
        bad_weights = client.post(
            "/admin/serviceconfig/1/action/configure_rollout",
            data={
                "_from": "detail",
                "_hx_present.action.rollout": "1",
                "action.rollout.start_date": "2026-11-01",
                "action.rollout.canary_pct": "20",
                "_hx_present.action.targets": "1",
                "_hx_order.action.targets": ["0", "1"],
                "action.targets.0.region": "eu-west",
                "action.targets.0.weight": "30",
                "action.targets.1.region": "us-east",
                "action.targets.1.weight": "30",
            },
            headers=HX,
        )
        assert bad_weights.status_code == 422
        assert "Weights must sum to 100." in bad_weights.text
        assert 'name="action.targets.0.weight" value="30" aria-invalid="true"' in bad_weights.text

        # Valid submission runs handler with typed values (datetime.date, int)
        ok = client.post(
            "/admin/serviceconfig/1/action/configure_rollout",
            data={
                "_from": "detail",
                "_hx_present.action.rollout": "1",
                "action.rollout.start_date": "2026-11-01",
                "action.rollout.canary_pct": "20",
                "_hx_present.action.targets": "1",
                "_hx_order.action.targets": ["1", "0"],
                "action.targets.1.region": "eu-west",
                "action.targets.1.weight": "60",
                "action.targets.0.region": "us-east",
                "action.targets.0.weight": "40",
            },
            headers=HX,
        )
        assert ok.status_code == 200
        assert len(received) == 1
        assert received[0]["rollout"]["start_date"] == datetime.date(2026, 11, 1)
        assert received[0]["rollout"]["canary_pct"] == 20
        assert received[0]["targets"] == [
            {"region": "eu-west", "weight": 60},
            {"region": "us-east", "weight": 40},
        ]


# ---------------------------------------------------------------------------
# 8. Client-side Alpine controller unit tests (Node)
# ---------------------------------------------------------------------------


@needs_node
def test_structured_list_and_object_js_controls(
    factory: AppFactory, make_client: MakeClient
) -> None:
    app = factory.app()
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all)

    @admin.register
    class ServiceView(ModelView[ServiceConfig]):
        model = ServiceConfig
        form_fields = ("name", ListField("tags", Field("tag", "str"), max_items=3))

    with make_client(app) as client:
        html = client.get("/admin/serviceconfig/new").text

    probe = """
    function makeItem(html) {
      const el = {
        html,
        parentElement: null,
        attrs: { "data-list-item": "" },
        header: {
          badge: { textContent: "" },
          up: { disabled: false },
          down: { disabled: false },
          querySelector(sel) {
            if (sel === "[data-list-index]") return this.badge;
            if (sel === "[data-list-move-up]") return this.up;
            if (sel === "[data-list-move-down]") return this.down;
            return null;
          },
        },
        hasAttribute(a) { return a in this.attrs; },
        querySelector(sel) { return sel === ":scope > [data-list-header]" ? this.header : null; },
        querySelectorAll() { return []; },
        remove() {
          const idx = this.parentElement.children.indexOf(this);
          if (idx >= 0) this.parentElement.children.splice(idx, 1);
          this.parentElement = null;
        },
      };
      return el;
    }
    const container = {
      children: [],
      insertAdjacentHTML(_, html) {
        const item = makeItem(html);
        item.parentElement = this;
        this.children.push(item);
      },
      insertBefore(item, ref) {
        const cur = this.children.indexOf(item);
        if (cur >= 0) this.children.splice(cur, 1);
        const idx = ref ? this.children.indexOf(ref) : this.children.length;
        this.children.splice(idx < 0 ? this.children.length : idx, 0, item);
      },
      set innerHTML(v) { if (v === "") this.children = []; },
    };
    const comp = factories.structuredList(0, "__HX_KEY_0__", false, 2);
    comp.$refs = {
      items: container,
      template: { innerHTML: '<input name="tags.__HX_KEY_0__"><template>__HX_KEY_1__</template>' },
    };
    comp.$nextTick = (fn) => fn();
    comp.init();
    comp.add();
    comp.add();
    comp.add(); // ignored because maxItems = 2
    const snap = (c) => [
      c.html, c.header.badge.textContent, c.header.up.disabled, c.header.down.disabled
    ];
    const afterAdd = container.children.map(snap);
    comp.move(container.children[1], -1);
    const afterMove = container.children.map(snap);
    comp.remove(container.children[0]);
    const afterRemove = container.children.map((c) => [c.html, c.header.badge.textContent]);
    comp.clear();
    const obj = factories.structuredObject(false);
    obj.$refs = { fields: null };
    obj.$nextTick = (fn) => fn();
    obj.enable();
    const objEnabled = obj.present;
    obj.clear();
    console.log(JSON.stringify({
      afterAdd,
      afterMove,
      afterRemove,
      afterClear: [comp.present, comp.count],
      objStates: [objEnabled, obj.present],
    }));
    """
    result = run_layout_js(html, probe)
    assert result["afterAdd"] == [
        ['<input name="tags.0"><template>__HX_KEY_1__</template>', "#1", True, False],
        ['<input name="tags.1"><template>__HX_KEY_1__</template>', "#2", False, True],
    ]
    assert result["afterMove"] == [
        ['<input name="tags.1"><template>__HX_KEY_1__</template>', "#1", True, False],
        ['<input name="tags.0"><template>__HX_KEY_1__</template>', "#2", False, True],
    ]
    assert result["afterRemove"] == [
        ['<input name="tags.0"><template>__HX_KEY_1__</template>', "#1"],
    ]
    assert result["afterClear"] == [False, 0]
    assert result["objStates"] == [True, False]
