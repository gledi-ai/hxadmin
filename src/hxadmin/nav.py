import dataclasses
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from hxadmin.deps import Database
from hxadmin.query import count_many
from hxadmin.users import refresh_user

if TYPE_CHECKING:
    from hxadmin.admin import HxAdmin

logger = logging.getLogger("hxadmin")


@dataclass(frozen=True, slots=True)
class NavItem:
    label: str
    url: str
    icon: str | None
    active: bool


@dataclass(frozen=True, slots=True)
class NavGroup:
    label: str | None
    items: tuple[NavItem, ...]


def build_nav(admin: "HxAdmin", request: Request) -> list[NavGroup]:
    """The sidebar (and palette "Go to") entries: visible, accessible views, then nav pages."""
    groups: dict[str | None, list[NavItem]] = {None: []}
    for view in admin.views.values():
        if not (view.is_visible(request) and view.is_accessible(request)):
            continue
        url = admin.url(request, f"/{view.identity}/")
        item = NavItem(view.name_plural, url, view.icon, request.url.path.startswith(url))
        groups.setdefault(view.category, []).append(item)
    for page in admin.pages:
        if not page.in_nav:
            continue
        url = admin.url(request, page.path)
        item = NavItem(page.title, url, page.icon, request.url.path == url)
        groups.setdefault(page.category, []).append(item)
    return [NavGroup(label, tuple(items)) for label, items in groups.items() if items]


@dataclass(frozen=True, slots=True)
class DashboardCard:
    label: str
    url: str
    icon: str | None
    count: int | None
    category: str | None = None


@dataclass(frozen=True, slots=True)
class DashboardGroup:
    label: str | None
    cards: tuple[DashboardCard, ...]


async def build_dashboard(
    admin: "HxAdmin", request: Request, session: Database
) -> list[DashboardGroup]:
    """One card per visible, accessible view, counted through its `get_query` in one query.

    One-model categories join the unheaded group (see `fold_single_categories`).

    A view whose query cannot be built, or a count query that fails, shows no count
    (the error goes to the `hxadmin` logger) instead of breaking the dashboard.
    """
    views = [v for v in admin.views.values() if v.is_visible(request) and v.is_accessible(request)]
    stmts: dict[str, Select[Any]] = {}
    for view in views:
        try:
            stmts[view.identity] = view.get_query(request)
        except Exception:
            logger.exception("Dashboard: get_query of %s failed", type(view).__name__)
    counts: dict[str, int] = {}
    try:
        counts = dict(zip(stmts, await count_many(session, list(stmts.values())), strict=True))
    except SQLAlchemyError:
        logger.exception("Dashboard: counting rows failed")
        await session.rollback()
        if isinstance(session, AsyncSession):
            await refresh_user(request, session)
    groups: dict[str | None, list[DashboardCard]] = {None: []}
    for view in views:
        url = admin.url(request, f"/{view.identity}/")
        groups.setdefault(view.category, []).append(
            DashboardCard(view.name_plural, url, view.icon, counts.get(view.identity))
        )
    return fold_single_categories(groups)


def fold_single_categories(groups: dict[str | None, list[DashboardCard]]) -> list[DashboardGroup]:
    """Uncategorised cards plus every one-model category's card (labelled) first, then the rest."""
    loose = list(groups.get(None, []))
    headed: list[DashboardGroup] = []
    for label, cards in groups.items():
        if label is None:
            continue
        if len(cards) == 1:
            loose.append(dataclasses.replace(cards[0], category=label))
        else:
            headed.append(DashboardGroup(label, tuple(cards)))
    return ([DashboardGroup(None, tuple(loose))] if loose else []) + headed
