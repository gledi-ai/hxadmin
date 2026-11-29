import re
from contextlib import suppress
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from anyio import to_thread

_LOCAL_KEY = re.compile(r"[0-9a-f]{32}/[A-Za-z0-9_.-]{1,100}")


class FileStorage(Protocol):
    """Store one file per key. Save must issue a new key and clean up on failure."""

    async def save(self, filename: str, content: bytes) -> str: ...

    async def read(self, key: str) -> bytes: ...

    async def delete(self, key: str) -> None: ...


class LocalFileStorage:
    """Store uploads under a private directory. Keys are relative to that directory."""

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory).resolve()

    def _path(self, key: str) -> Path:
        if not _LOCAL_KEY.fullmatch(key) or key.endswith(("/.", "/..")):
            raise FileNotFoundError(key)
        return self.directory / key

    async def save(self, filename: str, content: bytes) -> str:
        basename = filename.replace("\\", "/").rsplit("/", 1)[-1]
        safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", basename)[:100].lstrip(".") or "file"
        key = f"{uuid4().hex}/{safe_name}"
        path = self._path(key)

        def write() -> None:
            path.parent.mkdir(parents=True)
            try:
                path.write_bytes(content)
            except OSError:
                path.unlink(missing_ok=True)
                path.parent.rmdir()
                raise

        await to_thread.run_sync(write)
        return key

    async def read(self, key: str) -> bytes:
        return await to_thread.run_sync(self._path(key).read_bytes)

    async def delete(self, key: str) -> None:
        try:
            path = self._path(key)
        except FileNotFoundError:
            return

        def remove() -> None:
            path.unlink(missing_ok=True)
            with suppress(FileNotFoundError):
                path.parent.rmdir()

        await to_thread.run_sync(remove)
