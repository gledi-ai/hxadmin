# hxadmin

Admin interface for FastAPI and async SQLAlchemy 2.0+, rendered with Jinja2, htmx, Alpine.js and Tailwind CSS.

- One `ModelView` class per model: list, detail, create, edit and delete from class attributes.
- Search, sort, pagination, per-column filters and [advanced filter groups](lists.md#advanced-filters).
- Row and bulk actions with typed action forms, confirmation dialogs and toasts.
- [Opt-in audit history](audit.md) with previews for record restoration and change reversal.
- [Two-person approval](approvals.md) for changes to selected fields.
- Custom pages that share the admin shell.
- [Declarative dashboards](dashboards.md) with metric cards, charts and reporting tables.
- CSV export built in; Excel `.xlsx` export with the `xlsx` extra.
- [Opt-in CSV and Excel imports with column mapping and bulk updates](import.md) with a validation preview.
- [File and image fields](forms.md#file-and-image-fields) with configurable storage.
- [English and French](localization.md) with per-request language selection.
- Light, dark and system themes.
- Async only, fully typed (`py.typed`), no WTForms, no sync engines.

```python
from fastapi import FastAPI
from hxadmin import HxAdmin, ModelView

from myapp.db import get_session  # yields an AsyncSession
from myapp.models import Task

app = FastAPI()
admin = HxAdmin(app, session=get_session, auth=current_admin_user)


@admin.register
class TaskView(ModelView[Task]):
    model = Task
    list_columns = ("title", "status", "due_date", "project", "assignee")
    searchable = ("title",)
    list_filters = ("status", "due_date", "project")
    export_formats = ("csv",)
```

`current_admin_user` is your own FastAPI dependency that returns the signed-in user or raises `HTTPException(status.HTTP_401_UNAUTHORIZED)`. [Getting started](getting-started.md) builds this app step by step, models included, and [Auth and sessions](auth.md) shows a complete `auth`.
