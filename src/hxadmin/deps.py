from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

type SessionDependency = (
    Callable[..., AsyncSession]
    | Callable[..., AsyncIterator[AsyncSession]]
    | Callable[..., Awaitable[AsyncSession]]
)
type ConnectionDependency = (
    Callable[..., AsyncConnection]
    | Callable[..., AsyncIterator[AsyncConnection]]
    | Callable[..., Awaitable[AsyncConnection]]
)
type Database = AsyncSession | AsyncConnection
type AuthDependency = Callable[..., Any]
