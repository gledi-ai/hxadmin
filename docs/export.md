# Export

```python
@admin.register
class TaskView(ModelView[Task]):
    model = Task
    export_formats = ("csv", "xlsx")  # default (): no export
    export_columns = ()  # default: list_columns
    export_max_rows = 10_000  # default; None removes the limit
```

CSV needs nothing extra. Excel export needs XlsxWriter:

```bash
pip install 'hxadmin[xlsx]'
```

Listing `"xlsx"` without it installed raises `ImportError` when the view is registered.

## What is exported

The export button downloads the enabled format directly. When both CSV and XLSX are enabled, the main button downloads CSV and the chevron opens a menu with both formats.

**Export all matching** includes every row matching the current search and filters, in the current sort order, across all pages. This includes filters and sort applied by the active [list preset or personal saved view](lists.md#named-list-presets). When you check rows, the toolbar switches to **Export selected**, which downloads only those rows. The `export_max_rows` limit applies to **Export all matching**. Rows always come through `get_query`.

When more rows match the search and filters than `export_max_rows`, no file is produced: the browser returns to the list with a warning toast.

## Cells

The header row has the field labels. A column with a `format_<name>` method exports its output; otherwise:

| Value | CSV | XLSX |
|---|---|---|
| empty | empty | blank cell |
| bool | `true` / `false` | boolean |
| number | as written | number; NaN is `#NUM!`, infinity `#DIV/0!` |
| date, datetime, time | ISO 8601 | date cell; aware datetimes converted to UTC |
| enum | its value | its value: text, or a number for int-valued enums |
| many-to-one relation | the related row's `display()` (`str()` when its model has no view) | text |
| to-many relation | number of rows | number |
| JSON | JSON text | text |

CSV files are UTF-8 with a byte-order mark so Excel detects the encoding. Text cells starting with `=`, `+`, `-`, `@`, tab or carriage return are prefixed with `'` so spreadsheet programs do not run them as formulas; XLSX cells are always written as text, never as formulas.

Excel's own limits apply to XLSX files: a cell holds at most 32,767 characters (longer text is cut), dates before 1900 are not real dates to Excel, and a sheet has at most 1,048,576 rows.

Files are named `{identity}-{YYYYMMDD-HHMMSS}.{csv|xlsx}` (UTC).

Exports apply [field permissions](views.md#permissions-per-field) to each record using the `"export"` operation. Columns hidden for every returned record are omitted. If a column is visible on some records, hidden cells in that column are empty. This also applies to selected-row exports and XLSX files.
