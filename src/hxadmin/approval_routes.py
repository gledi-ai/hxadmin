import json
from collections.abc import Mapping, Sequence
from hashlib import sha256
from math import isfinite
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED
from typing import TYPE_CHECKING, Annotated, Any
from urllib.parse import urlencode

from anyio import CancelScope
from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import DataError, DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from hxadmin.approvals import APPROVAL_PAGE_SIZE, ApprovalDecision, ChangeRequests
from hxadmin.audit import AuditLog, encode_values, guard_commit, snapshot
from hxadmin.fields import Field
from hxadmin.forms import (
    FormError,
    FormErrors,
    build_schema,
    initial_values,
    parse_form,
    prepare_values,
    validate,
)
from hxadmin.i18n import gettext as _
from hxadmin.pk import INT64_MAX, fetch_by_pks
from hxadmin.query import fetch_one
from hxadmin.toasts import Toast
from hxadmin.users import refresh_user
from hxadmin.views import ModelView
from hxadmin.write_policy import WriteProposal

if TYPE_CHECKING:
    from hxadmin.admin import HxAdmin


def _check_policy(
    request: Request, view: ModelView[Any], obj: Any, values: Mapping[str, object]
) -> None:
    view.validate_write(request, obj, WriteProposal(values=values, extra={}, files={}))


async def _target(
    request: Request, session: AsyncSession, view: ModelView[Any], key: str, *, lock: bool = False
) -> Any:
    query = view.get_query(request)
    if lock:
        query = query.with_for_update(of=view.model).execution_options(populate_existing=True)
    obj = await fetch_one(session, view, query, key)
    if obj is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if not view.is_record_operation_allowed(request, "edit", obj):
        raise HTTPException(status.HTTP_403_FORBIDDEN)
    return obj


def _baseline_token(baseline: Mapping[str, Any], revision: int) -> str:
    return sha256(json.dumps([baseline, revision], sort_keys=True).encode()).hexdigest()


def _policy_error(exc: FormError, fields: Sequence[Field]) -> FormErrors:
    if exc.field is not None and any(field.name == exc.field for field in fields):
        return FormErrors({exc.field: exc.message})
    return FormErrors(form=exc.message)


def _concurrent_write(exc: Exception) -> bool:
    if not isinstance(exc, DBAPIError):
        return False
    orig = exc.orig
    sqlite_code = getattr(orig, "sqlite_errorcode", 0) & 0xFF
    return sqlite_code in {SQLITE_BUSY, SQLITE_LOCKED} or getattr(orig, "sqlstate", None) in {
        "40001",
        "40P01",
    }


def _write_conflict() -> HTTPException:
    return HTTPException(
        status.HTTP_409_CONFLICT,
        _("Another write is in progress. Refresh the page and try again."),
    )


def build_approval_router(admin: "HxAdmin", store: ChangeRequests, audit: AuditLog) -> APIRouter:
    router = APIRouter()
    queue_path = "/{identity}/_approvals/queue"
    review_path = "/{identity}/_approvals/requests/{request_id}"

    def approval_view(request: Request, identity: str) -> ModelView[Any]:
        view = admin.views.get(identity)
        if view is None or not view.approval_fields:
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        if not view.is_accessible(request) or not view.allows_approval_requests(request):
            raise HTTPException(status.HTTP_403_FORBIDDEN)
        return view

    async def actor_id(request: Request, session: AsyncSession) -> str:
        return await session.run_sync(lambda _: audit.actor_id(request.state.hxadmin_user))

    async def review_target(
        request: Request, session: AsyncSession, identity: str, request_id: int
    ) -> tuple[ModelView[Any], RowMapping, Any, str]:
        view = approval_view(request, identity)
        entry = await store.get(session, identity, request_id)
        if entry is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        obj = await _target(request, session, view, entry.record_key)
        actor = await actor_id(request, session)
        if entry.requester_id != actor and not view.is_approval_allowed(request, obj):
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        return view, entry, obj, actor

    @router.api_route("/{identity}/{pk}/_request-change", methods=["GET", "POST"])
    async def request_change(
        request: Request,
        identity: str,
        pk: str,
        session: Annotated[AsyncSession, Depends(admin.current_session)],
    ) -> Response:
        view = approval_view(request, identity)
        schema = view.approval_schema
        if schema is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        obj = await _target(request, session, view, pk)
        key = view.pk_of(obj)
        fields = view.approval_form_fields
        baseline = await session.run_sync(lambda _: snapshot(obj, view.approval_fields))
        revision = await audit.revision(session, identity, key)
        token = _baseline_token(baseline, revision)
        values = await session.run_sync(lambda _: initial_values(admin, view, obj, fields))
        errors = FormErrors()
        reason = ""
        response_status = status.HTTP_200_OK
        if request.method == "POST":
            async with request.form(max_files=0, max_fields=len(fields) + 2) as form:
                if form.get("_baseline") != token:
                    raise HTTPException(
                        status.HTTP_409_CONFLICT,
                        _("The record changed. Reopen the form to see its current values."),
                    )
                raw = parse_form(fields, form, created=False)
                submitted = form.get("_reason")
            reason = submitted.strip() if isinstance(submitted, str) else ""
            validated, errors = validate(schema, raw)
            values.update(raw)
            if not 1 <= len(reason) <= 1000:
                errors.fields["_reason"] = _("Enter a reason of up to 1,000 characters.")
            if not errors:
                prepared = await prepare_values(admin, request, session, view, validated, fields)
                changed = await session.run_sync(
                    lambda _: {
                        name: value
                        for name, value in prepared.values.items()
                        if value != getattr(obj, name)
                    }
                )
                for name, value in changed.items():
                    if isinstance(value, float) and not isfinite(value):
                        errors.fields[name] = _("Enter a valid number.")
                if not changed:
                    errors = FormErrors(form=_("Change at least one value before submitting."))
                elif not errors:
                    try:
                        _check_policy(request, view, obj, changed)
                    except FormError as exc:
                        errors = _policy_error(exc, fields)
                    else:
                        try:
                            request_id = await store.submit(
                                session,
                                identity=identity,
                                key=key,
                                requester_id=await actor_id(request, session),
                                reason=reason,
                                baseline=baseline,
                                values=encode_values({name: validated[name] for name in changed}),
                                audit_revision=revision,
                            )
                            with CancelScope(shield=True):
                                await session.commit()
                        except DBAPIError as exc:
                            await session.rollback()
                            await refresh_user(request, session)
                            if _concurrent_write(exc):
                                raise _write_conflict() from None
                            raise
                        path = review_path.format(identity=identity, request_id=request_id)
                        return admin.redirect(
                            request,
                            admin.url(request, path),
                            toast=Toast(_("Change request submitted.")),
                        )
            response_status = status.HTTP_422_UNPROCESSABLE_CONTENT
        response = admin.render(
            request,
            "hxadmin/approvals/form.html",
            {
                "view": view,
                "obj": obj,
                "record_url": admin.url(request, f"/{identity}/{key}"),
                "fields": fields,
                "values": values,
                "reason": reason,
                "baseline": token,
                "errors": errors,
            },
            status_code=response_status,
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.get(queue_path)
    async def approval_queue(
        request: Request,
        identity: str,
        session: Annotated[AsyncSession, Depends(admin.current_session)],
        before: Annotated[int | None, Query(gt=0, le=INT64_MAX)] = None,
        all_requests: bool = False,
    ) -> HTMLResponse:
        view = approval_view(request, identity)
        actor = await actor_id(request, session)
        entries: list[tuple[RowMapping, str]] = []
        cursor = before
        while len(entries) <= APPROVAL_PAGE_SIZE:
            batch = await store.page(session, identity, before=cursor, pending=not all_requests)
            keys = list(dict.fromkeys(entry.record_key for entry in batch))
            records = await fetch_by_pks(session, view.model, keys, stmt=view.get_query(request))
            by_key = {view.pk_of(obj): obj for obj in records}
            for entry in batch:
                obj = by_key.get(entry.record_key)
                if (
                    obj is not None
                    and view.is_record_operation_allowed(request, "edit", obj)
                    and (entry.requester_id == actor or view.is_approval_allowed(request, obj))
                ):
                    entries.append((entry, view.display(obj)))
            if len(batch) < APPROVAL_PAGE_SIZE:
                break
            cursor = batch[-1].id
        url = admin.url(request, queue_path.format(identity=identity))
        next_url = None
        if len(entries) > APPROVAL_PAGE_SIZE:
            query = urlencode(
                {"before": entries[APPROVAL_PAGE_SIZE - 1][0].id, "all_requests": int(all_requests)}
            )
            next_url = f"{url}?{query}"
        response = admin.render(
            request,
            "hxadmin/approvals/queue.html",
            {
                "view": view,
                "entries": entries[:APPROVAL_PAGE_SIZE],
                "all_requests": all_requests,
                "queue_url": url,
                "next_url": next_url,
            },
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.get(review_path)
    async def review(
        request: Request,
        identity: str,
        request_id: Annotated[int, Path(gt=0, le=INT64_MAX)],
        session: Annotated[AsyncSession, Depends(admin.current_session)],
    ) -> HTMLResponse:
        view, entry, obj, actor = await review_target(request, session, identity, request_id)
        path = review_path.format(identity=identity, request_id=request_id)
        response = admin.render(
            request,
            "hxadmin/approvals/review.html",
            {
                "view": view,
                "obj": obj,
                "entry": entry,
                "can_review": entry.state == "pending" and entry.requester_id != actor,
                "record_url": admin.url(request, f"/{identity}/{entry.record_key}"),
                "queue_url": admin.url(request, queue_path.format(identity=identity)),
                "review_url": admin.url(request, path),
            },
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.post(review_path + "/{decision}")
    async def decide(
        request: Request,
        identity: str,
        request_id: Annotated[int, Path(gt=0, le=INT64_MAX)],
        decision: ApprovalDecision,
        session: Annotated[AsyncSession, Depends(admin.current_session)],
    ) -> Response:
        view, entry, obj, actor = await review_target(request, session, identity, request_id)
        if entry.requester_id == actor:
            raise HTTPException(status.HTTP_403_FORBIDDEN, _("You cannot review your own request."))
        stale = False
        try:
            # Claim once. On SQLite this also acquires the write lock before reading the target.
            if not await store.decide(session, request_id, actor, decision):
                raise HTTPException(
                    status.HTTP_409_CONFLICT, _("This request has already been reviewed.")
                )
            obj = await _target(request, session, view, entry.record_key, lock=True)
            if not view.is_approval_allowed(request, obj):
                raise HTTPException(status.HTTP_403_FORBIDDEN)
            if decision == "approved":
                baseline = await session.run_sync(lambda _: snapshot(obj, view.approval_fields))
                revision = await audit.revision(session, identity, entry.record_key)
                stale = baseline != entry.baseline or revision != entry.audit_revision
                if stale:
                    await store.mark_stale(session, request_id)
                else:
                    await _apply_request(admin, audit, request, session, view, entry, obj, actor)
            with CancelScope(shield=True):
                await session.commit()
        except (FormError, IntegrityError, DataError, StaleDataError) as exc:
            await session.rollback()
            await refresh_user(request, session)
            detail = (
                exc.message if isinstance(exc, FormError) else _("The change could not be saved.")
            )
            raise HTTPException(status.HTTP_409_CONFLICT, detail) from None
        except Exception as exc:
            await session.rollback()
            await refresh_user(request, session)
            if _concurrent_write(exc):
                raise _write_conflict() from None
            raise
        if stale:
            await refresh_user(request, session)
            raise HTTPException(
                status.HTTP_409_CONFLICT, _("The record changed. Submit a new request for review.")
            )
        return admin.redirect(
            request,
            admin.url(request, review_path.format(identity=identity, request_id=request_id)),
            toast=Toast(_("Change approved.") if decision == "approved" else _("Change rejected.")),
        )

    return router


async def _apply_request(
    admin: "HxAdmin",
    audit: AuditLog,
    request: Request,
    session: AsyncSession,
    view: ModelView[Any],
    entry: RowMapping,
    obj: Any,
    actor: str,
) -> None:
    proposed = entry["values"]
    fields = [field for field in view.approval_form_fields if field.name in proposed]
    values, errors = validate(build_schema(view.model, fields), proposed)
    if errors or encode_values(values) != proposed:
        raise FormError(_("The proposed values are no longer valid. Submit a new request."))
    prepared = await prepare_values(admin, request, session, view, values, fields)
    _check_policy(request, view, obj, prepared.values)
    before = await session.run_sync(lambda _: snapshot(obj, view.audit_fields))
    prepared.apply(obj)
    transaction = session.get_transaction()
    with guard_commit(session, operation="an approval"):
        await view.on_save(request, session, obj, created=False)
        if session.get_transaction() is not transaction:
            raise RuntimeError("Leave transaction control for approvals to hxadmin")
        await session.flush()
    await session.refresh(obj, attribute_names=view.audit_fields)
    after = snapshot(obj, view.audit_fields)
    if (
        any(
            getattr(obj, name) != prepared.values[name]
            if name in prepared.values
            else after[name] != entry.baseline[name]
            for name in view.approval_fields
        )
        or view.pk_of(obj) != entry.record_key
    ):
        raise FormError(_("Saving would change the reviewed values. Submit a new request."))
    await audit.record(
        session,
        actor_id=actor,
        identity=view.identity,
        key=entry.record_key,
        operation="update",
        before=before,
        after=after,
    )
