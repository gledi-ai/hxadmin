import json
import logging
from base64 import b64encode
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import aclosing, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from functools import partial
from hmac import compare_digest
from itertools import batched
from tempfile import TemporaryFile
from typing import TYPE_CHECKING, Annotated, Any, Literal, TextIO, cast
from urllib.parse import quote, unquote, urlencode, urlsplit

from anyio import CancelScope, to_thread
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import ColumnElement, Select, inspect, select
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import Mapper, RelationshipProperty, with_parent
from starlette.datastructures import FormData, QueryParams
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from hxadmin.actions import Action, ActionResult
from hxadmin.advanced_filters import (
    MAX_DEPTH,
    MAX_LENGTH,
    MAX_RULES,
    filter_schema,
    relation_values,
)
from hxadmin.approval_routes import build_approval_router
from hxadmin.audit import HISTORY_PAGE_SIZE, Snapshot, guard_commit, snapshot
from hxadmin.concurrency import (
    BASELINE_INPUT,
    baseline_matches,
    concurrent_write,
    edit_baseline,
    lock_edit_query,
)
from hxadmin.deletion import DeletionImpact, deletion_impact
from hxadmin.deps import Database
from hxadmin.export import CSV_MEDIA_TYPE, XLSX_MEDIA_TYPE, export_response, xlsx_bytes
from hxadmin.field_choices import (
    ChoiceContext,
    FieldChoices,
    ForwardField,
    RelationChoices,
    build_forwarded_for_spec,
    parse_forward_param,
    render_choice_context,
    resolve_field_choices,
    resolve_forwarded_values,
    resolve_searchable_labels,
    scoped_relation_query,
    search_field_choices,
)
from hxadmin.fields import (
    CollectionField,
    ExtraField,
    Field,
    FileField,
    FormControl,
    ListField,
    RelationField,
    field_widget,
)
from hxadmin.filters import Filter, FilterValue, relation_labels, visible_filters
from hxadmin.forms import (
    FormError,
    FormErrors,
    PreparedValues,
    _relation_value,
    apply,
    build_schema,
    form_relations,
    initial_values,
    parse_form,
    prepare_values,
    relabel,
    relation_scope,
    resolve_relation,
    validate,
)
from hxadmin.i18n import gettext as _
from hxadmin.i18n import ngettext
from hxadmin.import_csv import (
    CsvRow,
    ImportPlan,
    check_import_access,
    current_update_values,
    import_fields_for,
    mapped_rows,
    plan_import,
    update_target,
    validate_import_row,
    validate_match,
)
from hxadmin.import_files import (
    MAX_COLUMNS,
    MAX_ROWS,
    CsvImportError,
    import_payload,
    read_dataset,
    template_bytes,
)
from hxadmin.inlines import (
    InlineChange,
    InlineGroup,
    allows_parent_binding,
    inline_group,
    inline_groups,
    load_inlines,
    parse_inlines,
    related_form_fields,
)
from hxadmin.list_presets import preset_query
from hxadmin.nav import build_dashboard, build_nav
from hxadmin.pk import INT64_MAX, fetch_by_pks, pk_string_for
from hxadmin.query import (
    ListParams,
    apply_search,
    count_rows,
    fetch_one,
    iter_view_keys,
    list_statement,
    parse_list_params,
    relation_option_page,
    run_list,
    view_rows,
    view_rows_by_key,
    with_relations,
)
from hxadmin.recovery import reversal_values
from hxadmin.recovery_routes import build_recovery_router
from hxadmin.saved_views import LABEL_MAX, SavedView
from hxadmin.structured import (
    initial_structured_value,
    matches_error_field,
    merge_structured_value,
    relabel_structured,
)
from hxadmin.tables import TableView
from hxadmin.toasts import Toast, hx_trigger
from hxadmin.uploads import FileChanges, PreparedFile, file_name, prepare_files, read_model_form
from hxadmin.users import refresh_user
from hxadmin.views import ModelView, RecordOperation
from hxadmin.write_policy import WriteParent, WriteProposal

if TYPE_CHECKING:
    from hxadmin.admin import HxAdmin

logger = logging.getLogger("hxadmin")

LOOKUP_LIMIT = 20
LOOKUP_SCAN_MAX = 2000
BULK_BATCH_SIZE = 100


@dataclass(frozen=True, slots=True)
class _RelatedCreate:
    parent: Any
    parent_view: ModelView[Any]
    parent_pk: str
    relationship: RelationshipProperty[Any]
    list_url: str
    parent_url: str
    inline: bool


@dataclass(frozen=True, slots=True)
class _PreparedWrite:
    assignments: PreparedValues
    files: tuple[PreparedFile, ...]


def _has_write_policy(view: ModelView[Any]) -> bool:
    return type(view).validate_write is not ModelView.validate_write


def _edit_conflict_message() -> str:
    return _("The record changed. Review the current values before saving again.")


def _bind_parent(obj: Any, parent: Any, relationship: RelationshipProperty[Any]) -> None:
    for parent_column, child_column in relationship.synchronize_pairs:
        parent_key = relationship.parent.get_property_by_column(parent_column).key
        child_key = relationship.mapper.get_property_by_column(child_column).key
        setattr(obj, child_key, getattr(parent, parent_key))
    if relationship.back_populates:
        setattr(obj, relationship.back_populates, parent)


async def _require_related(
    session: AsyncSession,
    view: ModelView[Any],
    pk: str,
    relation_filter: ColumnElement[bool],
    *,
    created: bool,
) -> None:
    belongs = select(1).select_from(view.model).where(*view.pk_clauses(pk), relation_filter)
    if await session.scalar(belongs) is None:
        raise FormError(
            _("The new record must belong to this related collection.")
            if created
            else _("The record must belong to this related collection.")
        )


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _view(admin: "HxAdmin", request: Request, identity: str) -> ModelView[Any]:
    view = admin.views.get(identity)
    if view is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    if not view.is_accessible(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    return view


def _palette_views(admin: "HxAdmin") -> list[ModelView[Any]]:
    """Views in nav order (grouped by category, like `build_nav`), ignoring pages."""
    groups: dict[str | None, list[ModelView[Any]]] = {None: []}
    for view in admin.views.values():
        groups.setdefault(view.category, []).append(view)
    return [view for views in groups.values() for view in views]


def _toast_only(status_code: int, toast: Toast) -> Response:
    return Response(
        status_code=status_code,
        headers={"HX-Trigger": hx_trigger(toast), "HX-Reswap": "none"},
    )


async def _rollback(request: Request, session: Database) -> None:
    await session.rollback()
    if isinstance(session, AsyncSession):
        await refresh_user(request, session)


def _list_return_url(request: Request, list_url: str) -> str:
    """`list_url` with the query of the `Referer` when that is the same list (search, sort, page).

    Only the query string is reused, so a foreign referer cannot redirect elsewhere.
    """
    if query := _originating_list_query(request):
        return f"{list_url}?{query}"
    referer = urlsplit(request.headers.get("referer", ""))
    if referer.path == list_url and referer.query:
        return f"{list_url}?{referer.query}"
    return list_url


def _originating_list_query(request: Request) -> str:
    query = request.query_params.get("_list", "")
    return str(QueryParams(query)) if query else ""


def _list_suffix(query: str) -> str:
    return f"?{urlencode({'_list': query})}" if query else ""


def build_router(admin: "HxAdmin") -> APIRouter:
    router = APIRouter(dependencies=[Depends(admin._localized_user)])
    audit = admin._audit
    if admin._approvals is not None and audit is not None:
        router.include_router(build_approval_router(admin, admin._approvals, audit))
    if audit is not None:
        router.include_router(build_recovery_router(admin, audit))

    saved_views = admin._saved_views

    async def _personal_views(
        request: Request, database: Database, identity: str
    ) -> dict[str, SavedView] | None:
        if saved_views is None or (owner := saved_views.owner(request)) is None:
            return None
        return await saved_views.list(database, owner, identity)

    def _main_list_params(
        request: Request,
        view: ModelView[Any],
        query: QueryParams | None = None,
        saved: dict[str, SavedView] | None = None,
    ) -> tuple[ListParams, tuple[Filter, ...]]:
        source = request.query_params if query is None else query
        filters = visible_filters(admin, request, view._query_filters)
        key = source.get("preset")
        if key is None and not source:
            key = next(
                (key for key, entry in (saved or {}).items() if entry.is_default),
                view.default_list_preset,
            )
        personal = saved.get(key) if saved is not None and key is not None else None
        preset = (
            personal.preset
            if personal is not None
            else view.configured_list_presets.get(key)
            if key is not None
            else None
        )
        if key is not None and key != "all" and preset is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        params = parse_list_params(
            request, view, query=preset_query(source, preset), filters=filters
        )
        if key is not None or view.configured_list_presets or saved is not None:
            params = replace(params, preset=key or "all")
        return params, filters

    async def _display_matches(
        request: Request, session: AsyncSession, stmt: Select[Any], q: str
    ) -> list[Any]:
        """Up to `LOOKUP_LIMIT` rows whose display contains `q`, scanning `LOOKUP_SCAN_MAX` rows."""
        needle = q.lower()
        matches: list[Any] = []
        scan = stmt.limit(LOOKUP_SCAN_MAX).execution_options(yield_per=200)
        result = await session.stream_scalars(scan)
        try:
            async for row in result:
                if needle in admin._display_for(row, request).lower():
                    matches.append(row)
                    if len(matches) == LOOKUP_LIMIT:
                        break
        finally:
            await result.close()
        return matches

    async def _list_context(
        request: Request,
        session: Database,
        view: ModelView[Any],
        query: QueryParams | None = None,
    ) -> dict[str, Any]:
        """List template context for `query` (default: the request's)."""
        saved = await _personal_views(request, session, view.identity)
        params, filters = _main_list_params(request, view, query, saved)
        result = await run_list(
            session,
            view,
            view.get_query(request),
            params,
            request=request,
            relation_scope=partial(admin.relation_scope, request),
        )
        advanced_values = relation_values(params.advanced, filters)
        selected = []
        for filter_ in filters:
            if filter_.kind == "relation":
                simple = params.filter_value(filter_.name).values
                advanced = sorted(advanced_values.get(filter_.name, ()))
                selected.append(
                    FilterValue(filter_.name, tuple(dict.fromkeys((*simple, *advanced))))
                )
        labels = (
            await relation_labels(admin, request, session, filters, selected)
            if isinstance(session, AsyncSession)
            else {}
        )
        candidates = view.permitted_actions(request, bulk=False)
        row_actions_by_pk: dict[str, tuple[Action, ...]] = {}
        if candidates:
            for obj in result.rows:
                actions = tuple(
                    action
                    for action in candidates
                    if view._record_action_allowed(request, action.name, obj)
                )
                if actions:
                    row_actions_by_pk[view.pk_of(obj)] = actions
        return {
            "view": view,
            "result": result,
            "base_url": admin.url(request, f"/{view.identity}/"),
            "push_url": True,
            "list_suffix": (
                _list_suffix(result.params.qs())
                if result.params.preset or result.params.advanced
                else ""
            ),
            "filters": filters,
            "list_presets": [(p.key, p.label) for p in view.configured_list_presets.values()],
            "saved_views": saved,
            "filter_options": {
                name: [
                    (pk, label) for pk, label in options if pk in params.filter_value(name).values
                ]
                for name, options in labels.items()
            },
            "advanced_filter_schema": filter_schema(filters, view.custom_filters),
            "advanced_filter_limits": (MAX_DEPTH, MAX_RULES, MAX_LENGTH),
            "advanced_filter_options": {
                name: [(pk, label) for pk, label in options if pk in advanced_values.get(name, ())]
                for name, options in labels.items()
            },
            "htmx": _is_htmx(request),
            "row_actions_by_pk": row_actions_by_pk,
        }

    async def _detail_context(
        request: Request, session: Database, view: ModelView[Any], pk: str
    ) -> dict[str, Any] | None:
        scalar_fields = [
            f for f in view.detail_fields if not (isinstance(f, RelationField) and f.multiple)
        ]
        relations = [f.name for f in scalar_fields if isinstance(f, RelationField)]
        if not view.detail_columns:
            # FK columns whose relation is also shown are redundant next to the relation link.
            shown_fk_columns = {
                name for f in scalar_fields if isinstance(f, RelationField) for name in f.fk_columns
            }
            scalar_fields = [
                f
                for f in scalar_fields
                if not (isinstance(f, Field) and f.name in shown_fk_columns)
            ]
        obj = await fetch_one(session, view, view.get_query(request), pk, relations=relations)
        if obj is None:
            return None
        scalar_fields = [
            f for f in scalar_fields if view._field_visible(request, "view", f.name, obj)
        ]
        collections = [
            (f, admin.url(request, f"/{view.identity}/_related/{pk}/{f.name}"))
            for f in view.detail_fields
            if isinstance(f, RelationField)
            and f.multiple
            and admin.can_reach(request, f.target)
            and view._field_visible(request, "view", f.name, obj)
        ]
        return {
            "view": view,
            "obj": obj,
            "scalar_fields": scalar_fields,
            "row_actions": tuple(
                action
                for action in view.permitted_actions(request, bulk=False)
                if view._record_action_allowed(request, action.name, obj)
            ),
            "collections": collections,
            "active_collection": request.query_params.get("tab"),
            "history_url": (
                admin.url(request, f"/{view.identity}/_history/{view.pk_of(obj)}")
                if audit is not None and view.audit_fields and view.is_history_allowed(request)
                else None
            ),
            "back_url": _list_return_url(request, admin.url(request, f"/{view.identity}/")),
            "list_suffix": _list_suffix(_originating_list_query(request)),
        }

    def _declared(view: ModelView[Any], name: str, request: Request, *, bulk: bool) -> Action:
        declared = view.actions.get(name)
        if declared is None or declared.bulk is not bulk:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        if declared.method != request.method:
            raise HTTPException(
                status_code=status.HTTP_405_METHOD_NOT_ALLOWED, headers={"Allow": declared.method}
            )
        if not view.is_action_allowed(request, name):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        return declared

    async def _action_input(request: Request) -> FormData | QueryParams:
        return await request.form() if request.method == "POST" else request.query_params

    @asynccontextmanager
    async def _audit_action(
        request: Request,
        session: Database,
        view: ModelView[Any],
        declared: Action,
        target: Any,
    ) -> AsyncGenerator[None]:
        if audit is None or not declared.audit:
            yield
            return
        rows = target if declared.bulk else (target,)
        fields = view.audit_fields
        if isinstance(session, AsyncConnection):
            table_view = cast(TableView[Any], view)
            actor_id = audit.actor_id(request.state.hxadmin_user)
            originals = [(view.pk_of(row), view._record_snapshot(row, fields)) for row in rows]
            transaction = session.get_transaction()
            with guard_commit(session, operation="an audited action"):
                yield
                if session.get_transaction() is not transaction:
                    raise RuntimeError("Leave transaction control for audited actions to hxadmin")
                for key, before in originals:
                    updated = await table_view._load(session, request, key)
                    await audit.record(
                        session,
                        actor_id=actor_id,
                        identity=view.identity,
                        key=key,
                        operation="update",
                        before=before,
                        after=view._record_snapshot(updated, fields),
                        action_name=declared.name,
                    )
            return
        with guard_commit(session, operation="an audited action"):
            actor_id = await session.run_sync(lambda _: audit.actor_id(request.state.hxadmin_user))
            originals = await session.run_sync(
                lambda _: [(obj, view.pk_of(obj), snapshot(obj, fields)) for obj in rows]
            )
            yield
            await session.flush()
            for obj, key, before in originals:
                if not inspect(obj).persistent:
                    raise ValueError("An audited action must keep its target rows")
                await session.refresh(obj, attribute_names=fields)
                if await session.run_sync(lambda _, record: view.pk_of(record), obj) != key:
                    raise ValueError("An audited action must keep its target primary keys")
                await audit.record(
                    session,
                    actor_id=actor_id,
                    identity=view.identity,
                    key=key,
                    operation="update",
                    before=before,
                    after=snapshot(obj, fields),
                    action_name=declared.name,
                )

    async def _invoke_action(
        request: Request,
        session: Database,
        view: ModelView[Any],
        declared: Action,
        target: Any,
        values: Mapping[str, Any],
    ) -> ActionResult:
        handler = view.action_handler(declared.name)
        if declared.all_matching:
            transaction = session.get_transaction()
            with guard_commit(session, operation="a bulk action with all_matching enabled"):
                async with aclosing(target) as batches:
                    result = await handler(request, session, batches, **values)
                    if await anext(batches, None) is not None:
                        raise RuntimeError("Consume every batch before returning from the action")
                    if session.get_transaction() != transaction:
                        raise RuntimeError("Leave transaction control for bulk actions to hxadmin")
        else:
            mapped = target
            if isinstance(session, AsyncConnection):
                mapped = (
                    [view._mapped_record(row) for row in target]
                    if declared.bulk
                    else view._mapped_record(target)
                )
            async with _audit_action(request, session, view, declared, target):
                result = await handler(request, session, mapped, **values)
                if not isinstance(result, ActionResult):
                    raise TypeError(f"expected ActionResult, got {type(result).__name__}")
        if not isinstance(result, ActionResult):
            raise TypeError(f"expected ActionResult, got {type(result).__name__}")
        return result

    async def _render_action_form(
        request: Request,
        session: Database,
        view: ModelView[Any],
        declared: Action,
        data: FormData | QueryParams,
        back: str,
        detail_pk: str | None,
        target: Any,
        values: Mapping[str, Any],
        errors: FormErrors,
        matching_count: int | None,
        *,
        action_record_pk: str | None = None,
        relation_scopes: Mapping[str, Select[Any]] | None = None,
    ) -> Response:
        hidden = [("_from", "detail" if detail_pk is not None else "list")]
        if matching_count is not None:
            hidden.extend((("_all_matching", "1"), ("_list", str(data["_list"]))))
        elif declared.bulk:
            pks = dict.fromkeys(pk for pk in data.getlist("pks") if isinstance(pk, str))
            hidden.extend(("pks", pk) for pk in pks)
        record = None if declared.bulk else target
        if action_record_pk is None and record is not None:
            action_record_pk = view.pk_of(record)
        shown: dict[str, Any] = dict(values)
        if isinstance(session, AsyncSession) and any(
            isinstance(f, RelationField) for f in declared.fields
        ):
            shown = await relabel(
                admin, request, session, declared.fields, values, relation_scopes=relation_scopes
            )
        else:
            for field_ in declared.fields:
                if isinstance(field_, ExtraField) and field_.widget == "password":
                    shown.pop(field_.name, None)
                elif isinstance(field_, (CollectionField, ListField)) and field_.name in values:
                    shown[field_.name] = relabel_structured(
                        field_, values[field_.name], created=True
                    )
        rendered = await render_choice_context(
            admin,
            request,
            session,
            view=view,
            operation="action",
            fields=declared.fields,
            specs=declared.field_choices,
            order=declared.choice_order,
            values=shown,
            record=record,
            action_name=declared.name,
            record_pk=action_record_pk,
        )
        htmx = _is_htmx(request)
        response = admin.render(
            request,
            "hxadmin/action/_dialog.html" if htmx else "hxadmin/action/form.html",
            {
                "view": view,
                "declared": declared,
                "hidden": hidden,
                "action_url": request.url.path
                + (f"?{request.url.query}" if request.url.query else ""),
                "action_target": "#detail" if detail_pk is not None else "#list",
                "back_url": back,
                "matching_count": matching_count,
                "values": shown,
                "errors": errors,
                "action_name": declared.name,
                "action_record_pk": action_record_pk,
                "field_choices_specs": declared.field_choices,
                "dynamic_choices": rendered.choices,
                "dep_configs": rendered.dependencies,
                "searchable_chips": rendered.chips,
            },
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT if errors else status.HTTP_200_OK,
        )
        if declared.field_choices or any(isinstance(f, RelationField) for f in declared.fields):
            response.headers["Cache-Control"] = "private, no-store"
        if htmx:
            response.headers["HX-Retarget"] = "#action-dialog"
        return response

    async def _run_action(
        request: Request,
        session: Database,
        view: ModelView[Any],
        declared: Action,
        target: Any,
        detail_pk: str | None,
        data: FormData | QueryParams,
        *,
        list_query: QueryParams | None = None,
        matching_count: int | None = None,
    ) -> Response:
        """Run a handler, commit or roll back, and answer for htmx or a native submit.

        `detail_pk` is set when the detail panel of that row is the view to re-render;
        otherwise the list (as shown at `HX-Current-URL`) is.
        """
        list_url = admin.url(request, f"/{view.identity}/")
        back = _list_return_url(request, list_url)
        if list_query:
            back = f"{list_url}?{list_query}"
        if detail_pk is not None:
            back = admin.url(request, f"/{view.identity}/{detail_pk}") + _list_suffix(
                _originating_list_query(request)
            )
        raw: dict[str, Any] = {}
        values: dict[str, Any] = {}
        action_rel_scopes: dict[str, Select[Any]] = {}
        action_record_pk = None if declared.bulk else view.pk_of(target)
        if declared.fields:
            if data.get("_action_form") == "1":
                initial_action = {
                    field.name: initial_structured_value(field, None, created=True)
                    for field in declared.fields
                    if isinstance(field, (CollectionField, ListField))
                }
                return await _render_action_form(
                    request,
                    session,
                    view,
                    declared,
                    data,
                    back,
                    detail_pk,
                    target,
                    initial_action,
                    FormErrors(),
                    matching_count,
                    action_record_pk=action_record_pk,
                )
            raw = parse_form(declared.fields, cast(FormData, data), created=True, prefix="action.")
            values, errors = validate(view._action_schemas[declared.name], raw)
            if not errors and declared.field_choices:
                resolved_action = await resolve_forwarded_values(
                    admin,
                    request,
                    session,
                    view=view,
                    operation="action",
                    fields=declared.fields,
                    specs=declared.field_choices,
                    order=declared.choice_order,
                    record=None if declared.bulk else target,
                    submitted=values,
                    validate_submitted=True,
                )
                action_rel_scopes = resolved_action.relation_scopes
                errors = resolved_action.errors
            if not errors and isinstance(session, AsyncSession):
                resolved_values = dict(values)
                rel_errors: dict[str, str] = {}
                for field in declared.fields:
                    if not isinstance(field, RelationField) or field.name not in values:
                        continue
                    try:
                        stmt = (
                            action_rel_scopes[field.name]
                            if field.name in action_rel_scopes
                            else relation_scope(admin, request, field)
                        )
                        resolved_values[field.name] = await _relation_value(
                            session, stmt, field, values[field.name]
                        )
                    except LookupError:
                        rel_errors[field.name] = _("Unknown selection.")
                if rel_errors:
                    errors = FormErrors(rel_errors)
                else:
                    values = resolved_values
            if errors:
                return await _render_action_form(
                    request,
                    session,
                    view,
                    declared,
                    data,
                    back,
                    detail_pk,
                    target,
                    raw,
                    errors,
                    matching_count,
                    action_record_pk=action_record_pk,
                    relation_scopes=action_rel_scopes,
                )
        try:
            result = await _invoke_action(request, session, view, declared, target, values)
            await session.commit()
        except StarletteHTTPException:
            await _rollback(request, session)
            raise
        except Exception as exc:
            await _rollback(request, session)
            if declared.fields and isinstance(exc, FormError):
                if (
                    not declared.bulk
                    and isinstance(session, AsyncSession)
                    and declared.field_choices
                ):
                    await session.refresh(target)
                return await _render_action_form(
                    request,
                    session,
                    view,
                    declared,
                    data,
                    back,
                    detail_pk,
                    target,
                    raw,
                    _save_errors(exc, declared.fields),
                    matching_count,
                    action_record_pk=action_record_pk,
                    relation_scopes=action_rel_scopes,
                )
            logger.exception("Action %r on %r failed", declared.name, view.identity)
            failed = Toast(_("%(action)s failed.", action=declared.label), "error")
            if _is_htmx(request):
                return _toast_only(500, failed)
            return admin.redirect(request, back, toast=failed)
        if result.raw is not None:
            return result.raw
        if result.url is not None:
            return admin.redirect(request, result.url)
        if not _is_htmx(request):
            return admin.redirect(request, back, toast=result.toast)
        if isinstance(session, AsyncSession):
            session.expire_all()
            await refresh_user(request, session)
        if detail_pk is not None:
            if not view.allows_operation(request, "view"):
                return admin.redirect(
                    request, _list_return_url(request, list_url), toast=result.toast
                )
            context = await _detail_context(request, session, view, detail_pk)
            if context is None:
                return admin.redirect(
                    request, _list_return_url(request, list_url), toast=result.toast
                )
            response: Response = admin.render(request, "hxadmin/detail/_panel.html", context)
        else:
            current = (
                list_query
                if list_query is not None
                else QueryParams(urlsplit(request.headers.get("HX-Current-URL", "")).query)
            )
            context = await _list_context(request, session, view, current)
            context["reset_bulk_selection"] = True
            response = admin.render(request, "hxadmin/list/_table.html", context)
        if result.toast is not None:
            response.headers["HX-Trigger"] = hx_trigger(result.toast)
        return response

    @router.get("/", name="dashboard", response_class=HTMLResponse)
    async def dashboard(
        request: Request,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> HTMLResponse:
        config = admin.dashboard
        context: dict[str, Any] = {}
        if config is not None:
            context["report_widgets"] = await config.load(admin, request, session)
        context["dashboard"] = (
            await build_dashboard(admin, request, session)
            if config is None or config.include_model_cards
            else []
        )
        return admin.render(request, "hxadmin/dashboard.html", context)

    @router.get("/_palette", name="palette", response_class=HTMLResponse)
    async def palette(
        request: Request,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> HTMLResponse:
        q = request.query_params.get("q", "").strip()
        go_to = [
            item
            for group in build_nav(admin, request)
            for item in group.items
            if not q or q.lower() in item.label.lower()
        ]
        records: list[tuple[ModelView[Any], list[tuple[str, str]]]] = []
        if q:
            views = [
                view
                for view in _palette_views(admin)
                if view._search_names and view.is_visible(request) and view.is_accessible(request)
            ][:8]
            for view in views:
                stmt = apply_search(
                    view.get_query(request),
                    view,
                    q,
                    relation_scope=partial(admin.relation_scope, request),
                ).limit(5)
                rows = await view_rows(session, view, stmt)
                if not rows:
                    continue
                if isinstance(session, AsyncSession):
                    labels = await session.run_sync(
                        lambda _, view=view, rows=rows: [
                            view._safe_record_label(request, row) for row in rows
                        ]
                    )
                else:
                    labels = [view._safe_record_label(request, row) for row in rows]
                list_url = admin.url(request, f"/{view.identity}/")
                hits = [
                    (
                        label,
                        admin.url(request, f"/{view.identity}/{view.pk_of(row)}")
                        if view.allows_operation(request, "view")
                        else f"{list_url}?{urlencode({'q': q})}",
                    )
                    for row, label in zip(rows, labels, strict=True)
                ]
                records.append((view, hits))
        return admin.render(
            request, "hxadmin/_palette.html", {"q": q, "go_to": go_to, "records": records}
        )

    @router.get("/{identity}/", name="list", response_class=HTMLResponse)
    async def list_view(
        request: Request,
        identity: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> HTMLResponse:
        view = _view(admin, request, identity)
        htmx = _is_htmx(request)
        context = await _list_context(request, session, view)
        return admin.render(
            request, "hxadmin/list/_table.html" if htmx else "hxadmin/list.html", context
        )

    @router.get("/{identity}/_filter-options/{name}", name="filter_options")
    async def filter_options(
        request: Request,
        identity: str,
        name: str,
        session: Annotated[AsyncSession, Depends(admin.current_session)],
        offset: Annotated[int, Query(ge=0, le=INT64_MAX)] = 0,
    ) -> JSONResponse:
        view = _view(admin, request, identity)
        field = next((f.field for f in view._query_filters if f.name == name), None)
        if not isinstance(field, RelationField):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        stmt = admin.relation_scope(request, field.target)
        if stmt is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        target = admin.view_for(field.target)
        q = request.query_params.get("q", "").strip()[:200]
        if target is not None and target._search_names:
            stmt = apply_search(
                stmt, target, q, relation_scope=partial(admin.relation_scope, request)
            )
            q = ""
        options, next_offset = await relation_option_page(
            session,
            field.target,
            stmt,
            partial(admin._display_for, request=request),
            offset=offset,
            size=LOOKUP_LIMIT,
            label_query=q,
        )
        return JSONResponse(
            {"options": options, "next_offset": next_offset},
            headers={"Cache-Control": "private, no-store"},
        )

    @router.post("/{identity}/_saved-views", name="saved_list_view")
    async def save_list_view(
        request: Request,
        identity: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> Response:
        view = _view(admin, request, identity)
        if saved_views is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        owner = saved_views.owner(request)
        if owner is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        async with request.form() as form:
            operation = form.get("operation")
            key = form.get("key")
            raw_label = form.get("label")
            raw_query = form.get("query")
        if operation not in ("create", "rename", "update", "delete", "default", "clear-default"):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
        values: dict[str, str] = {}
        if operation in ("create", "rename"):
            label = raw_label.strip() if isinstance(raw_label, str) else ""
            if not 1 <= len(label) <= LABEL_MAX:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    _("Enter a view name of 1 to %(limit)s characters.", limit=LABEL_MAX),
                )
            values["label"] = label
        if operation in ("create", "update"):
            if not isinstance(raw_query, str) or len(raw_query) > 8192:
                raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)
            params = parse_list_params(
                request,
                view,
                query=QueryParams(raw_query),
                filters=visible_filters(admin, request, view._query_filters),
            )
            values["query"] = params.qs(page=None)
        list_url = admin.url(request, f"/{identity}/")
        try:
            if operation == "create":
                key = await saved_views.create(
                    session, owner, identity, values["label"], values["query"]
                )
            else:
                if not isinstance(key, str) or not await saved_views.change(
                    session, owner, identity, key, operation, values
                ):
                    await session.rollback()
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
            with CancelScope(shield=True):
                await session.commit()
        except IntegrityError:
            await session.rollback()
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                _("The view could not be saved. Check the name or try again."),
            ) from None
        target = list_url if operation == "delete" else f"{list_url}?{urlencode({'preset': key})}"
        return admin.redirect(request, target)

    async def _object(
        request: Request,
        session: Database,
        view: ModelView[Any],
        pk: str,
        relations: Sequence[str] = (),
        *,
        record_operation: RecordOperation | None = None,
        lock: bool = False,
        lock_fields: bool = False,
    ) -> Any:
        stmt = view.get_query(request)
        lock_permissions = lock_fields or (
            record_operation == "edit"
            and request.method == "POST"
            and view._dynamic_field_permissions
        )
        if lock or lock_permissions:
            stmt = await lock_edit_query(session, view._source, stmt, require_supported=lock)
        obj = await fetch_one(session, view, stmt, pk, relations=relations)
        if obj is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        # Callers gate the operation at the view level before looking up the record.
        if record_operation is not None and not view._record_operation_allowed(
            request, record_operation, obj
        ):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        return obj

    async def _edit_target(
        request: Request,
        session: Database,
        view: ModelView[Any],
        pk: str,
        relations: Sequence[str] = (),
    ) -> tuple[Any, bool]:
        try:
            obj = await _object(
                request, session, view, pk, relations, record_operation="edit", lock=True
            )
        except Exception as exc:
            if not concurrent_write(exc):
                raise
            await _rollback(request, session)
            obj = await _object(request, session, view, pk, relations, record_operation="edit")
            return obj, True
        return obj, False

    async def _populate_inline_choices(
        request: Request,
        session: Database,
        parent_view: ModelView[Any],
        parent_obj: Any | None,
        parent_values: Mapping[str, Any],
        inlines: Sequence[InlineGroup],
    ) -> None:
        parent_pk = None if parent_obj is None else parent_view.pk_of(parent_obj)
        for group in inlines:
            if not group.view.field_choices:
                continue
            parent = WriteParent(group.name, parent_obj, parent_values)
            for row in group.rows:
                if not row.editable or not row.fields:
                    continue
                rendered_row = await render_choice_context(
                    admin,
                    request,
                    session,
                    view=group.view,
                    operation="create" if row.pk is None else "edit",
                    fields=row.fields,
                    specs=group.view.field_choices,
                    order=group.view._choice_order,
                    values=row.values,
                    record=row.obj,
                    parent=parent,
                    parent_view=parent_view,
                    parent_pk=parent_pk,
                    parent_rel=group.name,
                    record_pk=row.pk,
                )
                row.dynamic_choices = rendered_row.choices
                row.dep_configs = rendered_row.dependencies
                row.searchable_chips = rendered_row.chips

    def _render_form(
        request: Request,
        view: ModelView[Any],
        obj: Any | None,
        fields: Sequence[FormControl],
        values: dict[str, Any],
        errors: FormErrors,
        *,
        created: bool,
        related_create: _RelatedCreate | None = None,
        inlines: Sequence[InlineGroup] = (),
        status_code: int = status.HTTP_200_OK,
        baseline: str | None = None,
        current_values: Sequence[tuple[str, Any]] = (),
        dynamic_choices: Mapping[str, tuple[tuple[str, str], ...]] = {},
        dep_configs: Mapping[str, dict[str, Any]] = {},
        searchable_chips: Mapping[str, list[tuple[str, str]]] = {},
    ) -> HTMLResponse:
        list_url = admin.url(request, f"/{view.identity}/")
        preserved_list = _list_return_url(request, list_url)
        suffix = _list_suffix(_originating_list_query(request))
        pk = None if created else view.pk_of(obj)
        if related_create is not None:
            action_url = f"{related_create.list_url}/new"
            cancel_url = related_create.parent_url
        elif created:
            action_url = admin.url(request, f"/{view.identity}/new") + suffix
            cancel_url = preserved_list
        else:
            action_url = admin.url(request, f"/{view.identity}/{pk}/edit") + suffix
            cancel_url = (
                admin.url(request, f"/{view.identity}/{pk}") + suffix
                if view.allows_operation(request, "view")
                else preserved_list
            )
        return admin.render(
            request,
            "hxadmin/form/_fields.html" if _is_htmx(request) else "hxadmin/form.html",
            {
                "view": view,
                "obj": obj,
                "fields": fields,
                "values": values,
                "file_record_pk": pk,
                "errors": errors,
                "baseline_input": BASELINE_INPUT,
                "edit_baseline": baseline,
                "edit_conflict": status_code == status.HTTP_409_CONFLICT,
                "current_values": current_values,
                "action_url": action_url,
                "cancel_url": cancel_url,
                "back_url": preserved_list,
                "list_suffix": suffix,
                "created": created,
                "inlines": inlines,
                "has_uploads": any(isinstance(field, FileField) for field in fields)
                or any(
                    isinstance(field, FileField)
                    for group in inlines
                    for field in group.view.writable_fields
                ),
                "related_create": related_create is not None,
                "inline_related_url": (
                    related_create.list_url
                    if related_create is not None and related_create.inline
                    else None
                ),
                "field_choices_specs": view.field_choices,
                "dynamic_choices": dynamic_choices,
                "dep_configs": dep_configs,
                "searchable_chips": searchable_chips,
                "parent_view": related_create.parent_view if related_create is not None else None,
                "parent_pk": related_create.parent_pk if related_create is not None else None,
                "parent_rel": (
                    related_create.relationship.key if related_create is not None else None
                ),
                "has_parent_forward": any(group.view._has_parent_forward for group in inlines),
            },
            status_code=status_code,
        )

    def _save_errors(
        exc: IntegrityError | DataError | FormError, fields: Sequence[FormControl]
    ) -> FormErrors:
        if isinstance(exc, IntegrityError):
            logger.warning("Save rejected by a database constraint: %s", exc.orig)
            return FormErrors(
                {},
                form=_(
                    "Couldn't save: this conflicts with existing data "
                    "(for example a duplicate value)."
                ),
            )
        if isinstance(exc, DataError):
            logger.warning("Save rejected by the database: %s", exc.orig)
            return FormErrors({}, form=_("Couldn't save: the database rejected a value."))
        if exc.field is not None and matches_error_field(fields, exc.field):
            return FormErrors({exc.field: exc.message})
        return FormErrors({}, form=exc.message)

    async def _audit_save(
        session: AsyncSession,
        view: ModelView[Any],
        obj: Any,
        pk: str,
        actor_id: str | None,
        before: Snapshot,
        *,
        created: bool,
    ) -> None:
        if audit is not None and actor_id is not None:
            await session.refresh(obj, attribute_names=view.audit_fields)
            await audit.record(
                session,
                actor_id=actor_id,
                identity=view.identity,
                key=pk,
                operation="create" if created else "update",
                before=before,
                after=snapshot(obj, view.audit_fields),
            )

    def _after_save(request: Request, view: ModelView[Any], pk: str, then: Any) -> str:
        suffix = _list_suffix(_originating_list_query(request))
        if then == "another" and view.allows_operation(request, "create"):
            return admin.url(request, f"/{view.identity}/new") + suffix
        if view.allows_operation(request, "view"):
            return admin.url(request, f"/{view.identity}/{pk}") + suffix
        return _list_return_url(request, admin.url(request, f"/{view.identity}/"))

    async def _write_table(
        request: Request,
        connection: AsyncConnection,
        view: TableView[Any],
        obj: Any,
        values: Mapping[str, Any],
        *,
        uploads: Sequence[PreparedFile] = (),
        files: FileChanges | None = None,
    ) -> Any:
        columns: dict[str, Any] = {}
        for name, value in values.items():
            if name not in view.table.c:
                continue
            structured = view._structured_fields.get(name)
            if structured is not None:
                existing = None if obj is None else view._record_value(obj, name)
                value = merge_structured_value(structured, value, existing)
            columns[name] = value
        extra = {name: value for name, value in values.items() if name not in view.table.c}
        proposal = WriteProposal(
            values=view._column_values(columns),
            extra=extra,
            files={upload.field.name: upload.intent for upload in uploads},
        )
        saved = await view._save_row(
            request, connection, obj, proposal, uploads=uploads, files=files
        )
        if audit is not None and view.audit_fields:
            await audit.record(
                connection,
                actor_id=audit.actor_id(request.state.hxadmin_user),
                identity=view.identity,
                key=view.pk_of(saved),
                operation="create" if obj is None else "update",
                before={} if obj is None else view._record_snapshot(obj, view.audit_fields),
                after=view._record_snapshot(saved, view.audit_fields),
            )
        return saved

    async def _save_table(
        request: Request, connection: AsyncConnection, view: TableView[Any], pk: str | None
    ) -> Response:
        created = pk is None
        fields = view.writable_fields if created else view.edit_fields
        async with read_model_form(request) as form:
            obj = None
            conflict = False
            baseline = None
            if pk is not None:
                if view.prevent_stale_writes:
                    obj, conflict = await _edit_target(request, connection, view, pk)
                else:
                    obj = await _object(request, connection, view, pk, record_operation="edit")

            fields = view._form_fields_for(request, fields, created=created, obj=obj)
            schema = view._form_schema_for(fields, created=created)
            if not created and view.prevent_stale_writes:
                baseline = edit_baseline(view, obj, fields)
                conflict = conflict or not baseline_matches(form, baseline)
            raw = parse_form(fields, form, created=created)
            values, errors = validate(schema, raw)
            if not conflict and not errors and view.field_choices:
                resolved_table = await resolve_forwarded_values(
                    admin,
                    request,
                    connection,
                    view=view,
                    operation="create" if created else "edit",
                    fields=fields,
                    specs=view.field_choices,
                    order=view._choice_order,
                    record=None if created else obj,
                    submitted=values,
                    validate_submitted=True,
                )
                errors = resolved_table.errors
            if not conflict and not errors:
                files = FileChanges()
                committed = False
                try:
                    uploads = await prepare_files(
                        connection,
                        obj,
                        fields,
                        form,
                        created=created,
                        field_value=view._record_value,
                    )
                    saved = await _write_table(
                        request, connection, view, obj, values, uploads=uploads, files=files
                    )
                    key = view.pk_of(saved)
                    label = view._safe_record_label(request, saved)
                    url = _after_save(request, view, key, form.get("_then"))
                    with CancelScope(shield=True):
                        await connection.commit()
                        committed = True
                except (IntegrityError, DataError, FormError) as exc:
                    await _rollback(request, connection)
                    errors = _save_errors(exc, fields)
                except Exception as exc:
                    await _rollback(request, connection)
                    if pk is None or not view.prevent_stale_writes or not concurrent_write(exc):
                        raise
                    obj = await _object(request, connection, view, pk, record_operation="edit")
                    baseline = edit_baseline(view, obj, fields)
                    conflict = True
                else:
                    done = Toast(
                        _("%(model)s “%(label)s” created.", model=view.name, label=label)
                        if created
                        else _("%(model)s “%(label)s” saved.", model=view.name, label=label)
                    )
                    return admin.redirect(request, url, toast=done)
                finally:
                    await files.cleanup(committed=committed)

        fields = view._form_fields_for(
            request, view.writable_fields if created else view.edit_fields, created=created, obj=obj
        )
        raw = {f.name: raw[f.name] for f in fields if not f.readonly and f.name in raw}
        for field in fields:
            if isinstance(field, ExtraField) and field.widget == "password":
                raw.pop(field.name, None)
            elif isinstance(field, (CollectionField, ListField)) and field.name in raw:
                existing_val = (
                    None if created or obj is None else view._record_value(obj, field.name)
                )
                raw[field.name] = relabel_structured(
                    field, raw[field.name], existing_val, created=created
                )
        current_values: list[tuple[str, Any]] = []
        if conflict:
            errors = FormErrors(errors.fields, form=_edit_conflict_message())
            readable = [
                field
                for field in fields
                if isinstance(field, FileField)
                or (isinstance(field, (CollectionField, ListField)) and not field.readonly)
                or (
                    isinstance(field, Field)
                    and not field.readonly
                    and field_widget(field) not in ("password", "custom")
                )
            ]
            current = initial_values(admin, view, obj, readable, request=request)
            for field in readable:
                value = current[field.name]
                if isinstance(field, FileField) and value:
                    value = file_name(value)
                elif isinstance(field, (CollectionField, ListField)) and value is not None:
                    value = json.dumps(value, ensure_ascii=False)
                current_values.append((field.label, value))
        shown = initial_values(admin, view, None if created else obj, fields, request=request)
        shown.update(raw)
        for field in fields:
            if isinstance(field, FileField):
                removal = f"_hx_remove.{field.name}"
                shown[removal] = form.get(removal) == "on"
        rendered_table = await render_choice_context(
            admin,
            request,
            connection,
            view=view,
            operation="create" if created else "edit",
            fields=fields,
            specs=view.field_choices,
            order=view._choice_order,
            values=shown,
            record=None if created else obj,
            record_pk=None if created else pk,
        )
        return _render_form(
            request,
            view,
            None if created else obj,
            fields,
            shown,
            errors,
            created=created,
            baseline=baseline,
            current_values=current_values,
            status_code=status.HTTP_409_CONFLICT
            if conflict
            else status.HTTP_422_UNPROCESSABLE_CONTENT,
            dynamic_choices=rendered_table.choices,
            dep_configs=rendered_table.dependencies,
            searchable_chips=rendered_table.chips,
        )

    async def _run_save_hooks(
        request: Request,
        session: AsyncSession,
        view: ModelView[Any],
        obj: Any,
        fields: Sequence[FormControl],
        values: Mapping[str, object],
        *,
        created: bool,
    ) -> None:
        extra = {
            field.name: values[field.name]
            for field in fields
            if isinstance(field, ExtraField) and not field.readonly and field.name in values
        }
        await view.on_save_form(request, session, obj, created=created, extra=extra)
        await view.on_save(request, session, obj, created=created)

    async def _prepare_write(
        request: Request,
        session: AsyncSession,
        view: ModelView[Any],
        obj: Any | None,
        values: Mapping[str, Any],
        fields: Sequence[FormControl],
        *,
        form: FormData | None = None,
        prefix: str = "",
        parent: WriteParent | None = None,
        relation_scopes: Mapping[str, Select[Any]] | None = None,
    ) -> _PreparedWrite:
        try:
            assignments = await prepare_values(
                admin,
                request,
                session,
                view,
                values,
                fields,
                obj=obj,
                relation_scopes=relation_scopes,
            )
        except LookupError as exc:
            raise FormError(_("Unknown selection."), field=str(exc)) from exc
        files = (
            await prepare_files(session, obj, fields, form, created=obj is None, prefix=prefix)
            if form is not None
            else ()
        )
        view.validate_write(
            request,
            obj,
            WriteProposal(
                values=assignments.values,
                extra=assignments.extra,
                files={file.field.name: file.intent for file in files},
                parent=parent,
            ),
        )
        return _PreparedWrite(assignments, files)

    async def _save_inline(
        request: Request,
        session: AsyncSession,
        parent: Any,
        change: InlineChange,
        form: FormData,
        files: FileChanges,
        prepared: _PreparedWrite | None,
        relation_scopes: Mapping[str, Select[Any]] | None = None,
    ) -> None:
        group, row = change.group, change.row
        view = group.view
        created = row.pk is None
        obj = view.model() if created else row.obj
        before: Snapshot = {}
        actor_id = None
        if audit is not None and view.audit_fields:
            actor_id = await session.run_sync(lambda _: audit.actor_id(request.state.hxadmin_user))
            if not created:
                before = await session.run_sync(lambda _: snapshot(obj, view.audit_fields))
        if prepared is None:
            try:
                await apply(
                    admin,
                    request,
                    session,
                    view,
                    obj,
                    change.values,
                    row.fields,
                    relation_scopes=relation_scopes,
                )
            except LookupError as exc:
                raise FormError(_("Unknown selection."), field=str(exc)) from exc
        else:
            prepared.assignments.apply(obj)
        if created:
            session.add(obj)
            await session.run_sync(lambda _: _bind_parent(obj, parent, group.relationship))
        if prepared is None:
            await files.apply(
                session, obj, row.fields, form, created=created, prefix=f"{row.marker}."
            )
        else:
            await files.apply_prepared(session, obj, prepared.files, created=created)
        await _run_save_hooks(
            request, session, view, obj, row.fields, change.values, created=created
        )
        await session.flush()
        pk = view.pk_of(obj)
        await _require_related(
            session,
            view,
            pk,
            with_parent(parent, group.relationship.class_attribute),
            created=created,
        )
        await _audit_save(session, view, obj, pk, actor_id, before, created=created)

    async def _save(
        request: Request,
        session: AsyncSession,
        view: ModelView[Any],
        obj: Any,
        fields: Sequence[FormControl],
        schema: type[BaseModel],
        *,
        created: bool,
        related_create: _RelatedCreate | None = None,
    ) -> Response:
        async with read_model_form(request) as form:
            return await _save_form(
                request,
                session,
                view,
                obj,
                fields,
                schema,
                form,
                created=created,
                related_create=related_create,
            )

    async def _save_form(
        request: Request,
        session: AsyncSession,
        view: ModelView[Any],
        obj: Any,
        fields: Sequence[FormControl],
        schema: type[BaseModel],
        form: FormData,
        *,
        created: bool,
        related_create: _RelatedCreate | None,
        conflict: bool = False,
    ) -> Response:
        original_fields = fields
        fields = view._form_fields_for(
            request, fields, created=created, obj=None if created else obj
        )
        if fields != original_fields:
            schema = build_schema(view._source, fields)
        inlines = []
        if related_create is None:
            inlines = (
                inline_groups(admin, request, view, created=True)
                if created
                else await load_inlines(admin, request, session, view, obj, lock=True)
            )
        changes = parse_inlines(admin, inlines, form) if view.form_inlines else []
        raw = parse_form(fields, form, created=created)
        values, errors = validate(schema, raw)
        main_rel_scopes: dict[str, Select[Any]] = {}
        parent_effective: dict[str, Any] = {}
        related_parent = (
            WriteParent(related_create.relationship.key, related_create.parent, {})
            if related_create is not None
            else None
        )
        if not errors and view.field_choices:
            resolved_main = await resolve_forwarded_values(
                admin,
                request,
                session,
                view=view,
                operation="create" if created else "edit",
                fields=fields,
                specs=view.field_choices,
                order=view._choice_order,
                record=None if created else obj,
                submitted=values,
                parent=related_parent,
                parent_view=related_create.parent_view if related_create is not None else None,
                validate_submitted=True,
            )
            parent_effective = resolved_main.values
            main_rel_scopes = resolved_main.relation_scopes
            errors = resolved_main.errors
        elif not errors:
            parent_effective = dict(values)
        inline_rel_scopes: dict[str, dict[str, Select[Any]]] = {}
        for change in changes:
            if not change.row.errors and change.group.view.field_choices:
                inline_parent = WriteParent(
                    change.group.name,
                    None if created else obj,
                    parent_effective if not errors else {},
                )
                resolved_inline = await resolve_forwarded_values(
                    admin,
                    request,
                    session,
                    view=change.group.view,
                    operation="create" if change.row.pk is None else "edit",
                    fields=change.row.fields,
                    specs=change.group.view.field_choices,
                    order=change.group.view._choice_order,
                    record=change.row.obj,
                    submitted=change.values,
                    parent=inline_parent,
                    parent_view=view,
                    validate_submitted=True,
                )
                inline_rel_scopes[change.row.marker] = resolved_inline.relation_scopes
                if resolved_inline.errors:
                    change.row.errors = resolved_inline.errors
        baseline = None
        record_key = None
        if not created and view.prevent_stale_writes:
            record_key = view.pk_of(obj)
            baseline = await session.run_sync(lambda _: edit_baseline(view, obj, fields))
            conflict = conflict or not baseline_matches(form, baseline)
        inline_errors = any(change.row.errors for change in changes)
        before: Snapshot = {}
        actor_id = None
        if not conflict and not errors and not inline_errors:
            if audit is not None and view.audit_fields:
                actor_id = await session.run_sync(
                    lambda _: audit.actor_id(request.state.hxadmin_user)
                )
                if not created:
                    before = await session.run_sync(lambda _: snapshot(obj, view.audit_fields))
            files = FileChanges()
            committed = False
            current_change: InlineChange | None = None
            try:
                prepared_inlines: dict[str, _PreparedWrite] = {}
                if _has_write_policy(view) or any(_has_write_policy(c.group.view) for c in changes):
                    existing = None if created else obj
                    parent = related_parent
                    prepared = await _prepare_write(
                        request,
                        session,
                        view,
                        existing,
                        values,
                        fields,
                        form=form,
                        parent=parent,
                        relation_scopes=main_rel_scopes,
                    )
                    for change in changes:
                        current_change = change
                        row = change.row
                        prepared_inlines[row.marker] = await _prepare_write(
                            request,
                            session,
                            change.group.view,
                            row.obj,
                            change.values,
                            row.fields,
                            form=form,
                            prefix=f"{row.marker}.",
                            parent=WriteParent(
                                change.group.name, existing, prepared.assignments.values
                            ),
                            relation_scopes=inline_rel_scopes.get(row.marker),
                        )
                    current_change = None
                    prepared.assignments.apply(obj)
                    await files.apply_prepared(session, obj, prepared.files, created=created)
                else:
                    try:
                        await apply(
                            admin,
                            request,
                            session,
                            view,
                            obj,
                            values,
                            fields,
                            relation_scopes=main_rel_scopes,
                        )
                    except LookupError as exc:
                        raise FormError(_("Unknown selection."), field=str(exc)) from exc
                    await files.apply(session, obj, fields, form, created=created)
                if created:
                    session.add(obj)
                if related_create is not None:
                    await session.run_sync(
                        lambda _: _bind_parent(
                            obj, related_create.parent, related_create.relationship
                        )
                    )
                operation = (
                    "an inline save" if changes else "a file save" if files.pending else "an edit"
                )
                transaction = session.get_transaction()
                with (
                    guard_commit(session, operation=operation)
                    if changes or files.pending or baseline is not None
                    else nullcontext()
                ):
                    await _run_save_hooks(
                        request, session, view, obj, fields, values, created=created
                    )
                    if baseline is not None and session.get_transaction() is not transaction:
                        raise RuntimeError(
                            "Leave transaction control for a protected edit to hxadmin"
                        )
                    await session.flush()
                    for change in changes:
                        current_change = change
                        await _save_inline(
                            request,
                            session,
                            obj,
                            change,
                            form,
                            files,
                            prepared_inlines.get(change.row.marker),
                            relation_scopes=inline_rel_scopes.get(change.row.marker),
                        )
                current_change = None
                pk = view.pk_of(obj)
                listing = None
                if related_create is not None:
                    relation_filter = with_parent(
                        related_create.parent, related_create.relationship.class_attribute
                    )
                    await _require_related(session, view, pk, relation_filter, created=True)
                    if related_create.inline:
                        listing = await _related_table(
                            request,
                            session,
                            view,
                            relation_filter,
                            related_create.list_url,
                            can_create=True,
                        )
                await _audit_save(session, view, obj, pk, actor_id, before, created=created)
                label = await session.run_sync(lambda _: view._safe_record_label(request, obj))
                url = (
                    related_create.parent_url
                    if related_create is not None
                    else _after_save(request, view, pk, form.get("_then"))
                )
                with CancelScope(shield=True):
                    await session.commit()
                    committed = True
            except (IntegrityError, DataError, FormError) as exc:
                await _rollback(request, session)
                if not created:
                    await session.refresh(obj)
                if related_create is not None and view.field_choices:
                    await session.refresh(related_create.parent)
                if current_change is None:
                    errors = _save_errors(exc, fields)
                else:
                    current_change.row.errors = _save_errors(exc, current_change.row.fields)
            except Exception as exc:
                await _rollback(request, session)
                if record_key is None or not concurrent_write(exc):
                    raise
                obj = await _object(
                    request,
                    session,
                    view,
                    record_key,
                    form_relations(fields),
                    record_operation="edit",
                )
                baseline = await session.run_sync(lambda _: edit_baseline(view, obj, fields))
                conflict = True
            else:
                done = Toast(
                    _("%(model)s “%(label)s” created.", model=view.name, label=label)
                    if created
                    else _("%(model)s “%(label)s” saved.", model=view.name, label=label)
                )
                if listing is not None:
                    listing.headers["HX-Trigger"] = hx_trigger(done)
                    return listing
                return admin.redirect(request, url, toast=done)
            finally:
                await files.cleanup(committed=committed)
        # Permission rules may have changed after a failed or conflicting write.
        fields = view._form_fields_for(
            request, original_fields, created=created, obj=None if created else obj
        )
        raw = {f.name: raw[f.name] for f in fields if not f.readonly and f.name in raw}
        existing_structured: dict[str, Any] = {}
        if not created:
            structured_names = [
                f.name
                for f in fields
                if isinstance(f, (CollectionField, ListField)) and not f.readonly
            ]
            if structured_names:
                existing_structured = await session.run_sync(
                    lambda _: {name: view._record_value(obj, name) for name in structured_names}
                )
        shown = await relabel(
            admin,
            request,
            session,
            [f for f in fields if not f.readonly],
            raw,
            relation_scopes=main_rel_scopes,
            existing=existing_structured,
            created=created,
        )
        readonly_fields = [f for f in fields if f.readonly]
        shown.update(
            await session.run_sync(
                lambda _: initial_values(
                    admin, view, None if created else obj, readonly_fields, request=request
                )
            )
        )
        if not created:
            for field in fields:
                if isinstance(field, FileField):
                    shown[field.name] = await session.run_sync(
                        lambda _, name=field.name: getattr(obj, name)
                    )
                    removal = f"_hx_remove.{field.name}"
                    shown[removal] = form.get(removal) == "on"
        for change in changes:
            row = change.row
            row_existing: dict[str, Any] = {}
            if row.obj is not None:
                row_structured = [
                    f.name
                    for f in row.fields
                    if isinstance(f, (CollectionField, ListField)) and not f.readonly
                ]
                if row_structured:
                    row_existing = await session.run_sync(
                        lambda _, r=row, v=change.group.view, names=row_structured: {
                            name: v._record_value(r.obj, name) for name in names
                        }
                    )
            row.values.update(
                await relabel(
                    admin,
                    request,
                    session,
                    [f for f in row.fields if not f.readonly],
                    change.raw,
                    relation_scopes=inline_rel_scopes.get(row.marker),
                    existing=row_existing,
                    created=row.pk is None,
                )
            )
            for field in row.fields:
                if isinstance(field, FileField):
                    removal = f"_hx_remove.{field.name}"
                    row.values[removal] = form.get(f"{row.marker}.{removal}") == "on"
        rendered_main = await render_choice_context(
            admin,
            request,
            session,
            view=view,
            operation="create" if created else "edit",
            fields=fields,
            specs=view.field_choices,
            order=view._choice_order,
            values=shown,
            record=None if created else obj,
            parent=related_parent,
            parent_view=related_create.parent_view if related_create is not None else None,
            parent_pk=related_create.parent_pk if related_create is not None else None,
            parent_rel=related_create.relationship.key if related_create is not None else None,
            record_pk=None if created else view.pk_of(obj),
        )
        await _populate_inline_choices(
            request, session, view, None if created else obj, shown, inlines
        )
        current_values: list[tuple[str, Any]] = []
        if conflict:
            errors = FormErrors(errors.fields, form=_edit_conflict_message())
            display_fields = [
                f
                for f in fields
                if isinstance(f, FileField)
                or (isinstance(f, (CollectionField, ListField)) and not f.readonly)
                or (isinstance(f, RelationField) and f.fk_columns)
                or (
                    isinstance(f, Field)
                    and not f.readonly
                    and field_widget(f) not in ("password", "custom")
                )
            ]
            current = await session.run_sync(
                lambda _: initial_values(admin, view, obj, display_fields, request=request)
            )
            for field in display_fields:
                value = current[field.name]
                if isinstance(field, RelationField):
                    value = ", ".join(label for _, label in value) or None
                elif isinstance(field, FileField) and value:
                    value = file_name(value)
                elif isinstance(field, (CollectionField, ListField)) and value is not None:
                    value = json.dumps(value, ensure_ascii=False)
                current_values.append((field.label, value))
        return _render_form(
            request,
            view,
            None if created else obj,
            fields,
            shown,
            errors,
            created=created,
            related_create=related_create,
            inlines=inlines,
            status_code=status.HTTP_409_CONFLICT
            if conflict
            else status.HTTP_422_UNPROCESSABLE_CONTENT,
            baseline=baseline,
            current_values=current_values,
            dynamic_choices=rendered_main.choices,
            dep_configs=rendered_main.dependencies,
            searchable_chips=rendered_main.chips,
        )

    @router.get("/{identity}/new", name="create", response_class=HTMLResponse)
    async def create_form(
        request: Request,
        identity: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> HTMLResponse:
        view = _view(admin, request, identity)
        if not view.allows_operation(request, "create"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        fields = view._form_fields_for(request, view.writable_fields, created=True)
        values = initial_values(admin, view, None, fields, request=request)
        inlines = inline_groups(admin, request, view, created=True)
        rendered_create = await render_choice_context(
            admin,
            request,
            session,
            view=view,
            operation="create",
            fields=fields,
            specs=view.field_choices,
            order=view._choice_order,
            values=values,
        )
        return _render_form(
            request,
            view,
            None,
            fields,
            values,
            FormErrors(),
            created=True,
            inlines=inlines,
            dynamic_choices=rendered_create.choices,
            dep_configs=rendered_create.dependencies,
            searchable_chips=rendered_create.chips,
        )

    @router.post("/{identity}/new")
    async def create(
        request: Request,
        identity: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> Response:
        view = _view(admin, request, identity)
        if not view.allows_operation(request, "create"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        if isinstance(session, AsyncConnection):
            return await _save_table(request, session, cast(TableView[Any], view), None)
        return await _save(
            request,
            session,
            view,
            view.model(),
            view.writable_fields,
            view.create_schema,
            created=True,
        )

    def _import_view(
        request: Request, identity: str, *, update: bool, upsert: bool
    ) -> ModelView[Any]:
        view = _view(admin, request, identity)
        if update and upsert:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
        if upsert:
            allowed = view.allows_import_upsert(request)
        elif update:
            allowed = view.allows_import_update(request)
        else:
            allowed = view.allows_import(request)
        if not allowed:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        return view

    def _render_import(
        request: Request,
        view: ModelView[Any],
        *,
        update: bool,
        upsert: bool,
        columns: Sequence[str] = (),
        rows: Sequence[CsvRow] = (),
        payload: str = "",
        source_columns: Sequence[str] = (),
        mapping: Sequence[str] = (),
        error: str = "",
    ) -> HTMLResponse:
        invalid = bool(error) or any(row.errors for row in rows)
        response = admin.render(
            request,
            "hxadmin/import.html",
            {
                "view": view,
                "columns": columns,
                "rows": rows,
                "payload": payload,
                "source_columns": source_columns,
                "mapping": mapping,
                "mapping_fields": import_fields_for(view, request, update=update, upsert=upsert),
                "error": error,
                "update": update,
                "upsert": upsert,
                "max_rows": MAX_ROWS,
            },
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT if invalid else status.HTTP_200_OK,
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.get("/{identity}/_import/template", name="import_template")
    async def import_template(
        request: Request,
        identity: str,
        update: bool = False,
        upsert: bool = False,
        format: Literal["csv", "xlsx"] = "csv",
    ) -> Response:
        view = _import_view(request, identity, update=update, upsert=upsert)
        if format not in view.import_formats:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        fields = import_fields_for(view, request, update=update, upsert=upsert)
        columns = tuple(field.name for field in fields)
        stem = "update-template" if update else "upsert-template" if upsert else "import-template"
        if format == "xlsx":
            content = await to_thread.run_sync(xlsx_bytes, view.name_plural, columns, [])
            media_type = XLSX_MEDIA_TYPE
        else:
            content = template_bytes(columns)
            media_type = CSV_MEDIA_TYPE
        return Response(
            content,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{stem}.{format}"'},
        )

    @router.get("/{identity}/_import/upload", name="import_form", response_class=HTMLResponse)
    async def import_form(
        request: Request, identity: str, update: bool = False, upsert: bool = False
    ) -> HTMLResponse:
        return _render_import(
            request,
            _import_view(request, identity, update=update, upsert=upsert),
            update=update,
            upsert=upsert,
        )

    async def _prepare_import_row(
        request: Request,
        session: Database,
        view: ModelView[Any],
        plan: ImportPlan,
        row: CsvRow,
        seen: set[str],
        seen_keys: set[tuple[Any, ...]],
        *,
        update: bool,
        upsert: bool,
        confirm: bool,
    ) -> tuple[Any, _PreparedWrite | None]:
        obj = None
        if row.errors:
            return None, None
        prevalidated = row.update is not None
        if update or upsert:
            if not prevalidated:
                validate_match(plan, row)
                if row.errors:
                    return None, None
            if upsert:
                key = tuple(row.values[name] for name in view.import_match_fields)
                if key in seen_keys:
                    raise FormError(_("This match key is already listed in the file."))
                seen_keys.add(key)
            obj = await update_target(
                request, session, view, row, seen, confirm=confirm, upsert=upsert
            )
        row.update = obj is not None
        check_import_access(request, view, obj, plan.columns, update=row.update)
        if not prevalidated:
            await validate_import_row(admin, request, session, view, plan, row, update=row.update)
        if row.errors:
            return obj, None
        fields = view.import_update_fields if row.update else view.import_fields
        submitted_fields = [field for field in fields if field.name in plan.columns]
        values = {
            field.name: row.values[field.name]
            for field in submitted_fields
            if field.name in row.values
        }
        if row.update and not confirm:
            row.current = await session.run_sync(
                lambda _, target, record: current_update_values(view, record, target), obj, row
            )
            for field in submitted_fields:
                if not view._field_visible(request, "view", field.name, obj):
                    row.current.pop(field.name, None)
                elif isinstance(field, RelationField) and row.current.get(field.name) is not None:
                    if not isinstance(session, AsyncSession):
                        raise RuntimeError("Relationship preview requires an ORM session")
                    try:
                        await resolve_relation(
                            admin, request, session, field, row.current[field.name]
                        )
                    except LookupError:
                        row.current[field.name] = "Unavailable"
        relation_scopes: dict[str, Select[Any]] | None = None
        if view.field_choices:
            resolved = await resolve_forwarded_values(
                admin,
                request,
                session,
                view=view,
                operation="import",
                fields=submitted_fields,
                specs=view.field_choices,
                order=view._choice_order,
                record=obj,
                submitted=values,
                validate_submitted=True,
            )
            if resolved.errors:
                row.errors = resolved.errors
                return obj, None
            relation_scopes = resolved.relation_scopes
        if isinstance(session, AsyncConnection):
            if not confirm:
                table_view = cast(TableView[Any], view)
                view.validate_write(
                    request,
                    view._mapped_record(obj),
                    WriteProposal(
                        values=table_view._column_values(values),
                        extra={},
                        files={},
                    ),
                )
            prepared = None
        elif confirm or _has_write_policy(view):
            prepared = await _prepare_write(
                request,
                session,
                view,
                obj,
                values,
                submitted_fields,
                relation_scopes=relation_scopes,
            )
        else:
            prepared = None
            for field in submitted_fields:
                if isinstance(field, RelationField) and field.name in values:
                    try:
                        if relation_scopes is not None and field.name in relation_scopes:
                            await _relation_value(
                                session, relation_scopes[field.name], field, values[field.name]
                            )
                        else:
                            await resolve_relation(
                                admin, request, session, field, values[field.name]
                            )
                    except LookupError:
                        row.errors.fields[field.name] = _("Unknown selection.")
        return obj, prepared

    async def _commit_import(
        request: Request,
        session: Database,
        view: ModelView[Any],
        plan: ImportPlan,
        rows: list[CsvRow],
        *,
        update: bool,
        upsert: bool,
    ) -> Response:
        actor_id = None
        if audit is not None and view.audit_fields:
            actor_id = await session.run_sync(lambda _: audit.actor_id(request.state.hxadmin_user))
        active_row: CsvRow | None = None
        committing = False
        seen: set[str] = set()
        seen_keys: set[tuple[Any, ...]] = set()
        try:
            operation = "an import" if upsert or "xlsx" in view.import_formats else "a CSV import"
            with guard_commit(session, operation=operation):
                for row in rows:
                    active_row = row
                    obj, prepared = await _prepare_import_row(
                        request,
                        session,
                        view,
                        plan,
                        row,
                        seen,
                        seen_keys,
                        update=update,
                        upsert=upsert,
                        confirm=True,
                    )
                    if row.errors:
                        raise FormError(
                            _("Correct the highlighted rows and upload the file again.")
                        )
                    created = obj is None
                    if isinstance(session, AsyncConnection):
                        fields = view.import_fields if created else view.import_update_fields
                        values = {
                            field.name: row.values[field.name]
                            for field in fields
                            if field.name in row.values
                        }
                        try:
                            saved = await _write_table(
                                request, session, cast(TableView[Any], view), obj, values
                            )
                        except StarletteHTTPException as exc:
                            if exc.status_code not in (403, 404):
                                raise
                            raise FormError(_("No accessible record matches this row.")) from exc
                        if upsert and created:
                            seen.add(view.pk_of(saved))
                        continue
                    before: Snapshot = {}
                    if created:
                        obj = view.model()
                    elif actor_id is not None:
                        before = await session.run_sync(
                            lambda _, target: snapshot(target, view.audit_fields), obj
                        )
                    if prepared is None:
                        raise RuntimeError("Import assignments were not prepared")
                    prepared.assignments.apply(obj)
                    if created:
                        session.add(obj)
                    transaction = session.get_transaction()
                    await view.on_save(request, session, obj, created=created)
                    if session.get_transaction() is not transaction:
                        raise RuntimeError("Leave transaction control for imports to hxadmin")
                    await session.flush()
                    pk = view.pk_of(obj)
                    if upsert and created:
                        seen.add(pk)
                    await _audit_save(session, view, obj, pk, actor_id, before, created=created)
            committing = True
            await session.commit()
        except (IntegrityError, DataError, FormError) as exc:
            await _rollback(request, session)
            errors = _save_errors(exc, view.writable_fields)
            message = _("No records were updated.") if update else _("No records were imported.")
            if active_row is not None and not committing:
                if not active_row.errors:
                    active_row.errors = errors
            elif errors.form:
                message = errors.form
            return _render_import(
                request,
                view,
                update=update,
                upsert=upsert,
                columns=plan.columns,
                rows=rows,
                error=message,
            )
        except Exception:
            await _rollback(request, session)
            raise
        count = len(rows)
        message = (
            ngettext("Updated %(num)s record.", "Updated %(num)s records.", count, num=count)
            if update
            else ngettext("Imported %(num)s record.", "Imported %(num)s records.", count, num=count)
        )
        return admin.redirect(
            request, admin.url(request, f"/{view.identity}/"), toast=Toast(message)
        )

    async def _handle_import(
        request: Request,
        identity: str,
        session: Database,
        *,
        confirm: bool,
        update: bool,
        upsert: bool,
        mapping_step: bool = False,
    ) -> Response:
        view = _import_view(request, identity, update=update, upsert=upsert)
        try:
            upload = await import_payload(request, encoded=confirm or mapping_step)
            if upload.format not in view.import_formats:
                raise CsvImportError(_("This file format is not enabled for this view."))
            source_columns, source_rows = await to_thread.run_sync(
                read_dataset, upload.data, upload.format
            )
        except CsvImportError as exc:
            return _render_import(request, view, update=update, upsert=upsert, error=str(exc))
        payload = b64encode(upload.data).decode("ascii")
        if upload.map_columns and not (confirm or mapping_step):
            if len(source_columns) > MAX_COLUMNS:
                return _render_import(
                    request,
                    view,
                    update=update,
                    upsert=upsert,
                    error=_("Map up to %(limit)s columns at a time.", limit=MAX_COLUMNS),
                )
            names = {f.name for f in import_fields_for(view, request, update=update, upsert=upsert)}
            mapping = [column if column in names else "" for column in source_columns]
            return _render_import(
                request,
                view,
                update=update,
                upsert=upsert,
                source_columns=source_columns,
                mapping=mapping,
                payload=payload,
            )
        try:
            if mapping_step and upload.mapping is None:
                raise CsvImportError(_("Map each uploaded column to a field or ignore it."))
            columns, rows = mapped_rows(source_columns, source_rows, upload.mapping)
            plan = plan_import(view, request, columns, update=update, upsert=upsert)
            if not rows:
                raise CsvImportError(_("Add at least one record below the header."))
        except CsvImportError as exc:
            return _render_import(
                request,
                view,
                update=update,
                upsert=upsert,
                error=str(exc),
                source_columns=source_columns if mapping_step else (),
                mapping=upload.mapping or (),
                payload=payload if mapping_step else "",
            )
        if not upsert and not set(columns).intersection(view.import_lookups):
            for row in rows:
                if not row.errors:
                    await validate_import_row(
                        admin, request, session, view, plan, row, update=update
                    )
                    row.update = update
        if confirm:
            if any(row.errors for row in rows):
                return _render_import(
                    request, view, update=update, upsert=upsert, columns=columns, rows=rows
                )
            return await _commit_import(
                request, session, view, plan, rows, update=update, upsert=upsert
            )
        seen: set[str] = set()
        seen_keys: set[tuple[Any, ...]] = set()
        for row in rows:
            try:
                await _prepare_import_row(
                    request,
                    session,
                    view,
                    plan,
                    row,
                    seen,
                    seen_keys,
                    update=update,
                    upsert=upsert,
                    confirm=False,
                )
            except FormError as exc:
                row.errors = _save_errors(exc, plan.fields)
        return _render_import(
            request,
            view,
            update=update,
            upsert=upsert,
            columns=columns,
            rows=rows,
            payload="" if any(row.errors for row in rows) else payload,
            mapping=upload.mapping or (),
        )

    @router.post("/{identity}/_import/upload", name="import_preview")
    async def import_preview(
        request: Request,
        identity: str,
        session: Annotated[Database, Depends(admin.current_database)],
        update: bool = False,
        upsert: bool = False,
    ) -> Response:
        return await _handle_import(
            request, identity, session, confirm=False, update=update, upsert=upsert
        )

    @router.post("/{identity}/_import/map", name="import_mapping")
    async def import_mapping(
        request: Request,
        identity: str,
        session: Annotated[Database, Depends(admin.current_database)],
        update: bool = False,
        upsert: bool = False,
    ) -> Response:
        return await _handle_import(
            request,
            identity,
            session,
            confirm=False,
            update=update,
            upsert=upsert,
            mapping_step=True,
        )

    @router.post("/{identity}/_import/confirm", name="import_confirm")
    async def import_confirm(
        request: Request,
        identity: str,
        session: Annotated[Database, Depends(admin.current_database)],
        update: bool = False,
        upsert: bool = False,
    ) -> Response:
        return await _handle_import(
            request, identity, session, confirm=True, update=update, upsert=upsert
        )

    def _related_field(request: Request, view: ModelView[Any], rel: str) -> RelationField:
        if not view.allows_operation(request, "view"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        field = next((f for f in view.detail_fields if f.name == rel), None)
        if not isinstance(field, RelationField) or not field.multiple:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        return field

    async def _related_table(
        request: Request,
        session: AsyncSession,
        target: ModelView[Any],
        relation_filter: ColumnElement[bool],
        base_url: str,
        *,
        can_create: bool,
    ) -> HTMLResponse:
        stmt = target.get_query(request).where(relation_filter)
        params = parse_list_params(request, target)
        result = await run_list(
            session, target, stmt, params, relation_scope=partial(admin.relation_scope, request)
        )
        return admin.render(
            request,
            "hxadmin/list/_table.html",
            {
                "view": target,
                "result": result,
                "base_url": base_url,
                "push_url": False,
                "related_create_url": f"{base_url}/new" if can_create else None,
            },
        )

    @router.get("/{identity}/_related/{pk}/{rel}", name="related", response_class=HTMLResponse)
    async def related(
        request: Request,
        identity: str,
        pk: str,
        rel: str,
        session: Annotated[AsyncSession, Depends(admin.current_session)],
    ) -> HTMLResponse:
        view = _view(admin, request, identity)
        field = _related_field(request, view, rel)
        obj = await _object(request, session, view, pk)
        if not view._field_visible(request, "view", rel, obj):
            raise HTTPException(status.HTTP_403_FORBIDDEN)
        base_url = admin.url(request, f"/{view.identity}/_related/{pk}/{rel}")
        relation_filter = with_parent(obj, getattr(view.model, rel))
        target = admin.view_for(field.target)
        if target is None:
            stmt = select(field.target).where(relation_filter)
            rows = (await session.scalars(stmt.limit(100))).all()
            return admin.render(request, "hxadmin/detail/_related_plain.html", {"rows": rows})
        if not target.is_accessible(request):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        return await _related_table(
            request,
            session,
            target,
            relation_filter,
            base_url,
            can_create=rel in view.related_create
            and target.allows_operation(request, "create")
            and view._field_visible(request, "view", rel, obj)
            and view._field_editable(request, "edit", rel, obj)
            and allows_parent_binding(
                target, request, inspect(view.model, raiseerr=True).relationships[rel]
            ),
        )

    @router.get("/{identity}/_related/{pk}/{rel}/new", response_class=HTMLResponse)
    @router.post("/{identity}/_related/{pk}/{rel}/new")
    async def create_related(
        request: Request,
        identity: str,
        pk: str,
        rel: str,
        session: Annotated[AsyncSession, Depends(admin.current_session)],
    ) -> Response:
        view = _view(admin, request, identity)
        field = _related_field(request, view, rel)
        target = admin.view_for(field.target)
        if rel not in view.related_create or target is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        if not target.is_accessible(request) or not target.allows_operation(request, "create"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        parent = await _object(
            request,
            session,
            view,
            pk,
            lock_fields=request.method == "POST" and view._dynamic_field_permissions,
        )
        if not view._field_visible(request, "view", rel, parent) or not view._field_editable(
            request, "edit", rel, parent
        ):
            raise HTTPException(status.HTTP_403_FORBIDDEN)
        relationship = inspect(view.model, raiseerr=True).relationships[rel]
        if not allows_parent_binding(target, request, relationship):
            raise HTTPException(status.HTTP_403_FORBIDDEN)
        fields = related_form_fields(target.writable_fields, relationship)
        context = _RelatedCreate(
            parent,
            view,
            pk,
            relationship,
            admin.url(request, f"/{identity}/_related/{pk}/{rel}"),
            admin.url(request, f"/{identity}/{pk}?{urlencode({'tab': rel})}"),
            _is_htmx(request)
            and unquote(request.headers.get("HX-Target", "").removeprefix("div#"))
            == f"related-panel-{rel}",
        )
        if request.method == "GET":
            fields = target._form_fields_for(request, fields, created=True)
            values = initial_values(admin, target, None, fields, request=request)
            rendered_rel = await render_choice_context(
                admin,
                request,
                session,
                view=target,
                operation="create",
                fields=fields,
                specs=target.field_choices,
                order=target._choice_order,
                values=values,
                parent=WriteParent(rel, parent, {}),
                parent_view=view,
                parent_pk=pk,
                parent_rel=rel,
            )
            return _render_form(
                request,
                target,
                None,
                fields,
                values,
                FormErrors(),
                created=True,
                related_create=context,
                dynamic_choices=rendered_rel.choices,
                dep_configs=rendered_rel.dependencies,
                searchable_chips=rendered_rel.chips,
            )
        return await _save(
            request,
            session,
            target,
            target.model(),
            fields,
            build_schema(target.model, fields),
            created=True,
            related_create=context,
        )

    @router.get("/{identity}/_inline/{rel}/new", response_class=HTMLResponse)
    async def new_inline_row(
        request: Request,
        identity: str,
        rel: str,
        session: Annotated[AsyncSession, Depends(admin.current_session)],
    ) -> HTMLResponse:
        view = _view(admin, request, identity)
        if rel not in view.form_inlines:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        record_pk = request.query_params.get("record_pk")
        parent = None
        if record_pk is not None:
            if not view.allows_operation(request, "edit"):
                raise HTTPException(status.HTTP_403_FORBIDDEN)
            parent = await _object(request, session, view, record_pk, record_operation="edit")
        elif view._field_has_rule(rel) and not view.allows_operation(request, "create"):
            raise HTTPException(status.HTTP_403_FORBIDDEN)
        group = inline_group(admin, request, view, rel, parent=parent)
        if (
            group is None
            or not group.can_create
            or not (
                view.allows_operation(request, "create") or view.allows_operation(request, "edit")
            )
        ):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        row = group.new_row(admin)
        if group.view.field_choices:
            try:
                parent_raw_forwarded = parse_forward_param(
                    request.query_params.get("parent_forward")
                )
            except ValueError as exc:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
            rendered_inline = await render_choice_context(
                admin,
                request,
                session,
                view=group.view,
                operation="create",
                fields=row.fields,
                specs=group.view.field_choices,
                order=group.view._choice_order,
                values=row.values,
                parent=WriteParent(rel, parent, {}),
                parent_view=view,
                parent_raw_forwarded=parent_raw_forwarded if parent_raw_forwarded else None,
                parent_pk=group.parent_pk,
                parent_rel=rel,
            )
            row.dynamic_choices = rendered_inline.choices
            row.dep_configs = rendered_inline.dependencies
            row.searchable_chips = rendered_inline.chips
        response = admin.render(
            request,
            "hxadmin/form/_inline_row.html",
            {"group": group, "row": row, "focus_new": True},
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.get("/{identity}/_history/{pk}", name="history", response_class=HTMLResponse)
    async def history(
        request: Request,
        identity: str,
        pk: str,
        session: Annotated[Database, Depends(admin.current_database)],
        before: Annotated[int | None, Query(gt=0, le=INT64_MAX)] = None,
    ) -> HTMLResponse:
        view = _view(admin, request, identity)
        if not view.allows_operation(request, "view") or not view.is_history_allowed(request):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        if audit is None or not view.audit_fields:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        obj = await _object(request, session, view, pk)
        key = view.pk_of(obj)
        entries = await audit.history(session, view.identity, key, before=before)
        url = admin.url(request, f"/{identity}/_history/{key}")
        next_url = (
            f"{url}?before={entries[HISTORY_PAGE_SIZE - 1]['id']}"
            if len(entries) > HISTORY_PAGE_SIZE
            else None
        )
        return admin.render(
            request,
            "hxadmin/detail/_history.html",
            {
                "entries": entries[:HISTORY_PAGE_SIZE],
                "next_url": next_url,
                "view": view,
                "history_fields": [
                    name
                    for name in view.audit_fields
                    if view._field_visible(request, "view", name, obj)
                ],
                "reversible_ids": await session.run_sync(
                    lambda _: {
                        entry.id
                        for entry in entries[:HISTORY_PAGE_SIZE]
                        if reversal_values(request, view, obj, entry) is not None
                    }
                )
                if view.can_reverse
                else set(),
            },
        )

    async def _resolve_parent_context(
        request: Request,
        session: Database,
        view: ModelView[Any],
    ) -> tuple[
        WriteParent | None,
        ModelView[Any] | None,
        dict[str, Any] | None,
        RelationshipProperty[Any] | None,
    ]:
        parent_identity = request.query_params.get("parent_identity")
        parent_rel = request.query_params.get("parent_rel")
        parent_pk = request.query_params.get("parent_pk")
        raw_parent_fwd = request.query_params.get("parent_forward")
        if not parent_identity and not parent_rel:
            return None, None, None, None
        if not parent_identity or not parent_rel or not isinstance(session, AsyncSession):
            raise HTTPException(status.HTTP_400_BAD_REQUEST)
        parent_view = _view(admin, request, parent_identity)
        in_inlines = parent_rel in parent_view.form_inlines
        in_related = parent_rel in parent_view.related_create
        if not (in_inlines or in_related):
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        relationship = inspect(parent_view.model, raiseerr=True).relationships.get(parent_rel)
        if relationship is None or relationship.mapper.class_ is not view.model:
            raise HTTPException(status.HTTP_400_BAD_REQUEST)
        parent_obj = None
        if parent_pk is not None:
            if in_inlines and parent_view.allows_operation(request, "edit"):
                parent_obj = await _object(
                    request,
                    session,
                    parent_view,
                    parent_pk,
                    form_relations(parent_view.edit_fields),
                    record_operation="edit",
                )
                if not parent_view._field_editable(request, "edit", parent_rel, parent_obj):
                    raise HTTPException(status.HTTP_403_FORBIDDEN)
            elif in_related and parent_view.allows_operation(request, "view"):
                parent_obj = await _object(request, session, parent_view, parent_pk)
                if not parent_view._field_visible(
                    request, "view", parent_rel, parent_obj
                ) or not parent_view._field_editable(request, "edit", parent_rel, parent_obj):
                    raise HTTPException(status.HTTP_403_FORBIDDEN)
            else:
                raise HTTPException(status.HTTP_403_FORBIDDEN)
        else:
            if (
                not in_inlines
                or not parent_view.allows_operation(request, "create")
                or not parent_view._field_editable(request, "create", parent_rel)
            ):
                raise HTTPException(status.HTTP_403_FORBIDDEN)
        try:
            parent_fwd = parse_forward_param(raw_parent_fwd)
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
        return (
            WriteParent(parent_rel, parent_obj, {}),
            parent_view,
            parent_fwd if raw_parent_fwd is not None else None,
            relationship,
        )

    async def _resolve_field_choice_request(
        request: Request,
        identity: str,
        field: str,
        session: Database,
        *,
        require_searchable: bool = False,
    ) -> tuple[
        ModelView[Any],
        FormControl,
        ChoiceContext[Any],
        FieldChoices[Any] | RelationChoices[Any] | None,
    ]:
        view = _view(admin, request, identity)
        if not (view.allows_operation(request, "create") or view.allows_operation(request, "edit")):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        control = next((f for f in view.writable_fields if f.name == field), None)
        if control is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        spec = view.field_choices.get(field)
        if require_searchable:
            if not isinstance(control, RelationField) and not (
                isinstance(spec, FieldChoices) and spec.searchable
            ):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        elif spec is None and not isinstance(control, RelationField):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

        record_pk = request.query_params.get("record_pk")
        obj = None
        if record_pk is None:
            if (
                view._field_has_rule(field) and not view.allows_operation(request, "create")
            ) or not view._field_editable(request, "create", field):
                raise HTTPException(status.HTTP_403_FORBIDDEN)
            operation: Literal["create", "edit"] = "create"
            base_fields: Sequence[FormControl] = view.writable_fields
        else:
            if not view.allows_operation(request, "edit"):
                raise HTTPException(status.HTTP_403_FORBIDDEN)
            obj = await _object(
                request,
                session,
                view,
                record_pk,
                form_relations(view.edit_fields) if isinstance(session, AsyncSession) else (),
                record_operation="edit",
            )
            if not view._field_editable(request, "edit", field, obj):
                raise HTTPException(status.HTTP_403_FORBIDDEN)
            operation = "edit"
            base_fields = view.edit_fields

        parent, parent_view, parent_fwd, parent_rel_prop = await _resolve_parent_context(
            request, session, view
        )
        if parent_rel_prop is not None:
            base_fields = related_form_fields(base_fields, parent_rel_prop)
        active_fields = view._form_fields_for(
            request, base_fields, created=operation == "create", obj=obj
        )
        if not any(f.name == field and not f.readonly for f in active_fields):
            raise HTTPException(status.HTTP_403_FORBIDDEN)

        try:
            raw_forward = parse_forward_param(request.query_params.get("forward"))
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None

        q = request.query_params.get("q", "").strip()[:200]
        forwarded: dict[str, Any] = {}
        if spec is not None:
            resolved_req = await resolve_forwarded_values(
                admin,
                request,
                session,
                view=view,
                operation=operation,
                fields=active_fields,
                specs=view.field_choices,
                order=view._choice_order,
                record=obj,
                raw_forwarded=raw_forward,
                parent=parent,
                parent_view=parent_view,
                parent_raw_forwarded=parent_fwd,
                validate_submitted=False,
            )
            forwarded = await build_forwarded_for_spec(
                spec, available=resolved_req.values, parent_values=resolved_req.parent_values
            )
        ctx = ChoiceContext(
            request=request,
            database=session,
            operation=operation,
            record=view._mapped_record(obj) if obj is not None else None,
            forwarded=forwarded,
            parent=parent,
            search=q,
        )
        return view, control, ctx, spec

    async def _resolve_action_choice_request(
        request: Request,
        identity: str,
        action_name: str,
        field: str,
        session: Database,
        *,
        require_searchable: bool = False,
    ) -> tuple[
        ModelView[Any],
        Action,
        ExtraField | RelationField,
        ChoiceContext[Any],
        FieldChoices[Any] | RelationChoices[Any] | None,
    ]:
        view = _view(admin, request, identity)
        declared = view.actions.get(action_name)
        if declared is None or not declared.fields:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        if not view.is_action_allowed(request, action_name):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        control = next((f for f in declared.fields if f.name == field), None)
        if not isinstance(control, (ExtraField, RelationField)):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        spec = declared.field_choices.get(field)
        if require_searchable:
            if not isinstance(control, RelationField) and not (
                isinstance(spec, FieldChoices) and spec.searchable
            ):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        elif spec is None and not isinstance(control, RelationField):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        obj = None
        if not declared.bulk:
            record_pk = request.query_params.get("record_pk")
            if record_pk is None:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
            obj = await _object(request, session, view, record_pk)
            if not view._record_action_allowed(request, action_name, obj):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        try:
            raw_forward = parse_forward_param(request.query_params.get("forward"))
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
        q = request.query_params.get("q", "").strip()[:200]
        forwarded: dict[str, Any] = {}
        if spec is not None:
            resolved_act_req = await resolve_forwarded_values(
                admin,
                request,
                session,
                view=view,
                operation="action",
                fields=declared.fields,
                specs=declared.field_choices,
                order=declared.choice_order,
                record=obj,
                raw_forwarded=raw_forward,
                validate_submitted=False,
            )
            forwarded = await build_forwarded_for_spec(
                spec,
                available=resolved_act_req.values,
                parent_values=resolved_act_req.parent_values,
            )
        ctx = ChoiceContext(
            request=request,
            database=session,
            operation="action",
            record=view._mapped_record(obj) if obj is not None else None,
            forwarded=forwarded,
            search=q,
        )
        return view, declared, control, ctx, spec

    async def _lookup_options_html(
        request: Request,
        session: Database,
        control: FormControl,
        ctx: ChoiceContext[Any],
        spec: FieldChoices[Any] | RelationChoices[Any] | None,
    ) -> HTMLResponse:
        q = ctx.search
        if isinstance(control, RelationField):
            if not isinstance(session, AsyncSession):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
            target = admin.view_for(control.target)
            if target is not None and not target.is_accessible(request):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
            try:
                stmt = await scoped_relation_query(
                    admin,
                    request,
                    control,
                    spec if isinstance(spec, RelationChoices) else None,
                    ctx,
                )
            except LookupError:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN) from None
            pk_columns = cast(Mapper[Any], inspect(control.target)).primary_key
            if target is not None:
                stmt = apply_search(
                    stmt,
                    target,
                    q,
                    relation_scope=partial(admin.relation_scope, request),
                )
            stmt = stmt.order_by(*pk_columns)
            if q and (target is None or not target._search_names):
                rows = await _display_matches(request, session, stmt, q)
            else:
                rows = (await session.scalars(stmt.limit(LOOKUP_LIMIT))).all()
            options = [
                (pk_string_for(control.target, row), admin._display_for(row, request))
                for row in rows
            ]
        elif isinstance(spec, FieldChoices) and spec.searchable:
            options = await search_field_choices(spec, ctx, limit=LOOKUP_LIMIT)
        else:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        response = admin.render(request, "hxadmin/form/_options.html", {"options": options, "q": q})
        response.headers["Cache-Control"] = "private, no-store"
        return response

    async def _field_options_json(
        request: Request,
        session: Database,
        control: FormControl,
        ctx: ChoiceContext[Any],
        spec: FieldChoices[Any] | RelationChoices[Any] | None,
    ) -> JSONResponse:
        selected = [v for v in request.query_params.getlist("selected") if v != ""]
        if isinstance(control, RelationField):
            if not isinstance(session, AsyncSession):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
            target = admin.view_for(control.target)
            if target is not None and not target.is_accessible(request):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
            try:
                stmt = await scoped_relation_query(
                    admin,
                    request,
                    control,
                    spec if isinstance(spec, RelationChoices) else None,
                    ctx,
                )
            except LookupError:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN) from None
            rows = (
                await fetch_by_pks(session, control.target, selected, stmt=stmt) if selected else []
            )
            valid_selected = [
                [pk_string_for(control.target, row), admin._display_for(row, request)]
                for row in rows
            ]
            return JSONResponse(
                {"options": [], "valid_selected": valid_selected},
                headers={"Cache-Control": "private, no-store"},
            )
        if isinstance(spec, FieldChoices):
            if spec.searchable:
                valid = await resolve_searchable_labels(spec, ctx, selected)
                return JSONResponse(
                    {"options": [], "valid_selected": [[k, label] for k, label in valid]},
                    headers={"Cache-Control": "private, no-store"},
                )
            options = await resolve_field_choices(spec, ctx)
            allowed = dict(options)
            valid_selected = [[k, allowed[k]] for k in selected if k in allowed]
            return JSONResponse(
                {
                    "options": [[k, label] for k, label in options],
                    "valid_selected": valid_selected,
                },
                headers={"Cache-Control": "private, no-store"},
            )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    @router.get("/{identity}/_lookup/{field}", name="lookup", response_class=HTMLResponse)
    async def lookup(
        request: Request,
        identity: str,
        field: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> HTMLResponse:
        _view_obj, control, ctx, spec = await _resolve_field_choice_request(
            request, identity, field, session, require_searchable=True
        )
        return await _lookup_options_html(request, session, control, ctx, spec)

    @router.get("/{identity}/_field-options/{field}", name="field_options")
    async def field_options(
        request: Request,
        identity: str,
        field: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> JSONResponse:
        _view_obj, control, ctx, spec = await _resolve_field_choice_request(
            request, identity, field, session, require_searchable=False
        )
        return await _field_options_json(request, session, control, ctx, spec)

    @router.get(
        "/{identity}/_action-lookup/{action_name}/{field}",
        name="action_lookup",
        response_class=HTMLResponse,
    )
    async def action_lookup(
        request: Request,
        identity: str,
        action_name: str,
        field: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> HTMLResponse:
        _view_obj, _declared, control, ctx, spec = await _resolve_action_choice_request(
            request, identity, action_name, field, session, require_searchable=True
        )
        return await _lookup_options_html(request, session, control, ctx, spec)

    @router.get("/{identity}/_action-options/{action_name}/{field}", name="action_options")
    async def action_options(
        request: Request,
        identity: str,
        action_name: str,
        field: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> JSONResponse:
        _view_obj, _declared, control, ctx, spec = await _resolve_action_choice_request(
            request, identity, action_name, field, session, require_searchable=False
        )
        return await _field_options_json(request, session, control, ctx, spec)

    @router.get("/{identity}/_export/{fmt}", name="export")
    async def export(
        request: Request,
        identity: str,
        fmt: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> Response:
        view = _view(admin, request, identity)
        if fmt not in view.export_formats:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        if not view.allows_operation(request, "export"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        stmt = with_relations(view.get_query(request), view._source, view.export_fields)
        pks = list(dict.fromkeys(request.query_params.getlist("pks")))
        if pks:
            rows = await view_rows_by_key(session, view, stmt, pks)
            return await export_response(admin, view, fmt, rows, request=request)
        saved = await _personal_views(request, session, view.identity)
        params, _filters = _main_list_params(request, view, saved=saved)
        stmt = list_statement(
            view,
            stmt,
            params,
            request=request,
            relation_scope=partial(admin.relation_scope, request),
        )
        limit = view.export_max_rows
        if limit is not None and await count_rows(session, stmt) > limit:
            list_url = admin.url(request, f"/{view.identity}/")
            query = request.url.query
            too_many = Toast(
                _(
                    "Export is limited to %(limit)s rows; narrow the search or filters.",
                    limit=f"{limit:,}",
                ),
                "warning",
            )
            return admin.redirect(
                request, f"{list_url}?{query}" if query else list_url, toast=too_many
            )
        response = await export_response(
            admin, view, fmt, await view_rows(session, view, stmt), request=request
        )
        if saved is not None:
            response.headers["Cache-Control"] = "private, no-store"
        return response

    async def _action_rows(
        request: Request,
        session: Database,
        view: ModelView[Any],
        declared: Action,
        stmt: Select[Any],
        keys: Sequence[str],
        *,
        lock: bool,
    ) -> list[Any]:
        if lock and declared.all_matching and isinstance(session, AsyncSession):
            stmt = stmt.execution_options(populate_existing=True)
        if lock and declared.audit and isinstance(session, AsyncConnection) and keys:
            table = cast(TableView[Any], view).table
            stmt = await lock_edit_query(
                session, table, stmt.order_by(None).order_by(*table.primary_key)
            )
        rows = await view_rows_by_key(session, view, stmt, keys)
        if any(not view._record_action_allowed(request, declared.name, row) for row in rows):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        return rows

    async def _action_batches(
        request: Request,
        session: Database,
        view: ModelView[Any],
        declared: Action,
        stmt: Select[Any],
        keys: TextIO,
    ) -> AsyncGenerator[Sequence[Any]]:
        for lines in batched(keys, BULK_BATCH_SIZE, strict=False):
            rows = await _action_rows(
                request,
                session,
                view,
                declared,
                stmt,
                [json.loads(line) for line in lines],
                lock=True,
            )
            if rows:
                async with _audit_action(request, session, view, declared, rows):
                    yield [view._mapped_record(row) for row in rows]
                if isinstance(session, AsyncSession):
                    await session.flush()

    def _empty_action(request: Request, view: ModelView[Any]) -> Response:
        empty = Toast(_("No rows selected."), "warning")
        if _is_htmx(request):
            return _toast_only(400, empty)
        list_url = admin.url(request, f"/{view.identity}/")
        return admin.redirect(request, _list_return_url(request, list_url), toast=empty)

    @router.api_route("/{identity}/action/{name}", methods=["GET", "POST"], name="bulk_action")
    async def bulk_action(
        request: Request,
        identity: str,
        name: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> Response:
        view = _view(admin, request, identity)
        declared = _declared(view, name, request, bulk=True)
        data = await _action_input(request)
        opening = bool(declared.fields) and data.get("_action_form") == "1"
        pks = list(dict.fromkeys(v for v in data.getlist("pks") if isinstance(v, str)))
        stmt = view.get_query(request)
        all_matching = data.get("_all_matching") == "1"
        if not declared.all_matching:
            if all_matching:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
            objs = await _action_rows(request, session, view, declared, stmt, pks, lock=not opening)
            if not objs:
                return _empty_action(request, view)
            return await _run_action(request, session, view, declared, objs, None, data)

        query = None
        # Capture membership before the handler changes any fields used in the list filter.
        with TemporaryFile(mode="w+t", encoding="utf-8") as keys:
            if all_matching:
                raw = data.get("_list")
                if not isinstance(raw, str):
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
                query = QueryParams(raw)
                saved = await _personal_views(request, session, identity)
                params, _filters = _main_list_params(request, view, query, saved)
                matching = list_statement(
                    view,
                    stmt,
                    params,
                    request=request,
                    relation_scope=partial(admin.relation_scope, request),
                )
                matching_keys = iter_view_keys(session, view, matching, BULK_BATCH_SIZE)
                async with aclosing(matching_keys) as key_stream:
                    async for key in key_stream:
                        keys.write(json.dumps(key) + "\n")
            else:
                for key in pks:
                    keys.write(json.dumps(key) + "\n")
            keys.seek(0)
            count = 0
            for lines in batched(keys, BULK_BATCH_SIZE, strict=False):
                rows = await _action_rows(
                    request,
                    session,
                    view,
                    declared,
                    stmt,
                    [json.loads(line) for line in lines],
                    lock=False,
                )
                count += len(rows)
            if not count:
                return _empty_action(request, view)
            keys.seek(0)
            batches = _action_batches(request, session, view, declared, stmt, keys)
            return await _run_action(
                request,
                session,
                view,
                declared,
                batches,
                None,
                data,
                list_query=query,
                matching_count=count if all_matching else None,
            )

    @router.api_route("/{identity}/{pk}/action/{name}", methods=["GET", "POST"], name="row_action")
    async def row_action(
        request: Request,
        identity: str,
        pk: str,
        name: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> Response:
        view = _view(admin, request, identity)
        declared = _declared(view, name, request, bulk=False)
        data = await _action_input(request)
        opening = bool(declared.fields) and data.get("_action_form") == "1"
        obj = await _object(
            request,
            session,
            view,
            pk,
            lock=not opening and declared.audit and isinstance(session, AsyncConnection),
        )
        if not view._record_action_allowed(request, name, obj):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        from_detail = view.allows_operation(request, "view") and data.get("_from") != "list"
        return await _run_action(
            request, session, view, declared, obj, pk if from_detail else None, data
        )

    @router.get("/{identity}/{pk}/edit", name="edit", response_class=HTMLResponse)
    async def edit_form(
        request: Request,
        identity: str,
        pk: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> HTMLResponse:
        view = _view(admin, request, identity)
        if not view.allows_operation(request, "edit"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        fields = view.edit_fields
        obj = await _object(
            request, session, view, pk, form_relations(fields), record_operation="edit"
        )
        fields = view._form_fields_for(request, fields, created=False, obj=obj)
        values = initial_values(admin, view, obj, fields, request=request)
        baseline = None
        if isinstance(session, AsyncSession):
            inlines = await load_inlines(admin, request, session, view, obj)
            if view.prevent_stale_writes:
                baseline = await session.run_sync(lambda _: edit_baseline(view, obj, fields))
        else:
            inlines = []
            if view.prevent_stale_writes:
                baseline = edit_baseline(view, obj, fields)
        rendered_edit = await render_choice_context(
            admin,
            request,
            session,
            view=view,
            operation="edit",
            fields=fields,
            specs=view.field_choices,
            order=view._choice_order,
            values=values,
            record=obj,
            record_pk=view.pk_of(obj),
        )
        await _populate_inline_choices(request, session, view, obj, values, inlines)
        return _render_form(
            request,
            view,
            obj,
            fields,
            values,
            FormErrors(),
            created=False,
            inlines=inlines,
            baseline=baseline,
            dynamic_choices=rendered_edit.choices,
            dep_configs=rendered_edit.dependencies,
            searchable_chips=rendered_edit.chips,
        )

    @router.get("/{identity}/{pk}/_file/{name}", name="download_file")
    async def download_file(
        request: Request,
        identity: str,
        pk: str,
        name: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> Response:
        view = _view(admin, request, identity)
        if not view.allows_operation(request, "edit"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        field = next(
            (f for f in view.edit_fields if isinstance(f, FileField) and f.name == name), None
        )
        if field is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        obj = await _object(request, session, view, pk, record_operation="edit")
        if not view._field_visible(request, "edit", name, obj):
            raise HTTPException(status.HTTP_403_FORBIDDEN)
        key = await session.run_sync(lambda _: view._record_value(obj, field.name))
        if not key:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        try:
            content = await field.storage.read(key)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) from exc
        filename = quote(file_name(key), safe="")
        return Response(
            content,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.post("/{identity}/{pk}/edit")
    async def edit(
        request: Request,
        identity: str,
        pk: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> Response:
        view = _view(admin, request, identity)
        if not view.allows_operation(request, "edit"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        if isinstance(session, AsyncConnection):
            return await _save_table(request, session, cast(TableView[Any], view), pk)
        fields = view.edit_fields
        if view.prevent_stale_writes:
            async with read_model_form(request) as form:
                obj, conflict = await _edit_target(
                    request, session, view, pk, form_relations(fields)
                )
                return await _save_form(
                    request,
                    session,
                    view,
                    obj,
                    fields,
                    view.edit_schema,
                    form,
                    created=False,
                    related_create=None,
                    conflict=conflict,
                )
        obj = await _object(
            request, session, view, pk, form_relations(fields), record_operation="edit"
        )
        return await _save(request, session, view, obj, fields, view.edit_schema, created=False)

    @router.api_route("/{identity}/{pk}/_edit/{name}", methods=["GET", "POST"])
    async def list_edit(
        request: Request,
        identity: str,
        pk: str,
        name: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> Response:
        view = _view(admin, request, identity)
        if not view.allows_operation(request, "edit"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        if name not in view.list_edit_fields:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        field, schema = view.list_edit_fields[name]
        fields = (field,)
        form = FormData()
        conflict = False
        edit_rels = (
            form_relations(view.edit_fields)
            if isinstance(session, AsyncSession) and view.field_choices
            else ()
        )
        if request.method == "POST" and view.prevent_stale_writes:
            async with request.form() as form:
                obj, conflict = await _edit_target(request, session, view, pk, edit_rels)
        else:
            obj = await _object(request, session, view, pk, edit_rels, record_operation="edit")
            if request.method == "POST":
                async with request.form() as payload:
                    form = payload
        if not view._field_visible(request, "view", name, obj) or not view._field_editable(
            request, "edit", name, obj
        ):
            raise HTTPException(status.HTTP_403_FORBIDDEN)
        pk = view.pk_of(obj)
        baseline = (
            await session.run_sync(lambda _: edit_baseline(view, obj, fields))
            if view.prevent_stale_writes
            else None
        )
        query = str(request.query_params)
        suffix = f"?{query}" if query else ""
        list_url = admin.url(request, f"/{view.identity}/") + suffix
        action_url = admin.url(request, f"/{view.identity}/{pk}/_edit/{name}") + suffix
        if request.method == "GET":
            if not _is_htmx(request):
                target = admin.url(request, f"/{view.identity}/{pk}/edit")
                if request.query_params.get("preset"):
                    target += _list_suffix(query)
                return admin.redirect(request, target)
            value = await session.run_sync(
                lambda _: initial_values(admin, view, obj, fields, request=request)[name]
            )
            errors = FormErrors()
        else:
            submitted = form.getlist("value")
            if baseline is not None:
                conflict = conflict or not baseline_matches(form, baseline)
            if len(submitted) == 1 and isinstance(submitted[0], str):
                value = submitted[0]
                raw = {name: None if value == "" and field.nullable else value}
                values, errors = validate(schema, raw)
            else:
                value, values, errors = "", {}, FormErrors({name: _("This field is required.")})
            if not conflict and not errors and view.field_choices:
                if name in view.field_choices:
                    resolved_cell = await resolve_forwarded_values(
                        admin,
                        request,
                        session,
                        view=view,
                        operation="edit",
                        fields=fields,
                        specs=view.field_choices,
                        order=view._choice_order,
                        record=obj,
                        submitted=values,
                        validate_submitted=True,
                    )
                    errors = resolved_cell.errors
                if not errors:
                    dependents = {
                        dep_name
                        for dep_name, dep_spec in view.field_choices.items()
                        if any(
                            isinstance(fwd, ForwardField)
                            and not fwd.from_parent
                            and fwd.source == name
                            for fwd in dep_spec.forward_specs
                        )
                    }
                    if dependents:
                        edit_controls = view._form_fields_for(
                            request, view.edit_fields, created=False, obj=obj
                        )
                        dep_controls = [
                            f
                            for f in edit_controls
                            if not f.readonly and (f.name == name or f.name in dependents)
                        ]
                        dep_submitted: dict[str, Any] = dict(values)
                        for dep_f in dep_controls:
                            if dep_f.name == name:
                                continue
                            cur = await session.run_sync(
                                lambda _, f=dep_f: initial_values(
                                    admin, view, obj, (f,), request=request
                                )[f.name]
                            )
                            if cur not in (None, "", []):
                                dep_submitted[dep_f.name] = cur
                        resolved_deps = await resolve_forwarded_values(
                            admin,
                            request,
                            session,
                            view=view,
                            operation="edit",
                            fields=dep_controls,
                            specs=view.field_choices,
                            order=view._choice_order,
                            record=obj,
                            submitted=dep_submitted,
                            validate_submitted=True,
                        )
                        if resolved_deps.errors:
                            errors = FormErrors(
                                {
                                    name: _(
                                        "Another field depends on this value; "
                                        "edit the full record instead."
                                    )
                                }
                            )
            if not conflict and not errors:
                before: Snapshot = {}
                actor_id = None
                try:
                    if isinstance(session, AsyncConnection):
                        saved = await _write_table(
                            request, session, cast(TableView[Any], view), obj, values
                        )
                        label = view._safe_record_label(request, saved)
                    else:
                        if audit is not None and view.audit_fields:
                            actor_id = await session.run_sync(
                                lambda _: audit.actor_id(request.state.hxadmin_user)
                            )
                            before = await session.run_sync(
                                lambda _: snapshot(obj, view.audit_fields)
                            )
                        if _has_write_policy(view):
                            prepared = await _prepare_write(
                                request, session, view, obj, values, fields
                            )
                            prepared.assignments.apply(obj)
                        else:
                            await apply(admin, request, session, view, obj, values, fields)
                        transaction = session.get_transaction()
                        with guard_commit(session, operation="a list edit"):
                            await _run_save_hooks(
                                request, session, view, obj, fields, values, created=False
                            )
                            if (
                                baseline is not None
                                and session.get_transaction() is not transaction
                            ):
                                raise RuntimeError(
                                    "Leave transaction control for a protected edit to hxadmin"
                                )
                            await session.flush()
                        await _audit_save(session, view, obj, pk, actor_id, before, created=False)
                        label = await session.run_sync(
                            lambda _: view._safe_record_label(request, obj)
                        )
                    with CancelScope(shield=True):
                        await session.commit()
                except (IntegrityError, DataError, FormError) as exc:
                    await _rollback(request, session)
                    errors = _save_errors(exc, fields)
                except Exception as exc:
                    await _rollback(request, session)
                    if baseline is None or not concurrent_write(exc):
                        raise
                    obj = await _object(request, session, view, pk, record_operation="edit")
                    baseline = await session.run_sync(lambda _: edit_baseline(view, obj, fields))
                    conflict = True
                else:
                    done = Toast(_("%(model)s “%(label)s” saved.", model=view.name, label=label))
                    if not _is_htmx(request):
                        return admin.redirect(request, list_url, toast=done)
                    if isinstance(session, AsyncSession):
                        session.expire_all()
                        await refresh_user(request, session)
                    context = await _list_context(request, session, view)
                    response = admin.render(request, "hxadmin/list/_table.html", context)
                    response.headers.update(
                        {
                            "HX-Retarget": "#list",
                            "HX-Reswap": "innerHTML",
                            "HX-Trigger": hx_trigger(done),
                        }
                    )
                    return response

        if request.method == "POST" and view.field_permissions and (errors or conflict):
            obj = await _object(request, session, view, pk, edit_rels, record_operation="edit")
            if not view._field_visible(request, "view", name, obj) or not view._field_editable(
                request, "edit", name, obj
            ):
                raise HTTPException(status.HTTP_403_FORBIDDEN)
        current_value = None
        if conflict:
            errors = FormErrors(errors.fields, form=_edit_conflict_message())
            current_value = await session.run_sync(
                lambda _: initial_values(admin, view, obj, fields, request=request)[name]
            )
        dynamic_list_choices: tuple[tuple[str, str], ...] | None = None
        if name in view.field_choices:
            rendered_list = await render_choice_context(
                admin,
                request,
                session,
                view=view,
                operation="edit",
                fields=fields,
                specs=view.field_choices,
                order=view._choice_order,
                values={name: value},
                record=obj,
                record_pk=pk,
            )
            dynamic_list_choices = rendered_list.choices.get(name)
        return admin.render(
            request,
            "hxadmin/list/_edit_field.html",
            {
                "field": field,
                "value": value,
                "choices": dynamic_list_choices,
                "error": errors.form or errors.fields.get(name),
                "action_url": action_url,
                "list_url": list_url,
                "baseline_input": BASELINE_INPUT,
                "edit_baseline": baseline,
                "current_value": current_value,
                "conflict": conflict,
            },
            status_code=(
                status.HTTP_409_CONFLICT
                if conflict
                else status.HTTP_422_UNPROCESSABLE_CONTENT
                if errors
                else status.HTTP_200_OK
            ),
        )

    async def _delete_objects(
        request: Request,
        session: Database,
        view: ModelView[Any],
        objects: Sequence[Any],
        *,
        guarded: bool,
    ) -> None:
        """Delete explicit targets using the ordinary delete hooks and audit snapshots."""
        audit_fields = tuple(dict.fromkeys((*view.audit_fields, *view.restore_fields)))
        entries: list[tuple[str, Snapshot]] = []
        actor_id = ""
        if audit is not None and view.audit_fields:

            def capture() -> tuple[str, list[tuple[str, Snapshot]]]:
                return audit.actor_id(request.state.hxadmin_user), [
                    (view.pk_of(obj), view._record_snapshot(obj, audit_fields)) for obj in objects
                ]

            actor_id, entries = (
                await session.run_sync(lambda _: capture())
                if isinstance(session, AsyncSession)
                else capture()
            )
        transaction = session.get_transaction()
        with guard_commit(session, operation="a deletion") if guarded else nullcontext():
            if isinstance(session, AsyncConnection):
                table_view = cast(TableView[Any], view)
                if len(objects) == 1:
                    if not await table_view._delete(session, request, objects[0]):
                        raise HTTPException(
                            status.HTTP_409_CONFLICT if guarded else status.HTTP_404_NOT_FOUND
                        )
                else:
                    keys = [table_view.pk_of(obj) for obj in objects]
                    for obj in objects:
                        await table_view._before_delete(session, request, obj)
                    for key in keys:
                        if await table_view._delete_row(session, request, key):
                            continue
                        # A previous selected row may have deleted this row via a
                        # database cascade. A surviving out-of-scope row aborts.
                        exists = (
                            select(1)
                            .select_from(table_view.table)
                            .where(*table_view.pk_clauses(key))
                        )
                        if await session.scalar(exists):
                            raise _delete_conflict()
            else:
                for obj in objects:
                    await view.on_delete(request, session, obj)
                    if guarded and session.get_transaction() is not transaction:
                        raise RuntimeError("Leave transaction control for deletes to hxadmin")
                # Stage the whole selection before flushing, so the ORM can order
                # deletes and avoid nulling foreign keys of other selected rows.
                with session.no_autoflush if len(objects) > 1 else nullcontext():
                    for obj in objects:
                        await session.delete(obj)
                if entries:
                    await session.flush()
            if guarded and session.get_transaction() is not transaction:
                raise RuntimeError("Leave transaction control for deletes to hxadmin")
            if audit is not None:
                for key, before in entries:
                    await audit.record(
                        session,
                        actor_id=actor_id,
                        identity=view.identity,
                        key=key,
                        operation="delete",
                        before=before,
                        after={},
                    )
        with CancelScope(shield=True):
            await session.commit()

    def _delete_conflict() -> HTTPException:
        return HTTPException(
            status.HTTP_409_CONFLICT,
            _("The records or deletion impact changed. Open a new deletion preview."),
        )

    async def _preview_deletion(
        request: Request,
        session: Database,
        view: ModelView[Any],
        *,
        pk: str | None = None,
        data: FormData | None = None,
        confirming: bool = False,
    ) -> Response:
        if not view.allows_operation(request, "view") or not view.allows_operation(
            request, "delete"
        ):
            raise HTTPException(status.HTTP_403_FORBIDDEN)
        if pk is None and not view.allows_bulk_delete(request):
            raise HTTPException(status.HTTP_403_FORBIDDEN)

        list_url = admin.url(request, f"/{view.identity}/")
        back = _list_return_url(request, list_url)
        list_query = urlsplit(back).query
        all_matching = pk is None and data is not None and data.get("_all_matching") == "1"
        raw_list = data.get("_list") if data is not None else None
        if isinstance(raw_list, str):
            list_query = str(QueryParams(raw_list))
            back = f"{list_url}?{list_query}" if list_query else list_url
        keys = (
            [pk]
            if pk is not None
            else list(
                dict.fromkeys(
                    value
                    for value in (data.getlist("pks") if data is not None else ())
                    if isinstance(value, str)
                )
            )
        )
        if all_matching and not isinstance(raw_list, str) and "_list" not in request.query_params:
            raise HTTPException(status.HTTP_400_BAD_REQUEST)
        selection = [
            view.identity,
            "bulk" if pk is None else "single",
            list_query if all_matching else sorted(keys),
            all_matching,
        ]

        try:
            stmt = view.get_query(request)
            if confirming:
                stmt = await lock_edit_query(session, view._source, stmt)
            if all_matching:
                saved = await _personal_views(request, session, view.identity)
                params, _filters = _main_list_params(request, view, QueryParams(list_query), saved)
                matching = list_statement(
                    view,
                    view.get_query(request),
                    params,
                    request=request,
                    relation_scope=partial(admin.relation_scope, request),
                )
                async with aclosing(
                    iter_view_keys(session, view, matching, BULK_BATCH_SIZE)
                ) as stream:
                    keys = [key async for key in stream]
            if not keys:
                if confirming:
                    raise _delete_conflict()
                raise HTTPException(status.HTTP_400_BAD_REQUEST, _("No rows selected."))
            objects: list[Any] = []
            if pk is not None:
                obj = await fetch_one(session, view, stmt, pk)
                if obj is None:
                    if confirming:
                        raise _delete_conflict()
                    raise HTTPException(status.HTTP_404_NOT_FOUND)
                objects.append(obj)
                keys = [view.pk_of(obj)]
            else:
                for batch in batched(keys, BULK_BATCH_SIZE, strict=False):
                    rows = await view_rows_by_key(session, view, stmt, batch)
                    if len(rows) != len(batch):
                        if confirming:
                            raise _delete_conflict()
                        raise HTTPException(status.HTTP_404_NOT_FOUND)
                    objects.extend(rows)

            def inspect_impact(db: Any) -> DeletionImpact:
                if any(
                    not view._record_operation_allowed(request, "delete", obj) for obj in objects
                ):
                    raise HTTPException(status.HTTP_403_FORBIDDEN)
                return deletion_impact(
                    db, request, view, objects, tuple(admin.views.values()), lock=confirming
                )

            impact = await session.run_sync(inspect_impact)
            revisions = (
                [await audit.revision(session, view.identity, key) for key in sorted(keys)]
                if audit is not None and view.audit_fields
                else []
            )
            token = impact.token(admin._delete_preview_secret, [selection, sorted(keys)], revisions)
            if confirming:
                supplied = data.getlist("_baseline") if data is not None else []
                if (
                    len(supplied) != 1
                    or not isinstance(supplied[0], str)
                    or not supplied[0].isascii()
                    or not compare_digest(supplied[0], token)
                ):
                    raise _delete_conflict()
                if impact.blocked:
                    raise HTTPException(status.HTTP_409_CONFLICT, _("Deletion is blocked."))
                ordered = objects
                if isinstance(session, AsyncConnection):
                    by_key = {view.pk_of(obj): obj for obj in objects}
                    ordered = [by_key[key] for key in impact.order]
                await _delete_objects(request, session, view, ordered, guarded=True)
                deleted = Toast(
                    ngettext(
                        "%(num)s record deleted.",
                        "%(num)s records deleted.",
                        len(objects),
                        num=len(objects),
                    )
                )
                return admin.redirect(request, back, toast=deleted)
        except IntegrityError as exc:
            await _rollback(request, session)
            logger.warning("Delete rejected by a database constraint: %s", exc.orig)
            raise HTTPException(
                status.HTTP_409_CONFLICT, _("Other records still refer to the selected records.")
            ) from None
        except Exception as exc:
            await _rollback(request, session)
            if concurrent_write(exc):
                raise _delete_conflict() from None
            raise

        action_url = (
            admin.url(request, f"/{view.identity}/{pk}/delete")
            if pk is not None
            else admin.url(request, f"/{view.identity}/_delete")
        )
        if list_query or all_matching:
            action_url += "?" + urlencode({"_list": list_query})
        response = admin.render(
            request,
            "hxadmin/deletion/preview.html",
            {
                "view": view,
                "impact": impact,
                "token": token,
                "count": len(objects),
                "pks": keys if pk is None and not all_matching else (),
                "all_matching": all_matching,
                "action_url": action_url,
                "back_url": back,
                "cancel_url": (
                    admin.url(request, f"/{view.identity}/{pk}") + _list_suffix(list_query)
                    if pk is not None and request.query_params.get("_from") != "list"
                    else back
                ),
            },
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @router.post("/{identity}/_delete", name="bulk_delete")
    async def bulk_delete(
        request: Request,
        identity: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> Response:
        view = _view(admin, request, identity)
        if not view.can_bulk_delete:
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        data = await request.form()
        return await _preview_deletion(
            request, session, view, data=data, confirming=data.get("_confirm") == "1"
        )

    @router.get("/{identity}/{pk}/delete", name="delete_preview")
    async def delete_preview(
        request: Request,
        identity: str,
        pk: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> Response:
        view = _view(admin, request, identity)
        if not view.requires_delete_preview:
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        return await _preview_deletion(request, session, view, pk=pk)

    @router.post("/{identity}/{pk}/delete", name="delete")
    async def delete(
        request: Request,
        identity: str,
        pk: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> Response:
        view = _view(admin, request, identity)
        if not view.allows_operation(request, "delete"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        if view.requires_delete_preview:
            data = await request.form()
            return await _preview_deletion(
                request, session, view, pk=pk, data=data, confirming=True
            )
        label = ""
        try:
            obj = await _object(
                request,
                session,
                view,
                pk,
                record_operation="delete",
                lock=view.can_restore
                or (isinstance(session, AsyncConnection) and view.prevent_stale_writes),
            )
            label = await session.run_sync(lambda _: view._safe_record_label(request, obj))
            await _delete_objects(request, session, view, [obj], guarded=view.can_restore)
        except IntegrityError as exc:
            await _rollback(request, session)
            logger.warning("Delete rejected by a database constraint: %s", exc.orig)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=_(
                    "Couldn't delete %(model)s “%(label)s”: other records still refer to it.",
                    model=view.name,
                    label=label,
                ),
            ) from None
        except Exception as exc:
            await _rollback(request, session)
            if (isinstance(session, AsyncConnection) or view.can_restore) and concurrent_write(exc):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT, detail=_edit_conflict_message()
                ) from None
            raise
        deleted = Toast(_("%(model)s “%(label)s” deleted.", model=view.name, label=label))
        list_url = admin.url(request, f"/{view.identity}/")
        return admin.redirect(request, _list_return_url(request, list_url), toast=deleted)

    @router.get("/{identity}/{pk}", name="detail", response_class=HTMLResponse)
    async def detail(
        request: Request,
        identity: str,
        pk: str,
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> HTMLResponse:
        view = _view(admin, request, identity)
        if not view.allows_operation(request, "view"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        context = await _detail_context(request, session, view, pk)
        if context is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        return admin.render(
            request,
            "hxadmin/detail/_panel.html" if _is_htmx(request) else "hxadmin/detail.html",
            context,
        )

    return router
