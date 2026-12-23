# hxadmin

Admin interface for FastAPI and async SQLAlchemy 2.0+, built with Jinja2, htmx, Alpine.js and Tailwind CSS.

List, detail, create, edit and delete from class attributes, with search, sort, pagination, per-column and advanced filters, row and bulk actions, custom pages, declarative dashboards, CSV / Excel import and export and light / dark themes. Async only and fully typed.

## Install

```bash
pip install hxadmin              # CSV export included
pip install 'hxadmin[xlsx]'      # adds Excel export
pip install 'hxadmin[sessions]'  # adds the dependency for Starlette's signed sessions
```

## Quickstart

```python
from fastapi import FastAPI
from hxadmin import HxAdmin, ModelView

app = FastAPI()
admin = HxAdmin(app, session=get_session, auth=current_admin_user, title="My admin")


@admin.register
class UserView(ModelView[User]):
    model = User
    list_columns = ("email", "name", "active")
    searchable = ("email", "name")
    list_filters = ("active",)
    export_formats = ("csv",)
```

`session` yields an `AsyncSession`; `auth` returns the current user or raises `HTTPException(status.HTTP_401_UNAUTHORIZED)`. Open `/admin/`.

Documentation: [gledi-ai.github.io/hxadmin](https://gledi-ai.github.io/hxadmin/) (build locally with `nox -s docs`). Run `make demo` and open http://127.0.0.1:8001/admin/. Sign in as `ada@example.com` for full access or `staff@example.com` for read-only access in French. Both use the password `demo`. Run `make demo/tables` to see a project with ORM models mapped to existing tables (http://127.0.0.1:8002/admin/, `admin@example.com` / `demo`).

For native Core execution with an `AsyncConnection` and application-owned row mapping, open http://127.0.0.1:8002/core-admin/ after signing in to the inventory demo. See [SQLAlchemy Core tables](docs/views.md#sqlalchemy-core-tables).

The demos include [declarative dashboards](docs/dashboards.md). Open **Statistics** in the ORM demo or **Stock reports** in the inventory demo. Sign in as `grace@example.com` in the ORM demo to see reports scoped to the projects she belongs to.

To try [dynamic field permissions](docs/views.md#permissions-per-field), sign in to the ORM demo as `staff@example.com` to hide user emails or `grace@example.com` to see read-only task assignments and completed-task priority. The native Core admin demonstrates read-only SKUs and prices on products priced at 100 or more.

To try audit history, edit a task in the ORM demo, a stock move in the inventory demo, or a product in the native Core admin. Open **History** on its detail page and choose **Reverse change** to review and undo an update. Open **Deleted records** from the list page to preview and restore a deleted record. See the [audit history guide](docs/audit.md) to enable these features in your app.

To try [change approvals](docs/approvals.md), request a task due-date change as `grace@example.com`, then review it as `ada@example.com` in **Tasks → Change requests**. Both accounts use the password `demo`.

In the ORM demo, open **Tasks → Update from file** to map CSV or Excel columns and preview changes. The inventory demo also supports combined product imports and natural-key lookups for stock moves. Follow the [import walkthrough](docs/import.md#try-it-in-the-demo) for sample files.

## Development

```bash
uv sync            # installs the dev group (lint + test + demo + ipython)
prek install       # git hooks: ruff, pyrefly, zizmor, uv-lock, Conventional Commits
nox                # lint + tests on every supported Python
nox -s tests-3.14  # single Python version
nox -s tests_lowest  # tests against the lowest supported dependency versions
nox -s tests_latest  # tests against the newest allowed releases (weekly in CI)
nox -s wheel       # tests against the built wheel
nox -s audit       # dependency vulnerability audit
nox -s docs        # build the docs strictly into site/
nox -s css         # rebuild hxadmin.css after template changes (needs Node.js)
```

Versions come from git tags (`v0.1.0`) via uv-dynamic-versioning.
