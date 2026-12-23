import inspect
import keyword
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, Literal, Self

from pydantic import BaseModel
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Mapper
from starlette.responses import Response

from hxadmin.field_choices import FieldChoice, FieldChoices, validate_field_choices
from hxadmin.fields import CollectionField, ExtraField, ListField, RelationField, label_for
from hxadmin.icons import check_icon
from hxadmin.structured import structured_readonly
from hxadmin.toasts import Toast, ToastLevel

type ActionMethod = Literal["GET", "POST"]
type ActionHandler = Callable[..., Awaitable[Any]]
type ActionField = ExtraField | RelationField | CollectionField | ListField

ACTION_ATTR = "__hxadmin_action__"
_NAME = re.compile(r"[A-Za-z0-9_-]+")
_DEFAULT_ICON = "zap"


@dataclass(frozen=True, slots=True)
class Action:
    """Metadata declared by one `@action` method."""

    name: str
    label: str
    bulk: bool
    confirm: str | None
    method: ActionMethod
    icon: str | None = _DEFAULT_ICON
    audit: bool = False
    all_matching: bool = False
    fields: tuple[ActionField, ...] = ()
    field_choices: Mapping[str, FieldChoice[Any]] = MappingProxyType({})
    choice_order: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ActionResult:
    """Outcome of an action: a toast over the re-rendered view, a redirect, or a raw response."""

    toast: Toast | None = None
    url: str | None = None
    raw: Response | None = None

    @classmethod
    def message(cls, text: str, level: ToastLevel = "success") -> Self:
        return cls(toast=Toast(text, level))

    @classmethod
    def redirect(cls, url: str) -> Self:
        return cls(url=url)

    @classmethod
    def response(cls, response: Response) -> Self:
        return cls(raw=response)


def _require_async(name: str, func: object) -> None:
    if not inspect.iscoroutinefunction(func):
        raise TypeError(f"Action {name!r} must be an async function")


def action[F: ActionHandler](
    name: str,
    *,
    label: str | None = None,
    bulk: bool = False,
    confirm: str | None = None,
    method: ActionMethod = "POST",
    icon: str | None = _DEFAULT_ICON,
    audit: bool = False,
    all_matching: bool = False,
    fields: Sequence[ActionField] = (),
    field_choices: Mapping[str, FieldChoice[Any]] = MappingProxyType({}),
) -> Callable[[F], F]:
    """Declare a view's coroutine method as a row action, or a bulk action with `bulk=True`.

    Row handlers receive `(request, session, obj)`, bulk handlers `(request, session, objs)`.
    With `all_matching=True`, a bulk POST handler receives an async iterator of batches.
    With `fields`, a POST action opens a form and receives validated values as keyword arguments.
    POST actions run over htmx; `method="GET"` actions are plain links / form submits so a
    returned download reaches the browser.
    """
    if not _NAME.fullmatch(name):
        raise ValueError(f"Invalid action name {name!r}: use letters, digits, '_' and '-'")
    if method not in ("GET", "POST"):
        raise ValueError(f"Action {name!r}: method must be 'GET' or 'POST', not {method!r}")
    if audit and method != "POST":
        raise ValueError(f"Action {name!r}: only POST actions can be audited")
    if all_matching and (not bulk or method != "POST"):
        raise ValueError(f"Action {name!r}: all_matching requires a bulk POST action")
    fields = tuple(fields)
    choices_map = MappingProxyType(dict(field_choices))
    if (fields or choices_map) and method != "POST":
        raise ValueError(f"Action {name!r}: fields require a POST action")
    if choices_map and not fields:
        raise ValueError(f"Action {name!r}: field_choices requires fields")
    names: set[str] = set()
    resolved_fields: list[ActionField] = []
    for field in fields:
        if not isinstance(field, (ExtraField, RelationField, CollectionField, ListField)):
            raise TypeError(
                f"Action {name!r}: fields must be ExtraField instances, "
                "RelationField, CollectionField, or ListField instances"
            )
        if (
            not field.name.isidentifier()
            or field.name.startswith("_")
            or field.name == "q"
            or keyword.iskeyword(field.name)
            or hasattr(BaseModel, field.name)
        ):
            raise ValueError(f"Action {name!r}: invalid field name {field.name!r}")
        if field.name in names:
            raise ValueError(f"Action {name!r}: duplicate field {field.name!r}")
        if isinstance(field, RelationField):
            if not isinstance(sa_inspect(field.target, raiseerr=False), Mapper):
                raise ValueError(
                    f"Action {name!r}: relation field {field.name!r} target must be a mapped model"
                )
            resolved_fields.append(field)
        elif isinstance(field, (CollectionField, ListField)):
            resolved_fields.append(structured_readonly(field) if field.readonly else field)
        else:
            has_dynamic = isinstance(choices_map.get(field.name), FieldChoices)
            if field.kind == "other" or (
                field.kind == "enum" and not field.choices and not has_dynamic
            ):
                raise ValueError(
                    f"Action {name!r}: field {field.name!r} requires a supported kind "
                    "and choices for enums"
                )
            spec = choices_map.get(field.name)
            if isinstance(spec, FieldChoices) and not spec.searchable and field.widget is None:
                field = replace(field, widget="select")
            resolved_fields.append(field)
        names.add(field.name)
    choice_order = validate_field_choices(
        f"Action {name!r}",
        choices_map,
        resolved_fields,
        {},
        allow_relations=True,
        allow_parent_forward=False,
    )
    check_icon(icon)
    spec = Action(
        name,
        label or label_for(name.replace("-", "_")),
        bulk,
        confirm,
        method,
        icon,
        audit,
        all_matching,
        tuple(resolved_fields),
        choices_map,
        choice_order,
    )

    def decorate(func: F) -> F:
        _require_async(name, func)
        if fields:
            try:
                inspect.signature(func).bind(None, None, None, None, **dict.fromkeys(names))
            except TypeError as exc:
                raise TypeError(
                    f"Action {name!r}: handler must accept its declared fields: {exc}"
                ) from exc
        setattr(func, ACTION_ATTR, spec)
        return func

    return decorate
