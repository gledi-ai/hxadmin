import csv
import io
from base64 import b64decode
from collections.abc import AsyncGenerator, Generator, Sequence
from dataclasses import dataclass
from importlib.util import find_spec
from typing import Literal
from zipfile import ZipFile, is_zipfile

from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import Request

from hxadmin.i18n import gettext as _

type ImportFormat = Literal["csv", "xlsx"]
MAX_ROWS = 500
MAX_BYTES = 1024 * 1024
MAX_ENCODED_BYTES = 4 * ((MAX_BYTES + 2) // 3)
MAX_COLUMNS = 256
MAX_WORKBOOK_BYTES = 16 * MAX_BYTES


class CsvImportError(ValueError):
    pass


@dataclass(slots=True)
class ImportUpload:
    data: bytes
    format: ImportFormat
    mapping: list[str] | None
    map_columns: bool


@dataclass(slots=True)
class SourceRow:
    line: int
    cells: list[str]
    invalid_cells: tuple[int, ...] = ()


def check_import_formats(owner: str, formats: Sequence[ImportFormat]) -> None:
    if set(formats).difference(("csv", "xlsx")) or len(set(formats)) != len(formats):
        raise ValueError(f"{owner}: invalid import_formats")
    if "xlsx" in formats and (
        any(find_spec(name) is None for name in ("openpyxl", "defusedxml", "xlsxwriter"))
    ):
        raise ImportError(f"{owner}: import format 'xlsx' needs pip install 'hxadmin[xlsx]'")


def template_bytes(columns: Sequence[str]) -> bytes:
    buffer = io.StringIO(newline="")
    csv.writer(buffer).writerow(columns)
    return buffer.getvalue().encode("utf-8-sig")


async def import_payload(request: Request, *, encoded: bool) -> ImportUpload:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
    if content_type != "multipart/form-data":
        raise CsvImportError(_("Choose a file to import."))

    limit = (MAX_ENCODED_BYTES if encoded else MAX_BYTES) + 64 * 1024

    too_large = _("Choose a file that is 1 MiB or smaller.")

    async def bounded_stream() -> AsyncGenerator[bytes]:
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise MultiPartException(too_large)
            yield chunk

    parser = MultiPartParser(
        request.headers,
        bounded_stream(),
        max_files=0 if encoded else 1,
        max_fields=MAX_COLUMNS + 2 if encoded else 1,
        max_part_size=MAX_ENCODED_BYTES,
    )
    try:
        form = await parser.parse()
    except MultiPartException as exc:
        message = too_large if exc.message == too_large else _("The upload could not be read.")
        raise CsvImportError(message) from exc
    try:
        payload = form.get("csv")
        filename = ""
        if encoded and isinstance(payload, str):
            try:
                data = b64decode(payload, validate=True)
            except ValueError as exc:
                raise CsvImportError(_("Upload the file again to preview it.")) from exc
        elif not encoded and isinstance(payload, UploadFile):
            filename = (payload.filename or "").lower()
            data = await payload.read(MAX_BYTES + 1)
        else:
            raise CsvImportError(_("Choose a file to import."))
        mapping = form.getlist("mapping")
        if any(not isinstance(name, str) for name in mapping):
            raise CsvImportError(_("The column mapping could not be read."))
        map_columns = form.get("map_columns") == "1"
    finally:
        await form.close()

    if len(data) > MAX_BYTES:
        raise CsvImportError(_("Choose a file that is 1 MiB or smaller."))
    fmt = "xlsx" if filename.endswith(".xlsx") or is_zipfile(io.BytesIO(data)) else "csv"
    return ImportUpload(
        data, fmt, [str(name) for name in mapping] if mapping else None, map_columns
    )


def _csv_rows(data: bytes) -> Generator[SourceRow]:
    try:
        source = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CsvImportError(_("Save the CSV file as UTF-8 and upload it again.")) from exc
    reader = csv.reader(io.StringIO(source, newline=""), strict=True)
    try:
        while True:
            line = reader.line_num + 1
            cells = next(reader, None)
            if cells is None:
                break
            yield SourceRow(line, cells)
    except csv.Error as exc:
        raise CsvImportError(
            _("The CSV could not be read near line %(line)s.", line=reader.line_num)
        ) from exc


def _xlsx_rows(data: bytes) -> Generator[SourceRow]:
    from openpyxl import load_workbook

    try:
        with ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if (
                len(entries) > 1024
                or sum(entry.file_size for entry in entries) > MAX_WORKBOOK_BYTES
            ):
                raise CsvImportError(_("The Excel workbook is too large to read."))
        workbook = load_workbook(
            io.BytesIO(data), read_only=True, data_only=False, keep_links=False
        )
        try:
            if not workbook.worksheets:
                raise CsvImportError(_("The Excel workbook needs a worksheet."))
            sheet = workbook.worksheets[0]
            sheet.reset_dimensions()
            width = 0
            decoded_size = 0
            for line, row in enumerate(sheet.iter_rows(), 1):
                if line > 10_000 or len(row) > MAX_COLUMNS:
                    raise CsvImportError(_("The Excel worksheet is too large to read."))
                cells = ["" if cell.value is None else str(cell.value) for cell in row]
                decoded_size += sum(len(cell.encode("utf-8")) for cell in cells)
                if decoded_size > 4 * MAX_BYTES:
                    raise CsvImportError(_("The Excel worksheet is too large to read."))
                while cells and not cells[-1]:
                    cells.pop()
                if line == 1:
                    width = len(cells)
                elif cells and len(cells) < width:
                    cells.extend([""] * (width - len(cells)))
                invalid = tuple(i for i, cell in enumerate(row) if cell.data_type in {"f", "e"})
                yield SourceRow(line, cells, invalid)
        finally:
            workbook.close()
    except CsvImportError:
        raise
    except Exception as exc:
        raise CsvImportError(_("The Excel workbook could not be read.")) from exc


def read_dataset(data: bytes, fmt: ImportFormat) -> tuple[list[str], list[SourceRow]]:
    reader = _xlsx_rows(data) if fmt == "xlsx" else _csv_rows(data)
    try:
        first = next(reader, None)
        if first is None or not first.cells:
            message = (
                _("The Excel worksheet needs a header row.")
                if fmt == "xlsx"
                else _("The CSV file needs a header row.")
            )
            raise CsvImportError(message)
        columns = first.cells
        if first.invalid_cells:
            raise CsvImportError(_("The header must contain plain column names."))
        if len(set(columns)) != len(columns):
            raise CsvImportError(_("The header contains duplicate columns."))
        rows = []
        for row in reader:
            if not row.cells:
                continue
            if len(rows) >= MAX_ROWS:
                raise CsvImportError(_("Import up to %(limit)s records at a time.", limit=MAX_ROWS))
            rows.append(row)
        return columns, rows
    finally:
        reader.close()
