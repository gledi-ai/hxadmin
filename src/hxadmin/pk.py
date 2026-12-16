import re
from base64 import b64decode, urlsafe_b64encode
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time
from decimal import InvalidOperation
from enum import Enum
from math import isfinite
from typing import Any, cast

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Float,
    Integer,
    Numeric,
    Select,
    Table,
    and_,
    inspect,
    literal,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapper
from sqlalchemy.types import TypeEngine


def _pk_keys(model: type[Any] | Table) -> list[tuple[str, ColumnElement[Any]]]:
    if isinstance(model, Table):
        return [(c.key, c) for c in model.primary_key]
    mapper = cast(Mapper[Any], inspect(model))
    return [(mapper.get_property_by_column(c).key, c) for c in mapper.primary_key]


def pk_string_for(model: type[Any], obj: Any) -> str:
    """Join the primary key values of `obj` with `;` in mapper primary-key order."""
    return ";".join(str(getattr(obj, key)) for key, _ in _pk_keys(model))


_PATH_KEY = re.compile(r"[a-zA-Z0-9_.-]+")


def table_pk_string(table: Table, values: Mapping[str, Any]) -> str:
    """Encode table key components that would otherwise change how a URL is routed."""
    parts = []
    for column in table.primary_key:
        value = values[column.key]
        if isinstance(value, Enum):
            part = value.name
        elif isinstance(value, bytes):
            part = value.hex()
        else:
            part = str(value)
        if part in {".", "..", "new"} or not _PATH_KEY.fullmatch(part):
            part = "~" + urlsafe_b64encode(part.encode()).decode().rstrip("=")
        parts.append(part)
    return ";".join(parts)


def _table_key_value(type_: TypeEngine[Any], raw: str) -> Any:
    value = raw
    if raw.startswith("~"):
        encoded = raw[1:]
        try:
            value = b64decode(encoded + "=" * (-len(encoded) % 4), b"-_", validate=True).decode()
        except ValueError:
            raise ValueError(raw) from None
    python_type = _key_type(type_)
    if python_type in (date, datetime, time):
        return python_type.fromisoformat(value)
    if python_type is bytes:
        return bytes.fromhex(value)
    if python_type is bool:
        if value in {"True", "False"}:
            return value == "True"
        raise ValueError(raw)
    if issubclass(python_type, Enum):
        try:
            return python_type[value]
        except KeyError:
            raise ValueError(raw) from None
    try:
        converted = _coerce(python_type, value)
    except InvalidOperation:
        raise ValueError(raw) from None
    if isinstance(converted, float) and not isfinite(converted):
        raise ValueError(raw)
    return converted


def pk_clauses_for(model: type[Any] | Table, pk: str) -> list[ColumnElement[bool]]:
    """Turn a `;`-joined pk string into equality clauses; ValueError if it does not fit."""
    keys = _pk_keys(model)
    raw = pk.split(";")
    if len(raw) != len(keys):
        raise ValueError(pk)
    if isinstance(model, Table):
        return [
            column == wide_literal(column.type, _table_key_value(column.type, value))
            for (_, column), value in zip(keys, raw, strict=True)
        ]
    return [
        getattr(model, key) == wide_literal(column.type, _coerce(_key_type(column.type), value))
        for (key, column), value in zip(keys, raw, strict=True)
    ]


INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1


def in_int64_range(value: int) -> bool:
    """SQLite and asyncpg only accept signed 64-bit integers; anything else raises at execution."""
    return INT64_MIN <= value <= INT64_MAX


def wide_literal(type_: TypeEngine[Any], value: Any) -> Any:
    """`value` bound as BIGINT, FLOAT or unconstrained NUMERIC for a column of that family.

    asyncpg casts each bind to the column's type, so a value wider than an INTEGER or
    NUMERIC(p, s) column would raise instead of simply not matching.
    """
    if isinstance(type_, Integer):
        return literal(value, BigInteger())
    if isinstance(type_, Float):
        return literal(value, Float())
    if isinstance(type_, Numeric):
        return literal(value, Numeric(asdecimal=type_.asdecimal))
    return value


def _key_type(type_: TypeEngine[Any]) -> type[Any]:
    # SQLAlchemy 2.1 uses object for a type with no declared Python type.
    try:
        python_type = type_.python_type
    except NotImplementedError:
        return str
    return str if python_type is object else python_type


def _coerce(python_type: type[Any], value: str) -> Any:
    try:
        converted = python_type(value)
    except (TypeError, ValueError):
        raise ValueError(value) from None
    if python_type is int and not in_int64_range(converted):
        raise ValueError(value)
    return converted


async def fetch_by_pks(
    session: AsyncSession,
    model: type[Any],
    pks: Sequence[str],
    *,
    stmt: Select[Any] | None = None,
) -> list[Any]:
    """Load rows for the given pk strings in one query, ordered as `pks`; unknown pks are absent."""
    clauses = []
    for pk in pks:
        try:
            clauses.append(and_(*pk_clauses_for(model, pk)))
        except ValueError:
            continue
    if not clauses:
        return []
    base = select(model) if stmt is None else stmt
    rows = (await session.scalars(base.where(or_(*clauses)))).all()
    by_pk = {pk_string_for(model, row): row for row in rows}
    return [by_pk[pk] for pk in pks if pk in by_pk]
