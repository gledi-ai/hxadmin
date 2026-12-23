from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from hxadmin.fields import FormControl
    from hxadmin.forms import FormErrors
    from hxadmin.inlines import InlineGroup


@dataclass(frozen=True, slots=True)
class FormRow:
    """Fields that share a row on wider screens."""

    fields: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FormSection:
    """A named group. Set collapsed to True or False to make it collapsible."""

    label: str
    items: tuple[FormItem, ...]
    collapsed: bool | None = None


@dataclass(frozen=True, slots=True)
class FormTab:
    """One panel inside a FormTabs group."""

    label: str
    items: tuple[FormItem, ...]


@dataclass(frozen=True, slots=True)
class FormTabs:
    """A named group of tabs. The label identifies the group to assistive technology."""

    label: str
    tabs: tuple[FormTab, ...]


type FormItem = str | FormRow | FormSection | FormTabs
type FormLayout = tuple[FormItem, ...]


def validate_layout(
    layout: FormLayout,
    fields: Sequence[FormControl],
    inlines: Sequence[str],
    owner: str,
) -> None:
    names = {field.name for field in fields}
    if len(names) != len(fields):
        raise ValueError(f"{owner}: a form layout requires unique form field names")
    inline_names = set(inlines)
    seen: set[str] = set()

    def visit(items: Sequence[FormItem], *, row: bool = False) -> None:
        for item in items:
            if isinstance(item, str):
                if item not in names and (row or item not in inline_names):
                    raise ValueError(f"{owner}: {item!r} is not a field or inline for this layout")
                if item in seen:
                    raise ValueError(f"{owner}: {item!r} is placed more than once")
                seen.add(item)
            elif isinstance(item, FormRow):
                if not item.fields or any(not isinstance(name, str) for name in item.fields):
                    raise ValueError(f"{owner}: FormRow requires field names")
                visit(item.fields, row=True)
            elif isinstance(item, FormSection):
                if not item.label.strip() or not item.items:
                    raise ValueError(f"{owner}: FormSection requires a label and items")
                visit(item.items)
            elif isinstance(item, FormTabs):
                if not item.label.strip() or not item.tabs:
                    raise ValueError(f"{owner}: FormTabs requires a label and tabs")
                for tab in item.tabs:
                    if not isinstance(tab, FormTab) or not tab.label.strip() or not tab.items:
                        raise ValueError(f"{owner}: each FormTab requires a label and items")
                    visit(tab.items)
            else:
                raise ValueError(f"{owner}: invalid form layout item {item!r}")

    visit(layout)


@dataclass(frozen=True, slots=True)
class LayoutNode:
    kind: Literal["grid", "row", "inline", "section", "tabs", "tab"]
    label: str = ""
    children: tuple[LayoutNode, ...] = ()
    fields: tuple[FormControl, ...] = ()
    inline: InlineGroup | None = None
    collapsed: bool | None = None
    has_errors: bool = False


def render_layout(
    layout: FormLayout,
    fields: Sequence[FormControl],
    inlines: Sequence[InlineGroup],
    errors: FormErrors,
) -> tuple[LayoutNode, ...]:
    remaining_fields = {field.name: field for field in fields}
    remaining_inlines = {group.name: group for group in inlines}

    def controls(kind: Literal["grid", "row"], row_fields: tuple[FormControl, ...]) -> LayoutNode:
        return LayoutNode(
            kind,
            fields=row_fields,
            has_errors=any(
                f.name in errors.fields
                or any(key.startswith(f"{f.name}.") for key in errors.fields)
                for f in row_fields
            ),
        )

    def inline(group: InlineGroup) -> LayoutNode:
        return LayoutNode("inline", inline=group, has_errors=any(row.errors for row in group.rows))

    def resolve(items: FormLayout) -> tuple[LayoutNode, ...]:
        nodes: list[LayoutNode] = []
        pending_fields: list[FormControl] = []
        for item in items:
            if isinstance(item, str) and item in remaining_fields:
                pending_fields.append(remaining_fields.pop(item))
                continue
            node = resolve_item(item)
            if node is not None:
                if pending_fields:
                    nodes.append(controls("grid", tuple(pending_fields)))
                    pending_fields.clear()
                nodes.append(node)
        if pending_fields:
            nodes.append(controls("grid", tuple(pending_fields)))
        return tuple(nodes)

    def container(
        kind: Literal["section", "tab", "tabs"],
        label: str,
        children: tuple[LayoutNode, ...],
        collapsed: bool | None = None,
    ) -> LayoutNode | None:
        if children:
            return LayoutNode(
                kind,
                label=label,
                children=children,
                collapsed=collapsed,
                has_errors=any(child.has_errors for child in children),
            )
        return None

    def resolve_item(item: FormItem) -> LayoutNode | None:
        if isinstance(item, str):
            group = remaining_inlines.pop(item, None)
            return inline(group) if group is not None else None
        if isinstance(item, FormRow):
            row_fields = tuple(
                remaining_fields.pop(name) for name in item.fields if name in remaining_fields
            )
            return controls("row", row_fields) if row_fields else None
        if isinstance(item, FormSection):
            return container("section", item.label, resolve(item.items), item.collapsed)
        tabs = tuple(
            section
            for tab in item.tabs
            if (section := container("tab", tab.label, resolve(tab.items))) is not None
        )
        return container("tabs", item.label, tabs)

    nodes = list(resolve(layout))
    if remaining_fields:
        nodes.append(controls("grid", tuple(remaining_fields.values())))
    nodes.extend(inline(group) for group in remaining_inlines.values())
    return tuple(nodes)
