"""Parsing, validation, defaults, and merging for structured JSON fields."""

from __future__ import annotations

import datetime
import decimal
import enum
import uuid
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import replace
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    StringConstraints,
    create_model,
)
from pydantic import Field as PydField
from starlette.datastructures import FormData

from hxadmin.fields import (
    CollectionField,
    ExtraField,
    Field,
    FormControl,
    FormWidget,
    ListField,
    StructuredField,
)
from hxadmin.i18n import gettext as _
from hxadmin.i18n import ngettext

if TYPE_CHECKING:
    from hxadmin.forms import FormErrors

MAX_LIST_ITEMS = 1000
_STRING_KINDS = frozenset({"str", "text"})


def resolve_default(default: Any) -> Any:
    """Evaluate a literal or zero-arg callable default and detach mutable containers."""
    value = default() if callable(default) else default
    return deepcopy(value)


def to_json_value(value: Any) -> Any:
    """Convert validated Python values inside structured JSON fields to JSON-safe primitives."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, (decimal.Decimal, uuid.UUID)):
        return str(value)
    if isinstance(value, enum.Enum):
        return to_json_value(value.value)
    if isinstance(value, BaseModel):
        return to_json_value(value.model_dump())
    if isinstance(value, Mapping):
        return {str(k): to_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_json_value(item) for item in value]
    return value


def _plain_value(value: Any) -> Any:
    """Convert generated Pydantic BaseModels inside validated containers to plain dicts/lists."""
    if isinstance(value, BaseModel):
        return value.model_dump()
    if isinstance(value, list):
        return [_plain_value(item) for item in value]
    if isinstance(value, dict):
        return {k: _plain_value(v) for k, v in value.items()}
    return value


def structured_readonly[F: CollectionField | ListField](
    field: F, *, strip_widgets: bool = False
) -> F:
    """Return a copy of `field` with `readonly=True` propagated to every nested sub-field."""

    def mark(sub: StructuredField) -> StructuredField:
        if isinstance(sub, CollectionField):
            return replace(
                sub,
                fields=tuple(mark(child) for child in sub.fields),
                readonly=True,
                required=False,
            )
        if isinstance(sub, ListField):
            return replace(sub, field=mark(sub.field), readonly=True, required=False)
        updated = replace(sub, readonly=True, required=False)
        if strip_widgets and isinstance(updated.widget, FormWidget):
            updated = replace(updated, widget=None)
        return updated

    return cast(F, mark(field))


def _default_scalar_value(field: Field | ExtraField) -> Any:
    if isinstance(field, Field):
        if (
            field.kind == "bool"
            and field.default is None
            and not isinstance(field.widget, FormWidget)
        ):
            return False
        value = resolve_default(field.default)
        return str(value.value) if isinstance(value, enum.Enum) else value
    if field.kind == "bool" and not isinstance(field.widget, FormWidget):
        return False
    return None


def default_item_value(field: StructuredField) -> Any:
    """Initial value for a fresh item or sub-field (used in defaults and list prototypes)."""
    if isinstance(field, (CollectionField, ListField)):
        return initial_structured_value(field, None, created=True)
    return _default_scalar_value(field)


def _display_scalar(field: Field | ExtraField, value: Any) -> Any:
    if isinstance(value, enum.Enum):
        return str(value.value)
    return value


def _display_item(field: StructuredField, value: Any) -> Any:
    if isinstance(field, (CollectionField, ListField)):
        return initial_structured_value(field, value, created=False)
    return _display_scalar(field, value)


def initial_structured_value(
    field: CollectionField | ListField, existing: Any, *, created: bool
) -> Any:
    """Compute initial form state for a `CollectionField` or `ListField`."""
    if created:
        default = resolve_default(field.default)
        if isinstance(field, CollectionField):
            if default is None:
                if field.nullable and not field.required:
                    return None
                return {sub.name: default_item_value(sub) for sub in field.fields}
            if isinstance(default, Mapping):
                return {
                    sub.name: (
                        _display_item(sub, default[sub.name])
                        if sub.name in default
                        else default_item_value(sub)
                    )
                    for sub in field.fields
                }
            return {sub.name: default_item_value(sub) for sub in field.fields}
        if default is None:
            return None if (field.nullable and not field.required) else []
        if isinstance(default, list):
            return [_display_item(field.field, item) for item in default]
        return []

    if isinstance(field, CollectionField):
        if existing is None:
            if field.nullable and not field.required:
                return None
            return {sub.name: default_item_value(sub) for sub in field.fields}
        if isinstance(existing, Mapping):
            result: dict[str, Any] = {}
            for sub in field.fields:
                if sub.name in existing:
                    result[sub.name] = _display_item(sub, existing[sub.name])
                elif isinstance(sub, (CollectionField, ListField)):
                    result[sub.name] = initial_structured_value(sub, None, created=False)
                elif sub.kind == "bool" and not isinstance(sub.widget, FormWidget):
                    result[sub.name] = False
                else:
                    result[sub.name] = None
            return result
        if field.nullable and not field.required:
            return None
        return {sub.name: default_item_value(sub) for sub in field.fields}

    if existing is None:
        return None if (field.nullable and not field.required) else []
    if isinstance(existing, list):
        return [_display_item(field.field, item) for item in existing]
    return None if (field.nullable and not field.required) else []


def _single(form: FormData, name: str) -> str | None:
    value = form.get(name)
    return value if isinstance(value, str) else None


def _parse_scalar_value(field: Field | ExtraField, form: FormData, path: str) -> tuple[Any, bool]:
    if field.kind == "bool" and not isinstance(field.widget, FormWidget):
        present = path in form
        return present, present
    text = _single(form, path)
    if text is None or text == "":
        return ("" if bool(field.required) else None), False
    return text, True


def _fallback_list_keys(form: FormData, path: str) -> list[str]:
    prefix = f"{path}."
    marker_prefixes = (
        f"_hx_order.{path}.",
        f"_hx_present.{path}.",
        f"_hx_null.{path}.",
    )
    seen: list[str] = []
    seen_set: set[str] = set()
    for raw_key in form:
        rest: str | None = None
        if raw_key.startswith(prefix):
            rest = raw_key[len(prefix) :]
        else:
            for marker_prefix in marker_prefixes:
                if raw_key.startswith(marker_prefix):
                    rest = raw_key[len(marker_prefix) :]
                    break
        if rest is None:
            continue
        segment = rest.split(".", 1)[0]
        if segment and segment not in seen_set:
            seen_set.add(segment)
            seen.append(segment)
    if seen and all(key.isdigit() for key in seen):
        seen.sort(key=int)
    return seen


def _parse_collection(field: CollectionField, form: FormData, path: str) -> tuple[Any, bool]:
    null_marker = _single(form, f"_hx_null.{path}") == "1"
    present_marker = _single(form, f"_hx_present.{path}") == "1"
    if null_marker:
        return None, False
    raw: dict[str, Any] = {}
    any_input = False
    for sub in field.fields:
        if sub.readonly:
            continue
        sub_path = f"{path}.{sub.name}"
        if isinstance(sub, CollectionField):
            value, touched = _parse_collection(sub, form, sub_path)
        elif isinstance(sub, ListField):
            value, touched = _parse_list(sub, form, sub_path)
        else:
            value, touched = _parse_scalar_value(sub, form, sub_path)
        raw[sub.name] = value
        any_input = any_input or touched
    if field.nullable and not field.required and not present_marker and not any_input:
        return None, False
    return raw, (present_marker or any_input)


def _parse_list(field: ListField, form: FormData, path: str) -> tuple[Any, bool]:
    null_marker = _single(form, f"_hx_null.{path}") == "1"
    present_marker = _single(form, f"_hx_present.{path}") == "1"
    if null_marker:
        if field.nullable and not field.required:
            return None, False
        if field.required:
            return None, False
        return [], False
    order_key = f"_hx_order.{path}"
    if order_key in form:
        keys = list(
            dict.fromkeys(k for k in form.getlist(order_key) if isinstance(k, str) and k != "")
        )
    else:
        keys = _fallback_list_keys(form, path)
    if not keys:
        if field.nullable and not field.required and not present_marker and order_key not in form:
            return None, False
        return [], present_marker or (order_key in form)
    limit = max(MAX_LIST_ITEMS, (field.max_items or 0) + 1)
    items: list[Any] = []
    for key in keys[:limit]:
        item_path = f"{path}.{key}"
        item_field = field.field
        if isinstance(item_field, CollectionField):
            value, _ = _parse_collection(item_field, form, item_path)
        elif isinstance(item_field, ListField):
            value, _ = _parse_list(item_field, form, item_path)
        else:
            value, _ = _parse_scalar_value(item_field, form, item_path)
        items.append(value)
    return items, True


def parse_structured(field: CollectionField | ListField, form: FormData, path: str) -> Any:
    """Parse submitted form data for a `CollectionField` or `ListField` at `path`."""
    if isinstance(field, CollectionField):
        value, _ = _parse_collection(field, form, path)
        return value
    value, _ = _parse_list(field, form, path)
    return value


def _scalar_item_annotation(
    field: Field | ExtraField,
    *,
    custom_widgets: bool,
    strip_whitespace: bool,
) -> Any:
    from hxadmin.forms import _form_annotation

    required = bool(field.required)
    if field.kind == "bool" and not (custom_widgets and isinstance(field.widget, FormWidget)):
        return Literal[True] if required else bool
    annotation = _form_annotation(field, custom_widgets=custom_widgets)
    if field.kind in _STRING_KINDS:
        strip = strip_whitespace and field.widget != "password"
        if required:
            annotation = Annotated[
                annotation, StringConstraints(min_length=1, strip_whitespace=strip)
            ]
        elif strip:
            annotation = Annotated[annotation, StringConstraints(strip_whitespace=True)]
        else:
            annotation = Annotated[annotation, StringConstraints(strip_whitespace=False)]
    if not required:
        return annotation | None
    return annotation


def _scalar_sub_definition(
    field: Field | ExtraField,
    *,
    custom_widgets: bool,
    strip_whitespace: bool,
) -> tuple[Any, Any]:
    from hxadmin.forms import _form_annotation

    required = bool(field.required)
    if field.kind == "bool" and not (custom_widgets and isinstance(field.widget, FormWidget)):
        return (Literal[True], ...) if required else (bool, False)
    annotation = _form_annotation(field, custom_widgets=custom_widgets)
    if field.kind in _STRING_KINDS and field.widget == "password":
        annotation = Annotated[annotation, StringConstraints(strip_whitespace=False)]
    if not required:
        return annotation | None, None
    if field.kind in _STRING_KINDS:
        return annotation, PydField(min_length=1)
    return annotation, ...


def _collection_annotation(
    field: CollectionField,
    *,
    custom_widgets: bool,
    strip_whitespace: bool,
) -> Any:
    definitions: dict[str, Any] = {}
    for sub in field.fields:
        if sub.readonly:
            continue
        if isinstance(sub, (CollectionField, ListField)):
            definitions[sub.name] = structured_definition(
                sub, custom_widgets=custom_widgets, strip_whitespace=strip_whitespace
            )
        else:
            definitions[sub.name] = _scalar_sub_definition(
                sub, custom_widgets=custom_widgets, strip_whitespace=strip_whitespace
            )
    model_cls = create_model(
        f"Collection_{field.name}",
        __config__=ConfigDict(extra="ignore", str_strip_whitespace=strip_whitespace),
        **definitions,
    )
    validator = field.validator
    if validator is None:
        return model_cls

    def run_validator(value: BaseModel) -> BaseModel:
        validator(value.model_dump())
        return value

    return Annotated[model_cls, AfterValidator(run_validator)]


def _list_annotation(
    field: ListField,
    *,
    custom_widgets: bool,
    strip_whitespace: bool,
) -> Any:
    item_field = field.field
    if isinstance(item_field, CollectionField):
        item_ann = _collection_annotation(
            item_field, custom_widgets=custom_widgets, strip_whitespace=strip_whitespace
        )
        if item_field.nullable and not item_field.required:
            item_ann = item_ann | None
    elif isinstance(item_field, ListField):
        item_ann = _list_annotation(
            item_field, custom_widgets=custom_widgets, strip_whitespace=strip_whitespace
        )
        if item_field.nullable and not item_field.required:
            item_ann = item_ann | None
    else:
        item_ann = _scalar_item_annotation(
            item_field, custom_widgets=custom_widgets, strip_whitespace=strip_whitespace
        )

    required = bool(field.required)
    min_items = max(1, field.min_items or 0) if required else field.min_items
    max_items = field.max_items
    validator = field.validator

    def check_list(items: list[Any]) -> list[Any]:
        if min_items is not None and len(items) < min_items:
            if required and field.min_items is None and len(items) == 0:
                raise ValueError(_("This field is required."))
            raise ValueError(
                ngettext(
                    "Add at least %(limit)s item.",
                    "Add at least %(limit)s items.",
                    min_items,
                    limit=min_items,
                )
            )
        if max_items is not None and len(items) > max_items:
            raise ValueError(
                ngettext(
                    "Add at most %(limit)s item.",
                    "Add at most %(limit)s items.",
                    max_items,
                    limit=max_items,
                )
            )
        if validator is not None:
            validator(_plain_value(items))
        return items

    base_list: Any = list[item_ann]
    if min_items is not None or max_items is not None or validator is not None:
        return Annotated[base_list, AfterValidator(check_list)]
    return base_list


def structured_definition(
    field: CollectionField | ListField,
    *,
    custom_widgets: bool = True,
    strip_whitespace: bool = True,
) -> tuple[Any, Any]:
    """Build a Pydantic `(annotation, default)` pair for a `CollectionField` or `ListField`."""
    required = bool(field.required)
    if isinstance(field, CollectionField):
        ann = _collection_annotation(
            field, custom_widgets=custom_widgets, strip_whitespace=strip_whitespace
        )
        if field.nullable and not required:
            return ann | None, None
        return ann, ...
    ann = _list_annotation(field, custom_widgets=custom_widgets, strip_whitespace=strip_whitespace)
    if field.nullable and not required:
        return ann | None, None
    return ann, ...


def merge_structured_value(field: CollectionField | ListField, value: Any, existing: Any) -> Any:
    """Merge validated structured data with persisted readonly sub-fields and unknown keys."""
    if value is None:
        return None
    if isinstance(field, ListField):
        return value
    if not isinstance(value, Mapping):
        return value
    declared = {sub.name for sub in field.fields}
    merged: dict[str, Any] = {}
    if field.preserve_unknown_keys and isinstance(existing, Mapping):
        for key, existing_val in existing.items():
            if key not in declared:
                merged[str(key)] = deepcopy(existing_val)
    for sub in field.fields:
        if sub.readonly:
            if isinstance(existing, Mapping) and sub.name in existing:
                merged[sub.name] = deepcopy(existing[sub.name])
            elif existing is None and isinstance(sub, Field) and sub.default is not None:
                merged[sub.name] = resolve_default(sub.default)
        elif sub.name in value:
            if isinstance(sub, (CollectionField, ListField)):
                existing_sub = existing.get(sub.name) if isinstance(existing, Mapping) else None
                merged[sub.name] = merge_structured_value(sub, value[sub.name], existing_sub)
            else:
                merged[sub.name] = value[sub.name]
    return merged


def relabel_structured(
    field: CollectionField | ListField,
    raw: Any,
    existing: Any = None,
    *,
    created: bool = True,
) -> Any:
    """Prepare submitted structured values for error redisplay (strip passwords, keep readonly)."""
    if raw is None:
        return None
    if isinstance(field, CollectionField):
        if not isinstance(raw, Mapping):
            return raw
        shown: dict[str, Any] = {}
        for sub in field.fields:
            if sub.readonly:
                if not created and isinstance(existing, Mapping) and sub.name in existing:
                    shown[sub.name] = _display_item(sub, existing[sub.name])
                elif created:
                    shown[sub.name] = default_item_value(sub)
                else:
                    shown[sub.name] = None
                continue
            if isinstance(sub, (Field, ExtraField)) and sub.widget == "password":
                continue
            if sub.name in raw:
                if isinstance(sub, (CollectionField, ListField)):
                    existing_sub = existing.get(sub.name) if isinstance(existing, Mapping) else None
                    shown[sub.name] = relabel_structured(
                        sub, raw[sub.name], existing_sub, created=created
                    )
                else:
                    shown[sub.name] = raw[sub.name]
        return shown
    if not isinstance(raw, list):
        return raw
    item_field = field.field
    if isinstance(item_field, (Field, ExtraField)) and item_field.widget == "password":
        return [None for _ in raw]
    if isinstance(item_field, (CollectionField, ListField)):
        return [relabel_structured(item_field, item, None, created=True) for item in raw]
    return list(raw)


def has_field_error(errors: FormErrors, name: str) -> bool:
    """Return True if `name` itself or any nested path under `name.` has a validation error."""
    prefix = f"{name}."
    return name in errors.fields or any(key.startswith(prefix) for key in errors.fields)


def sub_errors(errors: FormErrors, prefix: str) -> FormErrors:
    """Scope `errors` to keys under `prefix` (e.g. `'address.'`), stripping `prefix`."""
    from hxadmin.forms import FormErrors

    return FormErrors(
        {
            key[len(prefix) :]: message
            for key, message in errors.fields.items()
            if key.startswith(prefix)
        }
    )


def list_item_field(field: StructuredField, key: str) -> StructuredField:
    """Bind a list's item field definition to a concrete item key while preserving its label."""
    return replace(field, name=key, label=field.label)


def list_item_errors(errors: FormErrors, list_name: str, key: str) -> FormErrors:
    """Extract errors for one list item (both exact scalar error and nested sub-field errors)."""
    from hxadmin.forms import FormErrors

    item_path = f"{list_name}.{key}"
    nested_prefix = f"{item_path}."
    scoped: dict[str, str] = {}
    if item_path in errors.fields:
        scoped[key] = errors.fields[item_path]
    for path, message in errors.fields.items():
        if path.startswith(nested_prefix):
            scoped[f"{key}.{path[len(nested_prefix) :]}"] = message
    return FormErrors(scoped)


def matches_error_field(fields: Sequence[FormControl], target: str) -> bool:
    """Whether `target` matches a field name or a nested path inside a structured field."""
    head, sep, tail = target.partition(".")
    control = next((f for f in fields if f.name == head), None)
    if control is None:
        return False
    if not sep:
        return True
    if not isinstance(control, (CollectionField, ListField)):
        return False
    current: StructuredField = control
    for part in tail.split("."):
        if not part:
            return False
        if isinstance(current, CollectionField):
            nxt = next((sub for sub in current.fields if sub.name == part), None)
            if nxt is None:
                return False
            current = nxt
        elif isinstance(current, ListField):
            if not part.isdigit():
                return False
            current = current.field
        else:
            return False
    return True
