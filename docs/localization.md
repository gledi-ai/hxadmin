# Localization

hxadmin ships English (`en`) and French (`fr`). Set `default_locale` and optionally pass a synchronous `locale_resolver` to use preferences from your application.

```python
from starlette.requests import Request

from hxadmin import HxAdmin


def preferred_locale(request: Request) -> str | None:
    user = getattr(request.state, "hxadmin_user", None)
    return getattr(user, "locale", None)


admin = HxAdmin(
    app,
    session=get_session,
    auth=current_admin_user,
    default_locale="en",
    locale_resolver=preferred_locale,
)
```

hxadmin uses the first available match.

1. The application resolver. It receives the authenticated user in `request.state.hxadmin_user` on admin routes. If you use `render_login()` from your own sign-in route, the user may be absent. Return `None` to defer to the browser.
2. The browser's `Accept-Language` header, honoring its preference weights. Locale matches are case-insensitive and can drop subtags. A preference for `fr-CA`, for example, matches the shipped `fr` locale.
3. The configured default. This must be a shipped locale. An unsupported value raises `ValueError` when you construct `HxAdmin`.

`admin.get_locale(request)` returns the locale for the current request. Full pages and htmx fragments use it for built-in labels, validation messages, and feedback. French uses localized dates and numbers in the UI. Date inputs submit ISO values in either language. CSV and Excel import and export use the same field names and data formats across locales.

Model names, field labels, custom action messages, and login errors supplied by your application use the text you provide. Use `admin.get_locale(request)` to select your application's translations when building a custom page or action response.

Run `make demo` and sign in at <http://127.0.0.1:8001/admin/> as `staff@example.com` with password `demo` to try French. The ORM demo presets French for this read-only account. Other demo accounts follow the browser preference.
