# Views

A `ModelView[T]` subclass configures one SQLAlchemy model. Register it with `@admin.register`; configuration errors (unknown column names, unsortable default sort, unfilterable filters, unknown export formats) raise at registration.

```python
@admin.register
class TaskView(ModelView[Task]):
    model = Task
    name = "Task"  # default: the model class name
    name_plural = "Tasks"  # default: name + "s", so set it for "Category" -> "Categories"
    identity = "task"  # URL segment; default: model name, lower-case
    category = "Work"  # sidebar group
    icon = "table"  # any Lucide icon name; unknown names raise ValueError at registration
```

## SQLAlchemy Core tables

Use `TableView` with a FastAPI dependency that yields an `AsyncConnection`.
For example, an application that already defines a `products` table and maps its rows
to an immutable domain object can reuse that mapper.

```python
from collections.abc import AsyncIterator, Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncConnection

from hxadmin import HxAdmin, TableView
from myapp.auth import current_admin_user
from myapp.db import engine, products
from myapp.products import Product, product_from_row


async def get_connection() -> AsyncIterator[AsyncConnection]:
    async with engine.connect() as connection:
        yield connection


admin = HxAdmin(app, connection=get_connection, auth=current_admin_user)


@admin.register
class ProductView(TableView[Product]):
    table = products
    searchable = ("name",)
    list_filters = ("stock",)
    export_formats = ("csv",)

    def map_row(self, row: Mapping[str, Any]) -> Product:
        return product_from_row(row)
```

The table needs a declared primary key, which can contain multiple columns. List and
form configuration use SQLAlchemy column keys. The default mapper creates an object
with those keys as attributes. A custom mapper can return an immutable domain object
and use its own field names. Hxadmin keeps the original SQL values for record identity,
forms, audit history and stale-write checks.
For a custom primary-key type without a declared Python type, hxadmin passes the decoded
string from the record URL to the column's bind processor.

Override `get_query(request)` to scope access. Select the table's columns and return
one row per record. You can pass additional values to `map_row` by selecting uniquely
labeled expressions, such as a warehouse name from a join. A newly inserted record must
be visible through this query for the create to commit.

Table views support generated CRUD, [list-cell editing](lists.md#inline-editing),
search, sorting, scalar filters, [contextual field choices](forms.md#contextual-field-choices-and-dependent-pickers)
(including searchable `FieldChoices` using `ctx.database`), [Data import](import.md), [export](export.md),
[file uploads](forms.md#file-and-image-fields), [audit history](audit.md) and
[approvals](approvals.md). Configure audit and approval tables on the admin using
the same database as the Core table. ORM relationship widgets, `RelationChoices`, related tabs and
inline collections are configured on `ModelView`.

Display hooks, permission hooks and `validate_write` receive the mapped object.
`on_table_save(request, connection, obj, *, created, extra)` runs after the row is
written so the hook can use values assigned by the database. It also receives
validated `ExtraField` inputs from interactive forms. `on_table_delete(request,
connection, obj)` runs before deleting the row. Use the supplied connection for
additional statements in the same transaction. Row and bulk [actions](actions.md)
receive the connection and mapped object or list of mapped objects. Declare
[action forms](actions.md#action-forms) with `ExtraField` values to receive typed
inputs as keyword arguments alongside the connection and action targets.

Yield a request-scoped connection from `engine.connect()` and let hxadmin commit
generated writes. Stale-write protection is enabled for edit forms and list cells
on PostgreSQL and SQLite with aiosqlite. Configure one database dependency per
`HxAdmin` instance. An app can mount instances under separate prefixes.

## Options

| Attribute | Default | Meaning |
|---|---|---|
| `list_columns` | all columns | Columns and relations shown in the list |
| `field_permissions` | `{}` | [Dynamic access rules](#permissions-per-field) for individual fields |
| `field_choices` | `{}` | [Contextual choices and dependent pickers](forms.md#contextual-field-choices-and-dependent-pickers) |
| `list_editable` | `()` | Writable scalar columns [editable from the list page](lists.md#inline-editing) |
| `list_presets` / `default_list_preset` | `()` / `None` | [Named list presets](lists.md#named-list-presets) and the optional default key |
| `list_relation_links` | `()` | To-one relationships in `list_columns` that link to their related records |
| `detail_columns` | all columns and relations | Fields on the detail page |
| `related_create` | `()` | One-to-many detail tabs that can create child records |
| `audit_fields` | `()` | Mapped columns to track in [Audit history](audit.md) |
| `can_restore` | `False` | Recover deleted records from [audit history](audit.md#restore-deleted-records) |
| `can_reverse` | `False` | Reverse historical updates from [audit history](audit.md#reverse-a-change) |
| `approval_fields` | `()` | Audited scalar fields that require [a change request](approvals.md) on existing records |
| `searchable` | `()` | Columns and [to-one relation paths](lists.md#searching-and-sorting-related-records) searched by `?q=` (case-insensitive substring) |
| `sortable` | direct columns in `list_columns` | Columns and [to-one relation paths](lists.md#searching-and-sorting-related-records) accepted by `?sort=` |
| `default_sort` | `None` | `("column", "asc" \| "desc")` |
| `page_size` / `page_size_options` | `25` / `(5, 10, 25, 50, 100)` | Pagination |
| `list_filters` | `()` | Filter panel; see [Lists and filters](lists.md) |
| `custom_filters` | `()` | Named SQL predicates for [advanced filters](lists.md#custom-filters) |
| `form_fields` / `form_exclude` | derived / `()` | See [Forms](forms.md) |
| `form_inlines` | `()` | One-to-many relationships edited in the [parent form](forms.md#editing-related-records-inline) |
| `form_layout` | `()` | [Rows, sections and tabs](forms.md#organizing-forms) shared by create and edit |
| `create_form_layout` / `edit_form_layout` | `None` | Override the shared layout for one operation |
| `export_formats` / `export_columns` / `export_max_rows` | `()` / list columns / `10_000` | See [Export](export.md) |
| `import_columns` | `()` | Opt in to [data import](import.md) and choose the create columns |
| `import_formats` | `("csv",)` | Accepted formats; add `"xlsx"` with the XLSX extra |
| `import_match_fields` / `import_update_columns` | `()` / `()` | Identify existing records and choose update columns |
| `import_relation_keys` | `{}` | Map relationship or table foreign key fields to related lookup columns |
| `import_upsert` | `False` | Enable combined create-and-update imports |
| `can_view` / `can_create` / `can_edit` / `can_delete` | `True` | Enable pages and buttons |
| `delete_preview` | `False` | Require a deletion impact preview before deleting a record |
| `can_bulk_delete` | `False` | Enable built-in bulk deletion and require previews for all built-in deletes |

## Deletion previews

Enable previews for the built-in row and detail **Delete** controls with `delete_preview = True`. To also offer **Delete selected** on the list, enable `can_bulk_delete = True`, which implies single-record previews.

```python
@admin.register
class TaskView(ModelView[Task]):
    model = Task
    can_bulk_delete = True
    audit_fields = ("title", "status")
    can_restore = True
```

The same options work on a `TableView`. Both default to false, preserving the existing single-record confirmation dialog and direct POST behavior on existing views.

The preview lists the selected records, related rows that will be deleted, association links removed by the ORM, related rows expected to change, and relationships that block deletion. It follows SQLAlchemy delete cascades and incoming foreign-key constraints, including database `ON DELETE CASCADE`, `SET NULL`, `SET DEFAULT`, `RESTRICT`, and `NO ACTION`. It follows cascades transitively and counts shared affected rows once. Core views use the foreign-key metadata. hxadmin inspects the database schemas represented by the configured view metadata to discover database-level constraints, including relationships declared outside SQLAlchemy. If database inspection is unavailable, the declared metadata is used and the preview indicates the uncertainty.

Previews require normal view and delete permission, and every selected record must be visible through `get_query(request)` and pass the record delete permission hook. For affected records with a registered view, cascaded deletes also require delete permission and foreign-key updates require edit permission on the affected records and fields. A related record outside the operator's view scope blocks confirmation and its values are withheld. Display labels and relationship field names respect field visibility. Unregistered tables may be shown with a count of affected rows and their table name.

The preview reads the database without running delete hooks or writing audit entries. The confirmation request resolves the selection and recomputes the impact under database locks. A signed fingerprint covers the selected keys, persisted values of the known affected rows, relationships, and relevant audit revisions. A changed selection, record, or known impact requires a fresh preview. Each explicit target receives its usual `on_delete` or `on_table_delete` hook, and audited targets receive ordinary delete entries suitable for [record restoration](audit.md#restore-deleted-records). The whole deletion and its audit entries commit together. The hooks must leave transaction control to hxadmin.

Confirmation uses the same PostgreSQL and SQLite with aiosqlite support as stale-write protection. For multi-worker or multi-instance deployments, pass the same stable secret bytes as `HxAdmin(..., delete_preview_secret=...)` to all workers serving previews and confirmations. A random secret is generated by default.

Impact analysis covers the available mapped relationships and foreign-key constraints. Database triggers, constraints in uninspected schemas, custom relationship behavior, effects of changing referenced keys, default expressions, and arbitrary code in hooks may have effects the preview cannot predict. The review page identifies that uncertainty. If a known related record or relationship cannot be inspected, confirmation is blocked. On SQLite, enable foreign-key enforcement with `PRAGMA foreign_keys=ON`; the preview protects existing declared references even when the database does not enforce them. The database remains responsible for constraint enforcement. For large selections, narrow the list filters to a manageable set, since reviewing the impact requires examining the selected and related records.

Try deleting a User or Project in the ORM demo to review association cleanup, foreign-key changes, and blocking tasks. Select multiple Tasks or Stock moves to try bulk deletion and restore the selected records from audit history. In the native Core inventory admin at `/core-admin/`, preview deleting a product with stock movements to see the database foreign-key restriction.

The confirmation workflow follows the approach described in [Django Admin's deletion confirmation documentation](https://docs.djangoproject.com/en/6.0/ref/contrib/admin/#django.contrib.admin.ModelAdmin.get_deleted_objects).

## Badges

Every enum column renders as a badge, in lists, on the detail page and in the detail header; `badges` declares which tone each value gets. Undeclared enum values fall back to a neutral badge. Bool columns render as a check or cross icon unless declared here, in which case they become "Yes" / "No" badges.

```python
class TaskView(ModelView[Task]):
    model = Task
    badges = {
        "status": {"done": "success", "doing": "accent", "todo": "neutral"},
        "archived": {"true": "neutral"},
    }
```

Keys are column names; inner keys are the enum's `.value` strings, or `"true"` / `"false"` for a bool column. Tones are `"neutral" | "accent" | "success" | "warning" | "danger"`. An unknown column name, a value the column cannot hold (such as `"Done"` for `"done"`) or an unknown tone raises `ValueError` at registration.

## Detail page

The detail page at `/{prefix}/{identity}/{pk}` shows a back link to the list, the row's `display` as the title with up to two enum badges, and the actions on the right: the row actions as buttons when there are at most two and none needs confirmation (otherwise they move into the `⋯` menu), Edit, and a `⋯` menu holding Delete. The body is a card holding a description list, two columns wide from the `md` breakpoint with each label above its value: the columns first, then the to-one relations in their own group. Long text and JSON span both columns. Values use the same cell formatting as the list; relations link to the related row when its model has a view with `can_view` that the current user can access. When `detail_columns` is empty, foreign-key columns whose relation is also shown are hidden. To-many relations appear as tabs below, each loading its list when first shown, through the related view's `get_query`. A relation whose view is not accessible to the current user gets no tab; one whose model has no view shows up to 100 rows as plain text.

### Creating related records

Set `related_create = ("tasks",)` on `ProjectView` to add **Add task** to the Tasks tab.
Each named relationship must be a writable one-to-many collection shown on the detail page.
The child model needs a registered view. Users must be able to view the parent record and
have create permission on the child view.

The tab uses the child view's create form, with the parent relationship and its foreign-key
fields supplied by hxadmin. The child's `on_save` hook and audit configuration apply as usual.
After saving, the tab refreshes with the related list.

## Hooks

| Method | Purpose |
|---|---|
| `get_query(request)` | Base `select()` for every list, detail, action and export; scope rows here |
| `format_<column>(obj)` | Display override for one column, used in lists, detail and export |
| `display(obj)` | Label of a row (default: `str(obj)` if the model defines `__str__`, otherwise the name and primary key, like `Task 3`) |
| `on_save_form(request, session, obj, *, created, extra)` | Receives validated [form-only values](forms.md#form-only-fields) before `on_save` on interactive create and edit |
| `validate_write(request, obj, proposal)` | Reject [proposed writes](forms.md#validating-proposed-writes) before assignment |
| `on_save(request, session, obj, *, created)` | Runs before commit on create and edit; see [Forms](forms.md#saving) |
| `on_delete(request, session, obj)` | Runs before delete |
| `is_visible(request)` | Show the view in the sidebar, dashboard and command palette |
| `is_accessible(request)` | Allow access at all (403 otherwise); an inaccessible view is also left out of the sidebar, dashboard and palette |
| `is_operation_allowed(request, operation)` | Allow an enabled built-in operation for the current user |
| `is_record_operation_allowed(request, operation, obj)` | Allow the current user to edit or delete a specific record |
| `is_history_allowed(request)` | Allow an authorized detail viewer to read [Audit history](audit.md#access-and-retention) |
| `is_action_allowed(request, name)` | Allow one action; see [Actions](actions.md#permissions) |
| `is_record_action_allowed(request, name, obj)` | Allow a custom action on a particular [record](actions.md#permissions-per-action-target) |

`request.state.hxadmin_user` is whatever your `auth` dependency returned, so the hooks can decide per user. The examples below assume the `auth` from [Auth and sessions](auth.md#auth), which returns the signed-in `User` row.

### Scoping rows with `get_query`

```python
from sqlalchemy import Select
from starlette.requests import Request


@admin.register
class TaskView(ModelView[Task]):
    model = Task

    def get_query(self, request: Request) -> Select[Task]:
        stmt = super().get_query(request).where(Task.archived.is_(False))
        user = request.state.hxadmin_user
        if not user.is_superuser:
            stmt = stmt.where(Task.assignee_id == user.id)
        return stmt
```

Everything that reads rows goes through `get_query`: the list and its count, the detail page, edit and delete, row and bulk actions, export, the dashboard count, the command palette, and the relation comboboxes and filters of other views that point at `Task`. A row outside the query answers 404, so a user cannot reach it by guessing its URL either.

`get_query` sets the row scope for lookups. To require new tasks to be assigned to the current user, validate the assignment with [`validate_write`](forms.md#validating-proposed-writes).

Keep `get_query` a plain `select(...)` of the model, narrowed with `where` (and `options` or `join` as needed). hxadmin adds its own search, filters, order and pagination on top. An `order_by` in it orders the list while no column is sorted (with the primary key as tie-breaker); sorting a column, or a `default_sort`, replaces it.

### Formatting a column

```python
class TaskView(ModelView[Task]):
    model = Task

    def format_due_date(self, obj: Task) -> str:
        return obj.due_date.strftime("%d %b %Y") if obj.due_date else "No due date"
```

The returned value is shown as text (HTML-escaped) in the list, the detail page and exports, in place of hxadmin's own rendering. A formatted enum or bool column therefore loses its badge or icon, and a formatted relation its link, so prefer `badges` for those. Exports get the formatted text too, so a formatted date column exports as text rather than as a date cell.

### Access per view

```python
@admin.register
class UserView(ModelView[User]):
    model = User

    def is_accessible(self, request: Request) -> bool:
        return request.state.hxadmin_user.is_superuser
```

`is_accessible` is enforced: every route of the view answers 403 for other users, and relations pointing at `User` from other views are locked (see [Lists and filters](lists.md#filters) and [Forms](forms.md)): detail pages show them as plain text instead of links and leave out their tabs. `is_visible` only hides the view from the sidebar, dashboard and palette; its URLs keep working. Use `is_visible` for views that are reachable through links but too noisy for the sidebar, and `is_accessible` for anything that is a permission.

### Permissions per operation

Override `is_operation_allowed` to let staff browse tasks while reserving changes and downloads for superusers. The hook is synchronous and defaults to allowing every enabled operation.

```python
from starlette.requests import Request

from hxadmin import ModelOperation, ModelView


@admin.register
class TaskView(ModelView[Task]):
    model = Task
    export_formats = ("csv",)

    def is_operation_allowed(self, request: Request, operation: ModelOperation) -> bool:
        return operation == "view" or request.state.hxadmin_user.is_superuser
```

`"view"` controls detail pages and their related tabs. Use `is_accessible` to restrict access to the entire view, including its list, and `get_query` to scope the rows a user can access. `"create"`, `"edit"`, and `"delete"` control the corresponding forms and writes. `"export"` controls both filtered-list and selected-row downloads in every configured format. Custom actions use `is_action_allowed`.

The built-in templates hide controls for denied operations, and direct requests for enabled operations denied by the hook return 403. The `can_*` flags and `export_formats` still control which operations are enabled. Template overrides can use `view.allows_operation(request, "edit")` and `view.permitted_export_formats(request)` to respect both settings.

### Permissions per record

Use `is_record_operation_allowed` to keep records visible while limiting who can change them. For example, users can browse the tasks in their normal query scope, edit their own unfinished tasks, and delete them only if they are superusers.

```python
from starlette.requests import Request

from hxadmin import ModelView, RecordOperation


class TaskView(ModelView[Task]):
    model = Task

    def is_record_operation_allowed(
        self, request: Request, operation: RecordOperation, obj: Task
    ) -> bool:
        user = request.state.hxadmin_user
        if operation == "delete":
            return user.is_superuser
        return obj.status != "done" and (user.is_superuser or obj.assignee_id == user.id)
```

The hook is synchronous and defaults to allowing the operation. Use loaded attributes such as scalar columns, since the hook also runs when rendering each row. The view-level operation must be enabled and allowed, and the record must be in scope for `get_query`. An in-scope record denied by the hook returns 403 on direct edit and delete requests, including list-cell edits and downloads attached to the edit form.

The hook sees the existing record before submitted values are applied. It also gates edits to existing children in inline forms and import updates. Use [`validate_write`](forms.md#validating-proposed-writes) for rules about submitted changes, such as who may reassign a task. Template overrides can use `view.allows_record_operation(request, "edit", obj)` to apply both permission checks. Custom actions use their own [permission hooks](actions.md#permissions).

### Permissions per field

Declare `field_permissions` on a `ModelView` or `TableView` to control a field in addition to the view and record permissions. Django Admin provides request- and object-aware hooks for selecting, excluding and making form fields read-only (`get_fields`, `get_exclude`, `get_readonly_fields`). Hxadmin uses the same context with an explicit operation for each field rule. [Django Admin reference](https://docs.djangoproject.com/en/stable/ref/contrib/admin/#django.contrib.admin.ModelAdmin.get_readonly_fields).

```python
from collections.abc import Mapping
from typing import ClassVar

from starlette.requests import Request

from hxadmin import FieldAccess, FieldOperation, FieldPermission, ModelView


def internal_notes_access(
    request: Request, operation: FieldOperation, obj: Task | None
) -> FieldAccess:
    if not request.state.hxadmin_user.is_manager:
        return FieldAccess.HIDDEN
    return FieldAccess.EDITABLE


def priority_access(request: Request, operation: FieldOperation, obj: Task | None) -> FieldAccess:
    if obj is not None and obj.status == TaskStatus.done:
        return FieldAccess.READ_ONLY
    return FieldAccess.EDITABLE


@admin.register
class TaskView(ModelView[Task]):
    model = Task
    field_permissions: ClassVar[Mapping[str, FieldPermission[Task]]] = {
        "internal_notes": internal_notes_access,
        "created_at": FieldAccess.READ_ONLY,
        "priority": {"edit": priority_access},
    }
```

A rule may be an access value, a synchronous callable, or a mapping of operations to either. `FieldAccess` has three values.

| Access | Read behavior | Write behavior |
|---|---|---|
| `HIDDEN` | Omit the field and its value | Exclude it from submitted assignments |
| `READ_ONLY` | Display its existing value | Exclude it from submitted assignments |
| `EDITABLE` | Display its value | Permit input when enabled by the view's existing configuration and permission hooks |

`FieldOperation` is `"view"` (lists, details, related tabs, history), `"create"`, `"edit"` (including inline rows and list-cell editing), or `"export"`. CSV creation and update use `"create"` and `"edit"`, respectively. An operation missing from a mapping defaults to `EDITABLE`. A field with no rule also defaults to `EDITABLE`. List-cell editing requires visibility in `"view"` and editability in `"edit"`.

The callback receives the request, the operation and the persisted record before any proposed values are applied. On creation the record is `None`. On `TableView[T]` it receives the object returned by `map_row`, using the configured SQL column key to select the rule. Keep rules synchronous and side-effect-free. If a rule needs related ORM data, eager-load it in `get_query(request)`.

Field rules restrict configured fields and respect the existing view and record permissions, form exclusions, static `Field.readonly`, primary-key restrictions and approval configuration. They support scalar columns, relationships, files and form-only `ExtraField` inputs. A relationship and its local foreign-key columns use the most restrictive of their rules. Assigning a collection also checks protected foreign keys and inverse relationships on affected child records. Hidden controls are omitted from the form layout. Read-only relationships and files are displayed without a picker or upload control.

Interactive forms discard submitted values for hidden and read-only fields, including checkbox, relationship and file inputs. They validate the remaining editable fields and pass only their values to `validate_write` and save hooks. Required protected create fields need a database default or a value supplied by application save logic. List-cell editing and protected file/relationship lookup URLs enforce the same policy on the server. Inline groups also respect the parent relationship's access, and each child uses its own rule and record state. Data imports reject protected input columns or rows in preview and confirmation, and a failed confirmation rolls back the batch.

Lists and exports omit columns hidden for every returned row and leave a blank cell when visibility varies across those rows. Audit history uses the reader's current field permissions, and change requests require editability at submission and approval. Built-in labels fall back to the record identity when mapped fields are hidden. Primary-key values used for record identity remain part of URLs and selection controls.

Search, ordering, filters and CSV match keys can reveal values through their effect on results. Hxadmin disables these query operations for fields that may be hidden in `"view"` or `"export"`, including to-one relation paths targeting a protected column. Use operation-specific mappings for create-only and edit-only restrictions when a field is always readable. Dynamic rules are evaluated again on every request, including confirmation of a CSV preview.

Application-defined `format_*` methods, custom filters, template overrides, actions and save hooks are trusted application code. Use the existing action permissions and `validate_write` to express constraints on application-defined mutations and on combinations of submitted values. Keep custom rendering and queries consistent with field visibility when they combine several fields.

Try the ORM demo with `staff@example.com` to see hidden user emails, or `grace@example.com` to see read-only task assignments and priority on completed tasks. The inventory demo's native Core admin at `/core-admin/` demonstrates a read-only SKU on edit and a record-dependent price rule.

### Async and relations

Relationships used in lists and detail are eager-loaded. Anything a template or `format_` method touches beyond those must be loaded by `get_query`, because async SQLAlchemy cannot lazy-load: touching an unloaded relationship raises `MissingGreenlet`. For example, to show the project's name next to the title in a list that does not have a `project` column:

```python
from sqlalchemy.orm import selectinload


class TaskView(ModelView[Task]):
    model = Task
    list_columns = ("title", "status")

    def get_query(self, request: Request) -> Select[Task]:
        return super().get_query(request).options(selectinload(Task.project))

    def format_title(self, obj: Task) -> str:
        return f"{obj.title} ({obj.project.name})"
```

`format_` and `display` are plain synchronous methods, so they cannot run queries themselves.

## Helpers

A registered view also has methods and attributes that hxadmin's templates use. They are useful in [template overrides](templates.md) and [custom pages](pages.md); `admin.view_for(Model)` returns the view registered for a model, or `None`.

| Method | Returns |
|---|---|
| `pk_of(obj)` | The row's primary key as it appears in URLs (composite keys `;`-joined) |
| `pk_clauses(pk)` | `where` clauses matching a URL primary key, for `select(...).where(*view.pk_clauses(pk))` |
| `cell(obj, name)` | The value shown for a field: `format_<name>(obj)` when defined, else the attribute |
| `field_access(request, operation, name, obj=None)` | The resolved dynamic `FieldAccess` value for a field and record |
| `badge_tone(name, raw)` | The `badges` tone of one value (`"neutral"` when none is declared) |
| `permitted_actions(request, *, bulk)` | The row or bulk actions the current user may run, in declaration order; each has `name`, `label`, `bulk`, `confirm` and `method` |
| `action_handler(name)` | The bound handler method of an action |

These attributes are resolved once at registration and should be treated as read-only:

| Attribute | Holds |
|---|---|
| `fields` | Every column and relationship of the model, by name |
| `pk_names` | Names of the primary key columns |
| `list_fields`, `detail_fields`, `export_fields` | The fields of the list, detail page and export, in order |
| `writable_fields`, `edit_fields` | The fields of the create form, and of the edit form (without primary keys) |
| `link_name`, `stretch_name` | The list's primary column (see [Table](lists.md#table)) and the column that takes the remaining width, or `None` |
| `sort_names` | The columns the list can sort by |
| `formatted` | Names of the fields with a `format_<name>` method |
| `filters` | The list's filters, in `list_filters` order |
| `actions`, `row_actions`, `bulk_actions` | Declared actions: all of them by name, then the row and bulk ones in declaration order |
| `create_schema`, `edit_schema` | The pydantic models validating the create and edit forms |
