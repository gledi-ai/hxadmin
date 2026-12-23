import inspect
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from http import HTTPStatus
from pathlib import Path
from secrets import token_bytes
from typing import Any, cast

from fastapi import Depends, FastAPI, status
from fastapi.staticfiles import StaticFiles
from jinja2 import (
    BaseLoader,
    ChoiceLoader,
    Environment,
    FileSystemLoader,
    PackageLoader,
    PrefixLoader,
    select_autoescape,
)
from sqlalchemy import Select, Table, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import BaseRoute

from hxadmin.approvals import ChangeRequests
from hxadmin.audit import AuditLog
from hxadmin.components import date_format, date_picker_locales, display_value, html_attrs, pick
from hxadmin.dashboard import Dashboard
from hxadmin.deps import AuthDependency, ConnectionDependency, Database, SessionDependency
from hxadmin.field_choices import choice_key, is_searchable_choice, lookup_url_for
from hxadmin.fields import default_widget, field_widget, field_width
from hxadmin.form_layout import render_layout
from hxadmin.i18n import (
    SUPPORTED_LOCALES,
    browser_locale,
    current_locale,
    gettext,
    match_locale,
    ngettext,
    normalize_locale,
    use_locale,
)
from hxadmin.icons import check_icon, icon
from hxadmin.nav import build_nav
from hxadmin.origin import is_cross_origin, normalize_origin
from hxadmin.pages import AdminPage, Page, PageEndpoint, PageHandler
from hxadmin.saved_views import SavedViews
from hxadmin.structured import (
    default_item_value,
    has_field_error,
    list_item_errors,
    list_item_field,
    sub_errors,
)
from hxadmin.tables import TableView
from hxadmin.toasts import FLASH_COOKIE, Toast, encode_flash, hx_trigger, read_flash
from hxadmin.users import user_initials, user_label
from hxadmin.views import ModelView

logger = logging.getLogger("hxadmin")


def json_pretty(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False)


def _first_segment(path: str) -> str:
    return path.strip("/").split("/", 1)[0]


def _require_async_page(path: str, handler: object) -> None:
    if not inspect.iscoroutinefunction(handler):
        raise TypeError(f"Page handler for {path!r} must be an async function")


_PAGE_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")


def _method_not_allowed(allowed: Sequence[str]) -> Callable[[], Awaitable[Response]]:
    """Endpoint answering 405 for a page path, so `/{identity}/{pk}` cannot claim it as a 404."""
    allow = ", ".join(m.upper() for m in allowed)

    async def not_allowed() -> Response:
        return Response(status_code=status.HTTP_405_METHOD_NOT_ALLOWED, headers={"Allow": allow})

    return not_allowed


class HxAdmin:
    current_user: Callable[..., Awaitable[Any]]
    current_session: Callable[..., Awaitable[AsyncSession]]
    current_database: Callable[..., Awaitable[Database]]
    _localized_user: Callable[..., AsyncIterator[None]]
    _page_slot: int

    def __init__(
        self,
        app: FastAPI,
        *,
        session: SessionDependency | None = None,
        connection: ConnectionDependency | None = None,
        auth: AuthDependency,
        title: str = "HxAdmin",
        prefix: str = "/admin",
        login_url: str | None = None,
        logout_url: str | None = None,
        logo_url: str | None = None,
        templates_dir: str | Path | None = None,
        trusted_origins: Sequence[str] = (),
        audit_table: Table | None = None,
        audit_actor: Callable[[Any], str] | None = None,
        approval_table: Table | None = None,
        saved_views_table: Table | None = None,
        saved_view_owner: Callable[[Request], str | None] | None = None,
        default_locale: str = "en",
        locale_resolver: Callable[[Request], str | None] | None = None,
        dashboard: Dashboard | None = None,
        delete_preview_secret: bytes | None = None,
    ) -> None:
        if (session is None) == (connection is None):
            raise ValueError("Configure exactly one of session or connection")
        self.default_locale = normalize_locale(default_locale)
        if self.default_locale not in SUPPORTED_LOCALES:
            raise ValueError(
                f"Unsupported default locale {default_locale!r}; use {SUPPORTED_LOCALES}"
            )
        self._locale_resolver = locale_resolver
        if (saved_views_table is None) != (saved_view_owner is None):
            raise ValueError("saved_views_table and saved_view_owner must be configured together")
        self._saved_views = (
            SavedViews(saved_views_table, saved_view_owner)
            if saved_views_table is not None and saved_view_owner is not None
            else None
        )
        if (audit_table is None) != (audit_actor is None):
            raise ValueError("audit_table and audit_actor must be configured together")
        self._audit = (
            AuditLog(audit_table, audit_actor)
            if audit_table is not None and audit_actor is not None
            else None
        )
        if approval_table is not None and self._audit is None:
            raise ValueError("approval_table requires an audit table and actor")
        self._approvals = (
            ChangeRequests(approval_table, audit_table)
            if approval_table is not None and audit_table is not None
            else None
        )
        self.app = app
        self.title = title
        self.prefix = prefix.rstrip("/")
        self.login_url = login_url
        self.logout_url = logout_url
        self.logo_url = logo_url
        self.dashboard = dashboard
        self._delete_preview_secret = (
            delete_preview_secret if delete_preview_secret is not None else token_bytes(32)
        )
        if not self._delete_preview_secret:
            raise ValueError("delete_preview_secret must be non-empty")
        self.views: dict[str, ModelView[Any]] = {}
        self.pages: list[AdminPage] = []
        self._page_methods: dict[str, set[str]] = {}
        self._method_fallbacks: dict[str, BaseRoute] = {}
        self._session = session
        self._connection = connection
        self._auth = auth
        self.trusted_origins = frozenset(normalize_origin(origin) for origin in trusted_origins)
        self.templates = self._make_environment(templates_dir)
        self.subapp = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
        self.subapp.mount(
            "/static",
            StaticFiles(directory=str(Path(__file__).parent / "static")),
            name="static",
        )
        self._build_dependencies()
        self._install_routes()
        self.subapp.add_exception_handler(StarletteHTTPException, self._handle_http_exception)
        self.subapp.add_exception_handler(Exception, self._handle_server_error)
        app.mount(self.prefix, self.subapp, name="hxadmin")

    def _make_environment(self, templates_dir: str | Path | None) -> Environment:
        builtin = PrefixLoader({"hxadmin-builtin": PackageLoader("hxadmin", "templates/hxadmin")})
        loaders: list[BaseLoader] = [builtin]
        if templates_dir is not None:
            loaders.append(FileSystemLoader(str(templates_dir)))
        loaders.append(PackageLoader("hxadmin", "templates"))
        env = Environment(
            loader=ChoiceLoader(loaders),
            autoescape=select_autoescape(["html"]),
            extensions=["jinja2.ext.i18n"],
        )
        # Jinja adds these methods when the i18n extension is loaded.
        cast(Any, env).install_gettext_callables(gettext, ngettext, newstyle=True)
        env.filters["json_pretty"] = json_pretty
        env.filters["hx_display_value"] = display_value
        env_globals = cast(dict[str, Any], env.globals)
        env_globals["default_widget"] = default_widget
        env_globals["field_widget"] = field_widget
        env_globals["field_width"] = field_width
        env_globals["hx_choice_key"] = choice_key
        env_globals["hx_lookup_url"] = lookup_url_for
        env_globals["hx_is_searchable_choice"] = is_searchable_choice
        env_globals["hx_sub_errors"] = sub_errors
        env_globals["hx_list_item_field"] = list_item_field
        env_globals["hx_list_item_errors"] = list_item_errors
        env_globals["hx_field_has_error"] = has_field_error
        env_globals["hx_structured_default"] = default_item_value
        env_globals["hx_render_layout"] = lambda layout, fields, errors: render_layout(
            layout, fields, (), errors
        )
        env_globals["hx_structured_for"] = lambda view, name: view._structured_fields.get(name)
        env_globals["lucide_icon"] = icon
        env_globals["hx_attrs"] = html_attrs
        env_globals["hx_pick"] = pick
        env_globals["hx_date_format"] = date_format
        env_globals["hx_date_picker_locales"] = date_picker_locales
        env_globals["hx_locale"] = current_locale
        env_globals["hx_user_label"] = user_label
        env_globals["hx_user_initials"] = user_initials
        return env

    def _build_dependencies(self) -> None:
        auth = self._auth
        session = self._session
        trusted = self.trusted_origins

        async def current_user(request: Request, user: Any = Depends(auth)) -> Any:
            request.state.hxadmin_user = user
            if is_cross_origin(request, trusted):
                logger.warning(
                    "Blocked cross-origin %s %s (Origin: %s, Sec-Fetch-Site: %s)",
                    request.method,
                    request.url.path,
                    request.headers.get("origin"),
                    request.headers.get("sec-fetch-site"),
                )
                raise StarletteHTTPException(
                    status.HTTP_403_FORBIDDEN,
                    self._translate(request, "Cross-origin request blocked."),
                )
            return user

        if session is not None:

            async def current_session(
                session_: AsyncSession = Depends(session),
            ) -> AsyncSession:
                return session_

            self.current_session = current_session
            self.current_database = current_session
        else:

            async def orm_only() -> AsyncSession:
                raise StarletteHTTPException(status.HTTP_404_NOT_FOUND)

            async def current_connection(
                connection_: AsyncConnection = Depends(self._connection),
            ) -> AsyncConnection:
                return connection_

            self.current_session = orm_only
            self.current_database = current_connection

        async def localized_user(
            request: Request, _: Any = Depends(current_user)
        ) -> AsyncIterator[None]:
            with use_locale(self.get_locale(request)):
                yield

        self.current_user = current_user
        self._localized_user = localized_user

    def get_locale(self, request: Request) -> str:
        """Resolve and cache the locale for the current request."""
        cached = getattr(request.state, "hxadmin_locale", None)
        if isinstance(cached, str):
            return cached
        header = ",".join(request.headers.getlist("accept-language"))
        locale = browser_locale(header) or self.default_locale
        request.state.hxadmin_locale = locale
        if self._locale_resolver is not None:
            preferred = self._locale_resolver(request)
            if preferred is not None:
                locale = match_locale(preferred) or locale
                request.state.hxadmin_locale = locale
        return locale

    def _translate(self, request: Request, message: str) -> str:
        with use_locale(self.get_locale(request)):
            return gettext(message)

    def _install_routes(self) -> None:
        from hxadmin.routes import build_router

        self._page_slot = len(self.subapp.router.routes)
        self.subapp.include_router(build_router(self))

    async def _handle_http_exception(self, request: Request, exc: Exception) -> Response:
        if not isinstance(exc, StarletteHTTPException):
            raise exc
        htmx = request.headers.get("HX-Request") == "true"
        authenticated = hasattr(request.state, "hxadmin_user")
        if (
            exc.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)
            and self.login_url is not None
            and not authenticated
        ):
            if htmx:
                return Response(
                    status_code=status.HTTP_200_OK, headers={"HX-Redirect": self.login_url}
                )
            return RedirectResponse(self.login_url, status_code=status.HTTP_303_SEE_OTHER)
        detail: Any = exc.detail
        if exc.status_code in HTTPStatus and detail == HTTPStatus(exc.status_code).phrase:
            with use_locale(self.get_locale(request)):
                detail = {
                    HTTPStatus.BAD_REQUEST: gettext("Bad Request"),
                    HTTPStatus.UNAUTHORIZED: gettext("Unauthorized"),
                    HTTPStatus.FORBIDDEN: gettext("Forbidden"),
                    HTTPStatus.NOT_FOUND: gettext("Not Found"),
                    HTTPStatus.METHOD_NOT_ALLOWED: gettext("Method Not Allowed"),
                    HTTPStatus.CONFLICT: gettext("Conflict"),
                }.get(HTTPStatus(exc.status_code), detail)
        if htmx:
            toast = Toast(str(detail), "error")
            response: Response = Response(
                status_code=exc.status_code,
                headers={
                    "HX-Trigger": hx_trigger(toast),
                    "HX-Reswap": "none",
                    "Content-Language": self.get_locale(request),
                },
            )
        else:
            response = self.render(
                request,
                "hxadmin/error.html",
                {"status_code": exc.status_code, "detail": detail},
                status_code=exc.status_code,
            )
        response.headers.update(exc.headers or {})
        return response

    async def _handle_server_error(self, request: Request, exc: Exception) -> Response:
        """An error toast for htmx, else the error page; Starlette still re-raises `exc`."""
        detail = self._translate(request, "Something went wrong.")
        if request.headers.get("HX-Request") == "true":
            return Response(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                headers={
                    "HX-Trigger": hx_trigger(Toast(detail, "error")),
                    "HX-Reswap": "none",
                    "Content-Language": self.get_locale(request),
                },
            )
        return self.render(
            request,
            "hxadmin/error.html",
            {"status_code": status.HTTP_500_INTERNAL_SERVER_ERROR, "detail": detail},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    def register[V: ModelView[Any]](self, view_cls: type[V]) -> type[V]:
        view = view_cls()
        if isinstance(view, TableView) != (self._connection is not None):
            dependency = "connection" if isinstance(view, TableView) else "session"
            raise ValueError(f"{view_cls.__name__} requires a {dependency} dependency")
        if view.audit_fields and self._audit is None:
            raise ValueError(f"{view_cls.__name__}: audit_fields requires an audit table and actor")
        if view.approval_fields and self._approvals is None:
            raise ValueError(f"{view_cls.__name__}: approval_fields requires an approval table")
        if any(
            (other.approval_fields or view.approval_fields) and other._source is view._source
            for other in self.views.values()
        ):
            raise ValueError(
                f"{view_cls.__name__}: a model with approval fields needs a single view"
            )
        if view.identity in self.views:
            raise ValueError(f"A view with identity {view.identity!r} is already registered")
        if any(_first_segment(page.path) == view.identity for page in self.pages):
            raise ValueError(f"A page path already uses {view.identity!r}")
        check_icon(view.icon)
        view._related_view = self.view_for
        self.views[view.identity] = view
        return view_cls

    def page[F: PageHandler](
        self,
        path: str,
        *,
        title: str,
        category: str | None = None,
        icon: str | None = None,
        methods: Sequence[str] = ("GET",),
        name: str | None = None,
    ) -> Callable[[F], F]:
        """Register a custom page under the admin prefix, guarded by `auth`, in the sidebar."""
        if "{" in path:
            raise ValueError(f"Sidebar page {path!r} cannot take path parameters; use admin.route")
        check_icon(icon)
        return self._add_page(AdminPage(path, title, category, icon, in_nav=True), methods, name)

    def add_dashboard(
        self,
        path: str,
        dashboard: Dashboard,
        *,
        title: str,
        category: str | None = None,
        icon: str | None = None,
        name: str | None = None,
    ) -> None:
        """Register a reporting dashboard as an authenticated sidebar page."""

        @self.page(path, title=title, category=category, icon=icon, name=name or path)
        async def report(
            request: Request, database: Database = Depends(self.current_database)
        ) -> Page:
            widgets = await dashboard.load(self, request, database)
            return Page("hxadmin/report.html", {"report_widgets": widgets})

    def route[F: PageHandler](
        self,
        path: str,
        *,
        title: str = "",
        methods: Sequence[str] = ("GET",),
        name: str | None = None,
    ) -> Callable[[F], F]:
        """Register a route under the admin prefix, guarded by `auth`, not in the sidebar."""
        return self._add_page(AdminPage(path, title), methods, name)

    def _add_page[F: PageHandler](
        self, page: AdminPage, methods: Sequence[str], name: str | None
    ) -> Callable[[F], F]:
        self._check_page_path(page.path)
        wanted = {m.upper() for m in methods}
        if "GET" in wanted:
            wanted.add("HEAD")
        clash = wanted & self._page_methods.get(page.path, set())
        if clash:
            raise ValueError(
                f"Page path {page.path!r} is already registered for {', '.join(sorted(clash))}"
            )
        if page.in_nav and any(p.in_nav and p.path == page.path for p in self.pages):
            raise ValueError(f"Page path {page.path!r} is already in the sidebar")

        def decorate(handler: F) -> F:
            _require_async_page(page.path, handler)
            routes = self.subapp.router.routes
            start = len(routes)
            self.subapp.add_api_route(
                page.path,
                PageEndpoint(self, page, handler),
                methods=list(methods),
                name=name or getattr(handler, "__name__", page.path),
                dependencies=[Depends(self._localized_user)],
                response_model=None,
                include_in_schema=False,
            )
            added = routes[start:]
            del routes[start:]
            routes[self._page_slot : self._page_slot] = added
            self._page_slot += len(added)
            allowed = self._page_methods.get(page.path, set()) | wanted
            self._page_methods[page.path] = allowed
            self._set_method_fallback(page.path, allowed)
            self.pages.append(page)
            return handler

        return decorate

    def _set_method_fallback(self, path: str, allowed: set[str]) -> None:
        """One 405 route per page path, kept after every page handler and before model routes."""
        routes = self.subapp.router.routes
        old = self._method_fallbacks.pop(path, None)
        if old is not None:
            routes.remove(old)
        other = [m for m in _PAGE_METHODS if m not in allowed]
        if not other:
            return
        self.subapp.add_api_route(
            path,
            _method_not_allowed(sorted(allowed)),
            methods=other,
            dependencies=[Depends(self._localized_user)],
            include_in_schema=False,
        )
        route = routes.pop()
        routes.insert(self._page_slot, route)
        self._method_fallbacks[path] = route

    def _check_page_path(self, path: str) -> None:
        first = _first_segment(path)
        if not path.startswith("/") or not first or first.startswith("{"):
            raise ValueError(f"Page path must start with a fixed segment like '/reports': {path!r}")
        if first == "static" or first in self.views:
            raise ValueError(f"Page path {path!r} collides with the admin's {first!r} routes")

    def view_for(self, model: type[Any] | Table) -> ModelView[Any] | None:
        return next((v for v in self.views.values() if v._source is model), None)

    def can_reach(self, request: Request, model: type[Any]) -> bool:
        """Whether rows of `model` may be offered: it has no view, or an accessible one."""
        target = self.view_for(model)
        return target is None or target.is_accessible(request)

    def relation_scope(self, request: Request, model: type[Any]) -> Select[Any] | None:
        """Rows of `model` a relation may offer or accept, or None if its view is locked."""
        target = self.view_for(model)
        if target is None:
            return select(model)
        if not target.is_accessible(request):
            return None
        return target.get_query(request)

    def display(self, obj: Any) -> str:
        view = self.view_for(type(obj))
        return view.display(obj) if view is not None else str(obj)

    def _display_for(self, obj: Any, request: Request | None) -> str:
        view = self.view_for(type(obj))
        if request is not None and view is not None and view._has_hidden_fields(request, obj):
            return f"{view.name} {view.pk_of(obj)}"
        return self.display(obj)

    def url(self, request: Request, path: str = "/") -> str:
        return f"{request.scope.get('root_path', '')}{path}"

    def redirect(self, request: Request, url: str, *, toast: Toast | None = None) -> Response:
        """Redirect after a successful write: HX-Redirect on 200 for htmx, 303 otherwise.

        A `toast` rides along in a short-lived cookie and is shown on the next full page.
        """
        if request.headers.get("HX-Request") == "true":
            response: Response = Response(
                status_code=status.HTTP_200_OK, headers={"HX-Redirect": url}
            )
        else:
            response = RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)
        if toast is not None:
            response.set_cookie(
                FLASH_COOKIE,
                encode_flash(toast),
                max_age=60,
                path=self.url(request, "/"),
                httponly=True,
                samesite="lax",
            )
        return response

    def render(
        self,
        request: Request,
        template: str,
        context: Mapping[str, Any] | None = None,
        *,
        status_code: int = status.HTTP_200_OK,
    ) -> HTMLResponse:
        consume = request.headers.get("HX-Request") != "true" and FLASH_COOKIE in request.cookies
        flash = read_flash(request) if consume else None
        full_context: dict[str, Any] = {
            "admin": self,
            "request": request,
            "user": getattr(request.state, "hxadmin_user", None),
            "nav": build_nav(self, request),
            "toasts": [flash.as_dict()] if flash is not None else [],
        }
        if context:
            full_context.update(context)
        response = self._render_template(request, template, full_context, status_code=status_code)
        if (
            getattr(request.state, "hxadmin_report", False)
            or full_context.get("saved_views") is not None
            or any(view.field_permissions or view.field_choices for view in self.views.values())
        ):
            response.headers["Cache-Control"] = "private, no-store"
        if consume:
            response.delete_cookie(
                FLASH_COOKIE, path=self.url(request, "/"), httponly=True, samesite="lax"
            )
        return response

    def _render_template(
        self, request: Request, template: str, context: Mapping[str, Any], *, status_code: int
    ) -> HTMLResponse:
        locale = self.get_locale(request)
        with use_locale(locale):
            html = self.templates.get_template(template).render(context)
        return HTMLResponse(
            html,
            status_code=status_code,
            headers={"Content-Language": locale, "Vary": "Accept-Language"},
        )

    def render_login(
        self,
        request: Request,
        *,
        error: str | None = None,
        username: str = "",
        username_label: str | None = None,
        note: str | None = None,
        action: str | None = None,
        status_code: int = status.HTTP_200_OK,
    ) -> HTMLResponse:
        """Render the sign-in page (`hxadmin/login.html`) from your own login route.

        The form posts `username` and `password` to `action`, which defaults to the
        current path. Pass `error` (with the submitted `username`) to show a failed
        attempt, and `note` for a line of text under the form.
        """
        if request.scope.get("app") is self.subapp:
            admin_root = self.url(request, "")
        else:
            admin_root = f"{request.scope.get('root_path', '')}{self.prefix}"
        context = {
            "admin": self,
            "request": request,
            "admin_root": admin_root,
            "action": action if action is not None else request.url.path,
            "error": error,
            "username": username,
            "username_label": (
                self._translate(request, "E-mail") if username_label is None else username_label
            ),
            "note": note,
        }
        return self._render_template(
            request, "hxadmin/login.html", context, status_code=status_code
        )
