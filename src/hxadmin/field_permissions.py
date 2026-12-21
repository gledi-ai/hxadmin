"""Field access rules shared by ORM and Core views."""

from collections.abc import Callable, Mapping
from enum import StrEnum
from typing import Literal

from starlette.requests import Request


class FieldAccess(StrEnum):
    HIDDEN = "hidden"
    READ_ONLY = "read_only"
    EDITABLE = "editable"


type FieldOperation = Literal["view", "create", "edit", "export"]
type FieldRule[T] = FieldAccess | Callable[[Request, FieldOperation, T | None], FieldAccess]
type FieldPermission[T] = FieldRule[T] | Mapping[FieldOperation, FieldRule[T]]
