from datetime import timedelta
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

from django.conf import settings
from django.core.files import File
from django.db import transaction
from django.utils import timezone
from docx import Document as DocxDocument
from PIL import Image
from pypdf import PdfReader

from ..models import MaterialVersion, UploadBatchItem
from .search import index_version, index_versions

logger = logging.getLogger(__name__)
_LOG_CTRL_RE = re.compile(r"[\r\n\t\x00-\x1f\x7f]")


def _sanitize_log(value, max_len=64):
    cleaned = _LOG_CTRL_RE.sub(" ", str(value or "")).strip()
    return cleaned[:max_len]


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


def recover_stale_processing_versions(*, stale_minutes=None, now=None):
    """Self-heal zombie PROCESSING tasks that timed out or whose worker died."""
    minutes = stale_minutes if stale_minutes is not None else getattr(settings, "STALE_PROCESSING_MINUTES", 15)
    cutoff = (now or timezone.now()) - timedelta(minutes=max(1, int(minutes)))
    message = "后台处理超时，任务已自动释放，可点击重试。"
    recovered = 0
    with transaction.atomic():
        stale_versions = list(
            MaterialVersion.objects.select_for_update(of=("self",))
            .select_related("material")
            .filter(status=MaterialVersion.Status.PROCESSING, updated_at__lte=cutoff)
            .order_by("pk")
        )
        for version in stale_versions:
            version.status = MaterialVersion.Status.FAILED
            version.error_message = message
            version.save(update_fields=["status", "error_message", "updated_at"])
            UploadBatchItem.objects.filter(
                material_id=version.material_id,
                material__current_version_id=version.pk,
            ).update(
                status=MaterialVersion.Status.FAILED,
                error_message=message,
            )
            recovered += 1
    if recovered:
        logger.warning("Recovered stale processing tasks count=%s cutoff_minutes=%s", recovered, minutes)
    return recovered


_ORIG_RECOVER_STALE_PROCESSING_VERSIONS = recover_stale_processing_versions


def index_versions_task(version_ids):
    _compat("index_versions", index_versions, _ORIG_INDEX_VERSIONS, ("library.search", "library.services.search"))(
        version_ids
    )


def process_version(version_id, *, force=False):
    started = time.monotonic()
    stale_minutes = max(1, int(getattr(settings, "STALE_PROCESSING_MINUTES", 15)))
    stale_cutoff = timezone.now() - timedelta(minutes=stale_minutes)
    with transaction.atomic():
        version = MaterialVersion.objects.select_for_update(of=("self",)).select_related("material").get(pk=version_id)
        if (
            not force
            and version.status == MaterialVersion.Status.READY
            and version.sha256
            and (version.extension != ".docx" or bool(version.preview_file))
        ):
            logger.info(
                "task.process_version.idempotent_skip version_id=%s material_id=%s ext=%s",
                version.pk,
                version.material_id,
                _sanitize_log(version.extension),
            )
            already_ready = True
            already_processing = False
        elif (
            not force
            and version.status == MaterialVersion.Status.PROCESSING
            and version.updated_at
            and version.updated_at > stale_cutoff
        ):
            logger.info(
                "task.process_version.already_processing version_id=%s material_id=%s",
                version.pk,
                version.material_id,
            )
            already_ready = False
            already_processing = True
        else:
            already_ready = False
            already_processing = False
            version.status = MaterialVersion.Status.PROCESSING
            version.error_message = ""
            version.content_type = "application/octet-stream"
            version.save(update_fields=["status", "error_message", "content_type", "updated_at"])
    if already_processing:
        return version.status
    if already_ready:
        _compat("index_version", index_version, _ORIG_INDEX_VERSION, ("library.search", "library.services.search"))(
            version
        )
        return version.status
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
                    "task.process_version.pdf_extract_failed version_id=%s err=%s",
                    version_id,
                    _sanitize_log(type(exc).__name__),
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
            except Exception as exc:
                logger.warning(
                    "task.process_version.docx_preview_failed version_id=%s err=%s",
                    version_id,
                    _sanitize_log(type(exc).__name__),
                )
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
        logger.warning(
            "task.process_version.failed version_id=%s material_id=%s ext=%s err=%s",
            version_id,
            version.material_id,
            _sanitize_log(version.extension),
            _sanitize_log(type(exc).__name__),
        )
        version.status = MaterialVersion.Status.FAILED
        version.error_message = f"文件解析失败：{type(exc).__name__}"[:500]
    version.save(
        update_fields=[
            "sha256",
            "extracted_text",
            "content_type",
            "status",
            "error_message",
            "preview_file",
            "updated_at",
        ]
    )
    UploadBatchItem.objects.filter(
        material_id=version.material_id,
        material__current_version_id=version.pk,
    ).update(status=version.status, error_message=version.error_message)
    _compat("index_version", index_version, _ORIG_INDEX_VERSION, ("library.search", "library.services.search"))(version)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    logger.info(
        "task.process_version.done version_id=%s material_id=%s ext=%s status=%s elapsed_ms=%s",
        version.pk,
        version.material_id,
        _sanitize_log(version.extension),
        _sanitize_log(version.status),
        elapsed_ms,
    )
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
