from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import Connection, Select, false, func, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request

from demos.audit import upgrade_audit_table
from demos.orm.auth import DEMO_PASSWORD, STAFF_EMAIL, authenticate, current_user, preferred_locale
from demos.orm.db import engine, get_session, sessionmaker
from demos.orm.models import Base, Project, Task, TaskStatus, User
from demos.orm.seed import seed
from hxadmin import (
    ActionResult,
    BadgeTone,
    Chart,
    ChoiceContext,
    CollectionField,
    CustomFilter,
    Dashboard,
    DataTable,
    ExtraField,
    Field,
    FieldAccess,
    FieldChoice,
    FieldChoices,
    FieldOperation,
    FieldPermission,
    FormError,
    FormRow,
    FormSection,
    FormTab,
    FormTabs,
    HxAdmin,
    ListField,
    ListPreset,
    MetricCard,
    ModelOperation,
    ModelView,
    Page,
    RelationChoices,
    RelationField,
    ReportContext,
    WriteProposal,
    action,
    define_approval_table,
    define_audit_table,
    define_saved_views_table,
)

audit_table = define_audit_table(Base.metadata)
approval_table = define_approval_table(Base.metadata)
saved_views_table = define_saved_views_table(Base.metadata)


def task_count(ctx: ReportContext, task_status: TaskStatus) -> Select[Any]:
    tasks = ctx.scope("task", "status")
    return select(func.count()).select_from(tasks).where(tasks.c.status == task_status)


def tasks_by_priority(ctx: ReportContext) -> Select:
    tasks = ctx.scope("task", "priority")
    return (
        select(tasks.c.priority.label("label"), func.count().label("value"))
        .group_by(tasks.c.priority)
        .order_by(tasks.c.priority)
    )


async def overdue_tasks(ctx: ReportContext) -> Sequence[Mapping[str, Any]]:
    tasks = ctx.scope("task", "title", "status", "due_date", "priority")
    stmt = (
        select(tasks)
        .where(tasks.c.due_date < datetime.now(UTC).date(), tasks.c.status != TaskStatus.done)
        .order_by(tasks.c.due_date)
        .limit(8)
    )
    return [dict(row) for row in (await ctx.database.execute(stmt)).mappings()]


task_dashboard = Dashboard(
    (
        *(
            MetricCard(
                task_status.value.capitalize(),
                lambda ctx, task_status=task_status: task_count(ctx, task_status),
                href=f"/stats/{task_status.value}",
                icon="list-checks",
            )
            for task_status in TaskStatus
        ),
        Chart("Tasks by priority", tasks_by_priority, span=5),
        DataTable(
            "Overdue tasks",
            overdue_tasks,
            columns={"title": "Task", "priority": "Priority", "due_date": "Due date"},
            span=7,
        ),
    ),
    include_model_cards=True,
)


def _upgrade_demo_schema(conn: Connection) -> None:
    inspector = inspect(conn)
    for table_name, column_name in (
        ("projects", "settings"),
        ("tasks", "labels"),
        ("tasks", "checklist"),
    ):
        existing = {column["name"] for column in inspector.get_columns(table_name)}
        if column_name not in existing:
            conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} JSON"))


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(upgrade_audit_table)
        await conn.run_sync(_upgrade_demo_schema)
    async with sessionmaker() as session:
        await seed(session)
    yield
    await engine.dispose()


app = FastAPI(title="Todo demo", lifespan=lifespan)
# Both demos run on 127.0.0.1, and cookies ignore the port, so each needs its own cookie name.
app.add_middleware(
    SessionMiddleware,
    secret_key="demo-only-not-a-secret",  # noqa: S106
    session_cookie="hxadmin_demo_session",
    https_only=False,
)
admin = HxAdmin(
    app,
    session=get_session,
    auth=current_user,
    locale_resolver=preferred_locale,
    title="Todo admin",
    login_url="/login",
    logout_url="/logout",
    templates_dir=Path(__file__).parent / "templates",
    audit_table=audit_table,
    audit_actor=lambda user: str(user.id),
    approval_table=approval_table,
    saved_views_table=saved_views_table,
    saved_view_owner=lambda request: str(request.state.hxadmin_user.id),
    dashboard=task_dashboard,
)
LOGIN_NOTE = (
    f"Sign in as ada@example.com for full access or {STAFF_EMAIL} for read-only access in French. "
    f"Sign in as grace@example.com to try delegated task access. Password is {DEMO_PASSWORD!r}."
)
TASK_OPERATOR_EMAIL = "grace@example.com"


@app.get("/login", response_model=None)
async def login_form(request: Request) -> HTMLResponse | RedirectResponse:
    if "user_id" in request.session:
        return RedirectResponse("/admin/", status_code=status.HTTP_303_SEE_OTHER)
    return admin.render_login(request, note=LOGIN_NOTE)


@app.post("/login", response_model=None)
async def login(
    request: Request, session: Annotated[AsyncSession, Depends(get_session)]
) -> HTMLResponse | RedirectResponse:
    form = await request.form()
    email = str(form.get("username", "")).strip()
    user = await authenticate(session, email, str(form.get("password", "")))
    if user is None:
        return admin.render_login(
            request,
            error="Wrong e-mail or password.",
            username=email,
            note=LOGIN_NOTE,
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    request.session.clear()
    request.session["user_id"] = user.id
    return RedirectResponse("/admin/", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/logout")
async def logout(request: Request) -> RedirectResponse:
    request.session.clear()
    return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)


class DemoPermissions:
    def is_operation_allowed(self, request: Request, operation: ModelOperation) -> bool:
        return operation == "view" or request.state.hxadmin_user.email not in {
            STAFF_EMAIL,
            TASK_OPERATOR_EMAIL,
        }

    def is_action_allowed(self, request: Request, name: str) -> bool:
        return self.is_operation_allowed(request, "edit")


def email_access(request: Request, operation: FieldOperation, obj: User | None) -> FieldAccess:
    return (
        FieldAccess.HIDDEN
        if request.state.hxadmin_user.email == STAFF_EMAIL
        else FieldAccess.EDITABLE
    )


def assignment_access(request: Request, operation: FieldOperation, obj: Task | None) -> FieldAccess:
    return (
        FieldAccess.READ_ONLY
        if request.state.hxadmin_user.email == TASK_OPERATOR_EMAIL
        else FieldAccess.EDITABLE
    )


def priority_access(request: Request, operation: FieldOperation, obj: Task | None) -> FieldAccess:
    if (
        request.state.hxadmin_user.email == TASK_OPERATOR_EMAIL
        and obj is not None
        and obj.status == TaskStatus.done
    ):
        return FieldAccess.READ_ONLY
    return FieldAccess.EDITABLE


def project_member_assignees(ctx: ChoiceContext[Task], query: Select[User]) -> Select[User]:
    project_id = ctx.forwarded.get("project")
    if project_id is None:
        return query.where(false())
    try:
        pid = int(project_id)
    except (TypeError, ValueError):
        return query.where(false())
    return query.where(User.projects.any(Project.id == pid))


def task_status_choices(ctx: ChoiceContext[Task]) -> Sequence[tuple[str, str]]:
    all_choices = [
        (TaskStatus.todo.value, "To do"),
        (TaskStatus.doing.value, "Doing"),
        (TaskStatus.done.value, "Done"),
    ]
    user = ctx.user
    if user.email != TASK_OPERATOR_EMAIL:
        return all_choices
    if ctx.record is not None and (
        ctx.record.status == TaskStatus.done or ctx.record.assignee_id == user.id
    ):
        return all_choices
    return [choice for choice in all_choices if choice[0] != TaskStatus.done.value]


def task_priority_choices(ctx: ChoiceContext[Task]) -> Sequence[tuple[int, str]]:
    if ctx.forwarded.get("status") == TaskStatus.done.value:
        return ((1, "1 — High"), (2, "2 — Medium"), (3, "3 — Normal"))
    return (
        (1, "1 — High"),
        (2, "2 — Medium"),
        (3, "3 — Normal"),
        (4, "4 — Low"),
        (5, "5 — Backlog"),
    )


@admin.register
class UserView(DemoPermissions, ModelView[User]):
    model = User
    delete_preview = True
    field_permissions: ClassVar[Mapping[str, FieldPermission[User]]] = {"email": email_access}
    category = "People"
    icon = "users"
    list_columns = ("name", "email", "projects")
    detail_columns = ("name", "email", "projects", "tasks")
    searchable = ("name", "email")
    default_sort = ("name", "asc")
    form_fields = (
        Field("name", "str", help_text="Full name"),
        Field("email", "str", "E-mail", widget="email"),
        "projects",
    )


@admin.register
class ProjectView(DemoPermissions, ModelView[Project]):
    model = Project
    delete_preview = True
    related_create = ("tasks",)
    form_fields = (
        "name",
        "members",
        "description",
        CollectionField(
            "settings",
            fields=(
                Field("repository", "str", widget="url", help_text="Source repository URL"),
                Field(
                    "visibility",
                    "enum",
                    choices=(
                        ("public", "Public"),
                        ("internal", "Internal"),
                        ("private", "Private"),
                    ),
                    default="internal",
                ),
                CollectionField(
                    "notifications",
                    fields=(
                        Field("enabled", "bool", default=False),
                        Field("channel", "str", help_text="Chat channel such as #team"),
                    ),
                ),
            ),
            layout=(FormRow(("repository", "visibility")), "notifications"),
        ),
    )
    form_inlines = ("tasks",)
    form_layout = (
        FormTabs(
            "Project settings",
            (
                FormTab("Overview", (FormRow(("name", "members")), "description")),
                FormTab("Configuration", ("settings",)),
                FormTab("Tasks", ("tasks",)),
            ),
        ),
    )
    category = "Work"
    icon = "folder-kanban"
    list_columns = ("name", "description", "members")
    searchable = ("name", "description")


@admin.register
class TaskView(DemoPermissions, ModelView[Task]):
    model = Task
    can_bulk_delete = True
    field_permissions: ClassVar[Mapping[str, FieldPermission[Task]]] = {
        "project": {"edit": assignment_access},
        "assignee": {"edit": assignment_access},
        "priority": {"edit": priority_access},
    }
    field_choices: ClassVar[Mapping[str, FieldChoice[Task]]] = {
        "assignee": RelationChoices(query=project_member_assignees, forward=("project",)),
        "status": FieldChoices(choices=task_status_choices),
        "priority": FieldChoices(choices=task_priority_choices, forward=("status",)),
    }
    prevent_stale_writes = True
    form_fields = (
        "title",
        "project",
        "assignee",
        "status",
        "priority",
        "due_date",
        ListField(
            "labels",
            Field("label", "str", required=True),
            help_text="Short tags used to group tasks.",
        ),
        ListField(
            "checklist",
            CollectionField(
                "item",
                fields=(
                    Field("title", "str", required=True),
                    Field("done", "bool"),
                ),
                layout=(FormRow(("title", "done")),),
            ),
            help_text="Ordered subtasks tracked inside this task.",
        ),
    )
    form_layout = (
        FormSection("Task", ("title", FormRow(("project", "assignee")))),
        FormSection("Planning", (FormRow(("status", "priority")),)),
        FormSection("Checklist & labels", ("labels", "checklist")),
        FormSection("Schedule", ("due_date",), collapsed=True),
    )
    audit_fields = ("title", "status", "priority", "due_date", "assignee_id", "labels", "checklist")
    approval_fields = ("due_date",)
    can_restore = True
    can_reverse = True
    category = "Work"
    icon = "list-checks"
    list_columns = ("title", "status", "priority", "due_date", "project", "assignee")
    list_editable = ("status", "priority")
    searchable = ("title", "project.name", "assignee.email")
    sortable = ("title", "status", "priority", "due_date", "project.name", "assignee.email")
    default_sort = ("due_date", "asc")
    page_size = 5
    list_filters = ("status", "priority", "due_date", "title", "project", "assignee")
    custom_filters = (
        CustomFilter(
            "assigned_to_me",
            "Assigned to me",
            lambda request: Task.assignee_id == request.state.hxadmin_user.id,
        ),
        CustomFilter(
            "overdue",
            "Overdue",
            lambda _: (Task.due_date < datetime.now(UTC).date()) & (Task.status != TaskStatus.done),
        ),
    )
    list_presets = (
        ListPreset("open", "Open tasks", filters={"status": ("todo", "doing")}),
        ListPreset("unassigned", "Unassigned", filters={"assignee.empty": "1"}),
    )
    default_list_preset = "open"
    export_formats = ("csv", "xlsx")
    export_columns = ("id", *list_columns)
    import_formats = ("csv", "xlsx")
    import_columns = ("title", "project", "status", "priority", "due_date", "assignee")
    import_match_fields = ("id",)
    import_update_columns = ("title", "status", "priority", "due_date", "assignee")
    badges: ClassVar[Mapping[str, Mapping[str, BadgeTone]]] = {
        "status": {"todo": "neutral", "doing": "accent", "done": "success"}
    }

    def get_query(self, request: Request) -> Select[Task]:
        stmt = super().get_query(request)
        user = request.state.hxadmin_user
        if user.email == TASK_OPERATOR_EMAIL:
            return stmt.where(Task.project.has(Project.members.any(User.id == user.id)))
        return stmt

    def is_operation_allowed(self, request: Request, operation: ModelOperation) -> bool:
        if request.state.hxadmin_user.email == TASK_OPERATOR_EMAIL:
            return operation in ("view", "edit")
        return super().is_operation_allowed(request, operation)

    def is_restore_allowed(self, request: Request, values: Mapping[str, Any]) -> bool:
        # The scoped task operator cannot create records. Other creators see all projects.
        return self.allows_operation(request, "create")

    def is_record_action_allowed(self, request: Request, name: str, obj: Task) -> bool:
        user = request.state.hxadmin_user
        return user.email != TASK_OPERATOR_EMAIL or obj.assignee_id == user.id

    def is_approval_allowed(self, request: Request, obj: Task) -> bool:
        return request.state.hxadmin_user.email not in {STAFF_EMAIL, TASK_OPERATOR_EMAIL}

    def validate_write(self, request: Request, obj: Task | None, proposal: WriteProposal) -> None:
        user = request.state.hxadmin_user
        if user.email != TASK_OPERATOR_EMAIL or obj is None:
            return
        assignee = str(obj.assignee_id) if obj.assignee_id is not None else None
        if proposal.values.get("assignee", assignee) != assignee:
            raise FormError("Only a manager can change the assignee.", field="assignee")
        if proposal.values.get("project", str(obj.project_id)) != str(obj.project_id):
            raise FormError("Only a manager can change the project.", field="project")
        if (
            proposal.values.get("status") == TaskStatus.done
            and obj.status != TaskStatus.done
            and obj.assignee_id != user.id
        ):
            raise FormError("You can only complete tasks assigned to you.", field="status")

    async def on_save(
        self, request: Request, session: AsyncSession, obj: Task, *, created: bool
    ) -> None:
        obj.title = obj.title.strip()
        if obj.title.lower() == "todo":
            raise FormError("Give the task a real title.", field="title")

    @action(
        "mark_done",
        label="Mark done",
        bulk=True,
        all_matching=True,
        confirm="Mark the selected tasks as done?",
        audit=True,
    )
    async def mark_done(
        self, request: Request, session: AsyncSession, batches: AsyncIterator[Sequence[Task]]
    ) -> ActionResult:
        count = 0
        async for batch in batches:
            for task in batch:
                task.status = TaskStatus.done
            count += len(batch)
        return ActionResult.message(f"{count} task(s) marked done.")

    @action("raise_priority", label="Raise priority", icon="arrow-up", audit=True)
    async def raise_priority(
        self, request: Request, session: AsyncSession, obj: Task
    ) -> ActionResult:
        if obj.priority <= 1:
            return ActionResult.message("Already at top priority.", level="warning")
        obj.priority -= 1
        return ActionResult.message(f"Priority raised to {obj.priority}.")

    @action(
        "set_priority",
        label="Set priority",
        icon="list-ordered",
        bulk=True,
        all_matching=True,
        audit=True,
        fields=(ExtraField("priority", "int", required=True, help_text="Choose 1 to 5."),),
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
        return ActionResult.message(f"Priority set to {priority} for {count} task(s).")

    @action(
        "reassign",
        label="Reassign",
        icon="user-check",
        audit=True,
        fields=(
            RelationField("project", "Project", Project, required=True),
            RelationField("assignee", "Assignee", User),
        ),
        field_choices={
            "assignee": RelationChoices(query=project_member_assignees, forward=("project",)),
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
        target_name = assignee.name if assignee is not None else "Unassigned"
        return ActionResult.message(f"Moved to {project.name} ({target_name}).")

    @action(
        "add_labels",
        label="Add labels",
        icon="tag",
        bulk=True,
        audit=True,
        fields=(
            ListField(
                "labels",
                Field("label", "str", required=True),
                required=True,
                help_text="Labels to add to every selected task.",
            ),
        ),
    )
    async def add_labels(
        self,
        request: Request,
        session: AsyncSession,
        objs: Sequence[Task],
        *,
        labels: list[str],
    ) -> ActionResult:
        for task in objs:
            merged = list(dict.fromkeys([*(task.labels or []), *labels]))
            task.labels = merged
        return ActionResult.message(f"Added {len(labels)} label(s) to {len(objs)} task(s).")


admin.add_dashboard(
    "/stats", task_dashboard, title="Statistics", category="Reports", icon="chart-column"
)


@admin.route("/stats/{status}", title="Tasks by status")
async def tasks_by_status(
    request: Request, status: TaskStatus, session: Annotated[AsyncSession, Depends(get_session)]
) -> Page:
    view = admin.views["task"]
    if not view.is_accessible(request) or not view.allows_operation(request, "view"):
        raise HTTPException(403)
    stmt = view.get_query(request).where(Task.status == status).order_by(Task.due_date, Task.id)
    tasks = (await session.scalars(stmt)).all()
    return Page("stats_status.html", {"status": status, "tasks": tasks})
