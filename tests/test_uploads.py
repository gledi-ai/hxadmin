import io
import struct
import zlib
from pathlib import Path

import pytest
from anyio import Path as AsyncPath
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import ForeignKey, Select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column, relationship
from starlette.requests import Request

from hxadmin import (
    FileField,
    FileStorage,
    FormError,
    HxAdmin,
    ImageField,
    LocalFileStorage,
    ModelOperation,
    ModelView,
    RecordOperation,
    define_audit_table,
    uploads,
)
from tests.conftest import AppFactory, Base, allow_all
from tests.test_inlines import marker
from tests.test_stale_writes import BASELINE, baseline

UPLOAD_AUDIT_TABLE = define_audit_table(Base.metadata, name="upload_audit")


class Folder(Base):
    __tablename__ = "upload_folders"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    documents: Mapped[list["Document"]] = relationship(back_populates="folder")


class Document(Base):
    __tablename__ = "upload_documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(unique=True)
    attachment: Mapped[str | None]
    cover: Mapped[str | None]
    folder_id: Mapped[int | None] = mapped_column(ForeignKey("upload_folders.id"))
    folder: Mapped[Folder | None] = relationship(back_populates="documents")


def upload_admin(
    factory: AppFactory,
    directory: Path,
    *,
    storage: FileStorage | None = None,
    protect_edits: bool = False,
) -> TestClient:
    app = factory.app()
    admin = HxAdmin(
        app,
        session=factory.get_session,
        auth=allow_all,
        audit_table=UPLOAD_AUDIT_TABLE,
        audit_actor=lambda user: user["name"],
    )
    storage = storage if storage is not None else LocalFileStorage(directory)

    @admin.register
    class FolderView(ModelView[Folder]):
        model = Folder
        form_inlines = ("documents",)
        related_create = ("documents",)

    @admin.register
    class DocumentView(ModelView[Document]):
        model = Document
        prevent_stale_writes = protect_edits
        form_fields = (
            "title",
            "folder",
            FileField("attachment", storage, max_size=8, allowed_extensions=("txt",)),
            ImageField("cover", storage),
        )
        audit_fields = ("attachment",)

        def get_query(self, request: Request) -> Select[Document]:
            query = super().get_query(request)
            if request.headers.get("X-Hide"):
                return query.where(Document.id < 0)
            return query

        def is_operation_allowed(self, request: Request, operation: ModelOperation) -> bool:
            return operation != "edit" or request.headers.get("X-Deny-Edit") is None

        def is_record_operation_allowed(
            self, request: Request, operation: RecordOperation, obj: Document
        ) -> bool:
            return request.headers.get("X-Deny-Document") != str(obj.id)

        async def on_save(
            self, request: Request, session: AsyncSession, obj: Document, *, created: bool
        ) -> None:
            if obj.title == "Rejected":
                raise FormError("Pick another title.", field="title")

    return TestClient(app)


def _files(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.glob("*/*"))


def png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2)).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.anyio
async def test_local_storage_deletion_is_idempotent_and_rejects_invalid_keys(
    tmp_path: Path,
) -> None:
    storage = LocalFileStorage(tmp_path)
    key = await storage.save("receipt.txt", b"receipt")
    with pytest.raises(FileNotFoundError):
        await storage.read("invalid-key")
    await storage.delete("invalid-key")
    assert await storage.read(key) == b"receipt"
    await storage.delete(key)
    await storage.delete(key)
    assert [entry async for entry in AsyncPath(tmp_path).iterdir()] == []


@pytest.mark.anyio
async def test_local_storage_removes_partial_files_on_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = LocalFileStorage(tmp_path)
    write_bytes = Path.write_bytes

    def write_then_fail(path: Path, content: bytes) -> int:
        write_bytes(path, content[:1])
        raise OSError("Disk write failed.")

    monkeypatch.setattr(Path, "write_bytes", write_then_fail)
    with pytest.raises(OSError, match="Disk write failed"):
        await storage.save("report.txt", b"report")
    assert [entry async for entry in AsyncPath(tmp_path).iterdir()] == []


def test_attachment_storage_failure_rolls_back_and_cleanup_failure_keeps_saved_file(
    factory: AppFactory, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class StorageWithErrors(LocalFileStorage):
        async def save(self, filename: str, content: bytes) -> str:
            if filename == "fail.png":
                raise OSError("The storage service stopped accepting writes.")
            return await super().save(filename, content)

        async def delete(self, key: str) -> None:
            if key.endswith("/initial.txt"):
                raise OSError("The old file could not be removed.")
            await super().delete(key)

    storage = StorageWithErrors(tmp_path)
    with upload_admin(factory, tmp_path, storage=storage) as client:
        created = client.post(
            "/admin/document/new",
            data={"title": "Initial title"},
            files={"attachment": ("initial.txt", b"old")},
            follow_redirects=False,
        )
        assert created.status_code == 303
        edit = "/admin/document/1/edit"
        download = "/admin/document/1/_file/attachment"
        failed = client.post(
            edit,
            data={"title": "Unsaved title"},
            files={"attachment": ("partial.txt", b"partial"), "cover": ("fail.png", png())},
        )
        assert failed.status_code == 422
        assert "The file could not be stored." in failed.text
        assert "Initial title" in client.get("/admin/document/1").text
        assert client.get(download).content == b"old"
        assert _files(tmp_path) == ["initial.txt"]

        saved = client.post(
            edit,
            data={"title": "Saved title"},
            files={"attachment": ("new.txt", b"new")},
            follow_redirects=False,
        )
        assert saved.status_code == 303
        assert client.get(download).content == b"new"
        assert "Saved title" in client.get("/admin/document/1").text
        assert "Could not clean up stored upload" in caplog.text


@pytest.mark.parametrize(("width", "height"), [(5001, 5000), (20000, 20000)])
def test_upload_rejects_large_image_dimensions_before_storage(
    factory: AppFactory, tmp_path: Path, width: int, height: int
) -> None:
    miniature = png()
    header = miniature[12:16] + struct.pack(">II", width, height) + miniature[24:29]
    image = miniature[:12] + header + struct.pack(">I", zlib.crc32(header)) + miniature[33:]
    with upload_admin(factory, tmp_path) as client:
        rejected = client.post(
            "/admin/document/new", data={"title": "Large"}, files={"cover": ("large.png", image)}
        )
        assert rejected.status_code == 422
        assert "Choose an image with at most 25 million pixels." in rejected.text
        assert _files(tmp_path) == []


def test_multipart_with_no_boundary_returns_a_bad_request(
    factory: AppFactory, tmp_path: Path
) -> None:
    with upload_admin(factory, tmp_path) as client:
        invalid = client.post(
            "/admin/document/new",
            headers={"Content-Type": "multipart/form-data"},
            content=b"title=Missing boundary",
        )
        assert invalid.status_code == 400
        assert "Missing boundary" in invalid.text
        assert _files(tmp_path) == []


def test_stale_multipart_edit_shows_the_current_attachment_and_related_record(
    factory: AppFactory, tmp_path: Path
) -> None:
    edit = "/admin/document/1/edit"
    download = "/admin/document/1/_file/attachment"
    with upload_admin(factory, tmp_path, protect_edits=True) as client:
        for name in ("Original location", "New location"):
            assert (
                client.post(
                    "/admin/folder/new", data={"name": name}, follow_redirects=False
                ).status_code
                == 303
            )
        assert (
            client.post(
                "/admin/document/new",
                data={"title": "Original", "folder": "1"},
                files={"attachment": ("original.txt", b"old")},
                follow_redirects=False,
            ).status_code
            == 303
        )
        token = baseline(client.get(edit).text)
        current = client.post(
            edit,
            data={BASELINE: token, "title": "Current", "folder": "2"},
            files={"attachment": ("current.txt", b"current")},
            follow_redirects=False,
        )
        assert current.status_code == 303

        stale = client.post(
            edit,
            data={BASELINE: token, "title": "My draft", "folder": "1"},
            files={"attachment": ("stale.txt", b"stale")},
            headers={"HX-Request": "true"},
        )
        assert stale.status_code == 409
        assert 'value="My draft"' in stale.text
        saved_values = stale.text.split("Current saved values", 1)[1].split("</dl>", 1)[0]
        assert ">Folder 2</dd>" in saved_values
        assert ">current.txt</dd>" in saved_values
        assert client.get(download).content == b"current"
        assert _files(tmp_path) == ["current.txt"]


def test_attachment_lifecycle_and_failed_replacement(factory: AppFactory, tmp_path: Path) -> None:
    edit = "/admin/document/1/edit"
    download = "/admin/document/1/_file/attachment"
    with upload_admin(factory, tmp_path) as client:
        new = client.get("/admin/document/new").text
        assert 'enctype="multipart/form-data"' in new
        assert 'hx-encoding="multipart/form-data"' in new
        assert 'type="file" name="attachment"' in new
        assert 'accept=".txt"' in new

        saved = client.post(
            "/admin/document/new",
            data={"title": "First"},
            files={"attachment": ("original.txt", b"original")},
            headers={"HX-Request": "true"},
        )
        assert saved.headers["HX-Redirect"] == "/admin/document/1"
        assert client.get(download).content == b"original"
        assert _files(tmp_path) == ["original.txt"]
        assert client.get(download, headers={"X-Deny-Edit": "1"}).status_code == 403
        assert client.get(download, headers={"X-Deny-Document": "1"}).status_code == 403
        assert client.get(download, headers={"X-Hide": "1"}).status_code == 404
        assert 'name="_hx_remove.attachment"' in client.get(edit).text

        rejected = client.post(
            edit, data={"title": "Rejected"}, files={"attachment": ("failed.txt", b"failed")}
        )
        assert rejected.status_code == 422
        assert "Pick another title." in rejected.text
        assert "original.txt" in rejected.text
        assert _files(tmp_path) == ["original.txt"]
        assert client.get(download).content == b"original"

        kept = client.post(edit, data={"title": "Updated"}, follow_redirects=False)
        assert kept.status_code == 303
        assert _files(tmp_path) == ["original.txt"]

        client.post("/admin/document/new", data={"title": "Duplicate"})
        conflict = client.post(
            edit, data={"title": "Duplicate"}, files={"attachment": ("failed.txt", b"failed")}
        )
        assert conflict.status_code == 422
        assert client.get(download).content == b"original"
        assert _files(tmp_path) == ["original.txt"]

        saved = client.post(
            edit,
            data={"title": "Updated"},
            files={"attachment": ("new.txt", b"new")},
            follow_redirects=False,
        )
        assert saved.status_code == 303
        response = client.get(download)
        assert response.content == b"new"
        assert response.headers["Content-Disposition"] == "attachment; filename*=UTF-8''new.txt"
        assert _files(tmp_path) == ["new.txt"]
        history = client.get("/admin/document/_history/1").text
        assert "original.txt" in history
        assert "new.txt" in history

        removed = client.post(
            edit,
            data={"title": "Updated", "_hx_remove.attachment": "on"},
            follow_redirects=False,
        )
        assert removed.status_code == 303
        assert client.get(download).status_code == 404
        assert _files(tmp_path) == []


def test_upload_validation(factory: AppFactory, tmp_path: Path) -> None:
    with upload_admin(factory, tmp_path) as client:
        for name, upload, text in (
            ("attachment", ("long.txt", b"x" * 9), "at most 8 bytes"),
            ("attachment", ("wrong.png", b"small"), "these extensions"),
            ("cover", ("fake.png", b"not an image", "image/png"), "valid raster image"),
        ):
            response = client.post(
                "/admin/document/new", data={"title": "Test"}, files={name: upload}
            )
            assert response.status_code == 422
            assert text in response.text
            assert _files(tmp_path) == []
        forged = client.post("/admin/document/new", data={"title": "Test", "attachment": "key"})
        assert forged.status_code == 422
        assert _files(tmp_path) == []
        saved = client.post(
            "/admin/document/new",
            data={"title": "Test"},
            files={"cover": ("cover.png", png())},
        )
        assert saved.url.path == "/admin/document/1"
        assert _files(tmp_path) == ["cover.png"]


def test_inline_uploads_share_parent_transaction(factory: AppFactory, tmp_path: Path) -> None:
    with upload_admin(factory, tmp_path) as client:
        assert 'hx-encoding="multipart/form-data"' in client.get("/admin/folder/new").text
        draft = "/admin/folder/_inline/documents/new"
        first = marker(client.get(draft).text, "new")
        second = marker(client.get(draft).text, "new")
        rejected = client.post(
            "/admin/folder/new",
            data={
                "name": "Folder",
                first: "new",
                f"{first}.title": "Document",
                second: "new",
                f"{second}.title": "Rejected",
            },
            files={f"{first}.attachment": ("first.txt", b"first")},
        )
        assert rejected.status_code == 422
        assert "Pick another title." in rejected.text
        assert _files(tmp_path) == []

        saved = client.post(
            "/admin/folder/new",
            data={"name": "Folder", first: "new", f"{first}.title": "Document"},
            files={f"{first}.attachment": ("first.txt", b"first")},
        )
        folder_edit = f"{saved.url.path}/edit"
        assert saved.url.path == "/admin/folder/1"
        existing = marker(client.get(folder_edit).text, "edit:1")
        saved = client.post(
            folder_edit,
            data={"name": "Folder", existing: "edit:1", f"{existing}.title": "Document"},
            files={f"{existing}.attachment": ("replacement.txt", b"second")},
        )
        assert saved.url.path == "/admin/folder/1"
        assert _files(tmp_path) == ["replacement.txt"]
        assert client.get("/admin/document/1/_file/attachment").content == b"second"

        related = "/admin/folder/_related/1/documents/new"
        assert 'hx-encoding="multipart/form-data"' in client.get(related).text
        saved = client.post(
            related,
            data={"title": "Related"},
            files={"attachment": ("related.txt", b"related")},
        )
        assert saved.url.path == "/admin/folder/1"
        assert client.get("/admin/document/2/_file/attachment").content == b"related"


def test_oversized_multipart_request_is_rejected(
    factory: AppFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(uploads, "MAX_FORM_BYTES", 1024)
    with upload_admin(factory, tmp_path) as client:
        rejected = client.post(
            "/admin/document/new",
            data={"title": "Too big"},
            files={"attachment": ("too-big.txt", b"x" * 1024)},
        )
        assert rejected.status_code == 413
        assert _files(tmp_path) == []
