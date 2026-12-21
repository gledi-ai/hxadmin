# CSV import

Set `import_columns` to add **Import CSV** to a model's list page.

```python
@admin.register
class TaskView(ModelView[Task]):
    model = Task
    import_columns = ("title", "project", "status", "due_date", "assignee")
```

Use writable create field names and include every required create field. The template uses the configured order, and an upload may reorder the columns or omit optional ones. Uploads require a header and accept up to 500 records and 1 MiB of UTF-8 CSV per file. Use the downloadable template for the import headers. [Exports](export.md) can contain formatted values and relationship labels.

Use the stored value for enums (for example, `todo`), `true` or `false` for booleans, and ISO 8601 for dates and times. Leave optional cells blank for the usual create defaults or nulls. A many-to-one field takes the related record's primary key. For a composite key, join its components with `;` in mapper primary-key order. The related view's access rules and query scope apply.

**Preview import** shows the submitted values, CSV line numbers, and field or relationship errors without saving. **Import records** checks the data again and creates all rows in a single transaction. Save hooks and database constraints can reject a row during confirmation, in which case the batch rolls back. Each record uses `on_save(..., created=True)` and gets a history entry when [audit history](audit.md) is enabled. Leave transaction control to hxadmin inside the hook.

**Import CSV** creates records and follows the view's normal [create permission](views.md#permissions-per-operation) and [field permissions](views.md#permissions-per-field). The create template includes only editable import columns. Update previews and confirmation check each record's current field permissions, and reject unauthorized input.

## Updating existing records

Set `import_match_fields` and `import_update_columns` to add **Update from CSV** to the list page. The update mode follows the view's [edit permission](views.md#permissions-per-operation) and can be enabled on its own or alongside `import_columns`.

```python
@admin.register
class TaskView(ModelView[Task]):
    model = Task
    import_match_fields = ("id",)
    import_update_columns = ("status", "due_date", "assignee")
```

Download the update template for the header names. Include every match column and at least one update column. For example, `id,status` with a row of `42,done` updates only the status of task 42. Omitted columns keep their existing values. An empty cell clears a nullable field when the edit form accepts an empty value. Use `true` or `false` for booleans. Use the related record's primary key for a many-to-one field. When starting with a regular [export](export.md), use the template's field names in place of display labels and supply the stored values for any formatted columns.

Choose a stable, unique match key, such as the primary key or a database-unique SKU. A match can use several columns, such as a composite primary key. Match columns accept strings, integers, UUIDs and enums, and serve only to identify the record.

The preview shows current and submitted values. A row must match exactly one record in `get_query(request)` that passes the [record edit permission](views.md#permissions-per-record), and each record may appear only once per upload. Confirmation checks permissions, row matches, and related values again. It applies the submitted columns to the records that match at that point, calls `on_save(..., created=False)`, and records any changes to configured audit fields. The update and audit entries commit in one transaction. If any row fails, the whole batch rolls back. The same 500-record and 1 MiB limits apply.

## Validating proposed writes

Both CSV modes run [`validate_write`](forms.md#validating-proposed-writes) during preview and again on confirmation. Preview shows a denial on the affected line and, when the field appears in the CSV, under that column. Confirmation uses the current row, scope, and relationship selections. A denial during confirmation rolls back the batch and its audit entries. Match columns only identify update targets and do not appear in `proposal.values`.

### Try it in the demo

Run `make demo` and sign in as `ada@example.com` with password `demo`. Open **Tasks** and choose **Update from CSV**. Download the template, or save the following as `task-updates.csv` to try it with a freshly seeded demo:

```csv
id,status,priority
1,done,1
```

Choose **Preview updates**, then **Update 1 record**. Open the updated task and select **History** to see the change. If you are using an existing demo database, use the ID from a current task's detail URL or CSV export.
