import inspect
import keyword
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Self

from pydantic import BaseModel
from starlette.responses import Response

from hxadmin.fields import ExtraField, label_for
from hxadmin.icons import check_icon
from hxadmin.toasts import Toast, ToastLevel

type ActionMethod = Literal["GET", "POST"]
type ActionHandler = Callable[..., Awaitable[Any]]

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
    fields: tuple[ExtraField, ...] = ()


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
    fields: Sequence[ExtraField] = (),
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
    if fields and method != "POST":
        raise ValueError(f"Action {name!r}: fields require a POST action")
    names: set[str] = set()
    for field in fields:
        if not isinstance(field, ExtraField):
            raise TypeError(f"Action {name!r}: fields must be ExtraField instances")
        if (
            not field.name.isidentifier()
            or field.name.startswith("_")
            or keyword.iskeyword(field.name)
            or hasattr(BaseModel, field.name)
        ):
            raise ValueError(f"Action {name!r}: invalid field name {field.name!r}")
        if field.name in names:
            raise ValueError(f"Action {name!r}: duplicate field {field.name!r}")
        if field.kind == "other" or (field.kind == "enum" and not field.choices):
            raise ValueError(
                f"Action {name!r}: field {field.name!r} requires a supported kind "
                "and choices for enums"
            )
        names.add(field.name)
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
        fields,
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
