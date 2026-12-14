import hashlib
import logging
import os
from pathlib import Path, PurePosixPath
import re
import tempfile
from types import SimpleNamespace
from urllib.parse import quote

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import (
    FileResponse,
    Http404,
    HttpResponse,
    HttpResponseNotModified,
    JsonResponse,
    StreamingHttpResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import NoReverseMatch, reverse
from django.utils.http import content_disposition_header, http_date
from django.views.decorators.cache import never_cache

from ..models import MaterialVersion, RecentMaterialAccess
from ..permissions import accessible_materials, can_annotate_material
from ..services.archives import (
    ARCHIVE_MIME_TYPES as ALL_ARCHIVE_MIME_TYPES,
)
from ..services.archives import (
    build_archive_member_response,
    detect_archive_format,
    inspect_archive,
    is_supported_archive,
)
from ..services.preview import (
    ARCHIVE_PREVIEW_EXTENSIONS,
    ARCHIVE_PREVIEW_MIME_TYPES,
    IMAGE_PREVIEW_FORMATS,
    IPYNB_PREVIEW_EXTENSIONS,
    MEDIA_PREVIEW_EXTENSIONS,
    OFFICE_PREVIEW_EXTENSIONS,
    TEXT_PREVIEW_EXTENSIONS,
    TEXT_PREVIEW_MIME_TYPES,
    TIFF_PREVIEW_EXTENSIONS,
    XLSX_PREVIEW_EXTENSIONS,
    PreviewRateLimitError,
    _extract_version_text,
    build_preview_context,
    build_zip_member_response,
    check_preview_rate_limit,
    inspect_zip_archive,
    read_bounded_text,
    render_image_thumbnail,
    render_tiff_page_png,
    validate_image_stream,
    validate_media_stream,
)
from ..services.preview.media import resolve_cached_thumbnail
from ..services.search.passages import get_version_matched_pages
from ..services.validation import MAX_DB_INT32, parse_ascii_int, strip_nul
from ..services.watermark import (
    EncryptedPdfWatermarkError,
    get_or_build_watermarked_pdf_file,
    is_watermark_required_for_material,
)
from ._helpers import _audit, _call_audit, _compat
from .reading_progress import get_reading_progress_preview_attrs

_PREVIEW_SANDBOX_CSP = "default-src 'none'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'"

logger = logging.getLogger(__name__)

_BYTE_RANGE_RE = re.compile(r"^bytes=(\d{0,18})-(\d{0,18})$", re.IGNORECASE)
_RANGE_CHUNK_SIZE = 65536
_RESUME_WINDOW_SECONDS = 120
_RESUME_MAX_CONTINUATIONS = 60


def _should_record_file_access(response, *, user_id: int, version_id: int, kind: str) -> bool:
    if response.status_code in (304, 416):
        return False
    prime_key = f"teaminfo:file_prime:{user_id}:{version_id}:{kind}"
    count_key = f"teaminfo:file_resume_cnt:{user_id}:{version_id}:{kind}"
    if getattr(response, "_is_resume_range", False):
        try:
            if not cache.get(prime_key):
                return True
            try:
                count = cache.incr(count_key)
            except ValueError:
                if cache.add(count_key, 1, timeout=_RESUME_WINDOW_SECONDS):
                    count = 1
                else:
                    count = cache.incr(count_key)
            return count > _RESUME_MAX_CONTINUATIONS
        except Exception:
            return True
    try:
        cache.set(prime_key, 1, timeout=_RESUME_WINDOW_SECONDS)
        cache.set(count_key, 0, timeout=_RESUME_WINDOW_SECONDS)
    except Exception:
        pass
    return True


class _RangedFileIterator:
    """Streams a single byte slice of an open binary file and guarantees close()."""

    def __init__(self, file_handle, start, length, chunk_size=_RANGE_CHUNK_SIZE):
        self.file_handle = file_handle
        self.remaining = length
        self.chunk_size = chunk_size
        self.file_handle.seek(start)

    def __iter__(self):
        return self

    def __next__(self):
        if self.remaining <= 0:
            self.close()
            raise StopIteration
        chunk = self.file_handle.read(min(self.chunk_size, self.remaining))
        if not chunk:
            self.close()
            raise StopIteration
        self.remaining -= len(chunk)
        return chunk

    def close(self):
        if self.file_handle and not self.file_handle.closed:
            self.file_handle.close()


def _parse_byte_range(range_header, file_size):
    """Parse an RFC 9110 single byte-range header.

    Returns:
      - None if header absent or multi-range (serve full 200 per RFC 9110)
      - "invalid" if syntactically bad or unsatisfiable (serve 416)
      - (start, end) inclusive bounds for a valid single byte range (serve 206)
    """
    if not range_header:
        return None
    raw = range_header.strip()
    if not raw.lower().startswith("bytes="):
        return None
    if "," in raw:
        return None
    match = _BYTE_RANGE_RE.fullmatch(raw)
    if not match:
        return "invalid"
    start_str, end_str = match.groups()
    if not start_str and not end_str:
        return "invalid"
    if file_size <= 0:
        return "invalid"
    if not start_str:
        suffix = int(end_str)
        if suffix <= 0:
            return "invalid"
        start = max(0, file_size - suffix)
        end = file_size - 1
        return start, end
    start = int(start_str)
    if start >= file_size:
        return "invalid"
    if not end_str:
        end = file_size - 1
    else:
        end = min(int(end_str), file_size - 1)
        if end < start:
            return "invalid"
    return start, end


def _compute_etag(version, file_size, *, is_preview=False):
    prefix = "p-" if is_preview else ""
    seed = (version.sha256 or f"v{version.pk}-{version.version_number}")[:24]
    return f'"{prefix}{seed}-{file_size}"'


def _etag_matches(if_none_match, etag):
    if not if_none_match:
        return False
    target = etag.removeprefix("W/").strip()
    for token in if_none_match.split(","):
        cleaned = token.strip()
        if cleaned == "*" or cleaned.removeprefix("W/").strip() == target:
            return True
    return False


def _resolve_thumbnail_x_accel_prefix() -> str:
    raw_prefix = (getattr(settings, "NGINX_X_ACCEL_REDIRECT_PREFIX", "") or "").strip().rstrip("/")
    use_flag = getattr(settings, "USE_X_ACCEL_REDIRECT", None)
    if use_flag is False:
        return ""
    if raw_prefix:
        return raw_prefix
    if use_flag is True:
        return "/internal-files"
    return ""


def _safe_x_accel_uri(file_field, *, prefix: str | None = None):
    resolved_prefix = (
        (getattr(settings, "NGINX_X_ACCEL_REDIRECT_PREFIX", "") or "").strip().rstrip("/")
        if prefix is None
        else prefix.strip().rstrip("/")
    )
    file_name = getattr(file_field, "name", None) if file_field is not None else None
    if not resolved_prefix or not file_name:
        return None
    normalized = str(file_name).replace("\\", "/").lstrip("/")
    posix = PurePosixPath(normalized)
    if not posix.parts or any(part in {".", ".."} for part in posix.parts):
        return None
    return f"{resolved_prefix}/{quote(posix.as_posix(), safe='/')}"


def _file_size_and_mtime(file_field, version):
    try:
        path = file_field.path
        stat = os.stat(path)
        return stat.st_size, stat.st_mtime
    except (AttributeError, NotImplementedError, OSError):
        try:
            size = file_field.size
        except (OSError, ValueError):
            size = version.file_size or 0
        mtime = version.created_at.timestamp() if version.created_at else None
        return size, mtime


def _build_file_response(
    request,
    file_field,
    *,
    version,
    filename,
    content_type,
    as_attachment,
    is_preview=False,
    csp=None,
):
    file_size, mtime = _file_size_and_mtime(file_field, version)
    etag = _compute_etag(version, file_size, is_preview=is_preview)
    last_modified = http_date(mtime) if mtime is not None else None

    if _etag_matches(request.META.get("HTTP_IF_NONE_MATCH", ""), etag):
        response = HttpResponseNotModified()
        response._is_resume_range = False
        response["ETag"] = etag
        if last_modified:
            response["Last-Modified"] = last_modified
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        if csp:
            response["Content-Security-Policy"] = csp
        return response

    if_range = request.META.get("HTTP_IF_RANGE", "").strip()
    range_allowed = True
    if if_range:
        range_allowed = (if_range == etag) or (last_modified is not None and if_range == last_modified)

    parsed_range = _parse_byte_range(request.META.get("HTTP_RANGE", ""), file_size) if range_allowed else None
    is_resume_range = bool(isinstance(parsed_range, tuple) and parsed_range[0] > 0)
    if parsed_range == "invalid":
        response = HttpResponse(status=416)
        response._is_resume_range = False
        response["Content-Range"] = f"bytes */{file_size}"
        response["Accept-Ranges"] = "bytes"
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        if csp:
            response["Content-Security-Policy"] = csp
        return response

    accel_uri = _safe_x_accel_uri(file_field)
    if accel_uri:
        try:
            os.stat(file_field.path)
        except (AttributeError, NotImplementedError):
            if not file_field.storage.exists(file_field.name):
                raise OSError("Stored file not found") from None
        response = HttpResponse(b"", content_type=content_type)
        response._is_resume_range = is_resume_range
        response["X-Accel-Redirect"] = accel_uri
        response["Content-Disposition"] = content_disposition_header(as_attachment, filename)
        response["Accept-Ranges"] = "bytes"
        response["ETag"] = etag
        if last_modified:
            response["Last-Modified"] = last_modified
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        if csp:
            response["Content-Security-Policy"] = csp
        return response

    file_handle = file_field.open("rb")
    try:
        if parsed_range is not None:
            start, end = parsed_range
            length = end - start + 1
            response = StreamingHttpResponse(
                _RangedFileIterator(file_handle, start, length),
                status=206,
                content_type=content_type,
            )
            response["Content-Range"] = f"bytes {start}-{end}/{file_size}"
            response["Content-Length"] = str(length)
            response["Content-Disposition"] = content_disposition_header(as_attachment, filename)
        else:
            response = FileResponse(
                file_handle,
                as_attachment=as_attachment,
                filename=filename,
                content_type=content_type,
            )
            if not as_attachment:
                response["Content-Disposition"] = content_disposition_header(False, filename)
    except Exception:
        file_handle.close()
        raise

    response["Accept-Ranges"] = "bytes"
    response["ETag"] = etag
    if last_modified:
        response["Last-Modified"] = last_modified
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    if csp:
        response["Content-Security-Policy"] = csp
    response._is_resume_range = is_resume_range
    return response


class _WatermarkedFileResponse(FileResponse):
    """Streaming FileResponse that also supports legacy `.content` inspection in existing tests."""

    @property
    def content(self) -> bytes:
        cached = getattr(self, "_cached_content", None)
        if cached is None:
            cached = b"".join(self.streaming_content)
            self._cached_content = cached
        return cached


class _WatermarkedStreamingResponse(StreamingHttpResponse):
    """StreamingHttpResponse supporting legacy `.content` inspection."""

    @property
    def content(self) -> bytes:
        cached = getattr(self, "_cached_content", None)
        if cached is None:
            cached = b"".join(self.streaming_content)
            self._cached_content = cached
        return cached


def _materialize_pdf_source(file_field, *, expected_sha256: str = "") -> tuple[Path, Path | None, str]:
    sha = (expected_sha256 or "").strip().lower()
    try:
        local_path = Path(file_field.path)
        if local_path.is_file():
            if not sha:
                h = hashlib.sha256()
                with local_path.open("rb") as fh:
                    while chunk := fh.read(65536):
                        h.update(chunk)
                sha = h.hexdigest()
            return local_path, None, sha
    except (AttributeError, NotImplementedError, OSError, ValueError):
        pass

    tmp_path: Path | None = None
    h = hashlib.sha256()
    try:
        with (
            file_field.open("rb") as source,
            tempfile.NamedTemporaryFile(prefix=".wm_src_", suffix=".pdf", delete=False) as tmp_fh,
        ):
            tmp_path = Path(tmp_fh.name)
            while chunk := source.read(65536):
                h.update(chunk)
                tmp_fh.write(chunk)
        return tmp_path, tmp_path, sha or h.hexdigest()
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _build_watermarked_pdf_response(
    request,
    file_field,
    *,
    filename,
    as_attachment,
    csp=None,
    watermark_identity=None,
    watermark_username=None,
    file_sha256="",
):
    raw_user = getattr(request, "user", None)
    agent_user = getattr(request, "agent_user", None)
    actor = raw_user if getattr(raw_user, "is_authenticated", False) else (agent_user or raw_user)
    effective_username = watermark_username or getattr(actor, "username", "") or "user"
    if watermark_identity:
        effective_identity = str(watermark_identity)
    elif getattr(actor, "pk", None):
        effective_identity = f"user:{actor.pk}:{effective_username}"
    else:
        effective_identity = f"anon:{effective_username}"

    source_path, temp_source, effective_sha = _materialize_pdf_source(file_field, expected_sha256=file_sha256)
    try:
        try:
            cache_path = get_or_build_watermarked_pdf_file(
                source_path,
                file_sha256=effective_sha,
                watermark_identity=effective_identity,
                username=effective_username,
                request_id="",
            )
        except (EncryptedPdfWatermarkError, ValueError) as exc:
            raise OSError("Unable to watermark PDF payload") from exc
    finally:
        if temp_source is not None:
            try:
                temp_source.unlink(missing_ok=True)
            except OSError:
                pass

    file_size = cache_path.stat().st_size
    parsed_range = _parse_byte_range(request.META.get("HTTP_RANGE", ""), file_size)
    if parsed_range == "invalid":
        response = HttpResponse(status=416)
        response._is_resume_range = False
        response["Content-Range"] = f"bytes */{file_size}"
        response["Accept-Ranges"] = "bytes"
        response["X-Watermark-Applied"] = "1"
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        if csp:
            response["Content-Security-Policy"] = csp
        return response

    file_handle = cache_path.open("rb")
    try:
        if parsed_range is not None:
            start, end = parsed_range
            length = end - start + 1
            response = _WatermarkedStreamingResponse(
                _RangedFileIterator(file_handle, start, length),
                status=206,
                content_type="application/pdf",
            )
            response["Content-Range"] = f"bytes {start}-{end}/{file_size}"
            response["Content-Length"] = str(length)
            response["Content-Disposition"] = content_disposition_header(as_attachment, filename)
            is_resume_range = start > 0
        else:
            response = _WatermarkedFileResponse(
                file_handle,
                as_attachment=as_attachment,
                filename=filename,
                content_type="application/pdf",
            )
            if not as_attachment:
                response["Content-Disposition"] = content_disposition_header(False, filename)
            response["Content-Length"] = str(file_size)
            is_resume_range = False
    except Exception:
        file_handle.close()
        raise

    response["Accept-Ranges"] = "bytes"
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    response["X-Watermark-Applied"] = "1"
    if csp:
        response["Content-Security-Policy"] = csp
    response._is_resume_range = is_resume_range
    return response


def _safe_diagram_frame_url(material_id: int) -> str:
    try:
        return reverse("material_preview_diagram_frame", args=[material_id])
    except NoReverseMatch:
        return f"/materials/{material_id}/preview/diagram-frame/"


def _preview_asset(version):
    if not version or not version.original_file:
        raise Http404
    extension = (version.extension or "").lower()
    if extension == ".pdf":
        file_field = version.original_file
        filename = version.original_name
    elif extension in OFFICE_PREVIEW_EXTENSIONS and version.preview_file:
        file_field = version.preview_file
        filename = f"{Path(version.original_name).stem}.pdf"
    elif extension in IMAGE_PREVIEW_FORMATS:
        file_field = version.original_file
        filename = version.original_name
    elif extension in MEDIA_PREVIEW_EXTENSIONS:
        file_field = version.original_file
        filename = version.original_name
        with file_field.open("rb") as source:
            mime_type = validate_media_stream(source, extension)
        return file_field, filename, mime_type
    elif extension in IPYNB_PREVIEW_EXTENSIONS:
        file_field = version.original_file
        filename = version.original_name
        with file_field.open("rb") as source:
            source.read(1)
        return file_field, filename, "application/x-ipynb+json"
    elif extension in TEXT_PREVIEW_EXTENSIONS:
        file_field = version.original_file
        filename = version.original_name
        with file_field.open("rb") as source:
            source.read(1)
        return file_field, filename, TEXT_PREVIEW_MIME_TYPES[extension]
    else:
        raise Http404

    with file_field.open("rb") as source:
        if extension in IMAGE_PREVIEW_FORMATS:
            mime_type = validate_image_stream(
                source,
                extension,
                full_decode=(version.status != MaterialVersion.Status.READY),
            )
            return file_field, filename, mime_type
        signature = source.read(8)
        if not signature.startswith(b"%PDF-"):
            raise Http404
    return file_field, filename, "application/pdf"


_ORIG_PREVIEW_ASSET = _preview_asset


def _rate_limit_response(message="预览请求过于频繁，请稍后再试。", *, csp=None):
    response = HttpResponse(message, status=429, content_type="text/plain; charset=utf-8")
    response["Retry-After"] = str(max(1, int(getattr(settings, "PREVIEW_RATE_WINDOW_SECONDS", 60))))
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    if csp:
        response["Content-Security-Policy"] = csp
    return response


@login_required
def download_material(request, material_id, version_id=None):
    material = get_object_or_404(accessible_materials(request.user).select_related("folder__group"), pk=material_id)
    version = (
        get_object_or_404(material.versions.defer("extracted_text"), pk=version_id)
        if version_id
        else material.current_version
    )
    if not version or not version.original_file:
        raise Http404
    try:
        if (version.extension or "").lower() == ".pdf" and is_watermark_required_for_material(material):
            response = _build_watermarked_pdf_response(
                request,
                version.original_file,
                filename=version.original_name,
                as_attachment=True,
                watermark_identity=f"user:{request.user.pk}:{request.user.username}",
                watermark_username=request.user.username,
                file_sha256=getattr(version, "sha256", "") or "",
            )
        else:
            response = _build_file_response(
                request,
                version.original_file,
                version=version,
                filename=version.original_name,
                content_type="application/octet-stream",
                as_attachment=True,
                is_preview=False,
            )
    except OSError:
        logger.warning("Missing or unreadable file for material %s version %s", material.pk, version.pk, exc_info=True)
        messages.error(request, "原文件暂时无法读取，请联系管理员检查存储。")
        return redirect("material_detail", material_id=material.pk)
    if _should_record_file_access(response, user_id=request.user.pk, version_id=version.pk, kind="download"):
        RecentMaterialAccess.record(request.user, material)
        _call_audit(_audit, request, "material.download", material, version=version.version_number)
    return response


@login_required
@never_cache
def preview_material(request, material_id, version_id=None):
    is_fragment = request.GET.get("fragment") == "1"
    material = get_object_or_404(
        accessible_materials(request.user).select_related("folder", "folder__group"), pk=material_id
    )
    version = (
        get_object_or_404(material.versions.defer("extracted_text"), pk=version_id)
        if version_id
        else material.current_version
    )
    download_url = (
        reverse("version_download", args=[material.pk, version.pk])
        if version_id and version
        else reverse("download_material", args=[material.pk])
    )
    detail_url = reverse("material_detail", args=[material.pk])
    try:
        check_preview_rate_limit(request.user.pk)
    except PreviewRateLimitError:
        if is_fragment:
            resp = JsonResponse(
                {
                    "ok": False,
                    "error": "预览请求过于频繁，请稍后再试。",
                    "detail_url": detail_url,
                    "download_url": download_url,
                },
                status=429,
            )
            resp["Retry-After"] = str(max(1, int(getattr(settings, "PREVIEW_RATE_WINDOW_SECONDS", 60))))
            resp["Cache-Control"] = "private, no-store"
            return resp
        return _rate_limit_response()
    if is_fragment and version and version.status == MaterialVersion.Status.FAILED:
        resp = JsonResponse(
            {
                "ok": False,
                "error": "当前版本解析失败，暂不可在线预览，请下载原件检查。",
                "detail_url": detail_url,
                "download_url": download_url,
            },
            status=400,
        )
        resp["Cache-Control"] = "private, no-store"
        return resp
    extension = (version.extension or "").lower() if version else ""
    archive_fmt = (
        detect_archive_format(getattr(version, "original_name", "") or "", extension)
        if (version and version.original_file)
        else None
    )
    precomputed_zip = None
    if version and version.original_file and (extension in ARCHIVE_PREVIEW_EXTENSIONS or archive_fmt is not None):
        try:
            if archive_fmt == "zip" or extension in ARCHIVE_PREVIEW_EXTENSIONS:
                precomputed_zip = inspect_zip_archive(version.original_file)
            else:
                precomputed_zip = inspect_archive(
                    version.original_file,
                    filename=version.original_name,
                    extension=extension,
                )
        except (OSError, ValueError) as exc:
            err_msg = (
                str(exc)
                if ("RAR" in str(exc) or "7z" in str(exc) or "工具" in str(exc))
                else "该文件类型暂不支持在线预览，请下载查看。"
            )
            if is_fragment:
                resp = JsonResponse(
                    {
                        "ok": False,
                        "error": err_msg,
                        "detail_url": detail_url,
                        "download_url": download_url,
                    },
                    status=400,
                )
                resp["Cache-Control"] = "private, no-store"
                return resp
            messages.info(request, err_msg)
            return redirect("material_detail", material_id=material.pk)
        filename = version.original_name
        content_type = ARCHIVE_PREVIEW_MIME_TYPES.get(extension) or ALL_ARCHIVE_MIME_TYPES.get(
            archive_fmt or "", "application/octet-stream"
        )
    elif version and version.original_file and extension in XLSX_PREVIEW_EXTENSIONS:
        filename = version.original_name
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        try:
            _, filename, content_type = _compat("_preview_asset", _preview_asset, _ORIG_PREVIEW_ASSET, "library.views")(
                version
            )
        except (Http404, OSError, ValueError):
            if is_fragment:
                resp = JsonResponse(
                    {
                        "ok": False,
                        "error": "该文件类型暂不支持在线预览，请下载查看。",
                        "detail_url": detail_url,
                        "download_url": download_url,
                    },
                    status=400,
                )
                resp["Cache-Control"] = "private, no-store"
                return resp
            messages.info(request, "该文件类型暂不支持在线预览，请下载查看。")
            return redirect("material_detail", material_id=material.pk)
    RecentMaterialAccess.record(request.user, material)
    _call_audit(_audit, request, "material.preview", material, version=version.version_number)
    preview_url = (
        reverse("version_preview_content", args=[material.pk, version.pk])
        if version_id
        else reverse("preview_content", args=[material.pk])
    )
    sheet_index = parse_ascii_int(request.GET.get("sheet"), min_value=0, max_value=100) or 0
    table_page = parse_ascii_int(request.GET.get("tpage"), min_value=1, max_value=1000) or 1
    tiff_page = parse_ascii_int(request.GET.get("tiff_page"), min_value=1, max_value=1000) or 1
    detail_query = strip_nul(request.GET.get("q") or "").strip()[:200]
    initial_pdf_page = parse_ascii_int(request.GET.get("page"), min_value=1, max_value=MAX_DB_INT32)
    can_annotate = can_annotate_material(request.user, material)
    preview_ctx = build_preview_context(
        version,
        content_type=content_type,
        preview_url=preview_url,
        precomputed_zip=precomputed_zip,
        include_extracted_text=not is_fragment,
        sheet_index=sheet_index,
        table_page=table_page,
        tiff_page=tiff_page,
        diagram_frame_url=_safe_diagram_frame_url(material.pk),
    )
    pdf_page_matches = []
    reading_progress_attrs = {}
    if preview_ctx.get("preview_kind") == "pdf":
        reading_progress_attrs = get_reading_progress_preview_attrs(request.user, material, version)
        if detail_query and version is not None and version.status != MaterialVersion.Status.FAILED:
            pdf_page_matches = get_version_matched_pages(version.pk, detail_query)
    context = {
        "material": material,
        "preview_name": filename,
        "preview_type": content_type,
        "preview_url": preview_url,
        "preview_version": version,
        "download_url": download_url,
        "detail_url": detail_url,
        "detail_query": detail_query,
        "initial_pdf_page": initial_pdf_page,
        "pdf_page_matches": pdf_page_matches,
        "can_annotate": can_annotate,
        "is_fragment": is_fragment,
        **reading_progress_attrs,
        **preview_ctx,
    }
    if is_fragment:
        stage_html = render_to_string("library/partials/preview_stage.html", context, request=request)
        resp = JsonResponse(
            {
                "ok": True,
                "id": material.pk,
                "title": material.title,
                "filename": filename,
                "version_label": f"v{version.version_number}",
                "preview_kind": preview_ctx.get("preview_kind", ""),
                "detail_url": detail_url,
                "download_url": download_url,
                "preview_page_url": reverse("version_preview", args=[material.pk, version.pk])
                if version_id
                else reverse("preview_material", args=[material.pk]),
                "html": stage_html,
            }
        )
        resp["Cache-Control"] = "private, no-store"
        return resp
    return render(request, "library/preview.html", context)


def _is_valid_range_continuation(request, material, version) -> bool:
    raw_range = (request.META.get("HTTP_RANGE", "") or "").strip()
    if not raw_range or not version or not version.original_file:
        return False
    ext = (version.extension or "").lower()
    if ext in TEXT_PREVIEW_EXTENSIONS or ext in IPYNB_PREVIEW_EXTENSIONS:
        return False
    if ext in TIFF_PREVIEW_EXTENSIONS and request.GET.get("raw") != "1":
        return False
    target_field = (
        version.preview_file if (ext in OFFICE_PREVIEW_EXTENSIONS and version.preview_file) else version.original_file
    )
    if not target_field:
        return False
    file_size, _ = _file_size_and_mtime(target_field, version)
    parsed = _parse_byte_range(raw_range, file_size)
    if isinstance(parsed, tuple):
        return True
    if ext == ".pdf" and file_size > 0 and is_watermark_required_for_material(material):
        match = _BYTE_RANGE_RE.fullmatch(raw_range)
        if match:
            start_str, end_str = match.groups()
            if start_str and (not end_str or int(end_str) >= int(start_str)):
                if int(start_str) < file_size + 65536:
                    return True
    return False


@login_required
def preview_content(request, material_id, version_id=None):
    material = get_object_or_404(accessible_materials(request.user).select_related("folder__group"), pk=material_id)
    version = (
        get_object_or_404(material.versions.defer("extracted_text"), pk=version_id)
        if version_id
        else material.current_version
    )
    try:
        if _is_valid_range_continuation(request, material, version):
            check_preview_rate_limit(request.user.pk, bucket="range")
        else:
            check_preview_rate_limit(request.user.pk)
    except PreviewRateLimitError:
        return _rate_limit_response("Too Many Requests", csp=_PREVIEW_SANDBOX_CSP)
    try:
        file_field, filename, content_type = _compat(
            "_preview_asset", _preview_asset, _ORIG_PREVIEW_ASSET, "library.views"
        )(version)
    except (Http404, OSError, ValueError) as exc:
        raise Http404 from exc
    if content_type in TEXT_PREVIEW_MIME_TYPES.values() or content_type == "application/x-ipynb+json":
        try:
            text, _, _ = read_bounded_text(file_field)
        except OSError as exc:
            raise Http404 from exc
        response = HttpResponse(text, content_type="text/plain; charset=utf-8")
        response["Content-Disposition"] = content_disposition_header(False, filename)
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        response["Content-Security-Policy"] = _PREVIEW_SANDBOX_CSP
        _call_audit(_audit, request, "material.preview.content", material, version=version.version_number)
        return response
    if version and (version.extension or "").lower() in TIFF_PREVIEW_EXTENSIONS and request.GET.get("raw") != "1":
        page_num = parse_ascii_int(request.GET.get("page"), min_value=1, max_value=1000) or 1
        try:
            png_bytes = render_tiff_page_png(
                version.original_file,
                page_num,
                sha256=getattr(version, "sha256", "") or "",
            )
        except (OSError, ValueError) as exc:
            raise Http404 from exc
        response = HttpResponse(png_bytes, content_type="image/png")
        response["Content-Disposition"] = content_disposition_header(False, f"{Path(filename).stem}_p{page_num}.png")
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        response["Content-Security-Policy"] = _PREVIEW_SANDBOX_CSP
        _call_audit(_audit, request, "material.preview.content", material, version=version.version_number)
        return response
    try:
        if content_type == "application/pdf" and is_watermark_required_for_material(material):
            response = _build_watermarked_pdf_response(
                request,
                file_field,
                filename=filename,
                as_attachment=False,
                csp=_PREVIEW_SANDBOX_CSP,
                watermark_identity=f"user:{request.user.pk}:{request.user.username}",
                watermark_username=request.user.username,
                file_sha256=getattr(version, "sha256", "") or "",
            )
        else:
            response = _build_file_response(
                request,
                file_field,
                version=version,
                filename=filename,
                content_type=content_type,
                as_attachment=False,
                is_preview=True,
                csp=_PREVIEW_SANDBOX_CSP,
            )
    except OSError as exc:
        raise Http404 from exc
    if _should_record_file_access(response, user_id=request.user.pk, version_id=version.pk, kind="preview"):
        _call_audit(_audit, request, "material.preview.content", material, version=version.version_number)
    return response


@login_required
def material_thumbnail(request, material_id):
    """Serve a strictly ACL-filtered, resized thumbnail for image materials."""
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    version = material.current_version
    if not version or not version.original_file or version.status == MaterialVersion.Status.FAILED:
        raise Http404
    extension = (version.extension or "").lower()
    if extension not in IMAGE_PREVIEW_FORMATS:
        raise Http404
    try:
        check_preview_rate_limit(request.user.pk)
    except PreviewRateLimitError:
        return _rate_limit_response("Too Many Requests", csp=_PREVIEW_SANDBOX_CSP)
    etag_seed = (version.sha256 or f"v{version.pk}-{version.version_number}")[:24]
    etag = f'"thumb-{etag_seed}"'
    if _etag_matches(request.META.get("HTTP_IF_NONE_MATCH"), etag):
        resp_304 = HttpResponseNotModified()
        resp_304["ETag"] = etag
        resp_304["Cache-Control"] = "private, max-age=300"
        resp_304["X-Content-Type-Options"] = "nosniff"
        resp_304["Content-Security-Policy"] = _PREVIEW_SANDBOX_CSP
        return resp_304

    accel_prefix = _resolve_thumbnail_x_accel_prefix()
    sha_hex = version.sha256 or ""
    if accel_prefix and sha_hex:
        cached_thumb = resolve_cached_thumbnail(sha_hex)
        if cached_thumb is not None:
            _, rel_path, cached_ctype = cached_thumb
            accel_uri = _safe_x_accel_uri(SimpleNamespace(name=rel_path), prefix=accel_prefix)
            if accel_uri:
                response = HttpResponse(b"", content_type=cached_ctype)
                response["X-Accel-Redirect"] = accel_uri
                response["ETag"] = etag
                response["Cache-Control"] = "private, max-age=300"
                response["X-Content-Type-Options"] = "nosniff"
                response["Content-Security-Policy"] = _PREVIEW_SANDBOX_CSP
                return response

    try:
        payload, content_type = render_image_thumbnail(
            version.original_file,
            extension,
            sha256=sha_hex,
        )
    except (OSError, ValueError) as exc:
        raise Http404 from exc

    if accel_prefix and sha_hex:
        cached_thumb = resolve_cached_thumbnail(sha_hex)
        if cached_thumb is not None:
            _, rel_path, cached_ctype = cached_thumb
            accel_uri = _safe_x_accel_uri(SimpleNamespace(name=rel_path), prefix=accel_prefix)
            if accel_uri:
                response = HttpResponse(b"", content_type=cached_ctype)
                response["X-Accel-Redirect"] = accel_uri
                response["ETag"] = etag
                response["Cache-Control"] = "private, max-age=300"
                response["X-Content-Type-Options"] = "nosniff"
                response["Content-Security-Policy"] = _PREVIEW_SANDBOX_CSP
                return response

    response = HttpResponse(payload, content_type=content_type)
    response["ETag"] = etag
    response["Cache-Control"] = "private, max-age=300"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = _PREVIEW_SANDBOX_CSP
    return response


@login_required
def material_extracted_text(request, material_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    try:
        check_preview_rate_limit(request.user.pk)
    except PreviewRateLimitError:
        resp = JsonResponse(
            {"ok": False, "error": "预览请求过于频繁，请稍后再试。"},
            status=429,
        )
        resp["Retry-After"] = str(max(1, int(getattr(settings, "PREVIEW_RATE_WINDOW_SECONDS", 60))))
        resp["X-Content-Type-Options"] = "nosniff"
        resp["Cache-Control"] = "private, no-store"
        return resp

    version = material.current_version
    if not version or not version.original_file:
        resp = JsonResponse({"ok": True, "text": "", "length": 0, "truncated": False, "has_text": False})
        resp["X-Content-Type-Options"] = "nosniff"
        resp["Cache-Control"] = "private, no-store"
        return resp

    extension = (version.extension or "").lower()
    text, truncated = _extract_version_text(version, extension)
    resp = JsonResponse(
        {
            "ok": True,
            "text": text,
            "length": len(text),
            "truncated": truncated,
            "has_text": bool(text.strip()),
        }
    )
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Cache-Control"] = "private, no-store"
    return resp


@login_required
def zip_entry_action(request, material_id, version_id=None):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    version = (
        get_object_or_404(material.versions.defer("extracted_text"), pk=version_id)
        if version_id
        else material.current_version
    )
    if not version or not version.original_file or not is_supported_archive(version):
        raise Http404
    try:
        check_preview_rate_limit(request.user.pk)
    except PreviewRateLimitError:
        return _rate_limit_response("Too Many Requests", csp=_PREVIEW_SANDBOX_CSP)

    member_path = (request.GET.get("member") or "").strip()
    if not member_path:
        raise Http404
    as_download = request.GET.get("download") in {"1", "true", "yes"}
    fmt = detect_archive_format(version.original_name or "", version.extension or "")
    try:
        if fmt == "zip":
            response = build_zip_member_response(version.original_file, member_path, download=as_download)
        else:
            response = build_archive_member_response(
                version.original_file,
                member_path,
                filename=version.original_name or "",
                extension=version.extension or "",
                download=as_download,
            )
    except FileNotFoundError as exc:
        raise Http404 from exc
    except (ValueError, OSError) as exc:
        err_resp = HttpResponse(str(exc), status=400, content_type="text/plain; charset=utf-8")
        err_resp["X-Content-Type-Options"] = "nosniff"
        err_resp["Cache-Control"] = "private, no-store"
        err_resp["Content-Security-Policy"] = _PREVIEW_SANDBOX_CSP
        return err_resp

    _call_audit(
        _audit,
        request,
        "material.zip.member_download" if as_download else "material.zip.member_preview",
        material,
        version=version.version_number,
        member=member_path,
    )
    return response


@login_required
@never_cache
def material_preview_page_matches(request, material_id):
    material = (
        accessible_materials(request.user)
        .select_related(None)
        .prefetch_related(None)
        .only("id", "current_version_id")
        .filter(pk=material_id)
        .first()
    )
    if material is None or not material.current_version_id:
        raise Http404

    version_id_raw = strip_nul(request.GET.get("version_id") or "").strip()
    if version_id_raw:
        parsed_vid = parse_ascii_int(version_id_raw, min_value=1)
        if parsed_vid is None:
            raise Http404
        if not MaterialVersion.objects.filter(pk=parsed_vid, material_id=material.pk).exists():
            raise Http404
        target_version_id = parsed_vid
    else:
        target_version_id = material.current_version_id

    q = strip_nul(request.GET.get("q") or "").strip()[:200]
    matches = get_version_matched_pages(target_version_id, q) if q else []
    response = JsonResponse(
        {
            "material_id": material.pk,
            "version_id": target_version_id,
            "query": q,
            "total_matched_pages": len(matches),
            "matches": matches,
        }
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response
