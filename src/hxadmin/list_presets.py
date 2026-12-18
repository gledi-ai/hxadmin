import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from starlette.datastructures import QueryParams

from hxadmin.advanced_filters import ADVANCED_PARAM, FilterGroup, parse_advanced
from hxadmin.filters import parse_filters

if TYPE_CHECKING:
    from hxadmin.views import ModelView, SortDir


@dataclass(frozen=True, slots=True)
class ListPreset:
    """A named starting point for one admin list."""

    key: str
    label: str
    filters: Mapping[str, str | Sequence[str]] = field(default_factory=dict, kw_only=True)
    advanced: FilterGroup | None = field(default=None, kw_only=True)
    search: str = field(default="", kw_only=True)
    sort: tuple[str, "SortDir"] | None = field(default=None, kw_only=True)
    page_size: int | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True)
class ResolvedPreset:
    key: str
    label: str
    query: QueryParams


def resolve_list_presets(view: "ModelView[Any]") -> dict[str, ResolvedPreset]:
    presets: dict[str, ResolvedPreset] = {}
    owner = type(view).__name__
    for preset in view.list_presets:
        key = preset.key
        if (
            not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", key)
            or key == "all"
            or key.startswith("saved-")
            or key in presets
        ):
            raise ValueError(f"{owner}: invalid or duplicate list preset key {key!r}")
        if not preset.label.strip():
            raise ValueError(f"{owner}: list preset {key!r} needs a label")
        pairs = [
            (f"f.{name}", value)
            for name, values in preset.filters.items()
            for value in ((values,) if isinstance(values, str) else values)
        ]
        filters = parse_filters(view.filters, QueryParams(pairs))
        canonical = [pair for value in filters for pair in value.pairs()]
        if sorted(name for name, _ in canonical) != sorted(name for name, _ in pairs):
            raise ValueError(f"{owner}: list preset {key!r} contains an invalid filter")
        if preset.advanced is not None:
            try:
                advanced = parse_advanced(preset.advanced.json(), view.filters, view.custom_filters)
            except ValueError as exc:
                raise ValueError(
                    f"{owner}: list preset {key!r} contains an invalid advanced filter"
                ) from exc
            canonical.append((ADVANCED_PARAM, advanced.json()))
        if preset.sort is not None:
            name, direction = preset.sort
            if name not in view.sort_names or direction not in ("asc", "desc"):
                raise ValueError(f"{owner}: list preset {key!r} contains an invalid sort")
            canonical.extend((("sort", name), ("dir", direction)))
        if preset.page_size is not None:
            if preset.page_size not in view.page_size_options:
                raise ValueError(f"{owner}: list preset {key!r} contains an invalid page size")
            canonical.append(("size", str(preset.page_size)))
        if preset.search:
            if not view.searchable or not preset.search.strip():
                raise ValueError(f"{owner}: list preset {key!r} contains an invalid search")
            canonical.append(("q", preset.search.strip()))
        presets[key] = ResolvedPreset(key, preset.label, QueryParams(canonical))
    if view.default_list_preset is not None and view.default_list_preset not in presets:
        raise ValueError(f"{owner}: unknown default list preset {view.default_list_preset!r}")
    return presets


def preset_query(query: QueryParams, preset: ResolvedPreset | None) -> QueryParams:
    if preset is None or query.get("preset_state") == "1":
        return query
    return QueryParams(
        [(key, value) for key, value in preset.query.multi_items() if key not in query]
        + query.multi_items()
    )
