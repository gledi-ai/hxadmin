import io
import logging
import struct
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from anyio import CancelScope, to_thread
from sqlalchemy import CursorResult, String, Table, inspect, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.types import TypeEngine
from starlette import status
from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import Request

from hxadmin.deps import Database
from hxadmin.fields import FileField, FormControl, ImageField
from hxadmin.forms import FormError
from hxadmin.i18n import gettext as _
from hxadmin.storage import FileStorage
from hxadmin.write_policy import FileWriteIntent

MAX_FORM_BYTES = 64 * 1024 * 1024
_IMAGE_FORMATS = ("AVIF", "BMP", "GIF", "JPEG", "PNG", "TIFF", "WEBP")
_MAX_IMAGE_PIXELS = 25_000_000
logger = logging.getLogger("hxadmin")


def file_name(key: str) -> str:
    return PurePosixPath(key.replace("\\", "/")).name or "download"


@asynccontextmanager
async def read_model_form(request: Request) -> AsyncGenerator[FormData]:
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if content_type != "multipart/form-data":
        async with request.form() as form:
            yield form
        return

    async def bounded_stream() -> AsyncGenerator[bytes]:
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_FORM_BYTES:
                raise HTTPException(
                    status.HTTP_413_CONTENT_TOO_LARGE,
                    _("The form exceeds the 64 MiB upload limit."),
                )
            yield chunk

    try:
        form = await MultiPartParser(request.headers, bounded_stream()).parse()
    except MultiPartException as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, exc.message) from exc
    try:
        yield form
    finally:
        with CancelScope(shield=True):
            await form.close()


def _verify_image(content: bytes) -> None:
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(content), formats=_IMAGE_FORMATS) as image:
            if image.width * image.height > _MAX_IMAGE_PIXELS:
                raise ValueError(_("Choose an image with at most 25 million pixels."))
            image.verify()
        with Image.open(io.BytesIO(content), formats=_IMAGE_FORMATS) as image:
            image.load()
    except Image.DecompressionBombError as exc:
        raise ValueError(_("Choose an image with at most 25 million pixels.")) from exc
    except (
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        EOFError,
        OverflowError,
        struct.error,
    ) as exc:
        raise ValueError(_("Choose a valid raster image.")) from exc


async def _upload_content(field: FileField, upload: UploadFile, filename: str) -> bytes:
    if upload.size is not None and upload.size > field.max_size:
        raise FormError(
            _("Choose a file of at most %(limit)s bytes.", limit=f"{field.max_size:,}"),
            field=field.name,
        )
    content = await upload.read(field.max_size + 1)
    if len(content) > field.max_size:
        raise FormError(
            _("Choose a file of at most %(limit)s bytes.", limit=f"{field.max_size:,}"),
            field=field.name,
        )
    extensions = field.accept.split(",") if field.allowed_extensions else ()
    if extensions and PurePosixPath(filename).suffix.lower() not in extensions:
        raise FormError(
            _(
                "Choose a file with one of these extensions: %(extensions)s.",
                extensions=field.accept,
            ),
            field=field.name,
        )
    try:
        if isinstance(field, ImageField):
            await to_thread.run_sync(_verify_image, content)
        if field.validator is not None:
            await to_thread.run_sync(field.validator, filename, content)
    except ValueError as exc:
        raise FormError(str(exc), field=field.name) from exc
    return content


@dataclass(frozen=True, slots=True)
class PreparedFile:
    field: FileField
    previous: str | None
    upload: UploadFile | None

    @property
    def intent(self) -> FileWriteIntent:
        if self.upload is None:
            return "remove"
        return "replace" if self.previous else "upload"


async def _file_changes(
    session: Database,
    obj: Any,
    fields: Sequence[FormControl],
    form: FormData,
    *,
    created: bool,
    prefix: str,
    field_value: Callable[[Any, str], Any] = getattr,
) -> AsyncIterator[PreparedFile]:
    for field in fields:
        if not isinstance(field, FileField) or field.readonly:
            continue
        uploads = form.getlist(prefix + field.name)
        if uploads == [""]:
            uploads = []
        if len(uploads) > 1 or (uploads and not isinstance(uploads[0], UploadFile)):
            raise FormError(_("Choose one file to upload."), field=field.name)
        upload = uploads[0] if uploads and isinstance(uploads[0], UploadFile) else None
        remove = form.get(f"{prefix}_hx_remove.{field.name}") == "on"
        previous = (
            None
            if created
            else await session.run_sync(lambda _, name=field.name: field_value(obj, name))
        )
        if upload is None or not upload.filename:
            if (created and field.required) or (remove and not field.nullable):
                raise FormError(_("This field is required."), field=field.name)
            if remove and previous:
                yield PreparedFile(field, previous, None)
        else:
            if remove:
                raise FormError(_("Choose either replacement or removal."), field=field.name)
            yield PreparedFile(field, previous, upload)


async def prepare_files(
    session: Database,
    obj: Any,
    fields: Sequence[FormControl],
    form: FormData,
    *,
    created: bool,
    prefix: str = "",
    field_value: Callable[[Any, str], Any] = getattr,
) -> tuple[PreparedFile, ...]:
    """Validate upload intent without reading or storing file contents."""
    prepared = [
        change
        async for change in _file_changes(
            session, obj, fields, form, created=created, prefix=prefix, field_value=field_value
        )
    ]
    return tuple(prepared)


class FileChanges:
    """Compensate for storage writes when the database save fails."""

    def __init__(self) -> None:
        self._added: list[tuple[FileStorage, str]] = []
        self._replaced: list[tuple[FileStorage, str]] = []

    @property
    def pending(self) -> bool:
        return bool(self._added or self._replaced)

    async def apply(
        self,
        session: AsyncSession,
        obj: Any,
        fields: Sequence[FormControl],
        form: FormData,
        *,
        created: bool,
        prefix: str = "",
    ) -> None:
        async for change in _file_changes(
            session, obj, fields, form, created=created, prefix=prefix
        ):
            await self._apply_file(session, obj, change, created=created)

    async def apply_prepared(
        self,
        session: AsyncSession,
        obj: Any,
        prepared: Sequence[PreparedFile],
        *,
        created: bool,
    ) -> None:
        for change in prepared:
            await self._apply_file(session, obj, change, created=created)

    async def _apply_file(
        self, session: AsyncSession, obj: Any, change: PreparedFile, *, created: bool
    ) -> None:
        field = change.field
        column = inspect(obj, raiseerr=True).mapper.columns[field.name]
        key = await self._store(change, column.type)
        if created:
            setattr(obj, field.name, key)
        else:
            await self._replace(session, obj, field, change.previous, key)
            if change.previous:
                self._replaced.append((field.storage, change.previous))

    async def store_for_table(
        self, table: Table, prepared: Sequence[PreparedFile]
    ) -> dict[str, str | None]:
        values = {}
        for change in prepared:
            name = change.field.name
            values[name] = await self._store(change, table.c[name].type)
            if change.previous:
                self._replaced.append((change.field.storage, change.previous))
        return values

    async def _store(self, change: PreparedFile, type_: TypeEngine[Any]) -> str | None:
        field = change.field
        upload = change.upload
        key = None
        if upload is not None:
            filename = file_name(upload.filename or "")
            content = await _upload_content(field, upload, filename)
            # Keep the storage write and its registration together under cancellation.
            with CancelScope(shield=True):
                try:
                    key = await field.storage.save(filename, content)
                except OSError as exc:
                    logger.warning(
                        "Upload storage write failed for field %s", field.name, exc_info=True
                    )
                    raise FormError(_("The file could not be stored."), field=field.name) from exc
                self._added.append((field.storage, key))
        if key and isinstance(type_, String) and type_.length and len(key) > type_.length:
            raise FormError(_("The storage key exceeds the column length."), field=field.name)
        return key

    async def _replace(
        self,
        session: AsyncSession,
        obj: Any,
        field: FileField,
        previous: str | None,
        key: str | None,
    ) -> None:
        state = inspect(obj, raiseerr=True)
        mapper = state.mapper
        column = mapper.columns[field.name]
        table = column.table
        criteria = await session.run_sync(
            lambda _: [
                pk == getattr(obj, mapper.get_property_by_column(pk).key)
                for pk in table.primary_key
            ]
        )
        # Compare and set so concurrent editors cannot overwrite each other's attachment.
        stmt = update(table).where(*criteria, column == previous).values({column: key})
        connection = await session.connection(bind_arguments={"mapper": mapper})
        result: CursorResult[Any] = await connection.execute(stmt)
        if result.rowcount != 1:
            raise FormError(
                _("This file changed. Reload the form and try again."), field=field.name
            )
        set_committed_value(obj, field.name, key)

    async def cleanup(self, *, committed: bool) -> None:
        with CancelScope(shield=True):
            for storage, key in self._replaced if committed else self._added:
                try:
                    await storage.delete(key)
                except Exception:
                    logger.warning("Could not clean up stored upload %r", key, exc_info=True)
