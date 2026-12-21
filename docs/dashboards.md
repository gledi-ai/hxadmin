# Dashboards and reporting

Compose dashboards from Python using `Dashboard`, `MetricCard`, `Chart` and `DataTable`. Widgets use the admin shell and its light, dark and system themes. They load data on each request through the configured `AsyncSession` or `AsyncConnection` dependency.

## Configure the home dashboard

This example assumes a registered `TaskView` with identity `task` and scalar fields `id`, `title`, `status` and `priority`.

```python
from sqlalchemy import func, select

from hxadmin import Chart, Dashboard, DataTable, HxAdmin, MetricCard, ReportContext


def count_tasks(ctx: ReportContext):
    return select(func.count()).select_from(ctx.scope("task"))


def tasks_by_status(ctx: ReportContext):
    tasks = ctx.scope("task", "status")
    return (
        select(tasks.c.status.label("label"), func.count().label("value"))
        .group_by(tasks.c.status)
        .order_by(tasks.c.status)
    )


def recent_tasks(ctx: ReportContext):
    tasks = ctx.scope("task", "id", "title", "status", "priority")
    return select(tasks).order_by(tasks.c.id.desc()).limit(10)


reports = Dashboard(
    (
        MetricCard("Tasks", count_tasks, icon="list-checks", href="/task/", span=4),
        Chart("Tasks by status", tasks_by_status, span=8),
        DataTable(
            "Recent tasks",
            recent_tasks,
            columns={"title": "Task", "status": "Status", "priority": "Priority"},
        ),
    ),
    include_model_cards=True,
)

admin = HxAdmin(app, session=get_session, auth=current_user, dashboard=reports)

# Register TaskView as usual.
```

With no `dashboard` configured, the home page shows the existing model count cards. A configured dashboard replaces those cards by default. Use `include_model_cards=True` to append them below your widgets on the home page.

Widgets appear in declaration order. Each occupies a `span` from 1 to 12 in a twelve-column grid on wider content areas. On narrow content areas they stack in one column. The defaults are 4 for metric cards, 6 for charts and 12 for tables. Long tables scroll horizontally within their cards.

## Data sources

Each widget takes a title and a data source. A source can be a SQLAlchemy select statement (including compound selects), a synchronous query factory accepting `ReportContext` and returning such a statement, or an asynchronous provider accepting `ReportContext`. Providers may fetch data from the database or other services.

```python
async def high_priority_tasks(ctx: ReportContext):
    tasks = ctx.scope("task", "priority")
    stmt = select(func.count()).select_from(tasks).where(tasks.c.priority >= 4)
    return await ctx.database.scalar(stmt)


card = MetricCard("High priority", high_priority_tasks, icon="list-checks")
```

The context provides `ctx.request`, `ctx.user` (the authenticated user), `ctx.admin` and `ctx.database` (the request's session or connection). Providers run sequentially on the shared database dependency. Keep them read-only. Scope and limit queries at the database as appropriate, especially for tables and charts with many rows.

### Metric cards

A metric accepts a scalar result such as an integer, decimal, date, or string. A select must return at most one row; its first column supplies the value. `None` displays as an em dash, and zero displays as zero. Optional `description` appears below the value, `icon` is a bundled Lucide icon name, and `href` is a path relative to the admin mount (for example `/task/`).

### Charts

A chart uses the source's mapping rows in their returned order. Set `kind="bar"` for a horizontal bar chart (the default) or `kind="line"` for a line chart. Each row supplies a label and a finite numeric value (integer, float or `Decimal`). The defaults are the keys `label` and `value`; override these with `label_key` and `value_key`. SQL select sources return mapping rows using their column labels.

```python
async def weekly_volume(ctx: ReportContext):
    # An application service returning data already scoped to the current user.
    return await reporting_service.weekly_volume(ctx.user)


trend = Chart(
    "Weekly volume",
    weekly_volume,
    kind="line",
    label_key="week",
    value_key="total",
)
```

Negative and zero values are supported, and the line chart includes an expandable list of exact values. Charts are rendered server-side and require no additional JavaScript library. Empty results display a localized empty state.

### Data tables

A data table uses mapping rows and an ordered mapping of result keys to column labels. Selects supply rows automatically. Async providers can return dictionaries with the corresponding keys. Only configured columns are rendered, with the existing localized date and number formatting. Tables are read-only report results; sorting, filtering and row limits belong in the source query or provider.

## Authentication, permissions and row scoping

Home dashboards and registered report pages use the same `auth` dependency, locale and session or connection as the rest of the admin. Widget results are request-specific, and report responses carry `Cache-Control: private, no-store`.

When reporting on registered models or tables, build the query using `ctx.scope(identity, *fields)`. The helper checks the view's `is_accessible()` and `allows_operation(request, "view")`, applies its `get_query(request)` and returns a SQLAlchemy subquery containing the requested scalar columns. With no fields, use the subquery as the source for a row count. Compose expressions from the returned `.c` columns, including filters, grouping, aggregates and ordering. For reports joining multiple views, scope every view involved.

The scope helper also checks the existing query-field permission rules. Fields hidden for viewing or export, and fields with record-dependent view or export permissions, cannot be selected for SQL reporting because SQL aggregates and predicates can disclose restricted values. If a view or field is denied, the whole widget is omitted. A report involving record-dependent permissions can use a custom provider that applies the application's authorization rules to each row before returning values.

Every widget also accepts an optional `permission` callable receiving the `Request`. Returning false omits the widget without invoking its source.

```python
MetricCard(
    "Team activity",
    count_tasks,
    permission=lambda request: request.state.hxadmin_user.can_report,
)
```

Direct select objects and custom providers are application code, just like custom page handlers. They are responsible for authorizing and scoping their own data, including data from external services or queries that use tables independently of `ctx.scope`. Use the scope helper for admin view data so the existing view rules apply automatically.

If a widget's source fails, hxadmin logs the exception and shows a localized error on that card. Each widget uses a database savepoint so a failed query can roll back while the other widgets continue using the request database. An explicit `HTTPException` from a provider goes through the normal admin exception handler.

## Additional dashboards and custom pages

Register additional dashboards in the sidebar using an existing configuration or a different one.

```python
admin.add_dashboard("/reports", reports, title="Reports", category="Operations", icon="chart-column")
```

The page is available under the admin prefix and uses the same routing and authentication as [custom pages](pages.md). `include_model_cards` applies to the home page only.

You can also load widgets alongside your own page content. This example uses a session-based admin. For a Core admin, inject `AsyncConnection` using `admin.current_database`.

```python
from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from hxadmin import Page


@admin.page("/team", title="Team overview")
async def team(request: Request, session: Annotated[AsyncSession, Depends(admin.current_database)]):
    widgets = await reports.load(admin, request, session)
    return Page("team.html", {"widgets": widgets})
```

```jinja
{% extends "hxadmin/page.html" %}
{% import "hxadmin/_macros.html" as m with context %}
{% block body %}
  <p class="mb-4 text-fg-muted">Overview of team activity</p>
  {{ m.report_dashboard(widgets) }}
{% endblock %}
```

Page-level restrictions can be applied in a custom page handler before loading the widgets. Each widget and its query keep their own permission checks.

## Theming and localization

The widgets use the existing theme tokens, cards, stat and alert components. Override `hxadmin/components/report.html` in `templates_dir` to customize the widget rendering, or override `hxadmin/report.html` for registered report pages. See [Templates and theming](templates.md). Labels, titles and descriptions supplied in Python use the application's text. Built-in feedback, chart value controls, dates and numbers use hxadmin's request [locale](localization.md).

## Try it in the demos

- Run `make demo`, then open **Statistics**. The task cards retain links to the status-specific pages. Sign in as `grace@example.com` (password `demo`) to view only tasks from her projects.
- Run `make demo/tables` to see the inventory dashboard, including the daily stock movement line chart and recent movements. Open `/core-admin/` after sign-in to see the same reporting API used with a native Core connection.
