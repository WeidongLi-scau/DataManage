import json

from django.conf import settings
from django.db.models.functions import Length

from ..archives import detect_archive_format, inspect_archive, is_supported_archive
from .archives import inspect_zip_archive
from .constants import (
    ARCHIVE_PREVIEW_EXTENSIONS,
    AUDIO_PREVIEW_EXTENSIONS,
    CODE_TEXT_PREVIEW_EXTENSIONS,
    CSV_PREVIEW_EXTENSIONS,
    IMAGE_PREVIEW_FORMATS,
    IPYNB_PREVIEW_EXTENSIONS,
    MARKDOWN_PREVIEW_EXTENSIONS,
    MEDIA_PREVIEW_EXTENSIONS,
    MEDIA_PREVIEW_MIME_TYPES,
    OFFICE_PREVIEW_EXTENSIONS,
    PREVIEW_CODE_MAX_LINES,
    PREVIEW_TABLE_PAGE_SIZE,
    TEXT_PREVIEW_EXTENSIONS,
    TIFF_PREVIEW_EXTENSIONS,
    TSV_PREVIEW_EXTENSIONS,
    VIDEO_PREVIEW_EXTENSIONS,
    XLSX_PREVIEW_EXTENSIONS,
    _pkg_attr,
)
from .markdown_code import highlight_code_lines, read_bounded_text, render_markdown_preview
from .media import inspect_tiff_pages
from .tables_ipynb import paginate_table_rows, parse_bounded_csv, parse_bounded_ipynb, parse_bounded_xlsx


def can_preview_version(version) -> bool:
    if not version or not version.original_file:
        return False
    extension = (version.extension or "").lower()
    if extension == ".pdf":
        return True
    if extension in XLSX_PREVIEW_EXTENSIONS:
        return True
    if extension in IMAGE_PREVIEW_FORMATS:
        return True
    if extension in TEXT_PREVIEW_EXTENSIONS:
        return True
    if extension in IPYNB_PREVIEW_EXTENSIONS:
        return True
    if extension in MEDIA_PREVIEW_EXTENSIONS:
        return True
    if extension in ARCHIVE_PREVIEW_EXTENSIONS:
        return True
    if _pkg_attr("is_supported_archive", is_supported_archive)(version):
        return True
    if extension in OFFICE_PREVIEW_EXTENSIONS:
        return bool(version.preview_file)
    return False


def _extract_version_text(version, extension: str) -> tuple[str, bool]:
    stored_text = (version.extracted_text or "").replace("\x00", "")
    if stored_text:
        return stored_text, len(stored_text) >= 1_000_000
    if extension in TEXT_PREVIEW_EXTENSIONS and version.original_file:
        try:
            text, truncated, _ = _pkg_attr("read_bounded_text", read_bounded_text)(version.original_file)
            return text, truncated
        except (OSError, ValueError):
            return "", False
    return "", False


def get_extracted_text_summary(version) -> tuple[int, bool]:
    if not version or not getattr(version, "pk", None):
        return 0, False
    from ...models import MaterialVersion

    text_len = (
        MaterialVersion.objects.filter(pk=version.pk)
        .annotate(_len=Length("extracted_text"))
        .values_list("_len", flat=True)
        .first()
    )
    length = max(0, int(text_len or 0))
    if length > 0:
        return length, True
    extension = (getattr(version, "extension", "") or "").lower()
    if extension in TEXT_PREVIEW_EXTENSIONS and getattr(version, "original_file", None):
        return 0, True
    return 0, False


def build_preview_context(
    version,
    *,
    content_type: str | None = None,
    preview_url: str = "",
    precomputed_zip: dict | None = None,
    include_extracted_text: bool = True,
    sheet_index: int = 0,
    table_page: int = 1,
    tiff_page: int = 1,
    diagram_frame_url: str = "",
) -> dict:
    if not version or not version.original_file:
        return {
            "preview_kind": "unavailable",
            "preview_payload": {},
            "preview_content_url": preview_url,
            "extracted_text": "",
            "extracted_truncated": False,
            "has_extracted_text": False,
        }

    cfg = _pkg_attr("settings", settings)
    detect_fmt_fn = _pkg_attr("detect_archive_format", detect_archive_format)
    inspect_archive_fn = _pkg_attr("inspect_archive", inspect_archive)
    inspect_zip_fn = _pkg_attr("inspect_zip_archive", inspect_zip_archive)
    inspect_tiff_fn = _pkg_attr("inspect_tiff_pages", inspect_tiff_pages)
    parse_xlsx_fn = _pkg_attr("parse_bounded_xlsx", parse_bounded_xlsx)
    read_text_fn = _pkg_attr("read_bounded_text", read_bounded_text)
    render_md_fn = _pkg_attr("render_markdown_preview", render_markdown_preview)
    parse_ipynb_fn = _pkg_attr("parse_bounded_ipynb", parse_bounded_ipynb)
    parse_csv_fn = _pkg_attr("parse_bounded_csv", parse_bounded_csv)
    paginate_fn = _pkg_attr("paginate_table_rows", paginate_table_rows)
    highlight_fn = _pkg_attr("highlight_code_lines", highlight_code_lines)
    extract_text_fn = _pkg_attr("_extract_version_text", _extract_version_text)

    extension = (version.extension or "").lower()
    archive_fmt = detect_fmt_fn(getattr(version, "original_name", "") or "", extension)
    extracted_text = ""
    extracted_truncated = False
    if include_extracted_text and extension not in TEXT_PREVIEW_EXTENSIONS:
        extracted_text, extracted_truncated = extract_text_fn(version, extension)
    max_bytes = int(getattr(cfg, "PREVIEW_TEXT_MAX_BYTES", 2 * 1024 * 1024))
    max_bytes_mb = max(1, round(max_bytes / (1024 * 1024)))

    if extension in TIFF_PREVIEW_EXTENSIONS:
        try:
            tiff_info = inspect_tiff_fn(version.original_file, sha256=getattr(version, "sha256", "") or "")
            page_count = tiff_info["page_count"]
            cur_page = max(1, min(page_count, int(tiff_page or 1)))
            preview_kind = "tiff"
            preview_payload = {
                **tiff_info,
                "current_page": cur_page,
                "pages": list(range(1, page_count + 1)),
                "has_prev": cur_page > 1,
                "has_next": cur_page < page_count,
                "prev_page": cur_page - 1,
                "next_page": cur_page + 1,
            }
        except (OSError, ValueError):
            preview_kind = "unavailable"
            preview_payload = {"error": "TIFF 图像文件无法解析或已损坏，请直接下载原件查看。"}
    elif extension in XLSX_PREVIEW_EXTENSIONS:
        try:
            xlsx_data = parse_xlsx_fn(
                version.original_file,
                sheet_index=sheet_index,
                page=table_page,
            )
            preview_kind = "xlsx"
            preview_payload = {
                **xlsx_data,
                "max_bytes_mb": max_bytes_mb,
            }
        except (OSError, ValueError):
            if version.preview_file:
                preview_kind = "pdf"
                preview_payload = {
                    "content_type": "application/pdf",
                    "is_office_converted": True,
                }
            else:
                preview_kind = "unavailable"
                preview_payload = {"error": "工作簿暂时无法解析，请直接下载原件查看。"}
    elif content_type == "application/pdf":
        preview_kind = "pdf"
        preview_payload = {
            "content_type": "application/pdf",
            "is_office_converted": extension in OFFICE_PREVIEW_EXTENSIONS,
        }
    elif content_type and content_type.startswith("image/"):
        preview_kind = "image"
        preview_payload = {"content_type": content_type}
    elif extension in IMAGE_PREVIEW_FORMATS:
        preview_kind = "image"
        preview_payload = {"content_type": IMAGE_PREVIEW_FORMATS[extension][1]}
    elif extension in VIDEO_PREVIEW_EXTENSIONS:
        preview_kind = "video"
        preview_payload = {"content_type": MEDIA_PREVIEW_MIME_TYPES[extension]}
    elif extension in AUDIO_PREVIEW_EXTENSIONS:
        preview_kind = "audio"
        preview_payload = {"content_type": MEDIA_PREVIEW_MIME_TYPES[extension]}
    elif extension == ".pdf" or (extension in OFFICE_PREVIEW_EXTENSIONS and bool(version.preview_file)):
        preview_kind = "pdf"
        preview_payload = {
            "content_type": "application/pdf",
            "is_office_converted": extension in OFFICE_PREVIEW_EXTENSIONS,
        }
    elif extension in MARKDOWN_PREVIEW_EXTENSIONS:
        try:
            raw_text, truncated, total_size = read_text_fn(version.original_file)
            md_rendered = render_md_fn(
                raw_text,
                diagram_frame_url=diagram_frame_url,
                version_id=getattr(version, "pk", None),
            )
            preview_kind = "markdown"
            preview_payload = {
                "html": md_rendered["html"],
                "has_math": md_rendered["has_math"],
                "mermaid_count": md_rendered["mermaid_count"],
                "truncated": truncated,
                "total_size": total_size,
                "max_bytes_mb": max_bytes_mb,
            }
            if include_extracted_text:
                stored_text = (version.extracted_text or "").replace("\x00", "")
                if stored_text:
                    extracted_text = stored_text
                    extracted_truncated = len(stored_text) >= 1_000_000
                else:
                    extracted_text = raw_text
                    extracted_truncated = truncated
        except (OSError, ValueError):
            preview_kind = "unavailable"
            preview_payload = {"error": "原文件暂时无法读取，请联系管理员检查存储或直接下载。"}
            if include_extracted_text:
                stored_text = (version.extracted_text or "").replace("\x00", "")
                if stored_text:
                    extracted_text = stored_text
                    extracted_truncated = len(stored_text) >= 1_000_000
    elif extension in IPYNB_PREVIEW_EXTENSIONS:
        try:
            raw_text, truncated, total_size = read_text_fn(version.original_file)
            nb_data = parse_ipynb_fn(
                raw_text,
                diagram_frame_url=diagram_frame_url,
                version_id=getattr(version, "pk", None),
            )
            preview_kind = "ipynb"
            preview_payload = {
                **nb_data,
                "truncated": truncated,
                "total_size": total_size,
                "max_bytes_mb": max_bytes_mb,
            }
        except (OSError, ValueError, json.JSONDecodeError):
            preview_kind = "unavailable"
            preview_payload = {"error": "Jupyter Notebook 文件格式无效或暂时无法读取，请下载原件查看。"}
    elif extension in (CSV_PREVIEW_EXTENSIONS | TSV_PREVIEW_EXTENSIONS):
        is_tsv = extension in TSV_PREVIEW_EXTENSIONS
        try:
            raw_text, truncated, total_size = read_text_fn(version.original_file)
            csv_data = parse_csv_fn(raw_text, delimiter="\t" if is_tsv else ",")
            csv_data = paginate_fn(csv_data, page=table_page, page_size=PREVIEW_TABLE_PAGE_SIZE)
            preview_kind = "csv"
            preview_payload = {
                **csv_data,
                "is_tsv": is_tsv,
                "format_label": "TSV" if is_tsv else "CSV",
                "truncated": truncated,
                "total_size": total_size,
                "max_bytes_mb": max_bytes_mb,
            }
            if include_extracted_text:
                stored_text = (version.extracted_text or "").replace("\x00", "")
                if stored_text:
                    extracted_text = stored_text
                    extracted_truncated = len(stored_text) >= 1_000_000
                else:
                    extracted_text = raw_text
                    extracted_truncated = truncated
        except (OSError, ValueError):
            preview_kind = "unavailable"
            preview_payload = {"error": "原文件暂时无法读取，请联系管理员检查存储或直接下载。"}
            if include_extracted_text:
                stored_text = (version.extracted_text or "").replace("\x00", "")
                if stored_text:
                    extracted_text = stored_text
                    extracted_truncated = len(stored_text) >= 1_000_000
    elif extension in CODE_TEXT_PREVIEW_EXTENSIONS:
        try:
            raw_text, truncated, total_size = read_text_fn(version.original_file)
            normalized_text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
            raw_lines = normalized_text.split("\n")
            highlighted = highlight_fn(
                normalized_text,
                extension=extension,
                filename=getattr(version, "original_name", "") or "",
            )
            preview_kind = "text"
            preview_payload = {
                "text": raw_text,
                "lines": raw_lines if len(raw_lines) <= PREVIEW_CODE_MAX_LINES else None,
                "highlighted_lines": highlighted,
                "truncated": truncated,
                "total_size": total_size,
                "max_bytes_mb": max_bytes_mb,
                "language": extension.lstrip("."),
            }
            if include_extracted_text:
                stored_text = (version.extracted_text or "").replace("\x00", "")
                if stored_text:
                    extracted_text = stored_text
                    extracted_truncated = len(stored_text) >= 1_000_000
                else:
                    extracted_text = raw_text
                    extracted_truncated = truncated
        except (OSError, ValueError):
            preview_kind = "unavailable"
            preview_payload = {"error": "原文件暂时无法读取，请联系管理员检查存储或直接下载。"}
            if include_extracted_text:
                stored_text = (version.extracted_text or "").replace("\x00", "")
                if stored_text:
                    extracted_text = stored_text
                    extracted_truncated = len(stored_text) >= 1_000_000
    elif extension in ARCHIVE_PREVIEW_EXTENSIONS or archive_fmt is not None:
        try:
            if precomputed_zip is not None:
                zip_data = precomputed_zip
            elif archive_fmt == "zip":
                zip_data = inspect_zip_fn(version.original_file)
            else:
                zip_data = inspect_archive_fn(
                    version.original_file,
                    filename=getattr(version, "original_name", "") or "",
                    extension=extension,
                )
            zip_data.setdefault("archive_format", archive_fmt or "zip")
            zip_data.setdefault(
                "can_extract", (archive_fmt or "zip") in {"zip", "tar", "tar.gz", "tar.bz2", "tar.xz", "7z"}
            )
            zip_data.setdefault("can_convert_to_zip", (archive_fmt or "zip") != "zip")
            preview_kind = "zip"
            preview_payload = zip_data
        except (OSError, ValueError) as exc:
            preview_kind = "unavailable"
            msg = (
                str(exc)
                if ("RAR" in str(exc) or "7z" in str(exc) or "工具" in str(exc))
                else "压缩包无法解析或已损坏，请直接下载原件检查。"
            )
            preview_payload = {"error": msg}
    else:
        preview_kind = "unavailable"
        preview_payload = {}

    return {
        "preview_kind": preview_kind,
        "preview_payload": preview_payload,
        "preview_content_url": preview_url,
        "extracted_text": extracted_text,
        "extracted_truncated": extracted_truncated,
        "has_extracted_text": bool(extracted_text.strip()),
    }


def build_detail_preview_context(
    version,
    *,
    view_mode: str = "original",
    preview_url: str = "",
    sheet_index: int = 0,
    table_page: int = 1,
    tiff_page: int = 1,
    diagram_frame_url: str = "",
) -> dict:
    active_mode = "text" if view_mode == "text" else "original"
    include_text = active_mode == "text"
    context = _pkg_attr("build_preview_context", build_preview_context)(
        version,
        preview_url=preview_url,
        include_extracted_text=include_text,
        sheet_index=sheet_index,
        table_page=table_page,
        tiff_page=tiff_page,
        diagram_frame_url=diagram_frame_url,
    )
    context["active_preview_mode"] = active_mode
    if include_text:
        context["extracted_text_length"] = len(context["extracted_text"])
    else:
        text_len, has_text = _pkg_attr("get_extracted_text_summary", get_extracted_text_summary)(version)
        context["extracted_text"] = ""
        context["extracted_text_length"] = text_len
        context["extracted_truncated"] = text_len >= 1_000_000
        context["has_extracted_text"] = has_text
    return context


__all__ = [
    "_extract_version_text",
    "build_detail_preview_context",
    "build_preview_context",
    "can_preview_version",
    "get_extracted_text_summary",
]
