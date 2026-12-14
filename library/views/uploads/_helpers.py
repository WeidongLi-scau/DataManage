import json
from pathlib import Path
import re
import sys
import time as time_mod

from django.conf import settings
from django.core.files.storage import default_storage
from django.http import Http404, JsonResponse
from django.urls import NoReverseMatch, reverse

from ...models import ArchiveGroup
from ...permissions import is_restricted_security_role, visible_group_id_set
from ...services.bibliography import (
    annotate_bib_duplicates,
    build_publication_duplicate_maps,
    decode_bib_bytes,
    save_publication,
)
from ...services.uploads import (
    PENDING_UPLOAD_PREFIX as _PENDING_UPLOAD_PREFIX,
)
from ...services.uploads import (
    ChunkUploadError,
    StagedUploadedFile,
    clean_upload_filename,
    cleanup_expired_pending_uploads,
    has_valid_upload_signature,
    parse_duplicate_resolution,
    resolve_upload_lifecycle_status,
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PENDING_UPLOAD_TTL_SECONDS = 1800
_PENDING_BIB_PDF_PREFIX = "pending_bib_pdfs:"

_StagedUploadedFile = StagedUploadedFile
_has_valid_upload_signature_for_duplicate_check = has_valid_upload_signature
_cleanup_expired_pending_uploads = cleanup_expired_pending_uploads
_parse_duplicate_resolution = parse_duplicate_resolution
_resolve_upload_lifecycle_status = resolve_upload_lifecycle_status
_decode_bib_bytes = decode_bib_bytes
_build_publication_duplicate_maps = build_publication_duplicate_maps
_annotate_bib_duplicates = annotate_bib_duplicates


def _pkg_attr(name: str, default=None):
    pkg = sys.modules.get("library.views.uploads")
    if pkg is not None and hasattr(pkg, name):
        return getattr(pkg, name)
    return default


class _PublicConfirmRequired(Exception):
    def __init__(self, group_names):
        super().__init__("public_confirm_required")
        self.group_names = group_names


def _save_publication(material, values):
    return save_publication(material, values)


_ORIG_SAVE_PUBLICATION = _save_publication


def _safe_reverse_upload(viewname: str, *args, fallback: str = "") -> str:
    try:
        return reverse(viewname, args=args)
    except NoReverseMatch:
        return fallback


def _ensure_batch_items_accessible(user, items) -> None:
    active_mats = [item.material for item in items if item.material_id and item.material.deleted_at is None]
    if not active_mats:
        return
    restricted = is_restricted_security_role(user)
    allowed_ids = visible_group_id_set(user)
    for mat in active_mats:
        if mat.folder_id and mat.folder is not None:
            if mat.folder.deleted_at is not None:
                raise Http404
            f_group = getattr(mat.folder, "group", None)
            if f_group is not None and restricted and f_group.sensitivity == ArchiveGroup.Sensitivity.SECRET:
                raise Http404
            if allowed_ids is not None and mat.folder.group_id not in allowed_ids:
                raise Http404
        mat_groups = list(mat.groups.all())
        if restricted and any(g.sensitivity == ArchiveGroup.Sensitivity.SECRET for g in mat_groups):
            raise Http404
        if allowed_ids is not None and not any(g.is_active and g.pk in allowed_ids for g in mat_groups):
            raise Http404


def _cleanup_expired_pending_bib_pdfs(session) -> None:
    now_ts = time_mod.time()
    expired_keys = []
    for key, val in list(session.items()):
        if not isinstance(key, str) or not key.startswith(_PENDING_BIB_PDF_PREFIX):
            continue
        if not isinstance(val, dict) or (now_ts - float(val.get("created_at", 0))) > _PENDING_UPLOAD_TTL_SECONDS:
            expired_keys.append(key)
    for key in expired_keys:
        entry = session.pop(key, None)
        if isinstance(entry, dict):
            for item in entry.get("items", []):
                staged_path = item.get("staged_path")
                if staged_path:
                    try:
                        default_storage.delete(staged_path)
                    except Exception:
                        pass


def _validate_bib_pdf_uploads(pdf_files) -> list[str]:
    errors = []
    max_files = min(200, max(1, int(getattr(settings, "MAX_UPLOAD_FILES", 500))))
    if len(pdf_files) > max_files:
        errors.append(f"单次最多附带上传 {max_files} 份 PDF 文件。")
        return errors
    max_batch_size = getattr(settings, "MAX_BATCH_UPLOAD_SIZE", 1024 * 1024 * 1024)
    if sum(item.size for item in pdf_files) > max_batch_size:
        errors.append("附带 PDF 文件总大小超过批量上传上限。")
        return errors
    max_size = settings.MAX_UPLOAD_SIZE
    sig_fn = _pkg_attr(
        "_has_valid_upload_signature_for_duplicate_check", _has_valid_upload_signature_for_duplicate_check
    )
    for uploaded in pdf_files:
        clean_name = clean_upload_filename(uploaded.name)
        if Path(clean_name).suffix.lower() != ".pdf":
            errors.append(f"附带文件“{clean_name}”不是 .pdf 格式。")
            continue
        if uploaded.size > max_size:
            errors.append(f"附带 PDF“{clean_name}”超过单文件大小上限。")
            continue
        if not sig_fn(uploaded):
            errors.append(f"附带 PDF“{clean_name}”文件头签名无效。")
    return errors


def _chunk_json_body(request) -> tuple[dict, bool]:
    ctype = (request.content_type or "").split(";")[0].strip().lower()
    if ctype == "application/json":
        try:
            raw = request.body.decode("utf-8") if request.body else "{}"
            parsed = json.loads(raw or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}, False
        if not isinstance(parsed, dict):
            return {}, False
        return parsed, True
    return {}, True


def _chunk_error_json(exc: ChunkUploadError) -> JsonResponse:
    payload = {"ok": False, "error": exc.message, "code": exc.code}
    if exc.details:
        payload.update(exc.details)
    return JsonResponse(payload, status=exc.status)


__all__ = [
    "_ORIG_SAVE_PUBLICATION",
    "_PENDING_BIB_PDF_PREFIX",
    "_PENDING_UPLOAD_PREFIX",
    "_PENDING_UPLOAD_TTL_SECONDS",
    "_SHA256_RE",
    "_PublicConfirmRequired",
    "_StagedUploadedFile",
    "_annotate_bib_duplicates",
    "_build_publication_duplicate_maps",
    "_chunk_error_json",
    "_chunk_json_body",
    "_cleanup_expired_pending_bib_pdfs",
    "_cleanup_expired_pending_uploads",
    "_decode_bib_bytes",
    "_ensure_batch_items_accessible",
    "_has_valid_upload_signature_for_duplicate_check",
    "_parse_duplicate_resolution",
    "_pkg_attr",
    "_resolve_upload_lifecycle_status",
    "_safe_reverse_upload",
    "_save_publication",
    "_validate_bib_pdf_uploads",
]
