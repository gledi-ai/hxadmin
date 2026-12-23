# Data import

Set `import_columns` to enable imports from a model's list page. CSV-only views show **Import CSV**. To enable **Import data** with Excel workbooks as well, install `hxadmin[xlsx]` and configure `import_formats`.

```bash
pip install 'hxadmin[xlsx]'
```

```python
@admin.register
class TaskView(ModelView[Task]):
    model = Task
    import_formats = ("csv", "xlsx")
    import_columns = ("title", "project", "status", "due_date", "assignee")
```

Use writable create field names and include every required create field. The downloadable templates use the configured order. Uploads may reorder columns or omit optional ones. Both formats require a header row and accept up to 500 records and 1 MiB per file. CSV must be UTF-8 (a byte-order mark is accepted). Excel import reads the first worksheet of an `.xlsx` workbook and accepts up to 256 columns and 10,000 worksheet rows, including blank rows. Oversized expanded workbooks are rejected. Formula and Excel error cells must be replaced with values before importing those columns.

Use enum values (for example, `todo`), booleans (`true` or `false`), numbers, and ISO 8601 dates and times. Excel native boolean, numeric, date and time cells are accepted too. For identifiers with leading zeros or many digits, format the Excel cells as text. Blank optional create cells use the existing default or null behavior. [Exports](export.md) may contain formatted values and relationship labels.

## Mapping uploaded columns

If a dataset has its own column names, check **Map columns before preview** when choosing a file. The next page shows each uploaded header and a dropdown of permitted import fields. Exact field names are preselected. Select a destination field or **Ignore column** for each header. Each destination field can be used once, and all required fields must be supplied. You can map up to 256 source columns.

For example, a file with `Task name,Project reference,Comments` can map to `title`, `project`, and **Ignore column**. The preview uses the model field names and the submitted data in the mapped columns. The mapping is reapplied and validated on confirmation. A file with existing template headers can go straight to preview using the default upload workflow.

## Related records

By default, a many-to-one field expects the related record's primary key. For a composite key, join its components with `;` in mapper primary-key order. To look up a related record by a natural key instead, use `import_relation_keys` to map a relationship field name to a column on its related model.

```python
class StockMoveView(ModelView[StockMove]):
    model = StockMove
    import_columns = ("product", "warehouse", "kind", "quantity", "moved_on")
    import_relation_keys = {"product": "sku", "warehouse": "name"}
```

The `product` column now accepts a SKU such as `KB-01`, and `warehouse` accepts a name such as `North`. Choose keys with unique values. Supported lookup columns are strings, integers, UUIDs and enums. The lookup must identify exactly one record within the related view's scope, and its key must be permitted for queries under the related view's field permissions. Lookup failures appear on the affected row. Blank nullable relations remain supported. Lookups are resolved before validating dynamic field choices and proposed writes, and are resolved again at confirmation.

For a `TableView`, use the name of a writable single-column foreign key and a lookup column on its referenced table. For example, `import_relation_keys = {"product_id": "sku"}` resolves the SKU to the referenced foreign key value. The registered related table view's scope and permissions apply.

## Updating existing records

Set `import_match_fields` and `import_update_columns` to enable **Update from CSV** (or **Update from file** when Excel is enabled). Update mode can be enabled on its own or alongside create imports.

```python
@admin.register
class TaskView(ModelView[Task]):
    model = Task
    import_match_fields = ("id",)
    import_update_columns = ("status", "due_date", "assignee")
```

Include every match column and at least one update column. For example, `id,status` with a row of `42,done` updates only the status of task 42. Omitted columns keep their existing values. An empty cell clears a nullable field when the edit form accepts an empty value.

Choose a stable, unique match key, such as the primary key or a database-unique SKU. A match can use several columns, such as a composite primary key. Match columns accept strings, integers, UUIDs and enums, and serve only to identify the record. Each row must match exactly one accessible record, and each record may appear only once per upload.

## Creating and updating in the same import

Enable `import_upsert` when both create and update imports are configured and the match fields are writable on create. For example, an inventory catalog can be synchronized using a unique SKU as its identifier.

```python
@admin.register
class ProductView(TableView):
    table = products
    import_formats = ("csv", "xlsx")
    import_columns = ("sku", "name", "price", "currency")
    import_match_fields = ("sku",)
    import_update_columns = ("name", "price")
    import_upsert = True
```

**Create or update** looks up each row using all configured match columns. Existing accessible records are updated, and keys that do not exist create records. A key belonging to a record outside the view's query scope produces a row error. Supply nonempty match values and use a database-unique match key to prevent concurrent duplicate inserts.

Combined imports accept the match columns and the fields shared by the create and update configuration. These must cover required create fields. In the example, `currency` is optional with a default and is omitted from the combined template. All submitted update fields follow edit permissions and match fields are written only when creating a record. If a newly created row lacks a required value, preview shows an error on that row. Combined mode requires both create and edit permissions and rejects duplicate match keys. Preview indicates the planned operation for each row. Confirmation resolves the match again against the current database.

## Preview, permissions and transaction handling

**Preview import** shows submitted values, file row numbers, and validation or relationship errors without saving. Updates also show current and submitted values. The create, update and combined modes enforce the respective [operation permissions](views.md#permissions-per-operation), [record edit permissions](views.md#permissions-per-record), [field permissions](views.md#permissions-per-field), query scope and approval-protected fields. Both preview and confirmation run [`validate_write`](forms.md#validating-proposed-writes) with the resolved proposed values. Match fields appear in the proposal only when creating a record.

**Import records** or **Update records** checks the file and permissions again. The complete batch commits in a single transaction. On `ModelView`, each record uses `on_save(..., created=True)` or `on_save(..., created=False)`. On `TableView`, the normal table save hook receives the corresponding `created` flag. When [audit history](audit.md) is enabled, create and update history entries commit with the records. A rejected row, database constraint or save-hook error rolls back the batch, including its audit entries. Leave transaction control to hxadmin in save hooks.

## Validating proposed writes

Preview and confirmation apply the same write-policy checks to CSV and Excel imports, even when columns are mapped or related values are looked up by natural key. Denials are reported on the affected line and field when possible. A denial during confirmation rolls back the batch and its history entries.

### Try it in the demo

Run `make demo` and sign in as `ada@example.com` with password `demo`. Open **Tasks → Update from file**. Download the CSV or Excel template, or save the following as `task-updates.csv`.

```csv
Task ID,State,Priority
1,done,1
```

Check **Map columns before preview**, map the three columns to `id`, `status` and `priority`, then preview and update the record. Open the task's **History** to see the change. For an existing demo database, use the ID from a current task's detail URL or export. You can also save the same data as an Excel workbook and follow the same steps.

Run `make demo/tables` and sign in as `admin@example.com` with password `demo`. Open **Products** in `/core-admin/` and choose **Create or update**. Try this dataset as CSV or Excel.

```csv
sku,name,price
KB-01,Mechanical keyboard,59.90
NEW-01,Wireless adapter,29.90
```

The preview labels the keyboard as an update and the adapter as a creation. Confirm the batch and inspect the history for both records. In `/admin/`, open **Stock moves → Import data** to try natural-key relationship lookups.

```csv
product,warehouse,kind,quantity,moved_on
KB-01,North,receipt,15,2026-12-01
```
