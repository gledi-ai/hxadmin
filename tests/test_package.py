from importlib.resources import files

import pytest

PACKAGE_DATA = [
    "py.typed",
    "templates/hxadmin/layout.html",
    "templates/hxadmin/list.html",
    "templates/hxadmin/import.html",
    "templates/hxadmin/approvals/form.html",
    "templates/hxadmin/approvals/queue.html",
    "templates/hxadmin/approvals/review.html",
    "templates/hxadmin/list/_table.html",
    "templates/hxadmin/detail.html",
    "templates/hxadmin/detail/_panel.html",
    "templates/hxadmin/page.html",
    "templates/hxadmin/report.html",
    "templates/hxadmin/components/report.html",
    "templates/hxadmin/login.html",
    "static/hxadmin.css",
    "static/vendor/htmx.min.js",
    "static/vendor/alpine.min.js",
    "static/vendor/alpine-anchor.min.js",
    "static/vendor/alpine-focus.min.js",
    "static/vendor/alpine-plugins.LICENSE",
    "static/vendor/lucide.json",
    "static/vendor/lucide.LICENSE",
]


@pytest.mark.parametrize("path", PACKAGE_DATA)
def test_package_data_is_shipped(path: str) -> None:
    assert files("hxadmin").joinpath(path).is_file()


def test_icons_ship_as_one_bundle_not_one_file_each() -> None:
    assert not files("hxadmin").joinpath("static/vendor/lucide").is_dir()
