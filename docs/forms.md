# Forms

Create and edit forms are derived from the mapper:

- autoincrement primary keys, foreign-key columns covered by a relationship, and columns of a type hxadmin has no input for (`LargeBinary`, `ARRAY`, `Interval`, ...) are skipped; naming a column of an unsupported type in `form_fields` raises at registration;
- `String(n)` columns accept at most `n` characters, and integer columns the range of their type (`SmallInteger` 16-bit, `Integer` 32-bit, `BigInteger` 64-bit);
- enum columns become selects, booleans checkboxes, dates and times the themed [date picker](#dates-and-times);
- relationships become a search-as-you-type combobox, backed by the related view's `searchable` columns (without any, it matches each row's display text, scanning the first 2,000 rows, so give large related tables `searchable` columns): a single relation looks like a select showing the current value with a clear `×`, a multiple one shows its values as removable chips;
- primary keys, including relationships whose foreign keys form the primary key, are left off the edit form.

The form is a left-aligned column up to 720px wide. Short fields (selects, numbers, checkboxes, dates and times, single relations) sit two to a row from the `sm` breakpoint; text, JSON and multiple relations take the full width.

```python
from hxadmin import Field, ModelView


@admin.register
class UserView(ModelView[User]):
    model = User
    form_fields = (
        Field("name", "str", help_text="Full name"),
        Field("email", "str", "E-mail", widget="email"),
        "active",
        "projects",
    )
```

`form_fields` lists the fields in display order. Refer to mapped columns and relationships by name. Use `Field(...)` to override a column's `label`, `widget`, `required`, `help_text` or `readonly`. Pass the column's kind (`"str"`, `"int"`, and so on) as the second argument. hxadmin derives the actual kind from the column. Use `ExtraField(...)` for an input that has no mapped attribute. Use [`field_permissions`](views.md#permissions-per-field) to hide fields or make them read-only for the current user, operation or record. Protected fields are excluded from form parsing and validation.

To keep the derived fields and drop a few, use `form_exclude` instead:

```python
@admin.register
class UserView(ModelView[User]):
    model = User
    form_exclude = ("password_hash", "tasks")
```

Exclude `password_hash` from editable columns and use a [form-only password input](#form-only-fields) to set it through your application's password hashing function.

A built-in widget name changes the HTML input only. For example, `widget="email"` enables the browser's email input and check. For server-side checks, use a [custom widget](#custom-widgets), `on_save`, or a database constraint.

Strings arrive stripped of surrounding whitespace. A non-nullable column without a default is required. With a default, an empty input is left to the default on create (leaving `priority` empty on a new task gives it `3`); on edit it is reported as required, except on a text column, where it saves an empty string. `DateTime(timezone=True)` columns receive naive values from the datetime picker.

Each field shows its label (with a red `*` when required), the input, the help text and then the error. The Cancel / Save footer sticks to the bottom of the viewport on long forms; the edit page title carries the row's `#pk`.

## Contextual field choices and dependent pickers

Declare `field_choices` on a `ModelView` or `TableView` to restrict available choices based on the current user, record, parent record, or other form values. Dependent fields refresh automatically in the browser when their controlling fields change, cascade through multi-step dependencies, clear invalidated selections, and enforce allowed choices on the server across generated write paths.

This design adapts [Django Autocomplete Light's field forwarding](https://django-autocomplete-light.readthedocs.io/en/master/tutorial.html#filtering-results-based-on-the-value-of-other-fields-in-the-form) to hxadmin's declarative views, htmx lookups, and server-side validation.

```python
from collections.abc import Mapping, Sequence
from typing import ClassVar

from sqlalchemy import Select, false
from hxadmin import (
    ChoiceContext,
    FieldChoice,
    FieldChoices,
    ForwardConst,
    ForwardField,
    ModelView,
    RelationChoices,
)
from myapp.models import Project, Task, TaskStatus, User


def project_members(ctx: ChoiceContext[Task], query: Select[User]) -> Select[User]:
    project_id = ctx.forwarded.get("project")
    if project_id is None:
        return query.where(false())
    return query.where(User.projects.any(Project.id == int(project_id)))


def allowed_priorities(ctx: ChoiceContext[Task]) -> Sequence[tuple[int, str]]:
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
class TaskView(ModelView[Task]):
    model = Task
    field_choices: ClassVar[Mapping[str, FieldChoice[Task]]] = {
        "assignee": RelationChoices(query=project_members, forward=("project",)),
        "priority": FieldChoices(choices=allowed_priorities, forward=("status",)),
    }
```

### Choice specifications

- **`RelationChoices(query, forward=())`** scopes an ORM `RelationField` picker on `ModelView` (and action forms). `query(ctx, base_query)` receives the target view's request-scoped `Select` and returns a narrowed `Select` (sync or `async`). hxadmin always intersects the returned query with `admin.relation_scope(request, target)` so target `get_query` and `is_accessible` restrictions can never be widened.
- **`FieldChoices(choices, forward=(), searchable=False, resolve=None)`** restricts a scalar `Field` or `ExtraField` on `ModelView`, `TableView`, or an action form. `choices(ctx)` (sync or `async`) returns `(value, label)` pairs or plain strings. By default it renders a `<select>`. Set `searchable=True` to render an asynchronous, searchable combobox backed by `_lookup` (or `_action-lookup`). For large tables with `searchable=True`, pass `resolve(ctx, keys)` returning a `{key: label}` mapping for the still-allowed keys; `choices(ctx)` then receives `ctx.search` for server-side filtering.
- **`ChoiceContext[T]`** provides:
  - `request` and `user` (`request.state.hxadmin_user`),
  - `database` (`AsyncSession` on `ModelView`, `AsyncConnection` on `TableView`),
  - `operation` (`"create"`, `"edit"`, `"action"`, or `"import"`),
  - `record` (the persisted record on edit, row actions, list-cell edits, approvals, or import updates; `None` on create or bulk actions),
  - `forwarded` (read-only mapping of controlling values keyed by their forwarded names),
  - `parent` (`WriteParent` in inline and related-create forms, or `None`),
  - `search` (search query string during searchable lookups).

### Forwarding controlling fields

Pass a sequence of forward specs to `forward=(...)`:

- A field name string such as `"project"` forwards that field under the same key.
- `ForwardField(source, key=None, *, from_parent=False)` renames `source` to `key` in `ctx.forwarded`, or reads `source` from the parent form when `from_parent=True` inside an inline editor.
- `ForwardConst(key, value)` injects a constant value server-side under `key` (never sent by or trusted from the browser), useful when sharing one callback across multiple fields.

Cyclic dependencies are rejected at registration. When a controlling field changes in the browser, hxadmin refreshes its dependents in topological order, clears selections that are no longer valid, and propagates any resulting changes to downstream dependents. In-flight requests for a field are cancelled when a newer change arrives.

### Inline forms, related creation, and permissions

- In inline forms (`form_inlines`) and related creation (`related_create`), a child field forwarding its parent-bound relationship (such as `"project"` on `TaskView` inside `ProjectView`) automatically receives the parent record's key on the server. Use `ForwardField("members", from_parent=True)` to react to unsaved parent form values in inline rows as well.
- `field_choices` integrates with [`field_permissions`](views.md#permissions-per-field): hidden or read-only dependent fields deny lookup and options requests with 403 and skip choice validation. Non-editable controlling fields (hidden, read-only, excluded, or parent-bound) are always resolved server-side from the persisted record or parent and never trust client-forwarded values.
- Forwarded relationship keys are verified against their target `get_query` scope before being passed to dependent callbacks.
- Server-side enforcement applies to model create and edit forms, inline child rows, related creation, [action forms](actions.md#action-forms), [list-cell editing](lists.md#inline-editing), data import preview/confirmation, change approval requests and decisions, and audit recovery.

Try this in the ORM demo (`make demo`) under **Tasks** (changing **Project** refreshes and validates **Assignee**, and changing **Status** updates **Priority**; **Reassign** uses dependent pickers in an action dialog) and in the Core tables demo (`make demo/tables`) at `/core-admin/` where **Currency** queries `exchange_rates` over `AsyncConnection`.

## Structured JSON editors and repeatable fields

Use `CollectionField` and `ListField` to edit JSON objects, arrays, and nested embedded data with typed controls instead of raw JSON textareas. Plain JSON columns that are not replaced with `CollectionField` or `ListField` keep the existing monospace JSON textarea editor.

```python
from hxadmin import CollectionField, Field, FormRow, ListField, ModelView


@admin.register
class ProjectView(ModelView[Project]):
    model = Project
    form_fields = (
        "name",
        CollectionField(
            "settings",
            fields=(
                Field("repository", "str", widget="url"),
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
                        Field("channel", "str"),
                    ),
                ),
            ),
            layout=(FormRow(("repository", "visibility")), "notifications"),
        ),
    )


@admin.register
class TaskView(ModelView[Task]):
    model = Task
    form_fields = (
        "title",
        ListField("labels", Field("label", "str", required=True)),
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
            min_items=0,
            max_items=20,
        ),
    )
```

### `CollectionField`

`CollectionField(name, fields, *, label="", layout=(), required=None, nullable=False, default=None, help_text=None, readonly=False, validator=None, preserve_unknown_keys=True)` edits a JSON object with individually typed sub-fields:

- `fields` accepts any sequence of `Field`, `ExtraField`, `CollectionField`, or `ListField` definitions, reusing the same field kinds, widgets (including `FormWidget`), choices, help text, and validation rules.
- `layout` accepts a [`FormLayout`](#organizing-forms) (`FormRow`, `FormSection`, `FormTabs`, `FormTab`) to organize nested fields. Nested sections expand and tabs highlight automatically when a child field fails validation.
- Sub-fields without an explicit `required=True` are optional. Blank optional sub-fields store `None`, and unchecked checkboxes store `False`.
- `validator(value)` optionally validates the parsed dictionary (with typed Python values) and raises `ValueError` to report a collection-level error.
- On `ModelView` and `TableView`, `CollectionField` binds to a non-primary-key `JSON` column and derives `nullable`, `default` (when unset on the field), `required` (when `required=None`), and `readonly` from the column.
- When `preserve_unknown_keys=True` (the default), editing an existing record preserves unconfigured keys already stored in the JSON object on the server without exposing them to the browser. Read-only sub-fields always keep their existing persisted values on edit.

### `ListField`

`ListField(name, field, *, label="", required=None, nullable=False, default=None, min_items=None, max_items=None, add_label=None, help_text=None, readonly=False, validator=None)` edits an ordered JSON array:

- `field` defines the repeated element and can be a scalar `Field`/`ExtraField`, a `CollectionField` for arrays of structured objects, or another `ListField` for nested arrays.
- Operators get add, remove, and move-up / move-down reorder controls. Adding a row clones a client-side prototype pre-filled with the item's defaults and activates date pickers and nested lists automatically.
- `required=True` requires at least one item. `min_items` and `max_items` enforce bounds on the server (and disable **Add** at `max_items`). `validator(items)` checks the validated list and raises `ValueError` on failure.
- On `ModelView` and `TableView`, a non-nullable `JSON` column allows an empty list `[]` unless `required=True` or `min_items` is set.

### Nullable values, defaults, types, and errors

- For nullable `CollectionField` and `ListField` columns (when not `required=True`), operators can leave the value unset (`None`), set/add data, or click **Clear** to reset it back to `None`. Untouched `None` stays `None` and untouched `{}` / `[]` stays empty so unrelated edits do not produce spurious audit diffs.
- `default` may be a literal `dict`/`list` or a zero-argument callable; mutable defaults are copied per request. Existing stored data whose shape does not match the configured structure renders safely without failing the page.
- Date, datetime, time, decimal, and UUID sub-fields are validated with their Python types (including inside `validator` callbacks) and serialized as ISO / string values when stored in a SQLAlchemy `JSON` column.
- Validation errors attach to exact nested paths (such as `settings.notifications.channel` or `checklist.1.title`), preserve submitted values and reordered list positions on HTTP 422, strip password sub-fields, and keep read-only sub-field values.
- `FormError(message, field="checklist.0.title")` raised from `validate_write`, `on_save`, `on_save_form`, or an action handler highlights the targeted nested field.

### Permissions, audit history, detail views, and write policy

- [`field_permissions`](views.md#permissions-per-field) apply to structured columns: `FieldAccess.HIDDEN` omits them from forms and parsing; `FieldAccess.READ_ONLY` makes every nested control read-only, removes add/remove/reorder/clear controls, and ignores submitted values.
- `audit_fields`, `prevent_stale_writes`, `validate_write` (`WriteProposal.values`), `can_restore` / `can_reverse`, `form_inlines`, `TableView`, and [action forms](actions.md#action-forms) all work with `CollectionField` and `ListField`. CSV / Excel import continues to accept JSON strings for the underlying column.
- Record detail pages render structured `CollectionField` and `ListField` values as nested definition lists and item cards (unless a `format_<field>` hook overrides the column).

Try this in the ORM demo (`make demo`) under **Projects** (`settings` nested object in tabs) and **Tasks** (`labels` scalar list, `checklist` object list, and the **Add labels** bulk action), and in the Core tables demo (`make demo/tables`) at `/core-admin/` under **Products** (`specs`).

## Custom widgets

Use `FormWidget` with `Field` or `ExtraField` to reuse an input template and its server-side rules across model forms. It works with the field types hxadmin already supports. For example, edit a JSON array of tags as comma-separated text.

```python
from hxadmin import Field, FormWidget, ModelView


def parse_tags(raw: str) -> list[str]:
    return [tag.strip() for tag in raw.split(",") if tag.strip()]


def validate_tags(tags: list[str]) -> None:
    if len(tags) != len(set(tags)):
        raise ValueError("Each tag must be unique.")


tag_editor = FormWidget("widgets/tags.html", parse=parse_tags, validate=validate_tags)


class TaskView(ModelView[Task]):
    model = Task  # This app's Task has a JSON column named tags.
    form_fields = ("title", Field("tags", "json", widget=tag_editor))
```

Save this partial as `widgets/tags.html` in the directory passed to `HxAdmin(templates_dir=...)`.

```jinja
<input id="{{ control_id }}" name="{{ control_name }}" class="{{ control }}"
       value="{{ value if value is string else (value or [])|join(', ') }}"
       {% if field.readonly %}readonly{% endif %}
       {% if error %}aria-invalid="true" aria-describedby="{{ error_id }}"{% endif %}>
```

- The widget submits one text value under `control_name`, which includes the row prefix in inline forms. Set the input's ID to `control_id` to connect it to hxadmin's label. hxadmin renders the label, help text, and field error around the partial.
- On initial render, `value` contains the field's initial value. On a rejected submission, it contains the submitted text, with a blank nullable field represented as `None`.
- `parse` optionally converts the submitted text before hxadmin applies the field type. For JSON, return a Python JSON value such as a list or dict. `validate` optionally checks the typed value. Either callback can raise `ValueError` with a message to show on the field. Missing values and nulls follow the field's usual default and required rules.
- The widget applies to create and edit forms, including inline child forms and forms opened from related tabs. Data import uses the column's usual input format. Put rules that also apply to data imports in `on_save`. Use a built-in widget for list-cell editing.

## Organizing forms

Set `form_layout` on a view to arrange create and edit forms. Layout items refer to fields already selected by `form_fields` or derived from the model. Fields and inline relationships omitted from a layout appear below it in their usual order.

```python
from hxadmin import FormRow, FormSection, FormTab, FormTabs, ModelView


@admin.register
class ProjectView(ModelView[Project]):
    model = Project
    form_fields = ("name", "description", "members")
    form_inlines = ("tasks",)
    form_layout = (
        FormTabs(
            "Project settings",
            (
                FormTab(
                    "Overview",
                    (
                        FormRow(("name", "members")),
                        "description",
                    ),
                ),
                FormTab("Work", (FormSection("Plan tasks", ("tasks",), collapsed=False),)),
            ),
        ),
    )
```

- A field name uses the usual responsive sizing. `FormRow` puts its fields side by side on wider screens and stacks them on narrow screens.
- `FormSection` groups items under a heading. Pass `collapsed=True` or `collapsed=False` to make it collapsible and set its initial state.
- `FormTabs` takes an accessible group label and a tuple of `FormTab` items. The arrow keys, Home and End move between tabs. With JavaScript disabled, all panels appear in order.
- Use an inline relationship's name to place its editor. Inline editors occupy the full width. A child editor uses the child view's layout, with fields bound to the parent omitted.

Use `create_form_layout` or `edit_form_layout` to override the shared layout for one operation. `None` inherits `form_layout`, and `()` uses the default layout. A create-only field such as a manually assigned primary key is automatically omitted from the shared layout on edit. Empty rows, sections and tabs disappear when their inputs are unavailable. Registration rejects unknown or duplicate field placements.

All panels submit together. When validation fails, sections containing errors expand, tab labels mark any errors they contain, and each group selects its first tab with an error. Entered values are redisplayed. File selections are kept when htmx swaps in validation errors for a form using a layout. A full-page submission requires selecting the files again.

## File and image fields

Add a `FileField` or `ImageField` to `form_fields` to let staff upload one attachment per field. Use a non-primary-key string or text column to hold the storage key. For local storage, use a private directory and a column that can hold at least 133 characters. A nullable column lets staff remove the attachment. A non-nullable column without a default requires a file on create.

```python
from hxadmin import FileField, ImageField, LocalFileStorage, ModelView

storage = LocalFileStorage("/var/lib/myapp/attachments")


@admin.register
class ProductView(ModelView[Product]):
    model = Product
    form_fields = (
        "name",
        ImageField("photo_key", storage, label="Photo", allowed_extensions=("jpg", "png")),
        FileField("manual_key", storage, label="Manual", allowed_extensions=("pdf",)),
    )
```

Install `hxadmin[images]` to use `ImageField`. It checks that the upload is an AVIF, BMP, GIF, JPEG, PNG, TIFF, or WebP image and limits it to 25 million pixels. Both fields default to 5 MiB per file. Set `max_size` in bytes to change the field limit. The total multipart request limit is 64 MiB. Extension checks are case-insensitive and apply to the filename. For content-specific checks, pass a synchronous `validator(filename, content)` that raises `ValueError` with the message to display.

The edit form links to the current file for users with edit permission and access to the record. Leaving the file picker empty keeps the existing file. Choose a new file to replace it or use **Remove existing file** to clear a nullable field. The same controls work in inline forms. If validation fails, select the upload again before resubmitting.

hxadmin discards new uploads after a failed save and deletes replaced or cleared files after the database commit. Give each field and record its own storage key. The application owns cleanup for record deletion, cascades, and changes made outside these forms. Optional file fields can coexist with data import. Leave their keys out of `import_columns` so imported rows use the column default or `NULL`.

For another backend, implement the async `FileStorage` protocol. `save(filename, content)` returns a fresh key, `read(key)` returns bytes and raises `FileNotFoundError` for missing objects, and `delete(key)` is idempotent. Put a filename in the final segment of the key if you want the edit and download controls to display it. A failed `save` must clean up any partial object.

## Form-only fields

Put an `ExtraField` in `form_fields` at the position where it should appear. Give it a unique name and a kind such as `"str"`, `"int"` or `"bool"`. hxadmin validates and converts the value on the server, then passes it to `on_save_form` in the `extra` mapping. Use `FormError` for business rules and cross-field validation.

The same `ExtraField` definitions and custom widgets can declare inputs for [row and bulk action forms](actions.md#action-forms).

This example uses the application's `hash_password` function to set a password on create and lets the admin leave it blank on edit.

```python
from collections.abc import Mapping

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from hxadmin import ExtraField, FormError, ModelView
from myapp.auth import hash_password
from myapp.models import User


@admin.register
class UserView(ModelView[User]):
    model = User
    form_fields = (
        "email",
        ExtraField("password", "str", widget="password"),
        ExtraField("confirm_password", "str", widget="password"),
    )

    async def on_save_form(
        self,
        request: Request,
        session: AsyncSession,
        obj: User,
        *,
        created: bool,
        extra: Mapping[str, object],
    ) -> None:
        password = extra["password"]
        confirmation = extra["confirm_password"]
        if created and password is None:
            raise FormError("Enter a password.", field="password")
        if password != confirmation:
            raise FormError("Passwords must match.", field="confirm_password")
        if isinstance(password, str):
            obj.password_hash = hash_password(password)
```

An empty optional field yields `None`. A checkbox yields `True` or `False`, and a required checkbox must be checked. Set `required=True` to require a field on both create and edit. An `"enum"` field takes `choices` as `(value, label)` pairs. Password inputs preserve surrounding whitespace and appear blank after a validation error.

`on_save_form` runs after the mapped fields are applied and before the existing `on_save` hook. It also runs for inline rows and records created from a related tab, using the submitted values for that record. hxadmin writes mapped values to the object and leaves any use of `extra` to your hook. Data import uses mapped fields and calls `on_save`. Put rules that must also apply during import in `on_save`.

## Editing related records inline

Set `form_inlines` to edit one-to-many relationships from the parent form. Register a
view for the child model as well.

```python
@admin.register
class ProjectView(ModelView[Project]):
    model = Project
    form_inlines = ("tasks",)


@admin.register
class TaskView(ModelView[Task]):
    model = Task
    form_fields = ("title", "status", "due_date")
```

`form_inlines` replaces the relationship picker for each named collection on the parent
form. **Add task** opens a draft above the saved tasks. Click a saved task to expand its
fields. **Discard draft** removes an unsaved task, and **Cancel edit** excludes a saved task
from the current submission. The form lists up to 20 children per relationship,
using the child view's `get_query` scope. Use the child view to edit additional records or
delete saved records.

Each inline uses the child view's fields and create or edit permission. A child denied by
its [record edit permission](views.md#permissions-per-record) is shown as a label.
hxadmin fills in the parent relationship and its foreign keys.
**Save project** validates the project and all open
inline rows, runs the parent's `on_save` first and then each submitted child's `on_save`,
and commits the changes and any configured audit entries together. A rejected child save
displays its error on that row and rolls back the entire save.

Try this in the ORM demo (`make demo`) under **Projects**. Open a project's edit form and
find the **Tasks** section.

## Dates and times

Date, datetime and time fields use a vendored [Air Datepicker](https://air-datepicker.com), themed with the admin tokens in light and dark. The visible input shows `mm/dd/yyyy` in English and `dd/mm/yyyy` in French, with `hh:mm` for datetimes. A hidden input carries the submitted ISO value, such as `YYYY-MM-DD`, `YYYY-MM-DDTHH:MM` or `HH:MM`. Clearing the input with its `×` clears the value. Use the `date_input` macro in your own templates.

```jinja
{% import "hxadmin/_macros.html" as m with context %}
{{ m.date_input("published_at", "2026-09-23T14:30", kind="datetime") }}
```

`date_input(name, value=None, kind="date" | "datetime" | "time", id=None, required=False, error=False, readonly=False, form=None, class="", value_class="")`: `class` styles the visible input, `value_class` goes on the hidden one, and `form` sets the hidden input's `form=` attribute. Every change fires a bubbling `change` event on the hidden input. Inside a popover, the calendar opens within it on click or ArrowDown.

## Validating proposed writes

Use [change approvals](approvals.md) when a second person must review changes to particular fields before they are saved.

Override `validate_write(request, obj, proposal)` to authorize a proposed change before it is applied. A create receives `obj=None`. An edit receives the existing record. For example, retain the current assignee unless the user can reassign tasks:

```python
from starlette.requests import Request

from hxadmin import FormError, ModelView, WriteProposal
from myapp.models import Task


class TaskView(ModelView[Task]):
    model = Task

    def validate_write(self, request: Request, obj: Task | None, proposal: WriteProposal) -> None:
        if obj is None or request.state.hxadmin_user.is_superuser:
            return
        current = str(obj.assignee_id) if obj.assignee_id is not None else None
        if proposal.values.get("assignee", current) != current:
            raise FormError("Only a manager can change the assignee.", field="assignee")
```

- `proposal.values` contains parsed, writable values the operation will assign. Scalars use the Python types assigned to the model. Relationships use primary-key strings, tuples of keys for collections, or `None` for a cleared to-one relationship. An omitted field keeps its existing value on edit or its default on create. An unchanged value may still be present on a submitted form.
- `proposal.extra` contains validated form-only values. Treat them as sensitive.
- `proposal.files` maps each file field with a change to `"upload"`, `"replace"`, or `"remove"`. Use file validators for checks that need the filename or contents.
- `proposal.parent` describes the server-supplied parent context for a related or inline write. It has the parent-side `relationship` name, a `record` when the parent already exists, and the parent's proposed `values` when the submission writes it too.

The hook runs on standalone and related forms, inline child forms, list-cell edits, and [data imports](import.md#validating-proposed-writes). Keep the hook synchronous and free of side effects. Read the loaded record and proposal and raise `FormError` to display a field or form error. A rejected inline write prevents the form from starting save hooks or file storage work. Use `on_save` for application-owned mutations after authorization.

## Saving

Validation errors re-render the form in place with status 422, with each message under its field and form-level errors in an alert above the fields. On success, `on_save(request, session, obj, *, created)` runs, then hxadmin commits and redirects to the row's detail page (the list when `can_view` is off), or to a blank form after **Save and add another**, with a toast such as *Task “Write docs” created.*

`on_save` runs after the form values are written onto `obj` and before anything is flushed, so it sees the new values and can still change them. `session` is the request's session, the same one hxadmin commits, so objects you add to it are saved with the row. On create, `obj` has no autoincrement primary key yet; `await session.flush()` assigns one if you need it.

Raise `FormError` from `on_save` to reject a save with a message:

```python
from datetime import date

from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from hxadmin import FormError, ModelView
from myapp.models import Task


@admin.register
class TaskView(ModelView[Task]):
    model = Task

    async def on_save(
        self, request: Request, session: AsyncSession, obj: Task, *, created: bool
    ) -> None:
        due_changed = inspect(obj).attrs.due_date.history.has_changes()
        if due_changed and obj.due_date is not None and obj.due_date < date.today():
            raise FormError("Due date is in the past.", field="due_date")
        if created and obj.assignee is None:
            obj.assignee = request.state.hxadmin_user
```

The due-date check only runs when the date changed, so a task whose due date has passed can still be edited without moving it. The last two lines assign new tasks to whoever creates them. They assume the `auth` from [Auth and sessions](auth.md#auth), which loads the signed-in `User` through the request's session: a relationship only accepts objects from the session that saves it, so a `User` loaded through a session of its own could not be assigned here.

The session is rolled back and the form re-renders with the message under `field`, or at the top of the form when `field` is omitted or not on the form. Integrity errors (such as a duplicate unique value) and values the database rejects also roll back and show a generic form-level error; the database's own message, which can name constraints and values, goes to the `hxadmin` logger instead. Any other exception rolls back and propagates: htmx requests get a "Something went wrong." toast, page loads the error page.

Delete lives in the detail page's `⋯` menu and in each list row's menu, and asks first in the shared confirm dialog. Deleting runs `on_delete(request, session, obj)` first; a row that other rows still reference is kept, and an error toast says "other records still refer to it" (the route answers 409).

### Stale edits

Set `prevent_stale_writes = True` on a view to protect its edit form and list-cell editors from overwriting changes made after the editor opened.

```python
@admin.register
class TaskView(ModelView[Task]):
    model = Task
    prevent_stale_writes = True
    list_editable = ("status",)
```

When a saved value has changed, hxadmin returns 409 and keeps the submitted draft alongside the current saved values. Review the draft and choose **Save reviewed changes** when ready. hxadmin checks for changes again before saving the row and writing the audit entry. Missing or outdated baselines also prompt a review, so refresh any edit forms opened before enabling this setting.

The check covers the editable scalar values, local foreign keys, and file references on the edited row. A list-cell editor checks its own value. If your mapper uses `version_id_col`, hxadmin includes it in both editors' checks and keeps it out of generated input fields. Table-first and imperatively mapped models use the same checks, and a schema change is optional. Child rows edited inline, relationship collections, import updates, deletes, and custom actions have their own write paths.

Use a transactional PostgreSQL or SQLite (`aiosqlite`) session. PostgreSQL needs a row-lockable view query. SQLite uses a database write transaction or detects conflicts when an existing read transaction tries to write. Leave transaction control to hxadmin in save hooks. If you replace the edit templates, include the hidden input using the `baseline_input` and `edit_baseline` template variables when a baseline is present.

To try it, open the same task in two tabs in the ORM demo. Save a title change in one tab, then submit a different edit from the other tab. The table-first demo enables the same protection for stock moves.
