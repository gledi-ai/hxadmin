from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

type FileWriteIntent = Literal["upload", "replace", "remove"]


def _snapshot(values: Mapping[str, object]) -> Mapping[str, object]:
    # Keep mutable JSON values separate from the actual assignments and save-hook inputs.
    return MappingProxyType(deepcopy(dict(values)))


@dataclass(frozen=True, slots=True)
class WriteParent:
    """Parent-side relationship and current and proposed parent data for a related write."""

    relationship: str
    record: object | None = field(repr=False)
    values: Mapping[str, object] = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", _snapshot(self.values))


@dataclass(frozen=True, slots=True)
class WriteProposal:
    """Validated assignments, form-only inputs, and file intent for one generated write."""

    values: Mapping[str, object] = field(repr=False)
    extra: Mapping[str, object] = field(repr=False)
    files: Mapping[str, FileWriteIntent]
    parent: WriteParent | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", _snapshot(self.values))
        object.__setattr__(self, "extra", _snapshot(self.extra))
        object.__setattr__(self, "files", MappingProxyType(dict(self.files)))
