from typing import TYPE_CHECKING, Annotated, Any

from anyio import CancelScope
from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from hxadmin.audit import HISTORY_PAGE_SIZE, AuditLog
from hxadmin.concurrency import concurrent_write
from hxadmin.deps import Database
from hxadmin.forms import FormError
from hxadmin.i18n import gettext as _
from hxadmin.pk import INT64_MAX
from hxadmin.recovery import (
    apply_plan,
    conflict,
    key_exists,
    plan_recovery,
    requires_approval,
    restoration_values,
    validate_plan,
)
from hxadmin.toasts import Toast
from hxadmin.users import refresh_user
from hxadmin.views import ModelView

if TYPE_CHECKING:
    from hxadmin.admin import HxAdmin


def build_recovery_router(admin: "HxAdmin", audit: AuditLog) -> APIRouter:
    router = APIRouter()

    def recovery_view(request: Request, identity: str, *, restoring: bool) -> ModelView[Any]:
        view = admin.views.get(identity)
        if view is None or not (view.can_restore if restoring else view.can_reverse):
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        if not view.is_accessible(request):
            raise HTTPException(status.HTTP_403_FORBIDDEN)
        return view

    @router.get("/{identity}/_restore/deleted")
    async def deleted_records(
        request: Request,
        identity: str,
        session: Annotated[Database, Depends(admin.current_database)],
        before: Annotated[int | None, Query(gt=0, le=INT64_MAX)] = None,
    ) -> HTMLResponse:
        view = recovery_view(request, identity, restoring=True)
        if not view.allows_restore(request):
            raise HTTPException(status.HTTP_403_FORBIDDEN)
        entries = []
        cursor = before
        while len(entries) <= HISTORY_PAGE_SIZE:
            batch = await audit.deleted(session, identity, before=cursor)
            for entry in batch:
                values = await session.run_sync(
                    lambda _, row=entry: restoration_values(request, view, row)
                )
                if values is not None and not await key_exists(session, view, entry.record_key):
                    entries.append((entry, values.get(view.link_name) if view.link_name else None))
            if len(batch) < HISTORY_PAGE_SIZE:
                break
            cursor = batch[-1].id
        url = admin.url(request, f"/{identity}/_restore/deleted")
        response = admin.render(
            request,
            "hxadmin/recovery/deleted.html",
            {
                "view": view,
                "entries": entries[:HISTORY_PAGE_SIZE],
                "next_url": f"{url}?before={entries[HISTORY_PAGE_SIZE - 1][0].id}"
                if len(entries) > HISTORY_PAGE_SIZE
                else None,
                "list_url": admin.url(request, f"/{identity}/"),
            },
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    async def recovery(
        request: Request,
        session: Database,
        identity: str,
        entry_id: int,
        *,
        restoring: bool,
    ) -> Response:
        view = recovery_view(request, identity, restoring=restoring)
        confirming = request.method == "POST"
        try:
            plan = await plan_recovery(
                audit, request, session, view, entry_id, restoring=restoring, lock=confirming
            )
            approval = requires_approval(view, plan)
            if confirming:
                async with request.form(max_files=0, max_fields=2) as form:
                    if form.getlist("_baseline") != [plan.token]:
                        raise conflict()
                    reason = form.get("_reason")
                actor = await session.run_sync(lambda _: audit.actor_id(request.state.hxadmin_user))
                if approval:
                    if admin._approvals is None:
                        raise HTTPException(status.HTTP_403_FORBIDDEN)
                    reason = reason.strip() if isinstance(reason, str) else ""
                    if not 1 <= len(reason) <= 1000:
                        raise FormError(_("Enter a reason of up to 1,000 characters."))
                    await validate_plan(admin, request, session, view, plan)
                    request_id = await admin._approvals.submit(
                        session,
                        identity=identity,
                        key=plan.entry.record_key,
                        requester_id=actor,
                        reason=reason,
                        baseline={name: plan.baseline[name] for name in plan.values},
                        values=plan.values,
                        audit_revision=plan.revision,
                        reversal_id=entry_id,
                        reversal_token=plan.token,
                    )
                    url = admin.url(request, f"/{identity}/_approvals/requests/{request_id}")
                    message = _("Change request submitted.")
                else:
                    await apply_plan(admin, audit, request, session, view, plan, actor=actor)
                    url = admin.url(request, f"/{identity}/{plan.entry.record_key}")
                    message = _("Record restored.") if restoring else _("Change reversed.")
                with CancelScope(shield=True):
                    await session.commit()
                return admin.redirect(request, url, toast=Toast(message))
            await validate_plan(admin, request, session, view, plan)
        except Exception as exc:
            await session.rollback()
            if isinstance(session, AsyncSession):
                await refresh_user(request, session)
            if concurrent_write(exc):
                raise conflict() from None
            if isinstance(exc, FormError):
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, exc.message) from None
            if isinstance(exc, (IntegrityError, DataError)):
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    _("The historical values conflict with existing data."),
                ) from None
            raise
        cancel_url = admin.url(
            request,
            f"/{identity}/_restore/deleted"
            if restoring
            else f"/{identity}/{plan.entry.record_key}?tab=history",
        )
        response = admin.render(
            request,
            "hxadmin/recovery/preview.html",
            {
                "view": view,
                "entry": plan.entry,
                "values": plan.values,
                "baseline": plan.baseline,
                "token": plan.token,
                "restoring": restoring,
                "approval": approval,
                "cancel_url": cancel_url,
            },
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.api_route("/{identity}/_restore/{entry_id:int}", methods=["GET", "POST"])
    async def restore(
        request: Request,
        identity: str,
        entry_id: Annotated[int, Path(gt=0, le=INT64_MAX)],
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> Response:
        return await recovery(request, session, identity, entry_id, restoring=True)

    @router.api_route("/{identity}/_reverse/{entry_id:int}", methods=["GET", "POST"])
    async def reverse(
        request: Request,
        identity: str,
        entry_id: Annotated[int, Path(gt=0, le=INT64_MAX)],
        session: Annotated[Database, Depends(admin.current_database)],
    ) -> Response:
        return await recovery(request, session, identity, entry_id, restoring=False)

    return router
