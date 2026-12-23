"""Plan and apply a single-record operation using immutable audit values."""

import json
from copy import deepcopy
from dataclasses import dataclass, replace
from hashlib import sha256
from math import isfinite
from typing import TYPE_CHECKING, Any, cast

from fastapi import HTTPException, status
from sqlalchemy import JSON, Numeric, Table, Uuid, inspect, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request

from hxadmin.audit import AuditLog, Snapshot, encode_values, guard_commit, same_value
from hxadmin.concurrency import lock_edit_query
from hxadmin.deps import Database
from hxadmin.field_choices import resolve_forwarded_values
from hxadmin.fields import CollectionField, Field, FormWidget, ListField, RelationField
from hxadmin.forms import (
    FormError,
    PreparedValues,
    build_schema,
    column_value,
    prepare_values,
    validate,
)
from hxadmin.i18n import gettext as _
from hxadmin.pk import pk_string_for, table_pk_string
from hxadmin.query import fetch_one
from hxadmin.tables import TableRecord, TableView
from hxadmin.views import ModelView
from hxadmin.write_policy import WriteProposal

if TYPE_CHECKING:
    from hxadmin.admin import HxAdmin


def conflict() -> HTTPException:
    return HTTPException(
        status.HTTP_409_CONFLICT, _("The record or its history changed. Open a new preview.")
    )


def unavailable() -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, _("This audit entry can no longer be applied."))


def forbidden() -> HTTPException:
    return HTTPException(status.HTTP_403_FORBIDDEN)


def _current_fields(view: ModelView[Any]) -> tuple[str, ...]:
    return tuple(
        name
        for name, field in view.fields.items()
        if isinstance(field, Field) and field.kind != "other"
    )


def recovery_snapshot(view: ModelView[Any], obj: Any) -> Snapshot:
    return view._record_snapshot(obj, _current_fields(view))


def reversal_values(
    request: Request, view: ModelView[Any], obj: Any, entry: RowMapping
) -> Snapshot | None:
    if entry.operation != "update" or not view.allows_reverse(request, obj):
        return None
    changes = entry.changes
    if any(name not in view.reversal_fields for name in changes):
        return None
    current = view._record_snapshot(obj, tuple(changes))
    values = {
        name: change["before"]
        for name, change in changes.items()
        if not same_value(current[name], change["before"])
    }
    if not values or any(
        not view._field_visible(request, "view", name, obj)
        or not view._field_editable(request, "edit", name, obj)
        for name in values
    ):
        return None
    return values


def restoration_values(
    request: Request, view: ModelView[Any], entry: RowMapping
) -> Snapshot | None:
    if entry.operation != "delete" or not view.allows_restore(request):
        return None
    if not set(view.restore_fields).issubset(entry.changes):
        return None
    values = {name: entry.changes[name]["before"] for name in view.restore_fields}
    if not view.is_restore_allowed(request, deepcopy(values)) or any(
        not view._field_editable(request, "create", name) for name in values
    ):
        return None
    try:
        typed = _typed_values(view, values)
    except FormError:
        return None
    if isinstance(view, TableView):
        if table_pk_string(view.table, typed) != entry.record_key:
            return None
        # A custom mapper can rely on projections from get_query. Only dynamic visibility
        # rules need a mapped candidate while the row is absent.
        dynamic = any(callable(rule) for name in values for rule in view._field_rules("view", name))
        try:
            candidate = TableRecord(typed, view.map_row(deepcopy(typed))) if dynamic else None
        except KeyError:
            return None
    else:
        candidate = view.model()
        for name, value in typed.items():
            setattr(candidate, name, value)
        if view.pk_of(candidate) != entry.record_key:
            return None
    if any(not view._field_visible(request, "view", name, candidate) for name in values):
        return None
    return values


async def key_exists(session: Database, view: ModelView[Any], key: str) -> bool:
    try:
        clauses = view.pk_clauses(key)
    except ValueError:
        raise unavailable() from None
    return (
        await session.scalar(select(1).select_from(view._source).where(*clauses).limit(1))
        is not None
    )


def _typed_values(view: ModelView[Any], values: Snapshot) -> dict[str, Any]:
    source = view._source
    columns = source.c if isinstance(source, Table) else inspect(source, raiseerr=True).columns
    configured = {field.name: field for field in view.writable_fields if isinstance(field, Field)}
    structured = {
        field.name: field
        for field in view.writable_fields
        if isinstance(field, (CollectionField, ListField))
    }
    fields = []
    raw = {}
    for name, value in values.items():
        field = configured.get(name, cast(Field, view.fields[name]))
        column_type = columns[name].type
        if value is None and not field.nullable and not isinstance(column_type, JSON):
            raise FormError(_("The historical value is no longer valid."), field=name)
        # Decode stored values directly. In particular JSON strings and nullable booleans
        # must retain their type, and stored strings must retain their whitespace.
        if isinstance(column_type, Numeric):
            field = replace(field, kind="decimal" if column_type.asdecimal else "float")
        fields.append(replace(field, readonly=False))
        raw[name] = (
            json.dumps(value)
            if field.kind == "json"
            else str(value)
            if field.kind == "enum" and value is not None
            else value
        )
    validated, errors = validate(
        build_schema(
            source, fields, nullable_booleans=True, custom_widgets=False, strip_whitespace=False
        ),
        raw,
    )
    if errors:
        raise FormError(_("The historical values are no longer valid."))
    decoded = {}
    for name, value in validated.items():
        field = configured.get(name)
        if (
            field is not None
            and isinstance(field.widget, FormWidget)
            and field.widget.validate is not None
        ):
            try:
                field.widget.validate(value)
            except ValueError as exc:
                raise FormError(str(exc), field=name) from exc
        structured_field = structured.get(name)
        if structured_field is not None and not structured_field.readonly:
            _validated_structured, structured_errors = validate(
                build_schema(
                    source,
                    (structured_field,),
                    custom_widgets=False,
                    strip_whitespace=False,
                ),
                {name: value},
            )
            if structured_errors:
                raise FormError(_("The historical value is no longer valid."), field=name)
        column_type = columns[name].type
        if isinstance(column_type, Uuid) and not column_type.as_uuid and value is not None:
            value = str(value)
        decoded[name] = column_value(column_type, value)
        if isinstance(value, float) and not isfinite(value):
            raise FormError(_("The historical value is no longer valid."), field=name)
    if not same_value(encode_values(decoded), values):
        raise FormError(_("The historical values are no longer valid."))
    return decoded


@dataclass(frozen=True, slots=True)
class RecoveryPlan:
    entry: RowMapping
    obj: Any
    baseline: Snapshot
    values: Snapshot
    revision: int

    @property
    def restoring(self) -> bool:
        return self.entry.operation == "delete"

    @property
    def token(self) -> str:
        payload = [
            self.entry.view_identity,
            self.entry.record_key,
            self.entry.id,
            self.revision,
            self.baseline,
            self.values,
        ]
        return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def requires_approval(view: ModelView[Any], plan: RecoveryPlan) -> bool:
    return not plan.restoring and bool(set(view.approval_fields).intersection(plan.values))


async def plan_recovery(
    audit: AuditLog,
    request: Request,
    session: Database,
    view: ModelView[Any],
    entry_id: int,
    *,
    restoring: bool,
    lock: bool = False,
) -> RecoveryPlan:
    if restoring:
        if not view.allows_restore(request):
            raise forbidden()
    elif not (
        view.can_reverse
        and view.allows_operation(request, "view")
        and view.allows_operation(request, "edit")
        and view.is_history_allowed(request)
    ):
        raise forbidden()
    if restoring and lock:
        # SQLite needs its write lock before reading the deletion. PostgreSQL locks
        # the audit entry below to serialize competing restores of an absent row.
        await lock_edit_query(session, view._source, select(view._source))
    entry = await audit.entry(session, view.identity, entry_id, lock=restoring and lock)
    if entry is None or entry.operation != ("delete" if restoring else "update"):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    key = entry.record_key
    if restoring:
        if not set(view.restore_fields).issubset(entry.changes):
            raise unavailable()
        values = await session.run_sync(lambda _: restoration_values(request, view, entry))
        if values is None:
            raise forbidden()
        if await key_exists(session, view, key):
            raise conflict()
        revision = await audit.revision(session, view.identity, key)
        if revision != entry_id:
            raise conflict()
        return RecoveryPlan(entry, None, {}, values, revision)
    query = view.get_query(request)
    if lock:
        query = await lock_edit_query(session, view._source, query)
    obj = await fetch_one(session, view, query, key)
    if obj is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if not view.allows_reverse(request, obj):
        raise forbidden()
    if await audit.boundary(session, view.identity, key) > entry_id:
        raise conflict()
    values = await session.run_sync(lambda _: reversal_values(request, view, obj, entry))
    if values is None:
        raise unavailable()
    baseline = await session.run_sync(lambda _: recovery_snapshot(view, obj))
    revision = await audit.revision(session, view.identity, key)
    return RecoveryPlan(entry, obj, baseline, values, revision)


async def _prepare(
    admin: "HxAdmin",
    request: Request,
    session: Database,
    view: ModelView[Any],
    plan: RecoveryPlan,
) -> tuple[WriteProposal, PreparedValues | None]:
    typed = _typed_values(view, plan.values)
    if isinstance(session, AsyncConnection):
        if view.field_choices:
            recovery_fields = [
                replace(cast(Field, view.fields[name]), readonly=False) for name in typed
            ]
            resolved = await resolve_forwarded_values(
                admin,
                request,
                session,
                view=view,
                operation="create" if plan.restoring else "edit",
                fields=recovery_fields,
                specs=view.field_choices,
                order=view._choice_order,
                record=plan.obj,
                submitted=typed,
                validate_submitted=True,
            )
            if resolved.errors:
                field_name, message = next(iter(resolved.errors.fields.items()))
                raise FormError(message, field=field_name)
        return WriteProposal(values=typed, extra={}, files={}), None
    mapper = inspect(view.model, raiseerr=True)
    values = dict(typed)
    fields: list[Field | RelationField] = [
        replace(cast(Field, view.fields[name]), readonly=False) for name in values
    ]
    configured_relations = {
        field.name
        for field in view.writable_fields
        if isinstance(field, RelationField) and not field.readonly
    }
    for field in view.fields.values():
        if not isinstance(field, RelationField) or not set(field.fk_columns).intersection(typed):
            continue
        relation = mapper.relationships[field.name]
        if relation.viewonly:
            continue
        clauses = []
        local_values = []
        for local, remote in relation.local_remote_pairs:
            name = mapper.get_property_by_column(local).key
            value = typed[name] if name in typed else view._record_value(plan.obj, name)
            local_values.append(value)
            clauses.append(remote == value)
        if all(value is None for value in local_values):
            related_key = None
        else:
            scope = admin.relation_scope(request, field.target)
            if scope is None or any(value is None for value in local_values):
                raise forbidden()
            related = (await session.scalars(scope.where(*clauses))).first()
            if related is None:
                raise FormError(_("Unknown selection."), field=field.name)
            related_key = pk_string_for(field.target, related)
        if field.name in configured_relations:
            values = {name: value for name, value in values.items() if name not in field.fk_columns}
            fields = [item for item in fields if item.name not in field.fk_columns]
            values[field.name] = related_key
            fields.append(field)
    # prepare_values accepts the decoded non-enum types and the serialized enum choices.
    for field in fields:
        if isinstance(field, Field) and field.kind == "enum":
            values[field.name] = plan.values[field.name]
    relation_scopes = None
    if view.field_choices:
        resolved = await resolve_forwarded_values(
            admin,
            request,
            session,
            view=view,
            operation="create" if plan.restoring else "edit",
            fields=fields,
            specs=view.field_choices,
            order=view._choice_order,
            record=plan.obj,
            submitted=values,
            validate_submitted=True,
        )
        relation_scopes = resolved.relation_scopes
        if resolved.errors:
            field_name, message = next(iter(resolved.errors.fields.items()))
            raise FormError(message, field=field_name)
    try:
        prepared = await prepare_values(
            admin,
            request,
            session,
            view,
            values,
            fields,
            obj=plan.obj,
            relation_scopes=relation_scopes,
        )
    except LookupError as exc:
        raise FormError(_("Unknown selection."), field=str(exc)) from exc
    return WriteProposal(values=prepared.values, extra={}, files={}), prepared


async def validate_plan(
    admin: "HxAdmin", request: Request, session: Database, view: ModelView[Any], plan: RecoveryPlan
) -> tuple[WriteProposal, PreparedValues | None]:
    proposal, prepared = await _prepare(admin, request, session, view, plan)
    await session.run_sync(
        lambda _: view.validate_write(request, view._mapped_record(plan.obj), proposal)
    )
    return proposal, prepared


async def apply_plan(
    admin: "HxAdmin",
    audit: AuditLog,
    request: Request,
    session: Database,
    view: ModelView[Any],
    plan: RecoveryPlan,
    *,
    actor: str,
    approved: bool = False,
) -> None:
    if requires_approval(view, plan) and not approved:
        raise forbidden()
    proposal, prepared = await _prepare(admin, request, session, view, plan)
    key = plan.entry.record_key
    if isinstance(session, AsyncConnection):
        obj = await cast(TableView[Any], view)._save_row(request, session, plan.obj, proposal)
    else:
        if prepared is None:
            raise RuntimeError("Expected ORM recovery assignments")
        await session.run_sync(lambda _: view.validate_write(request, plan.obj, proposal))
        obj = view.model() if plan.restoring else plan.obj
        # Explicit historical primary keys must be set before the insert.
        prepared.apply(obj)
        if plan.restoring:
            session.add(obj)
        transaction = session.get_transaction()
        with guard_commit(session, operation="audit recovery"):
            await view.on_save(request, session, obj, created=plan.restoring)
            if session.get_transaction() is not transaction:
                raise RuntimeError("Leave transaction control for recovery to hxadmin")
            await session.flush()
        await session.refresh(obj, attribute_names=_current_fields(view))
    if (
        view.pk_of(obj) != key
        or await fetch_one(session, view, view.get_query(request), key) is None
    ):
        raise forbidden()
    after = view._record_snapshot(obj, _current_fields(view))
    if any(not same_value(after[name], value) for name, value in plan.values.items()) or (
        not plan.restoring
        and any(
            not same_value(after[name], plan.baseline[name])
            for name in view.approval_fields
            if name not in plan.values
        )
    ):
        raise FormError(_("Saving would change the previewed values."))
    if await audit.revision(session, view.identity, key) != plan.revision:
        raise conflict()
    await audit.record(
        session,
        actor_id=actor,
        identity=view.identity,
        key=key,
        operation="create" if plan.restoring else "update",
        before={name: plan.baseline[name] for name in view.audit_fields}
        if not plan.restoring
        else {},
        after={name: after[name] for name in view.audit_fields},
        action_name=f"{'restore' if plan.restoring else 'reverse'}:{plan.entry.id}",
    )
