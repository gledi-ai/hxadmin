import json
from collections.abc import Callable

import pytest
from fastapi import FastAPI, status
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import HTMLResponse

from hxadmin import HxAdmin, ModelView
from tests.conftest import AppFactory, User, allow_all
from tests.js import needs_node, run_layout_js
from tests.test_date_input import CREATE_DATA
from tests.test_date_input import build as readings_app
from tests.test_save_feedback import flash_of


def test_locale_from_app_browser_and_default(
    factory: AppFactory, make_client: Callable[[FastAPI], TestClient]
) -> None:
    app = factory.app()

    def preference(request: Request) -> str | None:
        assert request.state.hxadmin_user == allow_all()
        return request.cookies.get("language")

    HxAdmin(app, session=factory.get_session, auth=allow_all, locale_resolver=preference)

    with make_client(app) as client:
        response = client.get("/admin/", headers={"Accept-Language": "en;q=0.5, fr-CA"})
        assert '<html lang="fr"' in response.text
        assert ">Tableau de bord</h1>" in response.text

        client.cookies.set("language", "en")
        response = client.get("/admin/", headers={"Accept-Language": "fr"})
        assert '<html lang="en"' in response.text

        client.cookies.set("language", "xx")
        response = client.get("/admin/", headers={"Accept-Language": "fr;q=0, xx, *"})
        assert '<html lang="en"' in response.text


def test_login_and_form_feedback_use_the_request_locale(
    factory: AppFactory, make_client: Callable[[FastAPI], TestClient]
) -> None:
    app = factory.app()
    admin = HxAdmin(app, session=factory.get_session, auth=allow_all, default_locale="fr")

    @app.get("/login")
    async def login(request: Request) -> HTMLResponse:
        return admin.render_login(request)

    @admin.register
    class UserView(ModelView[User]):
        model = User
        form_fields = ("email",)

    with make_client(app) as client:
        login_response = client.get("/login")
        assert login_response.headers["Content-Language"] == "fr"
        assert '<html lang="fr"' in login_response.text
        assert ">Se connecter</h1>" in login_response.text
        assert ">Sign in</h1>" in client.get("/login", headers={"Accept-Language": "en"}).text

        headers = {"Accept-Language": "fr", "HX-Request": "true"}
        invalid = client.post("/admin/user/new", data={"email": ""}, headers=headers)
        assert invalid.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert invalid.headers["Content-Language"] == "fr"
        assert "Ce champ est obligatoire." in invalid.text
        assert ">Enregistrer</button>" in invalid.text

        saved = client.post("/admin/user/new", data={"email": "test@example.com"}, headers=headers)
        assert flash_of(saved)["message"] == "Création de User « test@example.com » terminée."
        detail = client.get(saved.headers["HX-Redirect"], headers={"Accept-Language": "fr"})
        assert "test@example.com" in detail.text

        missing = client.get("/admin/user/999", headers=headers)
        assert missing.status_code == status.HTTP_404_NOT_FOUND
        assert (
            json.loads(missing.headers["HX-Trigger"])["hxadmin-toast"]["message"] == "Introuvable"
        )


def test_localized_dates_and_numbers_keep_iso_form_values(
    factory: AppFactory, make_client: Callable[[FastAPI], TestClient]
) -> None:
    headers = {"Accept-Language": "fr"}
    with make_client(readings_app(factory)) as client:
        created = client.post(
            "/admin/reading/new", data=CREATE_DATA, headers=headers, follow_redirects=False
        )
        detail = client.get(created.headers["location"], headers=headers)
        assert "23/09/2026" in detail.text
        assert "12,50" in detail.text

        form = client.get(created.headers["location"] + "/edit", headers=headers)
        assert 'placeholder="dd/mm/yyyy"' in form.text
        assert 'name="day" value="2026-09-23"' in form.text


def test_unknown_default_locale_fails_at_startup(factory: AppFactory) -> None:
    with pytest.raises(ValueError, match="Unsupported default locale"):
        HxAdmin(factory.app(), session=factory.get_session, auth=allow_all, default_locale="xx")


@needs_node
def test_french_picker_parses_day_first_and_uses_french_calendar_labels(
    factory: AppFactory, make_client: Callable[[FastAPI], TestClient]
) -> None:
    with make_client(readings_app(factory)) as client:
        html = client.get("/admin/reading/new", headers={"Accept-Language": "fr"}).text
    probe = """
    globalThis.AirDatepicker = class {
      constructor(_, options) { this.locale = options.locale; }
      selectDate(date) { this.selected = date; }
    };
    const component = factories.dateInput("date", "", "dd/MM/yyyy", "fr");
    component.$el = { closest: () => null };
    component.$refs = { visible: { value: "07/03/2026" } };
    component.$watch = () => {};
    component.init();
    component.commit();
    const picker = component.picker;
    console.log(JSON.stringify([
      picker.locale.months[2], picker.locale.firstDay,
      window.hxadminDates.toIso("date", picker.selected)
    ]));
    """
    assert run_layout_js(html, probe) == ["mars", 1, "2026-03-07"]
