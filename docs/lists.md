# Lists and filters

The list page at `/{prefix}/{identity}/` searches, sorts, filters and paginates through query parameters, so every state has a URL you can bookmark or share:

| Parameter | Meaning |
|---|---|
| `q` | Search over `searchable` columns (without any, the search box is disabled) |
| `sort`, `dir` | Sort column and `asc` / `desc`; ties are broken by primary key; with no sort, rows keep `get_query`'s own order, then primary key |
| `page`, `size` | Page number and page size (one of `page_size_options`) |
| `f.<name>...` | Filters, below |
| `advanced` | JSON condition tree from the advanced filter builder |
| `preset` | A named list preset, a personal saved view, or `all` |

Invalid simple list parameters fall back to the defaults, and a page past the end shows the last page. Invalid advanced filter expressions return HTTP 400. Requests with `HX-Request: true` get only the table partial, plus out-of-band updates for the filter summaries, the Reset button and the export links, so an open column filter popover stays open while the table refreshes.

## Named list presets

Use `ListPreset` on a `ModelView` or `TableView` to give operators one-click access to recurring lists.

```python
from hxadmin import ListPreset, ModelView


@admin.register
class TaskView(ModelView[Task]):
    model = Task
    list_filters = ("status", "assignee", "priority")
    list_presets = (
        ListPreset("open", "Open tasks", filters={"status": ("todo", "doing")}),
        ListPreset("unassigned", "Unassigned", filters={"assignee.empty": "1"}),
        ListPreset("urgent", "Urgent", filters={"priority.min": "3"}, sort=("priority", "desc")),
    )
    default_list_preset = "open"
```

Each key must be unique and use lowercase letters, digits, hyphens, or underscores. Start with a letter or digit. Leave `all` and the `saved-` prefix for hxadmin. Filter keys and values use the same format as [list filters](#filters) with the `f.` prefix omitted. A sequence supplies multiple values. A preset can also supply `search`, `sort`, and `page_size`. Configuration errors raise when the view is registered.

The default preset applies when opening the list without query parameters. Choose **All** to open the full authorized list. Selecting a preset starts at page one with its configured search, sort, and filters. Operators can edit the controls and clear filters. The list URL preserves those changes as well as the selected preset, and exports use the same state. A URL such as `?preset=open&f.priority.min=3` starts with the named preset and adds a minimum priority. An unknown preset key returns 404.

### Personal saved views

Enable personal views with a table and an owner resolver. Register the table on your application metadata and create it through the same migrations as your other tables.

```python
from hxadmin import HxAdmin, define_saved_views_table

saved_views = define_saved_views_table(Base.metadata)
admin = HxAdmin(
    app,
    session=get_session,
    auth=current_user,
    saved_views_table=saved_views,
    saved_view_owner=lambda request: str(request.state.hxadmin_user.id),
)
```

Return a stable, unique key for each signed-in operator. Include the tenant in the key when the same user needs separate lists per tenant. Return `None` to disable personal views for a request.

Set up the list and open **Saved views** to save its search, filters, sort, and page size. Select a personal view to rename it, update it from the list, make it the default, or delete it. A personal default takes precedence when opening the bare list URL. Choose **Use app default** to clear it. Saved names must be unique per operator and list.

Choose **Shareable link** to open a URL containing the current search, filters, and sort without the personal view ID. The recipient sees matching rows within their own access scope. Try preset tabs and personal views on **Tasks** in the ORM demo.

## Table

The header shows the plural name with the row count ("Tasks · 6", updated as you search and filter) and the New button. The table sits in a bordered card that scrolls within the viewport, with a sticky header. The first non-primary-key text or relation column takes the remaining width and links to the current row's detail page when `can_view` is enabled. If no column fits that rule, the first column links to the row and an empty column takes the remaining width. With `list_columns = ("id", "title", "status")`, the row link is `title`.

To make related records clickable, include their to-one relationships in both `list_columns` and `list_relation_links`. For example, set `list_relation_links = ("product", "warehouse")` to link those names to their detail pages. hxadmin uses the related view's `display()` for the label and shows plain text if the related view is unavailable or inaccessible. hxadmin chooses the current row's link from the remaining columns.

To-many relations show a row count. Enums and declared bools appear as [badges](views.md#badges), other bools as a check or cross, and missing values as `—`. Numbers are right-aligned with tabular figures. Checked rows are highlighted.

With no rows, the table is replaced by an empty state: "No tasks yet" (with a "New task" button when `can_create`), or "No tasks match these filters" with a "Reset filters" button when a search or filter is active.

Below the `sm` breakpoint, rows render as stacked cards instead: a checkbox, the primary column as the title, the next three list columns as `label: value` pairs, and the row menu. The search box shares the first toolbar row with Export, the filter buttons scroll horizontally on the row below, and a Select all checkbox sits above the cards.

## Searching and sorting related records

Use `relationship.column` in `searchable` or `sortable` to follow one to-one relationship. For example, the Tasks search box can match a task title, project name, or assignee email.

```python
@admin.register
class TaskView(ModelView[Task]):
    model = Task
    list_columns = ("title", "project", "assignee")
    searchable = ("title", "project.name", "assignee.email")
    sortable = ("title", "project.name", "assignee.email")
    default_sort = ("project.name", "asc")
```

The first sort path for a displayed relationship controls its column header. In this example, clicking **Assignee** sorts by email. A related column can also be searched or sorted when its relationship is absent from `list_columns`.

If the related model has a registered view, search and sort use rows allowed by that view's `is_accessible` and `get_query`. Missing or inaccessible related values sort last in both directions. Ties are broken by the current model's primary key. List exports apply the same search and ordering.

## Inline editing

Set `list_editable` to add an edit button next to selected values in the main list. Open a cell editor, change the value, and choose **Save**. Each save refreshes the list with the current search, filters, sort, and page. If a change makes a row stop matching a filter, the row drops out of the list. Validation errors appear beside the field so you can correct the value in place.

```python
@admin.register
class TaskView(ModelView[Task]):
    model = Task
    list_columns = ("title", "status", "priority")
    list_editable = ("status", "priority")
```

Use writable short text, boolean, enum, or numeric columns that appear in both the list and the edit form. Nullable fields can be cleared when the edit form permits an empty value. Relationship fields, foreign keys, primary keys, password widgets, and uploads are excluded.

Inline editing uses the view's [edit permission and row scope](views.md#permissions-per-operation) and enforces any configured [`field_choices`](forms.md#contextual-field-choices-and-dependent-pickers) (including rejecting cell edits that would invalidate another dependent field on the record). It runs `on_save_form` with an empty `extra` mapping, then `on_save` with `created=False`. Changes to configured [audit fields](audit.md) are recorded with the save. Try editing **Status** or **Priority** in the ORM demo's **Tasks** list.

Enable [stale-edit protection](forms.md#stale-edits) to keep a cell draft and show the current value when another write intervenes.

## Filters

```python
@admin.register
class TaskView(ModelView[Task]):
    model = Task
    list_filters = ("status", "priority", "due_date", "title", "project", "assignee")
```

With the [docs models](getting-started.md#the-models-in-these-docs), this gives `status` checkboxes (todo, doing, done), a `priority` and a `due_date` range, a "Contains…" box for `title`, and checkboxes of projects and users. `due_date` and `assignee` are nullable, so they also get **Empty**: "tasks without a due date" is `?f.due_date.empty=1`, and "unassigned or assigned to user 1" is `?f.assignee=1&f.assignee.empty=1`.

`list_filters` names columns or many-to-one relations. The control follows the column type:

| Column type | Control | Query parameters | Matches |
|---|---|---|---|
| enum, bool | checkboxes | `f.status=todo&f.status=doing`; bool uses `true` / `false` | any checked value |
| int, float, numeric, date, datetime, time | from / to inputs | `f.priority.min=2&f.priority.max=4` | inclusive range |
| string, text, uuid, other types | text box | `f.title=report` | case-insensitive substring of the value cast to text |
| many-to-one relation | checkboxes of related rows | `f.project=3` (primary key; `;`-joined if composite) | any checked row |

Range bounds are written back the way their inputs write them (`2026-02-01` on a datetime becomes `2026-02-01T00:00`). A datetime bound with a UTC offset on a column without time zone is converted to UTC; a time bound with an offset on such a column is ignored. Values no database could compare, such as non-finite numbers, are ignored.

Nullable columns and optional relations get an extra **Empty** checkbox (`f.<name>.empty=1`) that also matches rows without a value. Different filters combine with AND.

Relation filters load 20 options at a time, ordered by related primary key. Open the filter to browse, or type to search all available options. Choose **More results** to keep browsing and check multiple records across searches. Checked records stay visible when the option search changes. **Empty** also matches rows with no related record, and the filter URL still stores the checked primary keys.

When a related view is registered, the options and selected labels use its `get_query`. An inaccessible related view hides the filter. Set `searchable` on the related view to search those columns in the database before fetching options. For example, set `searchable = ("email",)` on `UserView` to find assignees by email. Without configured search columns, hxadmin checks the displayed labels in batches. Configure `searchable` for large related tables.

Matching a checked row compares primary keys and narrows the list's own authorized query. Filters on to-many relations, on the side of a one-to-one without the foreign key, and on JSON columns raise at registration.

Each visible filter gets its own pill in the toolbar: dashed with a `+` icon and the label when inactive, solid with the label and a summary of the active value when it has one. The summary shows up to two values as badges (otherwise "N selected"), a range as `≥ 2`, `≤ 5` or `2–5`, and text as the quoted value, with "+ Empty" appended when set (or "Empty" alone).

Clicking a pill opens its popover, and changes apply immediately. Every popover ends with Empty (nullable filters only) and Clear:

- choice filters use a search box to narrow the checkbox list;
- relation filters use a server-side search and a paged checkbox list;
- numeric ranges: From and To number inputs;
- date, datetime and time ranges: From and To [date pickers](forms.md#dates-and-times), which submit ISO values (`2026-09-23`, `2026-09-23T14:30`, `14:30`) under the same `f.<name>.min` / `.max` names;
- text: one "Contains…" input.

A Reset button appears once any filter is active. Sorting, paging, actions, export and returning to the list after a delete keep the active filters.

## Advanced filters

Choose **Advanced filters** to combine conditions using **Match all** (AND) or
**Match any** (OR). Each condition selects a field declared in `list_filters`,
an operator, and a value where the operator requires one. Add groups to express
conditions such as `priority >= 4 AND (status = doing OR assignee is empty)`.
The column filters and search box also narrow the result.

| Field type | Operators |
|---|---|
| Text, UUID and other text-cast fields | Contains, does not contain, equals, does not equal, starts with, ends with |
| Number, date, datetime, time | Equals, does not equal, greater than, greater than or equal, less than, less than or equal |
| Enum, boolean, many-to-one relation | Equals, does not equal |
| Nullable fields | Is empty, is not empty |

Text comparisons ignore case and treat percent and underscore literally. Empty
means SQL NULL. Other scalar comparisons exclude NULL, so include an empty
condition in an OR group when missing values should also match. Relation
comparisons use the related view's access scope and searchable options.

The advanced filter is stored in the list URL. It survives pagination, sorting,
exports, all-matching bulk actions and personal saved views. Apply commits the
conditions to the list. Clear removes the advanced conditions, and the list's
Reset button removes both kinds of filters.

### Custom filters

Declare named SQL predicates to let operators select business-specific
conditions. The predicate receives the current request and returns a SQLAlchemy
boolean expression. It is combined with the view's scoped query alongside the
other conditions. It can refer to authenticated user information, calculate
relative dates, or use SQL subqueries for related records.

```python
from datetime import UTC, datetime

from hxadmin import CustomFilter, ModelView


@admin.register
class TaskView(ModelView[Task]):
    model = Task
    list_filters = ("status", "priority", "due_date", "assignee")
    custom_filters = (
        CustomFilter(
            "assigned_to_me",
            "Assigned to me",
            lambda request: Task.assignee_id == request.state.hxadmin_user.id,
        ),
        CustomFilter(
            "overdue",
            "Overdue",
            lambda request: Task.due_date < datetime.now(UTC).date(),
        ),
    )
```

Custom filters use the **Matches** operator and do not require a value. They work
on ORM and native Core table views. For a table view, return an expression using
its table columns. The predicate should return an expression without executing
queries or modifying data, since it is evaluated every time the list, export or
all-matching action resolves its membership.

### Advanced list presets

Use `FilterGroup` and `FilterRule` to provide advanced conditions in a named preset.
For example, on the preceding task view:

```python
from hxadmin import FilterGroup, FilterRule, ListPreset

list_presets = (
    ListPreset(
        "attention",
        "Needs attention",
        advanced=FilterGroup(
            "or",
            (
                FilterRule("overdue", "matches"),
                FilterGroup(
                    "and",
                    (FilterRule("priority", "gte", "4"), FilterRule("assignee", "empty")),
                ),
            ),
        ),
    ),
)
```

Rules use the field's name, operator identifier and optional string value.
The operator identifiers are `contains`, `not_contains`, `eq`, `ne`,
`starts_with`, `ends_with`, `gt`, `gte`, `lt`, `lte`, `empty`,
`not_empty` and `matches`. Presets are validated during view registration.
Invalid advanced filter URLs, including unavailable fields, are rejected with
HTTP 400 so an invalid condition cannot expand an export or bulk action.
Advanced groups are limited to four levels, 32 conditions or nested groups,
and 4096 characters of URL-encoded filter state.

Try the advanced filter builder on **Tasks** in the ORM demo, including the
**Overdue** and **Assigned to me** custom filters.

## Row menu

When the view has Edit, Delete or a permitted row action, every row has a `⋯` button in its last column, always visible, opening a menu with View (when `can_view`), Edit (when `can_edit`), the row's permitted actions, a separator, then Delete in danger colour (when `can_delete`). Delete opens the shared confirm dialog or the [deletion impact preview](views.md#deletion-previews) when enabled. Custom actions with `confirm` open the shared dialog. Choosing any item closes the menu. The menu is keyboard-navigable: arrows move, Home and End jump, Esc closes and returns focus to the button.

## Pagination

Below the table, "Showing 1–25 of 60" sits next to a Rows per page select (`page_size_options`, default `page_size`), First, Previous, Next and Last buttons, and "Page 1 of 3". Changing the page size returns to page 1.

## Bulk actions

Set `can_bulk_delete = True` on a view to add **Delete selected**. Check individual rows, or select the current page and choose **Select all N matching rows** to include every page of the current search, filters, and preset. The next page shows the [deletion impact preview](views.md#deletion-previews). Confirmation rechecks membership and permissions for the entire selection and deletes the selected records in one transaction.

Rows have checkboxes when the view has permitted bulk deletion, bulk actions or `export_formats`. The selection toolbar shows a count, the available bulk actions, an Export menu when enabled, and a **Clear selection** button. The select-all checkbox shows an indeterminate state when some visible rows are checked. Sorting, paging, filtering, or running an action clears a selection of individual rows.

Bulk [action forms](actions.md#action-forms) open a dialog for inputs and keep the selected records through validation retries.

If an action [supports all matching rows](actions.md#actions-across-all-matching-pages), checking the whole page offers **Select all N matching rows** when there are results on other pages. Choose it to act on the current search, filters, and preset across pages. The confirmation shows how many rows match. Sorting and paging keep this selection. Changing the search, filters, or preset, clearing the selection, or completing an action resets it.

[List and field permissions](views.md#permissions-per-field) apply per record. Hidden values are omitted from desktop cells and mobile cards. List-cell editors are available only for visible, editable fields on records the user can edit. Protected fields that may be hidden are excluded from search, sorting and built-in filters.
