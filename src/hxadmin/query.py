from collections.abc import AsyncGenerator, Callable, Sequence
from dataclasses import dataclass, replace
from math import ceil
from typing import Any, cast
from urllib.parse import urlencode

from sqlalchemy import (
    ColumnElement,
    Select,
    String,
    Table,
    and_,
    case,
    func,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import aliased, selectinload
from sqlalchemy.sql.elements import KeyedColumnElement
from starlette.datastructures import QueryParams
from starlette.exceptions import HTTPException
from starlette.requests import Request

from hxadmin.advanced_filters import ADVANCED_PARAM, FilterGroup, advanced_clause, parse_advanced
from hxadmin.deps import Database
from hxadmin.fields import FormControl, RelationField
from hxadmin.filters import (
    Filter,
    FilterValue,
    RelationScope,
    apply_filters,
    escape_like,
    parse_filters,
    related_visibility,
)
from hxadmin.i18n import gettext as _
from hxadmin.pk import _pk_keys, fetch_by_pks, pk_string_for, table_pk_string
from hxadmin.tables import TableView
from hxadmin.views import ModelView, SortDir


def _column(view: ModelView[Any], name: str) -> Any:
    source = view._source
    return source.c[name] if isinstance(source, Table) else getattr(source, name)


@dataclass(frozen=True, slots=True)
class ListParams:
    q: str
    sort: str | None
    dir: SortDir
    page: int
    size: int
    filters: tuple[FilterValue, ...] = ()
    preset: str | None = None
    advanced: FilterGroup | None = None

    def filter_value(self, name: str) -> FilterValue:
        """The active value of filter `name`, or an empty one."""
        return next((v for v in self.filters if v.name == name), FilterValue(name))

    def qs(self, **changes: Any) -> str:
        merged = replace(self, **changes)
        pairs = [
            ("preset", merged.preset),
            ("preset_state", "1" if merged.preset else None),
            ("q", merged.q or None),
            *(pair for value in merged.filters for pair in value.pairs()),
            (ADVANCED_PARAM, merged.advanced.json() if merged.advanced is not None else None),
            ("sort", merged.sort),
            ("dir", merged.dir),
            ("page", merged.page),
            ("size", merged.size),
        ]
        return urlencode([(k, v) for k, v in pairs if v is not None])


@dataclass(frozen=True, slots=True)
class ListResult:
    rows: Sequence[Any]
    total: int
    params: ListParams

    @property
    def pages(self) -> int:
        return max(1, ceil(self.total / self.params.size))

    @property
    def start(self) -> int:
        return 0 if self.total == 0 else (self.params.page - 1) * self.params.size + 1

    @property
    def end(self) -> int:
        return 0 if self.total == 0 else self.start + len(self.rows) - 1

    @property
    def has_prev(self) -> bool:
        return self.params.page > 1

    @property
    def has_next(self) -> bool:
        return self.params.page < self.pages


def _int(value: str | None, default: int) -> int:
    try:
        return int(value) if value is not None else default
    except ValueError:
        return default


def parse_list_params(
    request: Request,
    view: ModelView[Any],
    *,
    query: QueryParams | None = None,
    filters: Sequence[Filter] | None = None,
) -> ListParams:
    """List params from `query` (default: the request's query string).

    Pass the filters visible to the current user to enable filtering. Invalid simple
    parameters fall back to defaults; an invalid advanced tree raises a 400.
    """
    source = request.query_params if query is None else query
    if filters is not None:
        filters = tuple(f for f in filters if view._query_field_allowed(f.name))
    default_sort, default_dir = view.default_sort or (None, "asc")
    sort = source.get("sort")
    if default_sort is not None and not view._query_field_allowed(default_sort):
        default_sort = None
    if sort not in view.sort_names or (sort is not None and not view._query_field_allowed(sort)):
        sort = default_sort
    raw_dir = source.get("dir")
    dir_: SortDir = raw_dir if raw_dir in ("asc", "desc") else default_dir
    size = _int(source.get("size"), view.page_size)
    if size not in view.page_size_options:
        size = view.page_size
    advanced = None
    raw_advanced = source.getlist(ADVANCED_PARAM) if filters is not None else []
    if len(raw_advanced) > 1:
        raise HTTPException(400, _("Invalid advanced filter."))
    if raw_advanced and raw_advanced[0]:
        try:
            advanced = parse_advanced(raw_advanced[0], filters or (), view.custom_filters)
        except ValueError as exc:
            raise HTTPException(400, _("Invalid advanced filter.")) from exc
    return ListParams(
        q=source.get("q", "").strip(),
        sort=sort,
        dir=dir_,
        page=max(1, _int(source.get("page"), 1)),
        size=size,
        filters=parse_filters(filters or (), source),
        advanced=advanced,
    )


def apply_search(
    stmt: Select[Any], view: ModelView[Any], q: str, *, relation_scope: RelationScope | None = None
) -> Select[Any]:
    """Filter `stmt` with a case-insensitive substring match over `view.searchable`."""
    if not q or not view._search_names:
        return stmt
    pattern = f"%{escape_like(q)}%"
    matches: list[ColumnElement[bool]] = []
    for name in view._search_names:
        related = view.related_query_columns.get(name)
        if related is None:
            matches.append(_column(view, name).cast(String).ilike(pattern, escape="\\"))
            continue
        field, column = related
        target = aliased(field.target)
        relation = getattr(view.model, field.name).of_type(target)
        match = getattr(target, column).cast(String).ilike(pattern, escape="\\")
        matches.append(
            relation.has(match & related_visibility(target, field.target, relation_scope))
        )
    return stmt.where(or_(*matches))


async def count_rows(session: Database, stmt: Select[Any]) -> int:
    """Row count of `stmt`, ignoring its ORDER BY."""
    total = await session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    return total or 0


async def count_many(session: Database, stmts: Sequence[Select[Any]]) -> list[int]:
    """Row counts of several statements in one round trip, in order, ignoring ORDER BY."""
    if not stmts:
        return []
    columns = [
        select(func.count()).select_from(s.order_by(None).subquery()).scalar_subquery()
        for s in stmts
    ]
    row = (await session.execute(select(*columns))).one()
    return [value or 0 for value in row]


def list_statement(
    view: ModelView[Any],
    stmt: Select[Any],
    params: ListParams,
    *,
    request: Request | None = None,
    relation_scope: RelationScope | None = None,
) -> Select[Any]:
    """`stmt` narrowed by the list's search and filters, ordered by its sort with the pk last."""
    stmt = apply_search(stmt, view, params.q, relation_scope=relation_scope)
    stmt = apply_filters(stmt, view._source, view._query_filters, params.filters)
    if params.advanced is not None:
        if request is None:
            raise ValueError("Advanced filters require a request")
        stmt = stmt.where(
            advanced_clause(
                view._source,
                params.advanced,
                view._query_filters,
                view.custom_filters,
                request,
                relation_scope,
            )
        )
    pk_columns = [_column(view, name) for name in view.pk_names]
    if params.sort is None or not view._query_field_allowed(params.sort):
        return stmt.order_by(*pk_columns)
    related = view.related_query_columns.get(params.sort)
    if related is None:
        column = _column(view, params.sort)
        null_order = ()
    else:
        field, name = related
        target = aliased(field.target)
        relation = getattr(view.model, field.name).of_type(target)
        visible = related_visibility(target, field.target, relation_scope)
        stmt = stmt.outerjoin_from(view.model, target, relation.and_(visible))
        column = getattr(target, name)
        null_order = (case((column.is_(None), 1), else_=0),)
    order = column.desc() if params.dir == "desc" else column.asc()
    return stmt.order_by(None).order_by(*null_order, order, *pk_columns)


def with_relations(
    stmt: Select[Any], model: type[Any] | Table, fields: Sequence[FormControl]
) -> Select[Any]:
    """`stmt` eager-loading every relation among `fields`."""
    return stmt.options(
        *(selectinload(getattr(model, f.name)) for f in fields if isinstance(f, RelationField))
    )


async def view_rows(session: Database, view: ModelView[Any], stmt: Select[Any]) -> Sequence[Any]:
    if isinstance(session, AsyncConnection):
        table_view = cast(TableView[Any], view)
        rows = (await session.execute(stmt)).mappings().all()
        return [table_view._from_row(row) for row in rows]
    return (await session.scalars(stmt)).all()


async def view_rows_by_key(
    session: Database, view: ModelView[Any], stmt: Select[Any], keys: Sequence[str]
) -> list[Any]:
    if not isinstance(session, AsyncConnection):
        return await fetch_by_pks(session, view.model, keys, stmt=stmt)
    clauses = []
    for key in keys:
        try:
            clauses.append(and_(*view.pk_clauses(key)))
        except ValueError:
            continue
    if not clauses:
        return []
    rows = await view_rows(session, view, stmt.where(or_(*clauses)))
    by_key = {view.pk_of(row): row for row in rows}
    return [by_key[key] for key in keys if key in by_key]


def _distinct_keys(source: type[Any] | Table, stmt: Select[Any]) -> Select[Any]:
    scoped = stmt.subquery()
    projected = []
    for _name, column in _pk_keys(source):
        key = scoped.corresponding_column(cast(KeyedColumnElement[Any], column))
        if key is None:
            raise ValueError("get_query must select all primary key columns")
        projected.append(key)
    return cast(Select[Any], select(*projected).distinct().order_by(*projected))


async def iter_view_keys(
    session: Database, view: ModelView[Any], stmt: Select[Any], batch_size: int
) -> AsyncGenerator[str]:
    """Stream distinct primary keys from the same statement that defines list membership."""
    source = view._source
    names = [name for name, _ in _pk_keys(source)]
    keys = _distinct_keys(source, stmt)
    result = await session.stream(keys.execution_options(yield_per=batch_size))
    try:
        async for row in result:
            if isinstance(source, Table):
                yield table_pk_string(source, dict(zip(names, row, strict=True)))
            else:
                yield ";".join(str(value) for value in row)
    finally:
        await result.close()


async def relation_option_page(
    session: AsyncSession,
    model: type[Any],
    stmt: Select[Any],
    display: Callable[[Any], str],
    *,
    offset: int,
    size: int,
    label_query: str,
) -> tuple[list[tuple[str, str]], int | None]:
    """Page through scoped records, checking Python display labels when required."""
    keys = _distinct_keys(model, stmt)
    needle = label_query.casefold()
    batch_size = max(200, size + 1) if needle else size + 1
    options: list[tuple[str, str]] = []
    while True:
        page = (await session.execute(keys.offset(offset).limit(batch_size))).all()
        pks = [";".join(str(value) for value in row) for row in page]
        rows = await fetch_by_pks(session, model, pks, stmt=stmt)
        by_pk = {pk_string_for(model, row): row for row in rows}
        for position, pk in enumerate(pks, start=offset):
            if pk not in by_pk:
                continue
            label = display(by_pk[pk])
            if needle and needle not in label.casefold():
                continue
            if len(options) == size:
                # Resume at the lookahead match after any skipped labels.
                return options, position
            options.append((pk, label))
        if len(pks) < batch_size:
            return options, None
        offset += len(pks)


async def run_list(
    session: Database,
    view: ModelView[Any],
    stmt: Select[Any],
    params: ListParams,
    *,
    request: Request | None = None,
    relation_scope: RelationScope | None = None,
) -> ListResult:
    stmt = list_statement(view, stmt, params, request=request, relation_scope=relation_scope)
    total = await count_rows(session, stmt)
    pages = max(1, ceil(total / params.size))
    if params.page > pages:
        params = replace(params, page=pages)
    stmt = with_relations(stmt, view._source, view.list_fields)
    stmt = stmt.offset((params.page - 1) * params.size).limit(params.size)
    rows = await view_rows(session, view, stmt)
    return ListResult(rows=rows, total=total, params=params)


async def fetch_one(
    session: Database,
    view: ModelView[Any],
    stmt: Select[Any],
    pk: str,
    *,
    relations: Sequence[str] = (),
) -> Any | None:
    """Load one row by pk string, eager-loading exactly the named relations."""
    try:
        clauses = view.pk_clauses(pk)
    except ValueError:
        return None
    stmt = stmt.where(*clauses)
    if isinstance(session, AsyncConnection):
        row = (await session.execute(stmt)).mappings().first()
        return cast(TableView[Any], view)._from_row(row) if row is not None else None
    stmt = stmt.options(*(selectinload(getattr(view.model, name)) for name in relations))
    return await session.scalar(stmt)
