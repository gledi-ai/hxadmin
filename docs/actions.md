# Actions

Actions are `async` methods of a view, decorated with `@action`, that run on one row (row actions) or on the checked rows of the list (bulk actions). This page uses the [docs models](getting-started.md#the-models-in-these-docs) and the `auth` from [Auth and sessions](auth.md#auth), which returns the signed-in `User` row.

```python
import hashlib
import secrets
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from hxadmin import ActionResult, ModelView, action
from myapp.mail import send_password_reset  # your own mail helper
from myapp.models import PasswordReset, User


@admin.register
class UserView(ModelView[User]):
    model = User

    @action("deactivate", label="Deactivate", bulk=True, confirm="Deactivate selected users?")
    async def deactivate(
        self, request: Request, session: AsyncSession, objs: Sequence[User]
    ) -> ActionResult:
        me = request.state.hxadmin_user
        changed = [user for user in objs if user.active and user.id != me.id]
        for user in changed:
            user.active = False
        return ActionResult.message(f"Deactivated {len(changed)} of {len(objs)} selected users.")

    @action("reset_password", label="Reset password", icon="key-round")
    async def reset_password(
        self, request: Request, session: AsyncSession, obj: User
    ) -> ActionResult:
        token = secrets.token_urlsafe(32)
        session.add(
            PasswordReset(
                user_id=obj.id,
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        email = obj.email
        await session.commit()
        await send_password_reset(email, f"https://app.example.com/reset?token={token}")
        return ActionResult.message(f"Reset link sent to {email}.", level="info")
```

`@action(name, *, label=None, bulk=False, confirm=None, method="POST", icon="zap", audit=False, all_matching=False, fields=())` marks a method as an action. `name` (letters, digits, `_` and `-`) is part of the action's URL and must be unique within the view; `label` defaults to the name capitalised, so `reset_password` shows as "Reset password". Handlers must be `async def`; anything else raises at registration.

Action buttons and menu items show the `zap` icon by default. Pass a Lucide icon name such as `icon="key-round"` to override it, or pass `icon=None` to hide it.

`send_password_reset` and the `/reset` page that redeems the token are your application's; hxadmin has no mail or password-reset support of its own.

## How changes are saved

The `session` argument is the request's session, and `obj` / `objs` were loaded through it (by `get_query`). SQLAlchemy tracks changes to loaded objects, so `deactivate` only sets attributes: there is no `session.add` and no commit in it. hxadmin commits after the handler returns, and rolls back if it raises.

Use `session` yourself to:

- add new rows, like the `PasswordReset` above (`session.add`);
- delete rows (`await session.delete(obj)`);
- query other rows, or run a bulk `update()` / `delete()` statement (`await session.execute(...)`);
- commit early, as `reset_password` does.

`reset_password` commits before sending the email because an email cannot be rolled back. If the commit failed after the email went out, the link would point at a token that was never stored. Committing inside the handler is fine: hxadmin's commit afterwards has nothing left to do. Read what you need from `obj` before the commit: a sessionmaker with `expire_on_commit=True` expires every attribute at commit, and reading one afterwards would need a lazy load, which async SQLAlchemy cannot do (`MissingGreenlet`).

For actions with `audit=True`, leave the commit to hxadmin so updates and their history share one transaction. See [Audit a custom action](audit.md#audit-a-custom-action) for setup and which rows it tracks.

`deactivate` only changes data. Whether an inactive user is locked out is up to your application: the `auth` in [Auth and sessions](auth.md#auth) refuses users whose `active` is false, so after this action they can no longer open the admin. It skips the signed-in user so an admin cannot lock themselves out, and its message counts the rows it actually changed.

## Where actions appear

Row actions (the default) receive one object. They appear in each list row's `⋯` menu and on the detail page: as buttons when a view has at most two and none has `confirm`, otherwise in the detail `⋯` menu.

Bulk actions (`bulk=True`) appear in the selection toolbar once rows are checked (see [Bulk actions](lists.md#bulk-actions)). A standard bulk action receives only checked rows on the current page. Rows are loaded through `get_query`. Checked rows that were deleted or left the user's scope are skipped. If none remain, hxadmin shows "No rows selected." without calling the handler.

`confirm` opens the shared confirmation dialog with that text before the action runs.

## Action forms

Declare inputs with `fields`, a sequence of `ExtraField`, `CollectionField`, `ListField`, or (on `ModelView`) `RelationField` definitions, and optionally `field_choices` for [contextual choices and dependent pickers](forms.md#contextual-field-choices-and-dependent-pickers). When the operator chooses the action, hxadmin opens a dialog containing those fields and any `confirm` text. The handler runs on submission and receives the validated values as keyword arguments matching the field names (`RelationField` inputs are resolved to ORM instances or lists of instances through the target view's `get_query` and any `RelationChoices` scope; `CollectionField` and `ListField` inputs produce validated `dict` and `list` values).

```python
from datetime import date

from sqlalchemy import Select, false
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from hxadmin import (
    ActionResult,
    ChoiceContext,
    ExtraField,
    ModelView,
    RelationChoices,
    RelationField,
    action,
)
from myapp.models import Project, Task, User


def project_members(ctx: ChoiceContext[Task], query: Select[User]) -> Select[User]:
    project_id = ctx.forwarded.get("project")
    if project_id is None:
        return query.where(false())
    return query.where(User.projects.any(Project.id == int(project_id)))


class TaskView(ModelView[Task]):
    model = Task
    audit_fields = ("due_date", "assignee_id")

    @action(
        "reschedule",
        icon="calendar",
        audit=True,
        confirm="Change this task's due date?",
        fields=(ExtraField("due_date", "date", required=True),),
    )
    async def reschedule(
        self, request: Request, session: AsyncSession, obj: Task, *, due_date: date
    ) -> ActionResult:
        obj.due_date = due_date
        return ActionResult.message(f"Rescheduled to {due_date}.")

    @action(
        "reassign",
        icon="user-check",
        audit=True,
        fields=(
            RelationField("project", "Project", Project, required=True),
            RelationField("assignee", "Assignee", User),
        ),
        field_choices={
            "assignee": RelationChoices(query=project_members, forward=("project",)),
        },
    )
    async def reassign(
        self,
        request: Request,
        session: AsyncSession,
        obj: Task,
        *,
        project: Project,
        assignee: User | None,
    ) -> ActionResult:
        obj.project = project
        obj.assignee = assignee
        return ActionResult.message(f"Reassigned to {project.name}.")
```

Action fields use the same types, widgets, labels, choice lists, help text, required rules, `field_choices` dependencies, [structured JSON editors](forms.md#structured-json-editors-and-repeatable-fields), and custom `FormWidget` parsing and validation as [extra form fields](forms.md#form-only-fields). On a row action, `ChoiceContext.record` holds the target record; on a bulk action it is `None`. Action lookup and options routes enforce `is_action_allowed` and `is_record_action_allowed`. For example, an `int` field produces an `int`, a `decimal` produces a `Decimal`, a `date` produces a `date`, a `CollectionField` produces a `dict` (or `None` when nullable), a `ListField` produces a `list` (or `None` when nullable), and a `RelationField` produces a model instance (or list when `multiple=True`). Optional fields receive `None` when left blank, or `False` for an unchecked checkbox. A required checkbox must be checked. Field names must be unique Python identifiers accepted by the handler. Actions with fields must use `method="POST"`. On `TableView`, use `ExtraField`, `CollectionField`, and `ListField` (alongside `FieldChoices`, including `searchable=True`) instead of `RelationField`.

### Bulk action forms

The same `fields` argument works with `bulk=True` and `all_matching=True`. Operators enter the inputs once for the entire selection. A standard bulk handler receives its usual sequence of records, followed by the input keyword arguments. With `all_matching=True`, the handler receives batches and the same validated arguments for every batch.

```python
from collections.abc import AsyncIterator, Sequence

from hxadmin import ActionResult, ExtraField, FormError, ModelView, action


class TaskView(ModelView[Task]):
    model = Task

    @action(
        "set_priority",
        bulk=True,
        all_matching=True,
        fields=(ExtraField("priority", "int", required=True),),
    )
    async def set_priority(
        self,
        request: Request,
        session: AsyncSession,
        batches: AsyncIterator[Sequence[Task]],
        *,
        priority: int,
    ) -> ActionResult:
        if not 1 <= priority <= 5:
            raise FormError("Choose a priority from 1 to 5.", field="priority")
        count = 0
        async for batch in batches:
            for task in batch:
                task.priority = priority
            count += len(batch)
        return ActionResult.message(f"Updated {count} tasks.")
```

If an input fails validation, the dialog stays open with its submitted values and field errors. Raise `FormError(message, field="field_name")` from the handler for application-specific validation, or omit `field` for a form-wide error. hxadmin rolls back the request's transaction and redisplays the form. Leave transaction control to hxadmin for changes that must roll back together.

The action's ordinary permission checks apply both when opening the form and when submitting it. The checked keys or all-matching list query are carried through validation retries. For all-matching selection, membership is evaluated again at execution. With `audit=True`, the usual record changes are audited under the action name in the same transaction.

On a `TableView`, the form works identically and the handler receives the request's `AsyncConnection` and mapped records. Use the connection for updates, followed by the same input keyword arguments.

## Actions across all matching pages

Use `all_matching=True` on a bulk POST action to offer **Select all matching rows**. The handler runs once and receives an async iterator of batches for both individually checked rows and all-matching selections.

```python
from collections.abc import AsyncIterator, Sequence

from hxadmin import ActionResult, ModelView, action


class UserView(ModelView[User]):
    model = User
    list_filters = ("active",)

    @action("deactivate", bulk=True, all_matching=True)
    async def deactivate(
        self, request: Request, session: AsyncSession, batches: AsyncIterator[Sequence[User]]
    ) -> ActionResult:
        changed = 0
        async for batch in batches:
            for user in batch:
                if user.active and user.id != request.state.hxadmin_user.id:
                    user.active = False
                    changed += 1
        return ActionResult.message(f"Deactivated {changed} users.")
```

hxadmin captures the primary keys matching the operator's search, filters, and preset at submission. It checks record permissions before invoking the handler, then checks scope and permissions again as each batch is loaded. Records that leave the view's scope before loading are skipped. Selection order for all matching rows is unspecified.

Consume the iterator through to completion and leave transaction control to hxadmin. Process each batch as it arrives to keep memory use bounded. A failure rolls back database changes across batches. With `audit=True`, history is written in the same transaction as the changes. Table views receive batches of their mapped row objects and use the request's connection.

## Results

Return one of:

- `ActionResult.message(text, level="success" | "info" | "warning" | "error")`: re-render the list or detail panel the action ran from, with a toast;
- `ActionResult.redirect(url)`;
- `ActionResult.response(response)`: any Starlette response, for example a download.

Returning anything else counts as a failure. The toast shows in the bottom-right corner with an icon per level. Toasts pause while hovered, and error toasts stay until dismissed.

A row action that deletes its object should return a redirect, since there is no detail page left to show; if a POST action returns a message, hxadmin falls back to the list:

```python
    @action("purge", label="Delete with tasks", confirm="Delete this user and all their tasks?")
    async def purge(self, request: Request, session: AsyncSession, obj: User) -> ActionResult:
        await session.execute(delete(Task).where(Task.assignee_id == obj.id))
        await session.delete(obj)
        return ActionResult.redirect(admin.url(request, "/user/"))
```

`admin.url(request, path)` prefixes `path` with the admin's mount point, so the link survives a change of `prefix`. (`delete` is `sqlalchemy.delete` and `Task` comes from the models.)

## Errors

Any exception rolls back and shows a "<label> failed." toast; the traceback goes to the `hxadmin` logger. `HTTPException` is the exception: it propagates, so `raise HTTPException(status.HTTP_409_CONFLICT, "Already archived.")` shows its detail as an error toast over htmx and as the error page otherwise. To tell the user something without failing, return a message with `level="warning"` or `"error"` instead; the changes made so far are still committed.

## Downloads and GET actions

POST actions (the default) run over htmx. `method="GET"` actions are plain links and form submits, so a returned file downloads:

```python
from starlette.responses import JSONResponse


class UserView(ModelView[User]):
    model = User

    @action("download", label="Download data", method="GET")
    async def download(self, request: Request, session: AsyncSession, obj: User) -> ActionResult:
        await session.refresh(obj, ["tasks"])
        data = {"name": obj.name, "email": obj.email, "tasks": [t.title for t in obj.tasks]}
        headers = {"Content-Disposition": f'attachment; filename="user-{obj.id}.json"'}
        return ActionResult.response(JSONResponse(data, headers=headers))
```

A GET action runs from a plain link, so it must not change data: another site could trigger it (see [Cross-site requests](auth.md#cross-site-requests)). Use POST for anything with side effects.

Handlers get objects without eager-loaded relationships (unless your `get_query` adds loader options), and async SQLAlchemy cannot lazy-load them: `await session.refresh(obj, ["tasks"])` loads one before you touch it, as above.

## Permissions

Override `is_action_allowed` to limit who may run an action:

```python
class UserView(ModelView[User]):
    model = User

    def is_action_allowed(self, request: Request, name: str) -> bool:
        if name in ("deactivate", "purge"):
            return request.state.hxadmin_user.is_superuser
        return True
```

A disallowed action is not rendered anywhere, and its routes answer 403. `request.state.hxadmin_user` is the value your `auth` dependency returned; with the `auth` from [Getting started](getting-started.md), which returns a plain dict, `.is_superuser` would raise, so check whatever your `auth` returns.

### Permissions per action target

Use `is_record_action_allowed` to narrow an allowed action to specific records. For example, a team member may see all their team's tasks but use `mark_done` only on tasks assigned to them.

```python
class TaskView(ModelView[Task]):
    model = Task

    def is_record_action_allowed(self, request: Request, name: str, obj: Task) -> bool:
        user = request.state.hxadmin_user
        return name != "mark_done" or user.is_superuser or obj.assignee_id == user.id
```

The hook is synchronous and can run when rendering each row. Use loaded attributes, such as `assignee_id`. The built-in list and detail menus hide denied row actions. Both GET and POST routes check permissions again on the scoped record before invoking the handler. If permission is denied on a visible record, the route answers 403.

Bulk actions stay visible according to `is_action_allowed`. The server checks every selected record it can still resolve through `get_query`. A single record denial returns 403 for the whole bulk action before any rows are changed or audited. Records that are no longer in scope follow the normal [selection rules](#where-actions-appear).

For custom templates, filter `view.permitted_actions(request, bulk=False)` using `view.is_record_action_allowed(request, action.name, obj)`. If your handler requires an invariant to hold through concurrent writes, enforce it in the handler's database operation as well. The record hook covers the action targets. Your handler owns any additional records it loads or writes.
