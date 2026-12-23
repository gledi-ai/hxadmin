from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any, ClassVar, Literal, cast

from pydantic import BaseModel
from sqlalchemy import Column, ColumnElement, Select, Table, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import RelationshipDirection
from starlette.requests import Request

from hxadmin.actions import ACTION_ATTR, Action
from hxadmin.advanced_filters import CustomFilter, validate_custom_filters
from hxadmin.audit import Snapshot, encode_values
from hxadmin.export import ExportFormat, check_export_formats
from hxadmin.field_choices import (
    FieldChoice,
    FieldChoices,
    ForwardField,
    action_schema,
    validate_field_choices,
)
from hxadmin.field_permissions import FieldAccess, FieldOperation, FieldPermission, FieldRule
from hxadmin.fields import (
    CollectionField,
    ExtraField,
    Field,
    FileField,
    FormControl,
    FormWidget,
    ImageField,
    ListField,
    RelationField,
    derive_fields,
    field_widget,
)
from hxadmin.filters import Filter, resolve_filters
from hxadmin.form_layout import FormLayout, LayoutNode, render_layout, validate_layout
from hxadmin.forms import build_schema
from hxadmin.import_files import ImportFormat, check_import_formats
from hxadmin.import_relations import relation_lookups
from hxadmin.list_presets import ListPreset, resolve_list_presets
from hxadmin.pk import pk_clauses_for, pk_string_for
from hxadmin.structured import structured_readonly

if TYPE_CHECKING:
    from hxadmin.forms import FormErrors
    from hxadmin.inlines import InlineGroup
    from hxadmin.write_policy import WriteProposal

type SortDir = Literal["asc", "desc"]
type BadgeTone = Literal["neutral", "accent", "success", "warning", "danger"]
type ModelOperation = Literal["view", "create", "edit", "delete", "export"]
type RecordOperation = Literal["edit", "delete"]

_BADGE_TONES: frozenset[str] = frozenset({"neutral", "accent", "success", "warning", "danger"})


class ModelView[T]:
    """Configuration for one SQLAlchemy model in the admin."""

    model: type[T]
    name: ClassVar[str]
    name_plural: ClassVar[str]
    identity: ClassVar[str]
    category: ClassVar[str | None] = None
    icon: ClassVar[str | None] = None

    field_permissions: ClassVar[Mapping[str, FieldPermission[Any]]] = {}
    field_choices: ClassVar[Mapping[str, FieldChoice[Any]]] = {}

    list_columns: ClassVar[tuple[str, ...]] = ()
    list_editable: ClassVar[tuple[str, ...]] = ()
    list_relation_links: ClassVar[tuple[str, ...]] = ()
    detail_columns: ClassVar[tuple[str, ...]] = ()
    related_create: ClassVar[tuple[str, ...]] = ()
    audit_fields: ClassVar[tuple[str, ...]] = ()
    can_restore: ClassVar[bool] = False
    can_reverse: ClassVar[bool] = False
    approval_fields: ClassVar[tuple[str, ...]] = ()
    searchable: ClassVar[tuple[str, ...]] = ()
    sortable: ClassVar[tuple[str, ...]] = ()
    default_sort: ClassVar[tuple[str, SortDir] | None] = None
    page_size: ClassVar[int] = 25
    page_size_options: ClassVar[tuple[int, ...]] = (5, 10, 25, 50, 100)
    can_view: ClassVar[bool] = True
    form_fields: ClassVar[
        tuple[str | Field | ExtraField | FileField | CollectionField | ListField, ...]
    ] = ()
    form_exclude: ClassVar[tuple[str, ...]] = ()
    form_inlines: ClassVar[tuple[str, ...]] = ()
    form_layout: ClassVar[FormLayout] = ()
    create_form_layout: ClassVar[FormLayout | None] = None
    edit_form_layout: ClassVar[FormLayout | None] = None
    can_create: ClassVar[bool] = True
    can_edit: ClassVar[bool] = True
    prevent_stale_writes: ClassVar[bool] = False
    can_delete: ClassVar[bool] = True
    delete_preview: ClassVar[bool] = False
    can_bulk_delete: ClassVar[bool] = False
    list_filters: ClassVar[tuple[str, ...]] = ()
    custom_filters: ClassVar[tuple[CustomFilter, ...]] = ()
    list_presets: ClassVar[tuple[ListPreset, ...]] = ()
    default_list_preset: ClassVar[str | None] = None
    export_formats: ClassVar[tuple[ExportFormat, ...]] = ()
    export_columns: ClassVar[tuple[str, ...]] = ()
    export_max_rows: ClassVar[int | None] = 10_000
    import_columns: ClassVar[tuple[str, ...]] = ()
    import_match_fields: ClassVar[tuple[str, ...]] = ()
    import_update_columns: ClassVar[tuple[str, ...]] = ()
    import_formats: ClassVar[tuple[ImportFormat, ...]] = ("csv",)
    import_relation_keys: ClassVar[Mapping[str, str]] = {}
    import_upsert: ClassVar[bool] = False
    badges: ClassVar[Mapping[str, Mapping[str, BadgeTone]]] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        cls._set_names()

    @classmethod
    def _set_names(cls) -> None:
        if "model" not in cls.__dict__ and not hasattr(cls, "model"):
            raise TypeError(f"{cls.__name__} must define `model`")
        if "model" in cls.__dict__:
            model_name: str = cls.model.__name__
            cls.name = cls.__dict__.get("name", model_name)
            cls.name_plural = cls.__dict__.get("name_plural", f"{cls.name}s")
            cls.identity = cls.__dict__.get("identity", model_name.lower())
        else:
            cls.name = cls.__dict__.get("name", cls.name)
            cls.name_plural = cls.__dict__.get("name_plural", cls.name_plural)
            cls.identity = cls.__dict__.get("identity", cls.identity)

    def __init__(self) -> None:
        owner = type(self).__name__
        self._related_view: Callable[[type[Any]], ModelView[Any] | None] | None = None
        self.fields = derive_fields(self._source)
        column_fields = [f for f in self.fields.values() if isinstance(f, Field)]
        self.pk_names = tuple(f.name for f in column_fields if f.primary_key)
        self.list_fields = self._resolve(self.list_columns or tuple(f.name for f in column_fields))
        for name in self.list_relation_links:
            field = self.fields.get(name)
            if (
                not isinstance(field, RelationField)
                or field.multiple
                or field not in self.list_fields
            ):
                raise ValueError(f"{owner}: {name!r} must be a to-one relationship in list_columns")
        row_link_fields = tuple(
            f for f in self.list_fields if f.name not in self.list_relation_links
        )
        self.stretch_name = next(
            (
                f.name
                for f in row_link_fields
                if f.kind in ("str", "text", "relation")
                and not (isinstance(f, Field) and f.primary_key)
            ),
            None,
        )
        self.link_name = self.stretch_name or (row_link_fields[0].name if row_link_fields else None)
        self.detail_fields = self._resolve(self.detail_columns or tuple(self.fields))
        if len(set(self.form_inlines)) != len(self.form_inlines):
            raise ValueError(f"{owner}: form_inlines contains duplicate relationships")
        if self.related_create or self.form_inlines:
            mapper = inspect(self.model, raiseerr=True)
            for name in dict.fromkeys((*self.related_create, *self.form_inlines)):
                field = self.fields.get(name)
                if (
                    not isinstance(field, RelationField)
                    or not field.multiple
                    or mapper.relationships[name].direction is not RelationshipDirection.ONETOMANY
                    or mapper.relationships[name].viewonly
                ):
                    detail = " detail" if name in self.related_create else ""
                    raise ValueError(
                        f"{owner}: {name!r} must be a writable one-to-many{detail} relationship"
                    )
                if name in self.related_create and field not in self.detail_fields:
                    raise ValueError(
                        f"{owner}: {name!r} must be a writable one-to-many detail relationship"
                    )
        for name in self.audit_fields:
            field = self.fields.get(name)
            if not isinstance(field, Field) or field.kind == "other":
                raise ValueError(f"{owner}: {name!r} is not a supported audit column")
        self.sort_names = self.sortable or tuple(
            f.name for f in self.list_fields if isinstance(f, Field)
        )
        self.related_query_columns: dict[str, tuple[RelationField, str]] = {}
        for name in dict.fromkeys((*self.searchable, *self.sort_names)):
            if isinstance(self.fields.get(name), Field):
                continue
            relation, _, column = name.partition(".")
            field = self.fields.get(relation)
            if (
                isinstance(field, RelationField)
                and not field.multiple
                and column in inspect(field.target).column_attrs
            ):
                self.related_query_columns[name] = (field, column)
                continue
            raise ValueError(f"{owner}: {name!r} is not a column or a to-one relation column")
        self.sort_headers: dict[str, str] = {}
        for name in self.sort_names:
            relation_column = self.related_query_columns.get(name)
            self.sort_headers.setdefault(relation_column[0].name if relation_column else name, name)
        if self.default_sort is not None and self.default_sort[0] not in self.sort_names:
            raise ValueError(f"{type(self).__name__}: {self.default_sort[0]!r} is not sortable")
        self.formatted = frozenset(
            name for name in self.fields if callable(getattr(self, f"format_{name}", None))
        )
        self.writable_fields = self._resolve_form_fields()
        self._structured_fields: dict[str, CollectionField | ListField] = {
            f.name: f for f in self.writable_fields if isinstance(f, (CollectionField, ListField))
        }
        is_table = isinstance(self._source, Table)
        self._choice_order = validate_field_choices(
            owner,
            self.field_choices,
            self.writable_fields,
            self.fields,
            allow_relations=not is_table,
            allow_parent_forward=not is_table,
        )
        if self.field_choices:
            self.writable_fields = tuple(
                replace(f, widget="select")
                if isinstance(f, (Field, ExtraField))
                and isinstance(self.field_choices.get(f.name), FieldChoices)
                and not cast(FieldChoices[Any], self.field_choices[f.name]).searchable
                and f.widget is None
                else f
                for f in self.writable_fields
            )
        known_fields = {*self.fields, *(f.name for f in self.writable_fields)}
        for name, rule in self.field_permissions.items():
            rules = rule.values() if isinstance(rule, Mapping) else (rule,)
            if (
                name not in known_fields
                or (
                    isinstance(rule, Mapping)
                    and set(rule).difference(("view", "create", "edit", "export"))
                )
                or any(not (isinstance(value, FieldAccess) or callable(value)) for value in rules)
            ):
                raise ValueError(f"{owner}: invalid field permission for {name!r}")
        # Foreign key columns and their relationship expose the same association.
        self._field_aliases: dict[str, set[str]] = {}
        for field in self.fields.values():
            if isinstance(field, RelationField) and field.fk_columns:
                names = {field.name, *field.fk_columns}
                aliases = names.union(*(self._field_aliases.get(name, set()) for name in names))
                for name in aliases:
                    self._field_aliases[name] = aliases

        pk_names = set(self.pk_names)
        self.edit_fields = tuple(
            f
            for f in self.writable_fields
            if not (isinstance(f, Field) and f.primary_key)
            and not (
                isinstance(f, RelationField) and f.fk_columns and pk_names.issuperset(f.fk_columns)
            )
        )
        for option, layout, fields in (
            ("form_layout", self.form_layout, self.writable_fields),
            ("create_form_layout", self.create_form_layout, self.writable_fields),
            ("edit_form_layout", self.edit_form_layout, self.edit_fields),
        ):
            if layout:
                validate_layout(layout, fields, self.form_inlines, f"{owner}.{option}")
        self.create_schema: type[BaseModel] = build_schema(self._source, self.writable_fields)
        mapped_fields = tuple(
            replace(cast(Field, self.fields[f.name]), readonly=f.readonly)
            if isinstance(f, (CollectionField, ListField))
            else f
            for f in self.writable_fields
            if isinstance(f, (Field, RelationField, CollectionField, ListField))
        )
        self.import_schema = (
            build_schema(self._source, mapped_fields, custom_widgets=False)
            if self.import_columns
            else self.create_schema
        )
        self.import_fields = self._resolve_import_fields(mapped_fields)
        self.import_key_fields, self.import_update_fields = self._resolve_import_update_fields()
        self.list_edit_fields = self._resolve_list_edit_fields()
        self.approval_form_fields = self._resolve_approval_fields()
        self.approval_schema = (
            build_schema(self._source, self.approval_form_fields)
            if self.approval_form_fields
            else None
        )
        if self.approval_fields:
            protected = set(self.approval_fields)
            self.edit_fields = tuple(
                replace(field, readonly=True, required=False)
                if isinstance(field, Field) and field.name in protected
                else field
                for field in self.edit_fields
            )
            self.import_update_fields = tuple(
                field for field in self.import_update_fields if field.name not in protected
            )
            for name in protected:
                self.list_edit_fields.pop(name, None)
        check_import_formats(owner, self.import_formats)
        self.import_lookups = relation_lookups(self)
        self.import_upsert_fields = self._resolve_import_upsert_fields()
        self.edit_schema: type[BaseModel] = build_schema(self._source, self.edit_fields)
        if (self.can_restore or self.can_reverse) and not self.audit_fields:
            raise ValueError(f"{owner}: recovery requires audit_fields")
        self.restore_fields, self.reversal_fields = self._recovery_fields()
        self.actions, self._action_attrs = self._collect_actions()
        self._action_schemas = {
            spec.name: action_schema(
                f"{type(self).__name__}_{spec.name}Form", spec.fields, spec.field_choices
            )
            for spec in self.actions.values()
            if spec.fields
        }
        self.row_actions = tuple(a for a in self.actions.values() if not a.bulk)
        self.bulk_actions = tuple(a for a in self.actions.values() if a.bulk)
        self.filters: tuple[Filter, ...] = resolve_filters(
            owner, self._source, self.fields, self.list_filters
        )
        validate_custom_filters(owner, self.filters, self.custom_filters)
        self.configured_list_presets = resolve_list_presets(self)
        check_export_formats(owner, self.export_formats)
        self.export_fields = (
            self._resolve(self.export_columns) if self.export_columns else self.list_fields
        )
        for name, tones in self.badges.items():
            field = self.fields.get(name)
            if not isinstance(field, Field) or field.kind not in ("enum", "bool"):
                raise ValueError(f"{owner}: cannot declare badges for {name!r}")
            known = {"true", "false"} if field.kind == "bool" else {v for v, _ in field.choices}
            for raw, tone in tones.items():
                if raw not in known:
                    raise ValueError(f"{owner}: {raw!r} is not a value of {name!r}")
                if tone not in _BADGE_TONES:
                    raise ValueError(f"{owner}: unknown badge tone {tone!r} for {name!r}")

    def _resolve(self, names: Sequence[str]) -> tuple[Field | RelationField, ...]:
        try:
            return tuple(self.fields[name] for name in names)
        except KeyError as exc:
            raise ValueError(f"{type(self).__name__}: unknown field {exc.args[0]!r}") from None

    def _recovery_fields(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        if not (self.can_restore or self.can_reverse):
            return (), ()
        source = self._source
        if isinstance(source, Table):
            columns, version = source.c, None
            mapper = None
        else:
            mapper = inspect(source, raiseerr=True)
            columns, version = mapper.columns, mapper.version_id_col
        writable = set()
        unsafe = {
            field.name
            for field in (*self.form_fields, *self.writable_fields)
            if isinstance(field, FileField)
            or (isinstance(field, Field) and field.widget == "password")
        }
        for field in self.writable_fields:
            if field.name in unsafe or field.readonly:
                continue
            if isinstance(field, (Field, CollectionField, ListField)):
                writable.add(field.name)
            elif (
                isinstance(field, RelationField)
                and not field.multiple
                and mapper is not None
                and not mapper.relationships[field.name].viewonly
            ):
                writable.update(field.fk_columns)
        restore, reverse = [], []
        for name, column in columns.items():
            field = self.fields[name]
            if not isinstance(column, Column) or column is version or column.computed is not None:
                continue
            supported = (
                isinstance(field, Field)
                and field.kind != "other"
                and name not in unsafe
                and not (column.identity and column.identity.always)
            )
            if self.can_restore:
                if not supported:
                    raise ValueError(f"{type(self).__name__}: cannot restore column {name!r}")
                restore.append(name)
            if (
                self.can_reverse
                and supported
                and isinstance(field, Field)
                and not field.primary_key
                and name in writable
                and name in self.audit_fields
            ):
                reverse.append(name)
        return tuple(restore), tuple(reverse)

    def _resolve_approval_fields(self) -> tuple[Field, ...]:
        if not self.approval_fields:
            return ()
        owner = type(self).__name__
        if len(set(self.approval_fields)) != len(self.approval_fields):
            raise ValueError(f"{owner}: approval_fields contains duplicate fields")
        source = self._source
        if isinstance(source, Table):
            columns, version = source.c, None
        else:
            mapper = inspect(source, raiseerr=True)
            columns, version = mapper.columns, mapper.version_id_col
        edit_fields = {field.name: field for field in self.edit_fields}
        fields: list[Field] = []
        for name in self.approval_fields:
            field = edit_fields.get(name)
            column = columns.get(name)
            if (
                not isinstance(field, Field)
                or field.readonly
                or not isinstance(column, Column)
                or column.computed is not None
                or column is version
                or column.foreign_keys
                or any(
                    isinstance(relation, RelationField) and name in relation.fk_columns
                    for relation in self.fields.values()
                )
                or field.kind in {"json", "other"}
                or (field.kind == "bool" and field.nullable)
                or isinstance(field.widget, FormWidget)
                or field.widget in {"password", "json"}
                or (
                    isinstance(self.field_choices.get(name), FieldChoices)
                    and cast(FieldChoices[Any], self.field_choices[name]).searchable
                )
            ):
                raise ValueError(f"{owner}: {name!r} must be a writable scalar approval field")
            if name not in self.audit_fields:
                raise ValueError(f"{owner}: approval field {name!r} must be in audit_fields")
            fields.append(field)
        return tuple(fields)

    def _resolve_list_edit_fields(self) -> dict[str, tuple[Field, type[BaseModel]]]:
        if not self.list_editable:
            return {}
        owner = type(self).__name__
        if len(set(self.list_editable)) != len(self.list_editable):
            raise ValueError(f"{owner}: list_editable contains duplicate fields")
        edit_fields = {field.name: field for field in self.edit_fields}
        list_names = {field.name for field in self.list_fields}
        source = self._source
        columns = source.c if isinstance(source, Table) else inspect(source, raiseerr=True).columns
        result = {}
        for name in self.list_editable:
            field = edit_fields.get(name)
            column = columns.get(name)
            if (
                name not in list_names
                or not isinstance(field, Field)
                or field.readonly
                or not isinstance(column, Column)
                or column.computed is not None
                or column.foreign_keys
                or field.kind not in {"str", "bool", "enum", "int", "float", "decimal"}
                or field_widget(field)
                not in {"text", "email", "url", "checkbox", "select", "number"}
                or (
                    isinstance(self.field_choices.get(name), FieldChoices)
                    and cast(FieldChoices[Any], self.field_choices[name]).searchable
                )
            ):
                raise ValueError(f"{owner}: {name!r} must be a writable scalar list column")
            result[name] = field, build_schema(source, (field,), nullable_booleans=True)
        return result

    def _render_form_layout(
        self,
        fields: Sequence[FormControl],
        inlines: Sequence[InlineGroup],
        errors: FormErrors,
        *,
        created: bool,
    ) -> tuple[LayoutNode, ...] | None:
        override = self.create_form_layout if created else self.edit_form_layout
        layout = self.form_layout if override is None else override
        return render_layout(layout, fields, inlines, errors) if layout else None

    def _resolve_form_fields(self) -> tuple[FormControl, ...]:
        if self.form_fields:
            resolved = [self._resolve_form_field(item) for item in self.form_fields]
            extra_names = [f.name for f in resolved if isinstance(f, ExtraField)]
            if len(extra_names) != len(set(extra_names)):
                raise ValueError(
                    f"{type(self).__name__}: form_fields contains duplicate extra fields"
                )
            for upload in (f for f in resolved if isinstance(f, FileField)):
                if sum(f.name == upload.name for f in resolved) != 1:
                    raise ValueError(f"{type(self).__name__}: duplicate file field {upload.name!r}")
            for structured in (f for f in resolved if isinstance(f, (CollectionField, ListField))):
                if sum(f.name == structured.name for f in resolved) != 1:
                    raise ValueError(
                        f"{type(self).__name__}: duplicate structured field {structured.name!r}"
                    )
        else:
            fk_columns = {
                name
                for f in self.fields.values()
                if isinstance(f, RelationField)
                for name in f.fk_columns
            }
            columns = [
                f
                for f in self.fields.values()
                if isinstance(f, Field)
                and not (f.primary_key and f.autoincrement)
                and f.name not in fk_columns
                and f.kind != "other"
            ]
            relations = [f for f in self.fields.values() if isinstance(f, RelationField)]
            resolved = [*columns, *relations]
        excluded = {*self.form_exclude, *self.form_inlines}
        if self.prevent_stale_writes and not isinstance(self._source, Table):
            mapper = inspect(self.model)
            if mapper.version_id_col is not None:
                excluded.add(mapper.get_property_by_column(mapper.version_id_col).key)
        return tuple(f for f in resolved if f.name not in excluded)

    def _resolve_import_fields(
        self, mapped_fields: Sequence[Field | RelationField]
    ) -> tuple[Field | RelationField, ...]:
        if not self.import_columns:
            return ()
        owner = type(self).__name__
        if any(isinstance(f, FileField) and f.required for f in self.writable_fields):
            raise ValueError(
                f"{owner}: CSV import cannot create records with a required file field"
            )
        schema_fields = self.import_schema.model_fields
        fields = {field.name: field for field in mapped_fields}
        if len(set(self.import_columns)) != len(self.import_columns):
            raise ValueError(f"{owner}: import_columns contains duplicate fields")
        for name in self.import_columns:
            if name not in schema_fields:
                raise ValueError(f"{owner}: {name!r} is not a writable create field")
            field = fields[name]
            self._check_import_relation(field)
        for name, info in schema_fields.items():
            if info.is_required() and name not in self.import_columns:
                raise ValueError(f"{owner}: import_columns must include {name!r}")
        return tuple(fields[name] for name in self.import_columns)

    def _check_import_relation(self, field: Field | RelationField) -> None:
        if isinstance(field, RelationField) and (
            field.multiple
            or not field.fk_columns
            or inspect(self.model, raiseerr=True).relationships[field.name].viewonly
        ):
            raise ValueError(
                f"{type(self).__name__}: {field.name!r} must be a writable many-to-one relationship"
            )

    def _resolve_import_update_fields(
        self,
    ) -> tuple[tuple[Field, ...], tuple[Field | RelationField, ...]]:
        if not self.import_match_fields and not self.import_update_columns:
            return (), ()
        owner = type(self).__name__
        if not self.import_match_fields or not self.import_update_columns:
            raise ValueError(
                f"{owner}: configure both import_match_fields and import_update_columns"
            )
        names = (*self.import_match_fields, *self.import_update_columns)
        if len(set(names)) != len(names):
            raise ValueError(f"{owner}: CSV match and update columns must be distinct")

        keys: list[Field] = []
        for name in self.import_match_fields:
            field = self.fields.get(name)
            if not isinstance(field, Field) or field.kind not in {
                "str",
                "text",
                "int",
                "uuid",
                "enum",
            }:
                raise ValueError(f"{owner}: {name!r} must be a supported CSV match column")
            keys.append(replace(field, readonly=False, required=True))

        edited = {field.name: field for field in self.edit_fields}
        update: list[Field | RelationField] = []
        for name in self.import_update_columns:
            field = edited.get(name)
            if isinstance(field, (CollectionField, ListField)):
                if field.readonly:
                    raise ValueError(f"{owner}: {name!r} is not a writable edit field")
                field = cast(Field, self.fields[name])
            if not isinstance(field, (Field, RelationField)) or (
                isinstance(field, Field) and (field.readonly or field.widget == "password")
            ):
                raise ValueError(f"{owner}: {name!r} is not a writable edit field")
            self._check_import_relation(field)
            if isinstance(field, RelationField) and set(field.fk_columns).intersection(
                (*names, *self.pk_names)
            ):
                raise ValueError(f"{owner}: {name!r} overlaps a CSV match or update column")
            update.append(field)
        return tuple(keys), tuple(update)

    def _resolve_import_upsert_fields(self) -> tuple[Field | RelationField, ...]:
        if not self.import_upsert:
            return ()
        owner = type(self).__name__
        create = {field.name: field for field in self.import_fields}
        if not self.import_match_fields or any(
            name not in create for name in self.import_match_fields
        ):
            raise ValueError(f"{owner}: import_upsert requires writable create match columns")
        if set(self.import_match_fields).intersection(self.import_relation_keys):
            raise ValueError(f"{owner}: import_upsert match columns cannot use related key lookups")
        keys = tuple(create[name] for name in self.import_match_fields)
        common = tuple(f for f in self.import_update_fields if f.name in create)
        if not common:
            raise ValueError(f"{owner}: import_upsert requires shared create and update columns")
        names = {f.name for f in (*keys, *common)}
        for name, info in self.import_schema.model_fields.items():
            if info.is_required() and name not in names:
                raise ValueError(
                    f"{owner}: import_upsert must include required create field {name!r}"
                )
        return (*keys, *(create[f.name] for f in common))

    def _resolve_form_field(
        self, item: str | Field | ExtraField | FileField | CollectionField | ListField
    ) -> FormControl:
        if isinstance(item, ExtraField):
            owner = type(self).__name__
            name = item.name
            # Relationship pickers submit their search text as `q`.
            if not name.isidentifier() or name.startswith("_") or name == "q":
                raise ValueError(f"{owner}: invalid extra field name {name!r}")
            if name in self.fields or hasattr(BaseModel, name):
                raise ValueError(f"{owner}: extra field name {name!r} is already in use")
            has_dynamic = isinstance(self.field_choices.get(name), FieldChoices)
            if item.kind == "other" or (
                item.kind == "enum" and not item.choices and not has_dynamic
            ):
                raise ValueError(
                    f"{owner}: extra field {name!r} requires a supported kind and choices for enums"
                )
            return item
        name = item if isinstance(item, str) else item.name
        derived = self._resolve((name,))[0]
        if isinstance(item, (CollectionField, ListField)):
            owner = type(self).__name__
            if not isinstance(derived, Field) or derived.kind != "json" or derived.primary_key:
                raise ValueError(
                    f"{owner}: structured field {name!r} must use a non-PK JSON column"
                )
            default = derived.default if item.default is None else item.default
            readonly = item.readonly or derived.readonly
            if isinstance(item, CollectionField):
                required = derived.required if item.required is None else item.required
            else:
                required = False if item.required is None else item.required
            resolved = replace(
                item,
                nullable=derived.nullable,
                default=default,
                required=required,
                readonly=readonly,
            )
            return structured_readonly(resolved) if resolved.readonly else resolved
        if isinstance(item, FileField):
            owner = type(self).__name__
            if (
                not isinstance(derived, Field)
                or derived.kind not in ("str", "text")
                or derived.primary_key
                or derived.readonly
            ):
                raise ValueError(f"{owner}: file field {name!r} must use a non-PK string column")
            if isinstance(item, ImageField):
                try:
                    import PIL.Image  # noqa: F401
                except ImportError as exc:
                    raise RuntimeError("ImageField requires the hxadmin[images] extra") from exc
            return replace(item, required=bool(derived.required), nullable=derived.nullable)
        if isinstance(derived, Field) and derived.kind == "other":
            raise ValueError(f"{type(self).__name__}: forms cannot edit the type of {name!r}")
        if isinstance(item, str):
            return derived
        if not isinstance(derived, Field):
            raise ValueError(f"{type(self).__name__}: {item.name!r} is not a column")
        return replace(
            item,
            kind=derived.kind,
            nullable=derived.nullable,
            primary_key=derived.primary_key,
            autoincrement=derived.autoincrement,
            unique=derived.unique,
            choices=derived.choices,
            default=derived.default,
            required=derived.required if item.required is None else item.required,
            readonly=item.readonly or derived.readonly,
        )

    def _collect_actions(self) -> tuple[dict[str, Action], dict[str, str]]:
        by_attr: dict[str, Action] = {}
        for klass in reversed(type(self).__mro__):
            for attr, value in vars(klass).items():
                spec = getattr(value, ACTION_ATTR, None)
                if isinstance(spec, Action):
                    by_attr[attr] = spec
                else:
                    by_attr.pop(attr, None)
        actions: dict[str, Action] = {}
        attrs: dict[str, str] = {}
        for attr, spec in by_attr.items():
            if spec.name in actions:
                raise ValueError(f"{type(self).__name__}: duplicate action {spec.name!r}")
            if spec.audit and not self.audit_fields:
                raise ValueError(
                    f"{type(self).__name__}: action {spec.name!r} requires audit_fields"
                )
            if isinstance(self._source, Table) and any(
                isinstance(field, RelationField) for field in spec.fields
            ):
                raise ValueError(
                    f"{type(self).__name__}: action {spec.name!r} RelationField requires ModelView"
                )
            actions[spec.name] = spec
            attrs[spec.name] = attr
        return actions, attrs

    def action_handler(self, name: str) -> Callable[..., Awaitable[Any]]:
        """The bound coroutine method declared with `@action(name)`."""
        return getattr(self, self._action_attrs[name])

    def get_query(self, request: Request) -> Select[T]:
        return select(self.model)

    @property
    def _source(self) -> type[T] | Table:
        return self.model

    def pk_of(self, obj: T) -> str:
        return pk_string_for(self.model, obj)

    def pk_clauses(self, pk: str) -> list[ColumnElement[bool]]:
        return pk_clauses_for(self.model, pk)

    def display(self, obj: T) -> str:
        if type(obj).__str__ is not object.__str__:
            return str(obj)
        return f"{self.name} {self.pk_of(obj)}"

    def _record_label(self, obj: Any) -> str:
        return self.display(obj)

    def _mapped_record(self, obj: Any) -> T:
        return obj

    def _record_value(self, obj: Any, name: str) -> Any:
        return getattr(obj, name)

    def _record_snapshot(self, obj: Any, names: Sequence[str]) -> Snapshot:
        return encode_values({name: self._record_value(obj, name) for name in names})

    def cell(self, obj: T, name: str) -> Any:
        if name in self.formatted:
            return getattr(self, f"format_{name}")(self._mapped_record(obj))
        return self._record_value(obj, name)

    def badge_tone(self, name: str, raw: object) -> BadgeTone:
        return self.badges.get(name, {}).get(str(raw), "neutral")

    def _field_rules(self, operation: FieldOperation, name: str) -> tuple[FieldRule[Any], ...]:
        rules = []
        for key in self._field_aliases.get(name, {name}):
            rule = self.field_permissions.get(key, FieldAccess.EDITABLE)
            rules.append(
                rule.get(operation, FieldAccess.EDITABLE) if isinstance(rule, Mapping) else rule
            )
        return tuple(rules)

    def field_access(
        self, request: Request, operation: FieldOperation, name: str, obj: Any = None
    ) -> FieldAccess:
        """Resolve the configured rule against the current persisted record (None on create)."""
        access = FieldAccess.EDITABLE
        for rule in self._field_rules(operation, name):
            result = rule(request, operation, self._mapped_record(obj)) if callable(rule) else rule
            if not isinstance(result, FieldAccess):
                raise TypeError(f"{type(self).__name__}: invalid field access for {name!r}")
            if result is FieldAccess.HIDDEN:
                return result
            if result is FieldAccess.READ_ONLY:
                access = result
        return access

    def _field_visible(
        self, request: Request, operation: FieldOperation, name: str, obj: Any = None
    ) -> bool:
        return self.field_access(request, operation, name, obj) is not FieldAccess.HIDDEN

    def _field_editable(
        self, request: Request, operation: FieldOperation, name: str, obj: Any = None
    ) -> bool:
        return self.field_access(request, operation, name, obj) is FieldAccess.EDITABLE

    def _form_fields_for(
        self, request: Request, fields: Sequence[FormControl], *, created: bool, obj: Any = None
    ) -> tuple[FormControl, ...]:
        operation: FieldOperation = "create" if created else "edit"
        result = []
        for field in fields:
            access = self.field_access(request, operation, field.name, obj)
            if access is FieldAccess.HIDDEN:
                continue
            if access is FieldAccess.READ_ONLY and not field.readonly:
                if isinstance(field, (CollectionField, ListField)):
                    field = structured_readonly(field, strip_widgets=True)
                else:
                    field = replace(field, readonly=True, required=False)
                    if isinstance(field, (Field, ExtraField)) and isinstance(
                        field.widget, FormWidget
                    ):
                        field = replace(field, widget=None)
            result.append(field)
        return tuple(result)

    def _form_schema_for(self, fields: Sequence[FormControl], *, created: bool) -> type[BaseModel]:
        if fields == (self.writable_fields if created else self.edit_fields):
            return self.create_schema if created else self.edit_schema
        return build_schema(self._source, fields)

    def _field_has_rule(self, name: str) -> bool:
        return any(key in self.field_permissions for key in self._field_aliases.get(name, {name}))

    @property
    def _dynamic_field_permissions(self) -> bool:
        return any(
            callable(rule)
            for name in self.field_permissions
            for rule in self._field_rules("edit", name)
        )

    @property
    def _has_parent_forward(self) -> bool:
        return any(
            isinstance(fwd, ForwardField) and fwd.from_parent
            for spec in self.field_choices.values()
            for fwd in spec.forward_specs
        )

    def _query_field_allowed(self, name: str) -> bool:
        # A record-dependent rule cannot safely authorize a SQL predicate or ordering globally.
        related = self.related_query_columns.get(name)
        if related is not None and self._related_view is not None:
            field, column = related
            target = self._related_view(field.target)
            if target is not None and not target._query_field_allowed(column):
                return False
        name = name.partition(".")[0]
        return all(
            rule in (FieldAccess.EDITABLE, FieldAccess.READ_ONLY)
            for operation in ("view", "export")
            for rule in self._field_rules(operation, name)
        )

    def _potentially_editable(self, operation: FieldOperation, name: str) -> bool:
        return all(
            callable(rule) or rule is FieldAccess.EDITABLE
            for rule in self._field_rules(operation, name)
        )

    @property
    def _search_names(self) -> tuple[str, ...]:
        return tuple(name for name in self.searchable if self._query_field_allowed(name))

    @property
    def _query_filters(self) -> tuple[Filter, ...]:
        return tuple(f for f in self.filters if self._query_field_allowed(f.name))

    def _list_fields_for(
        self, request: Request, rows: Sequence[Any]
    ) -> tuple[Field | RelationField, ...]:
        if not self.field_permissions:
            return self.list_fields
        return tuple(
            field
            for field in self.list_fields
            if any(self._field_visible(request, "view", field.name, row) for row in rows)
        )

    def _list_editable_for(
        self, request: Request, obj: Any
    ) -> dict[str, tuple[Field, type[BaseModel]]]:
        if not self.field_permissions:
            return self.list_edit_fields
        return {
            name: spec
            for name, spec in self.list_edit_fields.items()
            if self._field_visible(request, "view", name, obj)
            and self._field_editable(request, "edit", name, obj)
        }

    def _has_hidden_fields(self, request: Request, obj: Any) -> bool:
        return any(
            name in self.fields and not self._field_visible(request, operation, name, obj)
            for name in self.field_permissions
            for operation in ("view", "edit", "export")
        )

    def _safe_record_label(self, request: Request, obj: Any) -> str:
        # Application display hooks may combine multiple fields. Use the record key if
        # any mapped field has restricted visibility in a built-in representation.
        if self._has_hidden_fields(request, obj):
            return f"{self.name} {self.pk_of(obj)}"
        return self._record_label(obj)

    def _visible_approval_fields(self, request: Request, obj: Any) -> tuple[Field, ...]:
        return tuple(
            field
            for field in self.approval_form_fields
            if self._field_visible(request, "view", field.name, obj)
            and self._field_editable(request, "edit", field.name, obj)
        )

    def validate_write(self, request: Request, obj: T | None, proposal: WriteProposal) -> None:
        """Raise FormError to reject a proposed form or CSV write before assignment."""
        return None

    async def on_save(
        self, request: Request, session: AsyncSession, obj: T, *, created: bool
    ) -> None:
        return None

    async def on_save_form(
        self,
        request: Request,
        session: AsyncSession,
        obj: T,
        *,
        created: bool,
        extra: Mapping[str, object],
    ) -> None:
        """Handle validated form-only values before `on_save` in interactive forms."""
        return None

    async def on_delete(self, request: Request, session: AsyncSession, obj: T) -> None:
        return None

    def is_visible(self, request: Request) -> bool:
        return True

    def is_accessible(self, request: Request) -> bool:
        return True

    def is_history_allowed(self, request: Request) -> bool:
        """Whether a user with access to the record may read its audit history."""
        return True

    def is_restore_allowed(self, request: Request, values: Mapping[str, Any]) -> bool:
        """Authorize a deleted row's snapshot before its values can be shown or restored."""
        return type(self).get_query is ModelView.get_query

    def is_reverse_allowed(self, request: Request, obj: T) -> bool:
        """Whether an editable record may have an audit entry reversed."""
        return True

    def allows_restore(self, request: Request) -> bool:
        return (
            self.can_restore
            and self.allows_operation(request, "view")
            and self.allows_operation(request, "create")
            and self.is_history_allowed(request)
        )

    def allows_reverse(self, request: Request, obj: Any) -> bool:
        return (
            self.can_reverse
            and self.allows_operation(request, "view")
            and self.allows_operation(request, "edit")
            and self.is_history_allowed(request)
            and self._record_operation_allowed(request, "edit", obj)
            and self.is_reverse_allowed(request, self._mapped_record(obj))
        )

    def is_operation_allowed(self, request: Request, operation: ModelOperation) -> bool:
        """Whether the current user may use an enabled built-in operation."""
        return True

    def allows_operation(self, request: Request, operation: ModelOperation) -> bool:
        """Combine a view's configuration with its per-request permission hook."""
        enabled = (
            self.export_formats if operation == "export" else getattr(self, f"can_{operation}")
        )
        return bool(enabled) and self.is_operation_allowed(request, operation)

    def is_record_operation_allowed(
        self, request: Request, operation: RecordOperation, obj: T
    ) -> bool:
        """Whether the current user may edit or delete this record."""
        return True

    def allows_record_operation(self, request: Request, operation: RecordOperation, obj: T) -> bool:
        """Combine the view-level permission with the record-level restriction."""
        return self.allows_operation(request, operation) and self._record_operation_allowed(
            request, operation, obj
        )

    @property
    def requires_delete_preview(self) -> bool:
        return self.delete_preview or self.can_bulk_delete

    def allows_bulk_delete(self, request: Request) -> bool:
        return (
            self.can_bulk_delete
            and self.allows_operation(request, "view")
            and self.allows_operation(request, "delete")
        )

    def _record_operation_allowed(
        self, request: Request, operation: RecordOperation, obj: Any
    ) -> bool:
        return self.is_record_operation_allowed(request, operation, self._mapped_record(obj))

    def allows_approval_requests(self, request: Request) -> bool:
        return bool(
            self.approval_fields
            and self.allows_operation(request, "view")
            and self.allows_operation(request, "edit")
        )

    def is_approval_allowed(self, request: Request, obj: T) -> bool:
        """Whether the current user may review another actor's change request for this record."""
        return False

    def permitted_export_formats(self, request: Request) -> tuple[ExportFormat, ...]:
        return self.export_formats if self.allows_operation(request, "export") else ()

    def allows_import(self, request: Request) -> bool:
        return (
            bool(self.import_fields)
            and bool(self.import_formats)
            and self.allows_operation(request, "create")
            and any(
                self._field_editable(request, "create", field.name) for field in self.import_fields
            )
        )

    def allows_import_update(self, request: Request) -> bool:
        return (
            bool(self.import_update_fields)
            and bool(self.import_formats)
            and self.allows_operation(request, "edit")
            and all(self._query_field_allowed(name) for name in self.import_match_fields)
            and any(
                self._potentially_editable("edit", field.name)
                for field in self.import_update_fields
            )
        )

    def allows_import_upsert(self, request: Request) -> bool:
        return (
            bool(self.import_upsert_fields)
            and self.allows_import(request)
            and self.allows_import_update(request)
            and all(
                self._field_editable(request, "create", name) for name in self.import_match_fields
            )
            and any(
                f.name not in self.import_match_fields
                and self._field_editable(request, "create", f.name)
                and self._potentially_editable("edit", f.name)
                for f in self.import_upsert_fields
            )
        )

    def is_action_allowed(self, request: Request, name: str) -> bool:
        """Whether the current user may run action `name`; disallowed actions are hidden, 403."""
        return True

    def is_record_action_allowed(self, request: Request, name: str, obj: T) -> bool:
        """Whether an allowed custom action may run on this specific record."""
        return True

    def _record_action_allowed(self, request: Request, name: str, obj: Any) -> bool:
        return self.is_record_action_allowed(request, name, self._mapped_record(obj))

    def permitted_actions(self, request: Request, *, bulk: bool) -> tuple[Action, ...]:
        """Row (or bulk) actions the current user may run, in declaration order."""
        actions = self.bulk_actions if bulk else self.row_actions
        return tuple(a for a in actions if self.is_action_allowed(request, a.name))
