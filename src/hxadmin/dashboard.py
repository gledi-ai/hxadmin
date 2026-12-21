"""Declarative, request-scoped reporting widgets for admin pages."""

import inspect
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, Literal, cast

from sqlalchemy import CompoundSelect, Select, TextualSelect, literal, select
from sqlalchemy.sql import Subquery
from starlette.exceptions import HTTPException
from starlette.requests import Request

from hxadmin.deps import Database
from hxadmin.fields import Field
from hxadmin.icons import check_icon
from hxadmin.query import _column

if TYPE_CHECKING:
    from hxadmin.admin import HxAdmin

logger = logging.getLogger("hxadmin")


class _ScopeDenied(Exception):
    pass


@dataclass(frozen=True, slots=True)
class ReportContext:
    admin: "HxAdmin"
    request: Request
    database: Database

    @property
    def user(self) -> Any:
        return self.request.state.hxadmin_user

    def scope(self, identity: str, *fields: str) -> Subquery:
        """Select permitted scalar fields from a registered view's request-scoped query.

        With no fields, the subquery can be used to count visible rows. Build report
        expressions from the returned subquery's columns.
        """
        view = self.admin.views[identity]
        if not view.is_accessible(self.request) or not view.allows_operation(self.request, "view"):
            raise _ScopeDenied
        for name in fields:
            if not isinstance(view.fields.get(name), Field):
                raise ValueError(f"Unknown scalar field {name!r} on view {identity!r}")
            if not view._query_field_allowed(name):
                raise _ScopeDenied
        scoped = view.get_query(self.request).subquery()
        columns = []
        for name in fields:
            column = scoped.corresponding_column(_column(view, name))
            if column is None:
                raise ValueError(f"Scoped query for {identity!r} does not select {name!r}")
            columns.append(column.label(name))
        return select(*(columns or [literal(1).label("row")])).select_from(scoped).subquery()


type _ReportQuery = Select | CompoundSelect | TextualSelect
type ReportSource = _ReportQuery | Callable[[ReportContext], _ReportQuery | Awaitable[Any]]


@dataclass(frozen=True, slots=True, kw_only=True)
class _Widget:
    title: str = field(kw_only=False)
    source: ReportSource = field(kw_only=False)
    description: str | None = None
    span: int = 12
    permission: Callable[[Request], bool] | None = None

    widget_type: ClassVar[str]

    def __post_init__(self) -> None:
        if (
            not isinstance(self.span, int)
            or isinstance(self.span, bool)
            or not 1 <= self.span <= 12
        ):
            raise ValueError("Widget span must be an integer from 1 to 12")


@dataclass(frozen=True, slots=True, kw_only=True)
class MetricCard(_Widget):
    """A scalar value, such as a count or total."""

    span: int = 4
    icon: str | None = None
    href: str | None = None
    widget_type: ClassVar[str] = "metric"

    def __post_init__(self) -> None:
        _Widget.__post_init__(self)
        check_icon(self.icon)
        if self.href is not None and (not self.href.startswith("/") or self.href.startswith("//")):
            raise ValueError("Metric card href must be an admin-relative path starting with '/'")


@dataclass(frozen=True, slots=True, kw_only=True)
class Chart(_Widget):
    """A bar or line chart of labelled numeric values, in source order."""

    span: int = 6
    kind: Literal["bar", "line"] = "bar"
    label_key: str = "label"
    value_key: str = "value"
    widget_type: ClassVar[str] = "chart"

    def __post_init__(self) -> None:
        _Widget.__post_init__(self)
        if self.kind not in ("bar", "line"):
            raise ValueError("Chart kind must be 'bar' or 'line'")


@dataclass(frozen=True, slots=True, kw_only=True)
class DataTable(_Widget):
    """A read-only table of mapping rows, with columns in declaration order."""

    columns: Mapping[str, str]
    widget_type: ClassVar[str] = "table"

    def __post_init__(self) -> None:
        _Widget.__post_init__(self)
        if not self.columns:
            raise ValueError("DataTable requires at least one column")
        object.__setattr__(self, "columns", MappingProxyType(dict(self.columns)))


type Widget = MetricCard | Chart | DataTable


@dataclass(frozen=True, slots=True)
class _ChartPoint:
    label: Any
    value: Any
    position: float
    x: float
    y: float


@dataclass(frozen=True, slots=True)
class _ChartData:
    points: tuple[_ChartPoint, ...]
    zero: float
    low: Decimal
    high: Decimal

    @property
    def zero_y(self) -> float:
        return round(116 - self.zero * 1.12, 3)


def _chart_data(widget: Chart, rows: Sequence[Mapping[str, Any]]) -> _ChartData:
    labels = [row[widget.label_key] for row in rows]
    values = [row[widget.value_key] for row in rows]
    numbers = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
            raise ValueError("Chart values must be finite numbers")
        number = Decimal(str(value))
        if not number.is_finite():
            raise ValueError("Chart values must be finite numbers")
        numbers.append(number)
    low = min(min(numbers, default=Decimal(0)), Decimal(0))
    high = max(max(numbers, default=Decimal(0)), Decimal(0))
    extent = high - low or Decimal(1)
    zero = float(-low / extent * 100)
    points = []
    for index, (label, value, number) in enumerate(zip(labels, values, numbers, strict=True)):
        position = float((number - low) / extent * 100)
        x = 160 if len(numbers) == 1 else 4 + index * 312 / (len(numbers) - 1)
        points.append(
            _ChartPoint(label, value, position, round(x, 3), round(116 - position * 1.12, 3))
        )
    return _ChartData(tuple(points), zero, low, high)


@dataclass(frozen=True, slots=True)
class _LoadedWidget:
    widget: Widget
    data: Any = None
    failed: bool = False
    href: str | None = None


async def _load_data(widget: Widget, context: ReportContext) -> Any:
    source = widget.source
    data = source(context) if callable(source) else source
    if inspect.isawaitable(data):
        data = await data
    if isinstance(data, Select | CompoundSelect | TextualSelect):
        result = await context.database.execute(data)
        if isinstance(widget, MetricCard):
            return result.scalar_one_or_none()
        data = result.mappings().all()
    if isinstance(widget, MetricCard):
        return data
    rows = cast(Iterable[Mapping[str, Any]], data)
    if isinstance(widget, Chart):
        return _chart_data(widget, list(rows))
    return [tuple(row[key] for key in widget.columns) for row in rows]


@dataclass(frozen=True, slots=True)
class Dashboard:
    """An ordered collection of widgets, loaded afresh for each authenticated request."""

    widgets: Sequence[Widget]
    include_model_cards: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "widgets", tuple(self.widgets))

    async def load(
        self, admin: "HxAdmin", request: Request, database: Database
    ) -> tuple[_LoadedWidget, ...]:
        """Resolve an admin dashboard for the built-in template or a custom page."""
        request.state.hxadmin_report = True
        context = ReportContext(admin, request, database)
        loaded = []
        for widget in self.widgets:
            if widget.permission is not None and not widget.permission(request):
                continue
            try:
                # The widgets share a request database. A failed query must leave it usable
                # for subsequent widgets, including when the authenticated user is an ORM row.
                async with database.begin_nested():
                    data = await _load_data(widget, context)
            except _ScopeDenied:
                continue
            except HTTPException:
                raise
            except Exception:
                logger.exception("Dashboard: widget %r failed", widget.title)
                loaded.append(_LoadedWidget(widget, failed=True))
            else:
                href = (
                    admin.url(request, widget.href)
                    if isinstance(widget, MetricCard) and widget.href is not None
                    else None
                )
                loaded.append(_LoadedWidget(widget, data, href=href))
        return tuple(loaded)
