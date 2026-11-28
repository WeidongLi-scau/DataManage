import hashlib
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

from django.core.files import File
from django.db import transaction
from docx import Document as DocxDocument
from PIL import Image
from pypdf import PdfReader

from ..models import MaterialVersion
from .search import index_version, index_versions

logger = logging.getLogger(__name__)


def _compat(name, local_obj, orig_obj, extra_modules=()):
    if local_obj is not orig_obj:
        return local_obj
    for mod_name in ("library.tasks", *extra_modules):
        shim = sys.modules.get(mod_name)
        if shim is not None:
            shim_obj = getattr(shim, name, orig_obj)
            if shim_obj is not orig_obj:
                return shim_obj
    return local_obj


def _is_docx(path):
    try:
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) > 5000 or sum(item.file_size for item in entries) > 250_000_000:
                return False
            return any(item.filename == "word/document.xml" for item in entries)
    except (OSError, zipfile.BadZipFile):
        return False


def index_versions_task(version_ids):
    _compat("index_versions", index_versions, _ORIG_INDEX_VERSIONS, ("library.search", "library.services.search"))(
        version_ids
    )


def process_version(version_id):
    with transaction.atomic():
        version = MaterialVersion.objects.select_for_update().select_related("material").get(pk=version_id)
        version.status = MaterialVersion.Status.PROCESSING
        version.error_message = ""
        version.content_type = "application/octet-stream"
        version.save(update_fields=["status", "error_message", "content_type"])
    try:
        path = _compat("Path", Path, _ORIG_PATH)(version.original_file.path)
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        version.sha256 = digest.hexdigest()
        with path.open("rb") as source:
            signature = source.read(8)
        if version.extension == ".pdf" and signature.startswith(b"%PDF-"):
            version.content_type = "application/pdf"
            try:
                reader = PdfReader(str(path), strict=False)
                version.extracted_text = "\n".join(page.extract_text() or "" for page in reader.pages)[:1_000_000]
            except Exception as exc:
                logger.warning(
                    "Could not extract searchable text from PDF version %s: %s", version_id, type(exc).__name__
                )
                version.extracted_text = ""
                version.error_message = "PDF 原件已保存，可在线预览；正文解析失败，未加入全文检索。"
        elif version.extension == ".docx" and _compat("_is_docx", _is_docx, _ORIG_IS_DOCX)(path):
            document = DocxDocument(str(path))
            paragraphs = [paragraph.text for paragraph in document.paragraphs]
            table_cells = [cell.text for table in document.tables for row in table.rows for cell in row.cells]
            version.extracted_text = "\n".join(paragraphs + table_cells)[:1_000_000]
            version.content_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            try:
                _compat("_create_docx_preview", _create_docx_preview, _ORIG_CREATE_DOCX_PREVIEW)(version, path)
            except Exception:
                logger.warning("Could not create DOCX preview for version %s", version_id, exc_info=True)
                version.error_message = "DOCX 原件已保存；在线转换预览暂不可用，可下载原件查看。"
        elif version.extension == ".png" and signature == b"\x89PNG\r\n\x1a\n":
            with Image.open(path) as image:
                image.verify()
            version.content_type = "image/png"
        else:
            if version.extension in {".pdf", ".docx", ".png"}:
                raise ValueError("File signature does not match its extension")
        version.status = MaterialVersion.Status.READY
    except Exception as exc:
        logger.exception("Could not process material version %s", version_id)
        version.status = MaterialVersion.Status.FAILED
        version.error_message = f"文件解析失败：{type(exc).__name__}"[:500]
    version.save(update_fields=["sha256", "extracted_text", "content_type", "status", "error_message", "preview_file"])
    if version.material.current_version_id == version.pk and hasattr(version.material, "batch_item"):
        batch_item = version.material.batch_item
        batch_item.status = version.status
        batch_item.error_message = version.error_message
        batch_item.save(update_fields=["status", "error_message"])
    _compat("index_version", index_version, _ORIG_INDEX_VERSION, ("library.search", "library.services.search"))(version)
    return version.status


def _create_docx_preview(version, source_path):
    with tempfile.TemporaryDirectory(prefix="teaminfo-docx-") as temporary_directory:
        temp = Path(temporary_directory)
        safe_input = temp / "source.docx"
        shutil.copyfile(source_path, safe_input)
        profile = temp / "profile"
        _compat("subprocess", subprocess, _ORIG_SUBPROCESS).run(
            [
                "libreoffice",
                f"-env:UserInstallation={profile.as_uri()}",
                "--headless",
                "--nologo",
                "--nodefault",
                "--norestore",
                "--nolockcheck",
                "--convert-to",
                "pdf",
                "--outdir",
                str(temp),
                str(safe_input),
            ],
            check=True,
            capture_output=True,
            timeout=120,
            env={**os.environ, "HOME": str(temp)},
        )
        output = temp / "source.pdf"
        if not output.exists():
            raise RuntimeError("LibreOffice did not create a preview file")
        with output.open("rb") as pdf:
            version.preview_file.save(f"{version.pk}.pdf", File(pdf), save=False)


_ORIG_PATH = Path
_ORIG_SUBPROCESS = subprocess
_ORIG_IS_DOCX = _is_docx
_ORIG_INDEX_VERSION = index_version
_ORIG_INDEX_VERSIONS = index_versions
_ORIG_CREATE_DOCX_PREVIEW = _create_docx_preview
_ORIG_PROCESS_VERSION = process_version
