# Audit history

hxadmin can record changes made through built-in create, edit, and delete forms and through custom actions that opt in. Enable auditing per view by selecting the columns to track. Each record's **History** tab shows who changed it, when, and which values changed.

## Set up the table

Define the table in a module that both your app and migration tooling import. Use the metadata for the database that holds the audited models. This example uses an ORM base, and an app using Core tables can pass its `MetaData` directly.

```python
# myapp/models/audit.py
from hxadmin import define_audit_table

from myapp.models.base import Base

audit_table = define_audit_table(Base.metadata)
```

`define_audit_table` adds the `hxadmin_audit` definition and its record lookup index to your metadata. The helper accepts keyword arguments `name` and `schema` when you need a different table location.

Generate or write a migration that creates the table and its index, review it, and apply it before deploying code that enables auditing. If you generate migrations from metadata, import the module above before comparing metadata against the database. hxadmin issues no schema changes at startup. Your app owns migration deployment, backups, and retention. Keep historical migrations fixed when upgrading hxadmin.

If your audit table predates custom action auditing, add a nullable `action_name` text column to it before upgrading hxadmin. Existing entries keep a `NULL` action name and display their original operation.

## Enable a view

```python
from hxadmin import HxAdmin, ModelView

from myapp.models import Task
from myapp.models.audit import audit_table

admin = HxAdmin(
    app,
    session=get_session,
    auth=current_admin_user,
    audit_table=audit_table,
    audit_actor=lambda user: str(user.id),
)


@admin.register
class TaskView(ModelView[Task]):
    model = Task
    audit_fields = ("status", "assignee_id")
```

`audit_actor` is a synchronous callback that receives the value returned by `auth`. Return a stable, non-empty string. For auth that returns a dictionary, use a key from that dictionary, such as `lambda user: user["email"]`. Use one audit table for all audited views on that database. The audit insert uses the same session and transaction as the model change.

Use mapped column names in `audit_fields`. For relationship assignments, select the underlying foreign-key column, such as `assignee_id`. Relationship collections and unsupported column types, such as binary columns, cannot be audited. Choose fields whose historical values are safe for authorized readers to see. An audited column can appear in history even if you omit it from `detail_columns`.

Removing a field from `audit_fields` stops tracking it and hides its values from the tab. Existing entries still contain the values in the database until you remove them there.

## What gets recorded

An entry stores a UTC timestamp, actor ID, view identity, record key, operation (`create`, `update`, or `delete`), and a JSON object of field changes. For example, updating `status` can produce:

```json
{"status": {"before": "open", "after": "done"}}
```

Create entries use `null` for each `before` value and delete entries use `null` for each `after` value. Updates include only changed audited fields. Saving with no changes to those fields adds no entry. Dates, times, UUIDs, and decimals are stored as strings.

For edits, hxadmin compares the values read before applying the form with the values persisted after `on_save` and flush. Audit entries roll back with failed writes. Leave the final commit to hxadmin in `on_save` and `on_delete` so both writes remain in one transaction. If your models use version checks to reject concurrent edits, those checks also apply to audited saves.

Custom pages, direct database writes, cascaded changes to other records, and changes that predate activation are outside this feature.

## Audit a custom action

Add `audit=True` to a POST action on a view that declares `audit_fields`:

```python
@action("raise_priority", label="Raise priority", audit=True)
async def raise_priority(self, request: Request, session: AsyncSession, obj: Task) -> ActionResult:
    if obj.priority > 1:
        obj.priority -= 1
    return ActionResult.message(f"Priority is {obj.priority}.")
```

Include `priority` in the view's `audit_fields` for this action. The same flag works with `bulk=True`. hxadmin compares the configured columns before and after the handler and writes one update entry for each changed target row. The entry includes the action name and the History tab shows its label. A no-op produces zero entries.

The handler can flush changes, and hxadmin commits them with the audit entries. Leave transaction commits and savepoint commits to hxadmin when auditing an action. The target rows must keep their identity and primary keys. This captures updates to the row or rows the handler receives. Additional rows created, updated, or deleted by the handler are outside its audit scope.

## Access and retention

The History tab requires the normal detail permission and a record visible through `get_query`. Override `is_history_allowed(request)` to restrict access further. The same checks apply to requests for older entries.

The audit table has no foreign keys to the actor or record. Deleting a record preserves its entries for restoration where enabled and for inspection through your database tooling. The detail tab is available while the record exists. Keep view identities and primary keys stable. hxadmin separates uses of a key when it records the new create or prior delete, so avoid reusing keys outside hxadmin where neither event would be recorded.

## Restore deleted records

Enable `can_restore` on an audited `ModelView` or `TableView` to add **Deleted records** to the list page.

```python
class TaskView(ModelView[Task]):
    model = Task
    audit_fields = ("title", "status", "due_date")
    can_restore = True
```

Choose a deleted record, review the values and confirm restoration. hxadmin inserts the row with its original primary key. The deletion must be the latest audit entry for the key and the key must still be unused, including by records outside the operator's query scope. The restored record starts a new lifecycle in history with a **Restored** entry referencing the source deletion.

Ordinary delete entries contain only `audit_fields`. With restoration enabled, delete entries store the values of all supported insertable columns, including the original primary key, foreign keys and columns outside `audit_fields`. This uses the existing `changes` JSON format and requires no audit table migration. Older deletes are recoverable only when they already include every required snapshot column. Review the data retained by this option before enabling it, especially columns excluded from forms and detail pages.

Restoration covers one row. Database-generated computed columns and ORM version counters are regenerated. Views containing unsupported insertable types, file controls, password controls or always-generated identity columns cannot opt in. Relationships are restored through the saved foreign keys, and existing related-record access checks apply. Collections, cascaded deletions, file contents and extra form inputs are outside the snapshot. A missing referenced row or a database constraint can prevent restoration.

[Built-in bulk deletion](views.md#deletion-previews) creates a normal delete entry for each explicitly selected audited record in the same transaction. Each eligible record can be restored individually from **Deleted records**. Cascades and relationship changes remain outside the explicit target's audit snapshot.

Operators need access to the view, history, and the normal view and create operations. Create field permissions and historical value visibility also apply. For a view that overrides `get_query`, explicitly authorize the deleted snapshot before it can be displayed or restored, because an absent record cannot be selected through that query.

```python
def is_restore_allowed(self, request: Request, values: Mapping[str, Any]) -> bool:
    return values["tenant_id"] == request.state.hxadmin_user.tenant_id
```

`values` contains the encoded historical column values, using the same representation as audit entries. The default permits restoration for views using the default query. A restored row must also be visible through `get_query(request)` before commit. Table row mappers used by dynamic field visibility rules must be able to map the stored columns when previewing a deleted record.

## Reverse a change

Enable `can_reverse = True` on an audited view. **Reverse change** appears on eligible update entries in the record's History tab. The preview shows the current values and the selected entry's previous values for fields that would change. Confirm to apply the displayed proposal. This supports existing update entries, including audited custom actions, and can reverse an earlier change even when newer updates exist. Fields outside the selected update are retained, subject to normal save hooks.

Operators must have access to history, view and edit permission, record edit permission, and readable and editable access to the changed fields. Override `is_reverse_allowed(request, obj)` for additional record-specific restrictions. Only currently audited, writable scalar columns and the foreign-key columns of writable to-one relationships can be reversed. Primary keys, version counters, computed columns and file or password controls stay outside reversal. Entries containing fields that are no longer eligible cannot be reversed as a unit.

Reversals that would change any `approval_fields` require a reason and create a normal [change request](approvals.md). All the proposed values, including any unprotected fields from that entry, await a different authorized reviewer and apply together if approved. The audit history identifies the applied change as **Reversed** and references its source entry.

In the audit table, restoration uses the existing `create` operation and reversal uses `update`. Their `action_name` values are `restore:<id>` and `reverse:<id>`, where `<id>` is the source audit entry. Existing entries and custom action names retain their existing format.

## Validation and conflicts

Both operations build proposals from the stored history on the server and apply current column validation, field permissions, related-record scope and `validate_write`. Historical values use the audit representation, so distinctions discarded when reading a database value, such as SQL NULL and JSON null, cannot be recovered separately. Custom widgets validate the decoded historical value directly. Their input parsers are used for form text. Successful writes invoke `on_save` for ORM views or `on_table_save` for Core views. Restoration uses create semantics and reversal uses edit semantics. The preview is read-only. Confirmation compares the audit revision and the current supported column values with the preview under a database lock. If the record changes, the operator must open a new preview. PostgreSQL and SQLite with aiosqlite are supported for recovery writes.

The record write and the new audit entry commit in one transaction. If a hook rejects a value, a database constraint fails, or the persisted values differ from the proposal, the operation rolls back. Leave transaction control to hxadmin. The design uses the serialized-state recovery approach described by [django-reversion](https://django-reversion.readthedocs.io/en/stable/api.html), with hxadmin's existing field-level audit entries as the source for update reversals.

## Try it in the demos

- Run `make demo`, sign in as `ada@example.com` with password `demo`, and use **Raise priority** on a task with priority above `1`. Open the task detail and select **History**. The ORM demo records the user's ID and action name. The **Mark done** bulk action also records status changes.
- From that History tab, select **Reverse change**, review the prior priority and confirm. Delete a task, then open **Deleted records** from Tasks to preview and restore it. Reversing an approved due-date change creates a new change request.
- Run `make demo/tables`, sign in as `admin@example.com` with password `demo`, and edit the quantity on a stock move. Open its detail and select **History**. The inventory demo records the signed-in email.
- Open the native Core admin at `/core-admin/` in the inventory demo, edit a product priced below 100 and reverse the price change from its History tab. Create a product, delete it, and restore it from **Deleted records**.

Both demos create the table through their existing local database setup. The seed data has no audit entries, so make an edit through the form to see one.
