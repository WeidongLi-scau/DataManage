import base64
from collections import Counter
import csv
import datetime as _dt
import html as _html
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import stat
import struct
import tempfile
import time
from urllib.parse import urlencode
import warnings
import zipfile
import zlib

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models.functions import Length
from django.http import HttpResponse
from django.utils.http import content_disposition_header
from django.utils.safestring import mark_safe
import markdown
import nh3
from PIL import Image, ImageFile, ImageOps
from pygments.lexers import get_lexer_by_name, get_lexer_for_filename
from pygments.token import STANDARD_TYPES
from pygments.util import ClassNotFound

IMAGE_PREVIEW_FORMATS = {
    ".png": ("PNG", "image/png"),
    ".jpg": ("JPEG", "image/jpeg"),
    ".jpeg": ("JPEG", "image/jpeg"),
    ".webp": ("WEBP", "image/webp"),
    ".gif": ("GIF", "image/gif"),
    ".tif": ("TIFF", "image/tiff"),
    ".tiff": ("TIFF", "image/tiff"),
}
TIFF_PREVIEW_EXTENSIONS = {".tif", ".tiff"}
TIFF_MAX_PAGES = 50
MAX_IMAGE_PIXELS = 25_000_000

LEGACY_OFFICE_PREVIEW_EXTENSIONS = {".doc", ".xls", ".ppt"}
OFFICE_PREVIEW_EXTENSIONS = {".docx", ".pptx", ".xlsx", ".docm"} | LEGACY_OFFICE_PREVIEW_EXTENSIONS
OFFICE_MIME_TYPES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".docm": "application/vnd.ms-word.document.macroEnabled.12",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".doc": "application/msword",
    ".xls": "application/vnd.ms-excel",
    ".ppt": "application/vnd.ms-powerpoint",
}

MARKDOWN_PREVIEW_EXTENSIONS = {".md", ".markdown"}
CSV_PREVIEW_EXTENSIONS = {".csv"}
TSV_PREVIEW_EXTENSIONS = {".tsv"}
XLSX_PREVIEW_EXTENSIONS = {".xlsx"}
IPYNB_PREVIEW_EXTENSIONS = {".ipynb"}
VIDEO_PREVIEW_EXTENSIONS = {".mp4", ".webm", ".mov"}
AUDIO_PREVIEW_EXTENSIONS = {".mp3", ".wav", ".ogg", ".flac", ".m4a"}
MEDIA_PREVIEW_EXTENSIONS = VIDEO_PREVIEW_EXTENSIONS | AUDIO_PREVIEW_EXTENSIONS
MEDIA_PREVIEW_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
}
PREVIEW_XLSX_MAX_SHEETS = 10
PREVIEW_TABLE_PAGE_SIZE = 100
PREVIEW_IPYNB_MAX_CELLS = 200
PREVIEW_IPYNB_MAX_OUTPUTS = 20
PREVIEW_IPYNB_MAX_IMAGE_BYTES = 512 * 1024
CODE_TEXT_PREVIEW_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".csv",
    ".tsv",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".html",
    ".htm",
    ".css",
    ".scss",
    ".xml",
    ".sql",
    ".sh",
    ".bash",
    ".zsh",
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".cc",
    ".java",
    ".go",
    ".rs",
    ".r",
    ".tex",
    ".bib",
    ".m",
    ".log",
    ".env",
    ".gitignore",
}
PREVIEW_CODE_MAX_LINES = 5000
TEXT_PREVIEW_EXTENSIONS = (
    MARKDOWN_PREVIEW_EXTENSIONS | CSV_PREVIEW_EXTENSIONS | TSV_PREVIEW_EXTENSIONS | CODE_TEXT_PREVIEW_EXTENSIONS
)

TEXT_PREVIEW_MIME_TYPES = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".toml": "application/toml",
    ".ini": "text/plain",
    ".cfg": "text/plain",
    ".conf": "text/plain",
    ".py": "text/x-python",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".cjs": "text/javascript",
    ".ts": "text/typescript",
    ".tsx": "text/tsx",
    ".jsx": "text/jsx",
    ".html": "text/html",
    ".htm": "text/html",
    ".css": "text/css",
    ".scss": "text/x-scss",
    ".xml": "application/xml",
    ".sql": "application/sql",
    ".sh": "application/x-sh",
    ".bash": "application/x-sh",
    ".zsh": "application/x-sh",
    ".c": "text/x-csrc",
    ".h": "text/x-chdr",
    ".cpp": "text/x-c++src",
    ".hpp": "text/x-c++hdr",
    ".cc": "text/x-c++src",
    ".java": "text/x-java-source",
    ".go": "text/x-go",
    ".rs": "text/x-rust",
    ".r": "text/x-r-source",
    ".tex": "application/x-tex",
    ".m": "text/x-matlab",
    ".bib": "application/x-bibtex",
    ".log": "text/plain",
    ".env": "text/plain",
    ".gitignore": "text/plain",
}

ARCHIVE_PREVIEW_EXTENSIONS = {".zip"}
ARCHIVE_PREVIEW_MIME_TYPES = {
    ".zip": "application/zip",
}

PREVIEWABLE_EXTENSIONS = (
    {".pdf"}
    | set(IMAGE_PREVIEW_FORMATS)
    | OFFICE_PREVIEW_EXTENSIONS
    | TEXT_PREVIEW_EXTENSIONS
    | IPYNB_PREVIEW_EXTENSIONS
    | MEDIA_PREVIEW_EXTENSIONS
    | ARCHIVE_PREVIEW_EXTENSIONS
    | {".tar", ".tgz", ".tar.gz", ".tbz2", ".tar.bz2", ".txz", ".tar.xz", ".7z", ".rar"}
)

_SAFE_MD_TAGS = {
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "p",
    "br",
    "hr",
    "blockquote",
    "pre",
    "code",
    "em",
    "strong",
    "del",
    "s",
    "sub",
    "sup",
    "ul",
    "ol",
    "li",
    "dl",
    "dt",
    "dd",
    "table",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "th",
    "td",
    "a",
    "img",
    "kbd",
    "mark",
    "details",
    "summary",
    "span",
    "div",
}
_SAFE_MD_CLEAN_CONTENT_TAGS = {"script", "style", "iframe", "object", "embed", "svg", "math"}
_SAFE_MD_ATTRIBUTES = {
    "a": {"href", "title"},
    "img": {"src", "alt", "title", "width", "height"},
    "th": {"align", "colspan", "rowspan"},
    "td": {"align", "colspan", "rowspan"},
    "ol": {"start"},
}
_SAFE_MD_URL_SCHEMES = {"http", "https", "mailto"}


class PreviewRateLimitError(Exception):
    """Raised when a user exceeds the preview request rate limit."""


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
    from .archives import is_supported_archive

    if is_supported_archive(version):
        return True
    if extension in OFFICE_PREVIEW_EXTENSIONS:
        return bool(version.preview_file)
    return False


def decode_zip_entry_name(info: zipfile.ZipInfo) -> str:
    """Decode ZIP entry names safely, recovering Windows GBK/CP936 names when UTF-8 flag is unset."""
    name = info.filename or ""
    if not (getattr(info, "flag_bits", 0) & 0x800):
        try:
            raw = name.encode("cp437")
        except UnicodeEncodeError:
            raw = None
        if raw is not None:
            for enc in ("utf-8", "gb18030"):
                try:
                    name = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
    return name


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (getattr(info, "external_attr", 0) or 0) >> 16
    return stat.S_ISLNK(mode)


def _zip_limits() -> tuple[int, int, int, int]:
    max_entries = max(1, int(getattr(settings, "MAX_UPLOAD_FILES", 500)))
    max_single_size = max(1, int(getattr(settings, "MAX_UPLOAD_SIZE", 100 * 1024 * 1024)))
    max_total_size = max(1, int(getattr(settings, "MAX_BATCH_UPLOAD_SIZE", 1024 * 1024 * 1024)))
    max_ratio = max(1, int(getattr(settings, "PREVIEW_ZIP_MAX_COMPRESSION_RATIO", 100)))
    return max_entries, max_single_size, max_total_size, max_ratio


def validate_zip_member_path(raw_path: str, *, allow_dir: bool = False) -> tuple[str, tuple[str, ...], str]:
    """Strictly validate a ZIP member path against traversal, backslashes, absolute paths, and control chars."""
    if not isinstance(raw_path, str) or not raw_path:
        raise ValueError("压缩包路径不能为空。")
    if "\x00" in raw_path:
        raise ValueError("压缩包路径不能包含空字符。")
    if "\\" in raw_path:
        raise ValueError("压缩包路径不能包含反斜杠。")
    if raw_path.startswith("/") or (len(raw_path) >= 2 and raw_path[1] == ":" and raw_path[0].isalpha()):
        raise ValueError("压缩包不允许包含绝对路径。")
    is_dir_syntax = raw_path.endswith("/")
    if is_dir_syntax and not allow_dir:
        raise ValueError("目标条目不是有效的文件路径。")
    stripped = raw_path.rstrip("/") if is_dir_syntax else raw_path
    if not stripped:
        raise ValueError("压缩包路径不能为空。")
    parts = stripped.split("/")
    for part in parts:
        if not part or part in {".", ".."} or any(ord(ch) < 32 for ch in part):
            raise ValueError(f"压缩包包含不安全的路径片段：{part!r}")
    if is_dir_syntax:
        return stripped + "/", tuple(parts), ""
    if len(parts[-1]) > 255:
        raise ValueError("压缩包内文件名过长。")
    return stripped, tuple(parts[:-1]), parts[-1]


def _check_zip_bomb_entry(info: zipfile.ZipInfo, *, max_single_size: int, max_ratio: int) -> None:
    file_size = max(0, int(info.file_size or 0))
    comp_size = max(0, int(info.compress_size or 0))
    if file_size > max_single_size:
        raise ValueError("压缩包内单个文件超过大小限制。")
    if file_size > 64 * 1024:
        if info.compress_type != zipfile.ZIP_STORED and comp_size == 0:
            raise ValueError("检测到异常压缩比（疑似 Zip Bomb）。")
        if comp_size > 0 and (file_size / comp_size) > max_ratio:
            raise ValueError("检测到异常压缩比（疑似 Zip Bomb）。")


def inspect_zip_archive(file_field, max_entries: int | None = None) -> dict:
    """Inspect a ZIP archive's Central Directory only (zero bytes decompressed, Zip-Bomb safe)."""
    limit = max(1, int(max_entries if max_entries is not None else getattr(settings, "PREVIEW_ZIP_MAX_ENTRIES", 500)))
    try:
        with file_field.open("rb") as source:
            sig = source.read(4)
            if sig not in {b"PK\x03\x04", b"PK\x05\x06"}:
                raise ValueError("File signature does not match ZIP")
            source.seek(0)
            with zipfile.ZipFile(source, "r") as archive:
                infos = archive.infolist()
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, RuntimeError) as exc:
        raise ValueError("Invalid ZIP archive") from exc

    file_rows = []
    dir_count = 0
    total_uncompressed = 0
    total_compressed = 0
    ext_counter: Counter[str] = Counter()

    for info in infos:
        raw_decoded = decode_zip_entry_name(info)
        if not raw_decoded:
            continue
        is_symlink = _is_zip_symlink(info)
        normalized_for_dir = raw_decoded.replace("\x00", "").replace("\\", "/")
        is_dir = (info.is_dir() or normalized_for_dir.endswith("/")) and not is_symlink
        size = max(0, int(info.file_size or 0))
        comp_size = max(0, int(info.compress_size or 0))
        if is_dir:
            dir_count += 1
            continue
        is_safe = True
        unsafe_reason = ""
        if is_symlink:
            is_safe = False
            unsafe_reason = "symlink"
        else:
            try:
                validate_zip_member_path(raw_decoded, allow_dir=False)
            except ValueError as exc:
                is_safe = False
                unsafe_reason = str(exc)

        display_path = raw_decoded.replace("\x00", "").replace("\\", "/")
        total_uncompressed += size
        total_compressed += comp_size
        ext = PurePosixPath(display_path).suffix.lower()
        ext_label = ext if ext else "(无扩展名)"
        ext_counter[ext_label] += 1
        file_rows.append(
            {
                "path": display_path,
                "size": size,
                "compress_size": comp_size,
                "ext": ext.lstrip(".") or "file",
                "is_symlink": is_symlink,
                "is_safe": is_safe,
                "unsafe_reason": unsafe_reason,
            }
        )

    file_rows.sort(key=lambda item: item["path"].casefold())
    total_files = len(file_rows)
    truncated = total_files > limit
    top_extensions = [{"ext": ext, "count": count} for ext, count in ext_counter.most_common(5)]

    return {
        "total_files": total_files,
        "dir_count": dir_count,
        "total_uncompressed_size": total_uncompressed,
        "total_compressed_size": total_compressed,
        "truncated": truncated,
        "max_entries": limit,
        "top_extensions": top_extensions,
        "entries": file_rows[:limit],
    }


list_zip_entries = inspect_zip_archive

_ZIP_MEMBER_SANDBOX_CSP = "default-src 'none'; sandbox; object-src 'none'; base-uri 'none'"
_ZIP_ACTIVE_WEB_EXTENSIONS = frozenset({".html", ".htm", ".xhtml", ".svg", ".svgz", ".xml", ".js", ".mjs", ".cjs"})


def read_zip_member_bytes(
    file_field,
    member_path: str,
    *,
    max_bytes: int | None = None,
    download: bool = False,
) -> dict:
    """Safely read a single member from a ZIP archive with traversal, symlink, and Zip-Bomb checks."""
    norm_path, _, filename = validate_zip_member_path(member_path, allow_dir=False)
    _, max_single_size, _, max_ratio = _zip_limits()
    effective_limit = max_single_size if max_bytes is None else max(1, min(int(max_bytes), max_single_size))

    try:
        with file_field.open("rb") as source:
            sig = source.read(4)
            if sig not in {b"PK\x03\x04", b"PK\x05\x06"}:
                raise ValueError("Invalid ZIP signature")
            source.seek(0)
            with zipfile.ZipFile(source, "r") as archive:
                target_info = None
                for info in archive.infolist():
                    if decode_zip_entry_name(info) == norm_path:
                        target_info = info
                        break
                if target_info is None:
                    raise FileNotFoundError(f"ZIP entry not found: {norm_path}")
                if _is_zip_symlink(target_info):
                    raise ValueError("拒绝访问压缩包内的符号链接。")
                if target_info.is_dir() or norm_path.endswith("/"):
                    raise ValueError("目标条目是目录而非文件。")
                _check_zip_bomb_entry(target_info, max_single_size=effective_limit, max_ratio=max_ratio)

                buf = io.BytesIO()
                total_read = 0
                with archive.open(target_info, "r") as member_stream:
                    while True:
                        chunk = member_stream.read(65536)
                        if not chunk:
                            break
                        total_read += len(chunk)
                        if total_read > effective_limit:
                            raise ValueError("压缩包成员实际解压大小超出安全限制。")
                        buf.write(chunk)
                payload = buf.getvalue()
    except FileNotFoundError:
        raise
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, EOFError, RuntimeError, struct.error) as exc:
        raise ValueError("无法读取压缩包内的目标文件。") from exc

    ext = PurePosixPath(filename).suffix.lower()
    if download:
        content_type = "application/octet-stream"
    elif ext in IMAGE_PREVIEW_FORMATS:
        try:
            content_type = validate_image_stream(io.BytesIO(payload), ext, full_decode=True)
        except ValueError:
            content_type = "application/octet-stream"
    elif ext == ".pdf":
        content_type = "application/pdf" if payload.startswith(b"%PDF-") else "application/octet-stream"
    elif ext in _ZIP_ACTIVE_WEB_EXTENSIONS:
        # Never execute HTML/SVG/XML/JS inline under application origin
        content_type = "text/plain; charset=utf-8"
    elif ext in TEXT_PREVIEW_EXTENSIONS:
        content_type = "text/plain; charset=utf-8"
    else:
        content_type = "application/octet-stream"

    return {
        "path": norm_path,
        "filename": filename,
        "size": len(payload),
        "data": payload,
        "content_type": content_type,
        "headers": {
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": _ZIP_MEMBER_SANDBOX_CSP,
            "Cache-Control": "private, no-store",
        },
    }


def build_zip_member_response(
    file_field,
    member_path: str,
    *,
    download: bool = False,
    max_bytes: int | None = None,
) -> HttpResponse:
    member = read_zip_member_bytes(file_field, member_path, max_bytes=max_bytes, download=download)
    force_attachment = download or member["content_type"] == "application/octet-stream"
    response = HttpResponse(member["data"], content_type=member["content_type"])
    response["Content-Disposition"] = content_disposition_header(force_attachment, member["filename"])
    for key, value in member["headers"].items():
        response[key] = value
    return response


def preflight_zip_extraction(
    file_field,
    *,
    target_folder=None,
    max_depth: int = 20,
    max_path_length: int = 2048,
) -> dict:
    """Validate an entire ZIP archive structure & Zip-Bomb limits BEFORE creating any DB rows."""
    from .folders import clean_name, folder_depth_and_path

    max_entries, max_single_size, max_total_size, max_ratio = _zip_limits()

    if target_folder is not None:
        base_depth, base_rel = folder_depth_and_path(target_folder.parent, target_folder.name)
    else:
        base_depth, base_rel = 0, ""

    try:
        with file_field.open("rb") as source:
            sig = source.read(4)
            if sig not in {b"PK\x03\x04", b"PK\x05\x06"}:
                raise ValueError("文件不是有效的 ZIP 压缩包。")
            source.seek(0)
            with zipfile.ZipFile(source, "r") as archive:
                infos = archive.infolist()
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, RuntimeError) as exc:
        raise ValidationError("压缩包无法解析或已损坏。") from exc

    dir_set: set[tuple[str, ...]] = set()
    files: list[dict] = []
    seen_paths_cf: set[str] = set()
    total_uncompressed = 0

    for info in infos:
        raw_decoded = decode_zip_entry_name(info)
        if not raw_decoded:
            continue
        if _is_zip_symlink(info):
            raise ValidationError("压缩包包含符号链接，已拒绝解包。")
        is_dir = info.is_dir() or raw_decoded.endswith("/")
        try:
            norm_path, dir_parts, filename = validate_zip_member_path(raw_decoded, allow_dir=is_dir)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        cleaned_dirs: list[str] = []
        for seg in dir_parts:
            cleaned_dirs.append(clean_name(seg))
        dir_tuple = tuple(cleaned_dirs)

        for depth_idx in range(1, len(dir_tuple) + 1):
            prefix = dir_tuple[:depth_idx]
            resulting_depth = base_depth + depth_idx
            rel_str = "/".join(prefix)
            full_rel = f"{base_rel}/{rel_str}" if base_rel else rel_str
            if resulting_depth > max_depth or len(full_rel) > max_path_length:
                raise ValidationError(
                    f"解包后的目录层级（最多 {max_depth} 层）或路径长度（最多 {max_path_length} 字符）超出限制。"
                )
            dir_set.add(prefix)

        if is_dir:
            continue

        if any(ord(ch) < 32 for ch in filename) or filename in {".", ".."}:
            raise ValidationError(f"压缩包包含无效文件名：{filename}")

        try:
            _check_zip_bomb_entry(info, max_single_size=max_single_size, max_ratio=max_ratio)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        size = max(0, int(info.file_size or 0))
        total_uncompressed += size
        if len(files) + 1 > max_entries:
            raise ValidationError(f"压缩包内文件数超出限制（最多 {max_entries} 个）。")
        if total_uncompressed > max_total_size:
            raise ValidationError("压缩包解压总大小超出批量上传限制。")

        norm_key = "/".join((*dir_tuple, filename)).casefold()
        if norm_key in seen_paths_cf:
            raise ValidationError(f"压缩包存在大小写冲突或重复路径：{norm_path}")
        seen_paths_cf.add(norm_key)

        files.append(
            {
                "archive_name": info.filename,
                "norm_path": norm_path,
                "rel_dirs": dir_tuple,
                "filename": filename,
                "declared_size": size,
            }
        )

    if not files:
        raise ValidationError("压缩包内没有可导入的文件。")

    ordered_dirs = sorted(dir_set, key=lambda parts: (len(parts), [p.casefold() for p in parts]))
    return {
        "dirs": ordered_dirs,
        "files": files,
        "file_count": len(files),
        "total_uncompressed_size": total_uncompressed,
    }


def extract_zip_to_folder(
    user,
    file_field,
    *,
    group,
    target_folder=None,
    tags: str = "",
    category=None,
    record_type: str = "",
    lifecycle_status: str = "",
    title_prefix: str = "",
    token=None,
    enqueue_index_fn=None,
) -> dict:
    """Atomically extract a ZIP archive into group/target_folder preserving directory tree."""
    from ..models import ArchiveGroup, AuditLog, Folder, Material
    from ..permissions import (
        ROLE_MANAGER,
        can_publish_to_group,
        can_write_folder,
        user_group_role,
    )
    from .folders import MAX_FOLDER_DEPTH, MAX_FOLDER_PATH_LENGTH, get_or_create_folder
    from .material_ops import normalize_tags_value
    from .uploads import create_version, rollback_blob_cleanup

    if not can_publish_to_group(user, group, token=token):
        raise PermissionDenied("你没有权限向该项目组上传或解包资料。")
    if target_folder is not None:
        if target_folder.group_id != group.pk or target_folder.deleted_at is not None:
            raise ValidationError("目标目录不属于当前项目或已删除。")
        if not can_write_folder(user, target_folder, token=token):
            raise PermissionDenied("目标目录已锁定或你没有写入权限。")

    plan = preflight_zip_extraction(
        file_field,
        target_folder=target_folder,
        max_depth=MAX_FOLDER_DEPTH,
        max_path_length=MAX_FOLDER_PATH_LENGTH,
    )
    cleaned_tags = normalize_tags_value(tags) if tags else ""
    final_record_type = record_type or Material.RecordType.MATERIAL
    if final_record_type not in Material.RecordType.values:
        raise ValidationError("无效的资料类型。")
    final_lifecycle = lifecycle_status or (group.default_lifecycle_status or Material.LifecycleStatus.DRAFT)
    if final_lifecycle not in Material.LifecycleStatus.values:
        raise ValidationError("无效的生命周期状态。")

    _, max_single_size, max_total_size, _ = _zip_limits()
    is_manager_or_staff = bool(
        user.is_staff or user.is_superuser or user_group_role(user, group, token=token) == ROLE_MANAGER
    )

    created_folders: list[Folder] = []
    created_materials: list[Material] = []
    created_version_ids: list[int] = []

    with rollback_blob_cleanup(), transaction.atomic():
        ArchiveGroup.objects.select_for_update().get(pk=group.pk)
        locked_target = None
        if target_folder is not None:
            locked_target = (
                Folder.objects.select_for_update()
                .filter(pk=target_folder.pk, group_id=group.pk, deleted_at__isnull=True)
                .first()
            )
            if locked_target is None:
                raise ValidationError("目标目录已删除或不可用。")
            if not can_write_folder(user, locked_target, token=token):
                raise PermissionDenied("目标目录已锁定或你没有写入权限。")

        dir_map: dict[tuple[str, ...], Folder | None] = {(): locked_target}
        for dir_tuple in plan["dirs"]:
            parent_folder = dir_map[dir_tuple[:-1]]
            folder_obj, was_created = get_or_create_folder(group, parent_folder, dir_tuple[-1], user)
            if not was_created and folder_obj.is_locked and not is_manager_or_staff:
                raise PermissionDenied(f"子目录“{folder_obj.name}”已锁定，禁止写入。")
            dir_map[dir_tuple] = folder_obj
            if was_created:
                created_folders.append(folder_obj)

        actual_total_bytes = 0
        with file_field.open("rb") as source:
            source.seek(0)
            with zipfile.ZipFile(source, "r") as archive:
                for entry in plan["files"]:
                    info = archive.getinfo(entry["archive_name"])
                    buf = io.BytesIO()
                    entry_bytes = 0
                    with archive.open(info, "r") as member_stream:
                        while True:
                            chunk = member_stream.read(65536)
                            if not chunk:
                                break
                            entry_bytes += len(chunk)
                            actual_total_bytes += len(chunk)
                            if entry_bytes > max_single_size or actual_total_bytes > max_total_size:
                                raise ValidationError("压缩包实际解压大小超出安全限制。")
                            buf.write(chunk)
                    raw_payload = buf.getvalue()
                    dest_folder = dir_map[entry["rel_dirs"]]
                    if dest_folder is not None and dest_folder.is_locked and not is_manager_or_staff:
                        raise PermissionDenied(f"目录“{dest_folder.name}”已锁定，禁止写入。")
                    filename = entry["filename"]
                    base_title = Path(filename).stem[:220] or filename[:220]
                    mat_title = f"{title_prefix}{base_title}"[:255] if title_prefix else base_title[:255]
                    mat = Material.objects.create(
                        title=mat_title,
                        folder=dest_folder,
                        category=category,
                        tags=cleaned_tags,
                        record_type=final_record_type,
                        lifecycle_status=final_lifecycle,
                        uploaded_by=user,
                    )
                    mat.groups.add(group)
                    uploaded = SimpleUploadedFile(filename, raw_payload, content_type="application/octet-stream")
                    ver = create_version(material=mat, uploaded_file=uploaded, user=user, version_number=1)
                    mat.current_version = ver
                    mat.save(update_fields=["current_version"])
                    created_materials.append(mat)
                    created_version_ids.append(ver.pk)

        AuditLog.objects.create(
            actor=user,
            action="material.zip.extract",
            object_type="Folder" if locked_target else "ArchiveGroup",
            object_id=str(locked_target.pk if locked_target else group.pk),
            details={
                "group_id": group.pk,
                "folder_id": locked_target.pk if locked_target else None,
                "created_folders": len(created_folders),
                "created_materials": len(created_materials),
                "material_ids": [m.pk for m in created_materials],
            },
        )
        if created_materials and enqueue_index_fn is not None:
            mids = [m.pk for m in created_materials]
            vids = list(created_version_ids)
            transaction.on_commit(lambda m=mids, v=vids, fn=enqueue_index_fn: fn(m, version_ids=v))

    return {
        "created_folders": created_folders,
        "created_materials": created_materials,
        "version_ids": created_version_ids,
        "file_count": len(created_materials),
        "total_bytes": actual_total_bytes,
    }


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _max_image_pixels() -> int:
    try:
        limit = int(getattr(settings, "MAX_IMAGE_PIXELS", MAX_IMAGE_PIXELS))
    except (TypeError, ValueError):
        limit = MAX_IMAGE_PIXELS
    return max(1, limit)


def _check_image_pixel_limit(image, max_pixels: int) -> None:
    width, height = image.size
    if width <= 0 or height <= 0 or width * height > max_pixels:
        raise ValueError("Image dimensions exceed safety limit")


def validate_image_stream(stream, extension: str, *, full_decode: bool = True) -> str:
    ext = (extension or "").lower()
    spec = IMAGE_PREVIEW_FORMATS.get(ext)
    if spec is None:
        raise ValueError("Unsupported image format")
    expected_format, mime_type = spec
    max_pixels = _max_image_pixels()

    stream.seek(0)
    signature = stream.read(12)
    stream.seek(0)

    if ext == ".png":
        if signature[:8] != b"\x89PNG\r\n\x1a\n":
            raise ValueError("File signature does not match PNG")
    elif ext in {".jpg", ".jpeg"}:
        if signature[:3] != b"\xff\xd8\xff":
            raise ValueError("File signature does not match JPEG")
    elif ext == ".webp":
        if len(signature) < 12 or signature[:4] != b"RIFF" or signature[8:12] != b"WEBP":
            raise ValueError("File signature does not match WEBP")
    elif ext == ".gif":
        if signature[:6] not in {b"GIF87a", b"GIF89a"}:
            raise ValueError("File signature does not match GIF")
    elif ext in {".tif", ".tiff"}:
        if signature[:4] not in {b"II*\x00", b"MM\x00*"}:
            raise ValueError("File signature does not match TIFF")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(stream) as image:
                if image.format != expected_format:
                    raise ValueError("Image format mismatch")
                _check_image_pixel_limit(image, max_pixels)
                if full_decode:
                    image.verify()
            if full_decode:
                stream.seek(0)
                ImageFile.LOAD_TRUNCATED_IMAGES = False
                with Image.open(stream) as image_decoded:
                    if image_decoded.format != expected_format:
                        raise ValueError("Image format mismatch")
                    _check_image_pixel_limit(image_decoded, max_pixels)
                    image_decoded.load()
    except (
        OSError,
        ValueError,
        SyntaxError,
        EOFError,
        zlib.error,
        struct.error,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as exc:
        raise ValueError("Invalid image payload") from exc

    stream.seek(0)
    return mime_type


def render_image_thumbnail(file_field, extension: str, *, sha256: str = "", max_size=(480, 300)):
    """Generate and cache a metadata-stripped, EXIF-oriented thumbnail for an image version."""
    ext = (extension or "").lower()
    if ext not in IMAGE_PREVIEW_FORMATS or not file_field:
        raise ValueError("Unsupported thumbnail format")

    norm_sha = (sha256 or "").strip().lower()
    valid_sha = norm_sha if _SHA256_HEX_RE.fullmatch(norm_sha) else ""
    thumb_w = max(1, int(max_size[0]))
    thumb_h = max(1, int(max_size[1]))
    thumb_dir = None
    if valid_sha:
        thumb_dir = Path(settings.MEDIA_ROOT) / "thumbnails" / valid_sha[:2]
        for thumb_ext, ctype in (("png", "image/png"), ("jpg", "image/jpeg")):
            candidate = thumb_dir / f"{valid_sha}_{thumb_w}x{thumb_h}.{thumb_ext}"
            try:
                if candidate.is_file():
                    return candidate.read_bytes(), ctype
            except OSError:
                pass

    with file_field.open("rb") as source:
        validate_image_stream(source, ext, full_decode=False)
        source.seek(0)
        max_pixels = _max_image_pixels()
        try:
            ImageFile.LOAD_TRUNCATED_IMAGES = False
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(source) as img:
                    _check_image_pixel_limit(img, max_pixels)
                    img = ImageOps.exif_transpose(img)
                    _check_image_pixel_limit(img, max_pixels)
                    has_alpha = img.mode in {"RGBA", "LA"} or (img.mode == "P" and "transparency" in img.info)
                    if img.mode.startswith("I;16"):
                        img = img.point(lambda val: val * (1.0 / 256.0)).convert("RGB")
                    elif has_alpha:
                        img = img.convert("RGBA")
                    elif img.mode != "RGB":
                        img = img.convert("RGB")
                    img.thumbnail(max_size, Image.Resampling.LANCZOS)
                    buf = io.BytesIO()
                    if has_alpha:
                        img.save(buf, format="PNG", optimize=True)
                        content_type = "image/png"
                        thumb_ext = "png"
                    else:
                        img.save(buf, format="JPEG", quality=82, optimize=True)
                        content_type = "image/jpeg"
                        thumb_ext = "jpg"
                    payload = buf.getvalue()
        except (
            OSError,
            ValueError,
            SyntaxError,
            EOFError,
            zlib.error,
            struct.error,
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
        ) as exc:
            raise ValueError("Invalid image payload") from exc

    if thumb_dir is not None:
        tmp_path = None
        try:
            thumb_dir.mkdir(parents=True, exist_ok=True)
            target_path = thumb_dir / f"{valid_sha}_{thumb_w}x{thumb_h}.{thumb_ext}"
            with tempfile.NamedTemporaryFile(
                dir=thumb_dir,
                prefix=f".{valid_sha}_",
                suffix=f".{thumb_ext}.tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(payload)
                tmp_file.flush()
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, target_path)
            tmp_path = None
        except OSError:
            pass
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
    return payload, content_type


def check_preview_rate_limit(user_id) -> None:
    limit = int(getattr(settings, "PREVIEW_RATE_LIMIT", 120))
    window = int(getattr(settings, "PREVIEW_RATE_WINDOW_SECONDS", 60))
    if limit <= 0 or window <= 0 or not user_id:
        return
    bucket = int(time.time() // window)
    key = f"preview_rl:{user_id}:{bucket}"
    count = None
    try:
        if cache.add(key, 1, timeout=window):
            count = 1
        else:
            try:
                count = cache.incr(key)
            except ValueError:
                cache.set(key, 1, timeout=window)
                count = 1
    except Exception:
        return
    if count is not None and count > limit:
        raise PreviewRateLimitError("预览请求过于频繁，请稍后再试。")


def decode_text_bytes(raw: bytes, *, truncated: bool = False) -> str:
    """Decode text bytes preferring UTF-8 (with optional BOM) and falling back to GB18030 for legacy CJK files."""
    if not raw:
        return ""
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding).replace("\x00", "")
        except UnicodeDecodeError as exc:
            if truncated and exc.start >= max(0, len(raw) - 3) and exc.end == len(raw):
                try:
                    return raw[: exc.start].decode(encoding).replace("\x00", "")
                except UnicodeDecodeError:
                    continue
    return raw.decode("utf-8", errors="replace").replace("\x00", "")


def read_bounded_text(file_field, max_bytes: int | None = None) -> tuple[str, bool, int]:
    limit = max(
        1, int(max_bytes if max_bytes is not None else getattr(settings, "PREVIEW_TEXT_MAX_BYTES", 2 * 1024 * 1024))
    )
    total_size = None
    try:
        total_size = int(file_field.size)
    except (OSError, ValueError, TypeError, AttributeError):
        total_size = None

    with file_field.open("rb") as source:
        raw = source.read(limit + 1)

    truncated = len(raw) > limit
    if truncated:
        raw = raw[:limit]
    text = decode_text_bytes(raw, truncated=truncated)
    if total_size is None:
        total_size = len(raw)
    return text, truncated, total_size


def inspect_tiff_pages(file_field, *, sha256: str = "") -> dict:
    """Inspect multi-page TIFF frame count safely without rendering every page."""
    _ = sha256
    max_pages = max(1, int(getattr(settings, "PREVIEW_TIFF_MAX_PAGES", TIFF_MAX_PAGES)))
    max_pixels = _max_image_pixels()
    with file_field.open("rb") as source:
        validate_image_stream(source, ".tiff", full_decode=False)
        source.seek(0)
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(source) as img:
                _check_image_pixel_limit(img, max_pixels)
                n_frames = max(1, int(getattr(img, "n_frames", 1) or 1))
    return {
        "page_count": min(n_frames, max_pages),
        "total_pages": n_frames,
        "truncated": n_frames > max_pages,
        "max_pages": max_pages,
    }


def render_tiff_page_png(file_field, page_index: int = 1, *, sha256: str = "") -> bytes:
    """Render and cache a single 1-based page of a TIFF file as PNG bytes."""
    max_pages = max(1, int(getattr(settings, "PREVIEW_TIFF_MAX_PAGES", TIFF_MAX_PAGES)))
    page_num = max(1, int(page_index or 1))
    if page_num > max_pages:
        raise ValueError("TIFF page index exceeds limit")

    norm_sha = (sha256 or "").strip().lower()
    valid_sha = norm_sha if _SHA256_HEX_RE.fullmatch(norm_sha) else ""
    cache_dir = None
    if valid_sha:
        cache_dir = Path(settings.MEDIA_ROOT) / "tiff_pages" / valid_sha[:2]
        cached = cache_dir / f"{valid_sha}_p{page_num}.png"
        try:
            if cached.is_file():
                return cached.read_bytes()
        except OSError:
            pass

    max_pixels = _max_image_pixels()
    with file_field.open("rb") as source:
        validate_image_stream(source, ".tiff", full_decode=False)
        source.seek(0)
        try:
            ImageFile.LOAD_TRUNCATED_IMAGES = False
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(source) as img:
                    n_frames = max(1, int(getattr(img, "n_frames", 1) or 1))
                    if page_num > n_frames:
                        raise ValueError("TIFF page out of range")
                    img.seek(page_num - 1)
                    _check_image_pixel_limit(img, max_pixels)
                    frame = ImageOps.exif_transpose(img)
                    _check_image_pixel_limit(frame, max_pixels)
                    if frame.mode.startswith("I;16"):
                        frame = frame.point(lambda val: val * (1.0 / 256.0)).convert("RGB")
                    elif frame.mode in {"RGBA", "LA"} or (frame.mode == "P" and "transparency" in frame.info):
                        frame = frame.convert("RGBA")
                    elif frame.mode != "RGB":
                        frame = frame.convert("RGB")
                    buf = io.BytesIO()
                    frame.save(buf, format="PNG", optimize=True)
                    payload = buf.getvalue()
        except (
            OSError,
            ValueError,
            SyntaxError,
            EOFError,
            zlib.error,
            struct.error,
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
        ) as exc:
            raise ValueError("Invalid TIFF page payload") from exc

    if cache_dir is not None:
        tmp_path = None
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            target_path = cache_dir / f"{valid_sha}_p{page_num}.png"
            with tempfile.NamedTemporaryFile(
                dir=cache_dir,
                prefix=f".{valid_sha}_p{page_num}_",
                suffix=".png.tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(payload)
                tmp_file.flush()
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, target_path)
            tmp_path = None
        except OSError:
            pass
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
    return payload


def validate_media_stream(stream, extension: str) -> str:
    """Validate basic container magic bytes for audio/video preview streams."""
    ext = (extension or "").lower()
    mime_type = MEDIA_PREVIEW_MIME_TYPES.get(ext)
    if not mime_type:
        raise ValueError("Unsupported media format")
    stream.seek(0)
    sig = stream.read(16)
    stream.seek(0)
    if not sig:
        raise ValueError("Empty media payload")
    sig_lower = sig.lstrip().lower()
    if sig_lower.startswith((b"<html", b"<!doctype", b"<script", b"<svg", b"<?xml")):
        raise ValueError("Invalid media signature")
    if ext in {".mp4", ".m4a", ".mov"}:
        if len(sig) < 8 or sig[4:8] not in {b"ftyp", b"moov", b"mdat", b"wide", b"free"}:
            raise ValueError("File signature does not match MP4/MOV/M4A")
    elif ext == ".webm":
        if not sig.startswith(b"\x1a\x45\xdf\xa3"):
            raise ValueError("File signature does not match WebM")
    elif ext == ".wav":
        if len(sig) < 12 or sig[:4] != b"RIFF" or sig[8:12] != b"WAVE":
            raise ValueError("File signature does not match WAV")
    elif ext == ".ogg":
        if not sig.startswith(b"OggS"):
            raise ValueError("File signature does not match OGG")
    elif ext == ".flac":
        if not sig.startswith(b"fLaC"):
            raise ValueError("File signature does not match FLAC")
    elif ext == ".mp3":
        if not (sig.startswith(b"ID3") or (len(sig) >= 2 and sig[0] == 0xFF and (sig[1] & 0xE0) == 0xE0)):
            raise ValueError("File signature does not match MP3")
    return mime_type


_FENCE_START_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
_INLINE_CODE_RE = re.compile(r"(`+)([^`]|[^`].*?[^`])\1", re.S)
_DISPLAY_DOLLAR_RE = re.compile(r"\$\$(.+?)\$\$", re.S)
_DISPLAY_BRACKET_RE = re.compile(r"\\\[(.+?)\\\]", re.S)
_INLINE_DOLLAR_RE = re.compile(r"(?<![\\$\w])\$(?!\s)([^\n$]+?)(?<!\s)(?<!\\)\$(?![\w$])")
_INLINE_PAREN_RE = re.compile(r"\\\((.+?)\\\)")


def _extract_fenced_blocks_and_math(text: str, *, token: str) -> tuple[str, list[str], list[tuple[bool, str]]]:
    """Protect fenced code blocks (extracting mermaid blocks) and inline/display TeX math outside code."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out_chunks: list[str] = []
    mermaid_blocks: list[str] = []
    text_buf: list[str] = []

    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_is_mermaid = False
    fence_lines: list[str] = []

    def _flush_text_buf() -> None:
        if text_buf:
            out_chunks.append("\n".join(text_buf))
            text_buf.clear()

    for line in lines:
        if not in_fence:
            m = _FENCE_START_RE.match(line)
            if m:
                ticks, info = m.groups()
                info_lang = (info.strip().split() or [""])[0].lower()
                # Backtick info strings cannot contain backticks per CommonMark
                if ticks[0] == "`" and "`" in info:
                    text_buf.append(line)
                    continue
                in_fence = True
                fence_char = ticks[0]
                fence_len = len(ticks)
                fence_is_mermaid = info_lang == "mermaid"
                fence_lines = [] if fence_is_mermaid else [line]
                if fence_is_mermaid:
                    _flush_text_buf()
                continue
            text_buf.append(line)
        else:
            stripped = line.strip()
            is_closing = (
                len(stripped) >= fence_len and set(stripped) == {fence_char} and (len(line) - len(line.lstrip())) <= 3
            )
            if is_closing:
                if fence_is_mermaid:
                    idx = len(mermaid_blocks)
                    mermaid_blocks.append("\n".join(fence_lines).strip())
                    out_chunks.append(f"\n\n@@TI_MERMAID_{token}_{idx}@@\n\n")
                else:
                    fence_lines.append(line)
                    text_buf.extend(fence_lines)
                in_fence = False
                fence_is_mermaid = False
                fence_lines = []
            else:
                fence_lines.append(line)

    if in_fence:
        if fence_is_mermaid:
            idx = len(mermaid_blocks)
            mermaid_blocks.append("\n".join(fence_lines).strip())
            out_chunks.append(f"\n\n@@TI_MERMAID_{token}_{idx}@@\n\n")
        else:
            text_buf.extend(fence_lines)
    _flush_text_buf()

    math_items: list[tuple[bool, str]] = []
    # Now scan non-code-fence segments? Wait: non-mermaid fenced blocks were kept in text_buf,
    # so protect all fenced code blocks & inline code spans while extracting math!
    combined = "\n".join(out_chunks)
    code_placeholders: list[str] = []

    def _mask_code(segment: str) -> str:
        # Mask fenced code blocks first, then inline code spans
        def _keep_fence(match):
            idx = len(code_placeholders)
            code_placeholders.append(match.group(0))
            return f"@@TI_CODE_{token}_{idx}@@"

        def _keep_inline(match):
            idx = len(code_placeholders)
            code_placeholders.append(match.group(0))
            return f"@@TI_CODE_{token}_{idx}@@"

        masked = re.sub(r"(?m)^[ \t]{0,3}(`{3,}|~{3,})[^\n]*\n[\s\S]*?^[ \t]{0,3}\1[ \t]*$", _keep_fence, segment)
        masked = _INLINE_CODE_RE.sub(_keep_inline, masked)
        return masked

    masked = _mask_code(combined)

    def _add_math(is_display: bool, tex: str) -> str:
        cleaned_tex = tex.strip()
        if not cleaned_tex:
            return ""
        idx = len(math_items)
        math_items.append((is_display, cleaned_tex))
        return f"@@TI_MATH_{token}_{idx}@@"

    masked = _DISPLAY_DOLLAR_RE.sub(lambda m: _add_math(True, m.group(1)), masked)
    masked = _DISPLAY_BRACKET_RE.sub(lambda m: _add_math(True, m.group(1)), masked)
    masked = _INLINE_DOLLAR_RE.sub(lambda m: _add_math(False, m.group(1)), masked)
    masked = _INLINE_PAREN_RE.sub(lambda m: _add_math(False, m.group(1)), masked)

    for idx, original_code in enumerate(code_placeholders):
        masked = masked.replace(f"@@TI_CODE_{token}_{idx}@@", original_code)

    return masked, mermaid_blocks, math_items


def extract_markdown_mermaid_blocks(text: str) -> list[str]:
    """Return ordered list of Mermaid diagram sources from fenced ```mermaid blocks in Markdown."""
    token = secrets.token_hex(8)
    _, mermaid_blocks, _ = _extract_fenced_blocks_and_math(text or "", token=token)
    return mermaid_blocks


def extract_version_mermaid_blocks(version) -> list[str]:
    """Extract ordered Mermaid diagram sources from a Markdown or Jupyter Notebook version."""
    if not version or not getattr(version, "original_file", None):
        return []
    ext = (getattr(version, "extension", "") or "").lower()
    raw_text, _, _ = read_bounded_text(version.original_file)
    if ext in MARKDOWN_PREVIEW_EXTENSIONS:
        return extract_markdown_mermaid_blocks(raw_text)
    if ext in IPYNB_PREVIEW_EXTENSIONS:
        try:
            nb = json.loads(raw_text)
        except (json.JSONDecodeError, ValueError):
            return []
        cells = nb.get("cells") if isinstance(nb, dict) else None
        if not isinstance(cells, list):
            return []
        blocks: list[str] = []
        for cell in cells[:PREVIEW_IPYNB_MAX_CELLS]:
            if not isinstance(cell, dict) or cell.get("cell_type") != "markdown":
                continue
            src = cell.get("source")
            cell_text = "".join(str(x) for x in src) if isinstance(src, list) else str(src or "")
            blocks.extend(extract_markdown_mermaid_blocks(cell_text))
        return blocks
    return []


def render_markdown_preview(
    text: str,
    *,
    diagram_frame_url: str = "",
    version_id: int | None = None,
    mermaid_offset: int = 0,
) -> dict:
    """Render Markdown safely via nh3 while preserving KaTeX math and sandboxed Mermaid iframes."""
    token = secrets.token_hex(10)
    prepared, mermaid_blocks, math_items = _extract_fenced_blocks_and_math(text or "", token=token)
    raw_html = markdown.markdown(prepared, extensions=["fenced_code", "tables", "sane_lists"])
    cleaned = nh3.clean(
        raw_html,
        tags=_SAFE_MD_TAGS,
        clean_content_tags=_SAFE_MD_CLEAN_CONTENT_TAGS,
        attributes=_SAFE_MD_ATTRIBUTES,
        url_schemes=_SAFE_MD_URL_SCHEMES,
        link_rel="noopener noreferrer",
        strip_comments=True,
    )

    for idx, (is_display, raw_tex) in enumerate(math_items):
        esc_tex = _html.escape(raw_tex, quote=True)
        if is_display:
            node = (
                f'<div class="math-display" data-katex="display" data-tex="{esc_tex}"><code>$${esc_tex}$$</code></div>'
            )
            cleaned = cleaned.replace(f"<p>@@TI_MATH_{token}_{idx}@@</p>", node)
        else:
            node = f'<code class="math-inline" data-katex="inline" data-tex="{esc_tex}">${esc_tex}$</code>'
        cleaned = cleaned.replace(f"@@TI_MATH_{token}_{idx}@@", node)

    for local_idx, m_src in enumerate(mermaid_blocks):
        global_idx = mermaid_offset + local_idx
        esc_src = _html.escape(m_src, quote=True)
        if diagram_frame_url:
            params = {"idx": global_idx}
            if version_id:
                params["version_id"] = version_id
            frame_src = _html.escape(f"{diagram_frame_url}?{urlencode(params)}", quote=True)
            diagram_html = (
                '<figure class="mermaid-diagram-figure" data-mermaid-figure>'
                f'<iframe class="mermaid-diagram-frame" sandbox="allow-scripts" src="{frame_src}" '
                f'title="Mermaid 图表 #{global_idx + 1}" loading="lazy"></iframe>'
                f'<noscript><pre class="mermaid-fallback-code"><code>{esc_src}</code></pre></noscript>'
                f'<details class="mermaid-source-details"><summary>查看 Mermaid 源码</summary><pre><code>{esc_src}</code></pre></details>'
                "</figure>"
            )
        else:
            diagram_html = f'<pre class="mermaid-fallback-code"><code class="language-mermaid">{esc_src}</code></pre>'
        marker = f"@@TI_MERMAID_{token}_{local_idx}@@"
        cleaned = cleaned.replace(f"<p>{marker}</p>", diagram_html)
        cleaned = cleaned.replace(marker, diagram_html)

    return {
        "html": mark_safe(cleaned),
        "has_math": bool(math_items),
        "mermaid_count": len(mermaid_blocks),
    }


def render_safe_markdown(text: str) -> str:
    return render_markdown_preview(text)["html"]


_PLAIN_NO_HIGHLIGHT_EXTS = frozenset({".txt", ".log", ".env", ".gitignore", ".csv", ".tsv", ".html", ".htm"})
_PYGMENTS_MAX_BYTES = 512 * 1024


def highlight_code_lines(text: str, *, extension: str = "", filename: str = "") -> list[str] | None:
    """Return per-line Pygments HTML spans using CSS classes (zero inline styles), or None to fall back."""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = normalized.split("\n")
    if (
        len(raw_lines) > PREVIEW_CODE_MAX_LINES
        or len(normalized.encode("utf-8", errors="ignore")) > _PYGMENTS_MAX_BYTES
    ):
        return None
    ext = (extension or "").lower()
    if ext in _PLAIN_NO_HIGHLIGHT_EXTS:
        return None

    lexer = None
    probe_name = filename or (f"source{ext}" if ext else "")
    if probe_name:
        try:
            lexer = get_lexer_for_filename(probe_name, stripnl=False, ensurenl=False)
        except ClassNotFound:
            lexer = None
    if lexer is None and ext:
        alias = ext.lstrip(".")
        try:
            lexer = get_lexer_by_name(alias, stripnl=False, ensurenl=False)
        except ClassNotFound:
            lexer = None
    if lexer is None:
        return None

    lines_parts: list[list[tuple[str, str]]] = [[]]
    for ttype, value in lexer.get_tokens(normalized):
        t = ttype
        while t not in STANDARD_TYPES and t.parent is not None:
            t = t.parent
        cls = STANDARD_TYPES.get(t, "")
        segments = value.split("\n")
        for seg_idx, seg in enumerate(segments):
            if seg_idx > 0:
                lines_parts.append([])
            if seg:
                current = lines_parts[-1]
                if current and current[-1][0] == cls:
                    current[-1] = (cls, current[-1][1] + seg)
                else:
                    current.append((cls, seg))

    rendered: list[str] = []
    for parts in lines_parts:
        buf = []
        for cls, chunk in parts:
            esc = _html.escape(chunk, quote=False)
            if cls:
                buf.append(f'<span class="{cls}">{esc}</span>')
            else:
                buf.append(esc)
        rendered.append(mark_safe("".join(buf)))

    # Ensure exact 1:1 line count parity with raw_lines
    if len(rendered) > len(raw_lines):
        rendered = rendered[: len(raw_lines)]
    elif len(rendered) < len(raw_lines):
        rendered.extend(mark_safe(_html.escape(line, quote=False)) for line in raw_lines[len(rendered) :])
    return rendered


def parse_bounded_csv(
    text: str,
    max_rows: int | None = None,
    max_cols: int | None = None,
    *,
    delimiter: str = ",",
) -> dict:
    row_limit = max(1, int(max_rows if max_rows is not None else getattr(settings, "PREVIEW_CSV_MAX_ROWS", 500)))
    col_limit = max(1, int(max_cols if max_cols is not None else getattr(settings, "PREVIEW_CSV_MAX_COLS", 100)))

    cleaned_text = (text or "").replace("\x00", "")
    parsed_rows = []
    rows_truncated = False
    cols_truncated = False

    try:
        reader = csv.reader(io.StringIO(cleaned_text, newline=""), delimiter=delimiter)
        for idx, row in enumerate(reader):
            if idx == 0:
                if len(row) > col_limit:
                    cols_truncated = True
                parsed_rows.append(row[:col_limit])
                continue
            if len(parsed_rows) > row_limit:
                rows_truncated = True
                break
            if len(row) > col_limit:
                cols_truncated = True
            parsed_rows.append(row[:col_limit])
    except csv.Error:
        parsed_rows = []
        rows_truncated = False
        cols_truncated = False
        for idx, line in enumerate(cleaned_text.splitlines()):
            cells = line.split(delimiter)
            if idx > 0 and len(parsed_rows) > row_limit:
                rows_truncated = True
                break
            if len(cells) > col_limit:
                cols_truncated = True
            parsed_rows.append(cells[:col_limit])

    if not parsed_rows:
        return {
            "headers": [],
            "rows": [],
            "rows_truncated": False,
            "cols_truncated": False,
            "col_count": 0,
            "max_rows": row_limit,
            "max_cols": col_limit,
        }

    headers = parsed_rows[0]
    data_rows = parsed_rows[1:]
    col_count = min(col_limit, max(len(r) for r in parsed_rows))
    if len(headers) < col_count:
        headers = headers + [""] * (col_count - len(headers))
    aligned_rows = [row + [""] * (col_count - len(row)) if len(row) < col_count else row for row in data_rows]

    return {
        "headers": headers,
        "rows": aligned_rows,
        "rows_truncated": rows_truncated,
        "cols_truncated": cols_truncated,
        "col_count": col_count,
        "max_rows": row_limit,
        "max_cols": col_limit,
    }


def paginate_table_rows(table_data: dict, *, page: int = 1, page_size: int = PREVIEW_TABLE_PAGE_SIZE) -> dict:
    """Slice bounded table rows into pages when row count exceeds page_size."""
    rows = table_data.get("rows") or []
    total_rows = len(rows)
    size = max(1, int(page_size))
    num_pages = max(1, (total_rows + size - 1) // size)
    cur_page = max(1, min(num_pages, int(page or 1)))
    start = (cur_page - 1) * size
    end = start + size
    return {
        **table_data,
        "rows": rows[start:end],
        "total_rows": total_rows,
        "page": cur_page,
        "num_pages": num_pages,
        "page_size": size,
        "has_prev": cur_page > 1,
        "has_next": cur_page < num_pages,
        "prev_page": cur_page - 1,
        "next_page": cur_page + 1,
        "page_range": list(range(1, num_pages + 1)),
    }


def _format_xlsx_cell(val) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"
    if isinstance(val, (_dt.datetime, _dt.date, _dt.time)):
        return val.isoformat()
    return str(val).replace("\x00", "")


def parse_bounded_xlsx(
    file_field,
    *,
    sheet_index: int = 0,
    page: int = 1,
    max_rows: int | None = None,
    max_cols: int | None = None,
    max_sheets: int | None = None,
) -> dict:
    """Parse an .xlsx workbook safely in read_only mode with strict sheet/row/col/zip-bomb bounds."""
    import openpyxl

    row_limit = max(1, int(max_rows if max_rows is not None else getattr(settings, "PREVIEW_CSV_MAX_ROWS", 500)))
    col_limit = max(1, int(max_cols if max_cols is not None else getattr(settings, "PREVIEW_CSV_MAX_COLS", 100)))
    sheet_limit = max(
        1,
        int(
            max_sheets
            if max_sheets is not None
            else getattr(settings, "PREVIEW_XLSX_MAX_SHEETS", PREVIEW_XLSX_MAX_SHEETS)
        ),
    )
    _, max_single_size, max_total_size, max_ratio = _zip_limits()

    with file_field.open("rb") as source:
        sig = source.read(4)
        if sig != b"PK\x03\x04":
            raise ValueError("Invalid XLSX signature")
        source.seek(0)
        with zipfile.ZipFile(source, "r") as zf:
            infos = zf.infolist()
            if len(infos) > 5000:
                raise ValueError("XLSX archive entry count exceeds limit")
            total_uncomp = sum(max(0, int(i.file_size or 0)) for i in infos)
            total_comp = sum(max(0, int(i.compress_size or 0)) for i in infos)
            if total_uncomp > max_total_size:
                raise ValueError("XLSX uncompressed size exceeds limit")
            for info in infos:
                _check_zip_bomb_entry(info, max_single_size=max_single_size, max_ratio=max_ratio)
            if total_uncomp > 64 * 1024 and total_comp > 0 and (total_uncomp / total_comp) > max_ratio:
                raise ValueError("XLSX compression ratio exceeds limit")

        source.seek(0)
        wb = openpyxl.load_workbook(source, read_only=True, data_only=True)
        try:
            all_names = list(wb.sheetnames)
            sheets_truncated = len(all_names) > sheet_limit
            selected_names = all_names[:sheet_limit]
            sheets: list[dict] = []
            for idx, name in enumerate(selected_names):
                ws = wb[name]
                raw_rows: list[list[str]] = []
                rows_truncated = False
                cols_truncated = False
                for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                    if r_idx == 0:
                        if len(row) > col_limit:
                            cols_truncated = True
                        raw_rows.append([_format_xlsx_cell(c) for c in row[:col_limit]])
                        continue
                    if len(raw_rows) > row_limit:
                        rows_truncated = True
                        break
                    if len(row) > col_limit:
                        cols_truncated = True
                    raw_rows.append([_format_xlsx_cell(c) for c in row[:col_limit]])

                # Trim trailing empty columns if any? Keep consistent col_count across rows
                if not raw_rows:
                    sheet_payload = {
                        "index": idx,
                        "title": name,
                        "headers": [],
                        "rows": [],
                        "total_rows": 0,
                        "col_count": 0,
                        "rows_truncated": False,
                        "cols_truncated": False,
                    }
                else:
                    col_count = min(col_limit, max(len(r) for r in raw_rows))
                    headers = raw_rows[0]
                    if len(headers) < col_count:
                        headers = headers + [""] * (col_count - len(headers))
                    data_rows = [r + [""] * (col_count - len(r)) if len(r) < col_count else r for r in raw_rows[1:]]
                    sheet_payload = {
                        "index": idx,
                        "title": name,
                        "headers": headers,
                        "rows": data_rows,
                        "total_rows": len(data_rows),
                        "col_count": col_count,
                        "rows_truncated": rows_truncated,
                        "cols_truncated": cols_truncated,
                    }
                sheets.append(sheet_payload)
        finally:
            wb.close()

    if not sheets:
        return {
            "sheets": [],
            "active_sheet": 0,
            "sheet_count": 0,
            "total_sheets": 0,
            "sheets_truncated": False,
            "max_rows": row_limit,
            "max_cols": col_limit,
            "max_sheets": sheet_limit,
        }

    active_idx = max(0, min(len(sheets) - 1, int(sheet_index or 0)))
    # Paginate active sheet; keep other sheets bounded for instant JS tab switching
    paginated_sheets: list[dict] = []
    for s in sheets:
        if s["index"] == active_idx:
            paginated = paginate_table_rows(s, page=page, page_size=PREVIEW_TABLE_PAGE_SIZE)
        else:
            paginated = paginate_table_rows(s, page=1, page_size=PREVIEW_TABLE_PAGE_SIZE)
        paginated_sheets.append(paginated)

    return {
        "sheets": paginated_sheets,
        "active_sheet": active_idx,
        "sheet_count": len(paginated_sheets),
        "total_sheets": len(all_names),
        "sheets_truncated": sheets_truncated,
        "max_rows": row_limit,
        "max_cols": col_limit,
        "max_sheets": sheet_limit,
        "active_payload": paginated_sheets[active_idx],
    }


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _sanitize_ipynb_html(raw_html: str) -> str:
    cleaned = nh3.clean(
        raw_html or "",
        tags=_SAFE_MD_TAGS,
        clean_content_tags=_SAFE_MD_CLEAN_CONTENT_TAGS,
        attributes=_SAFE_MD_ATTRIBUTES,
        url_schemes=_SAFE_MD_URL_SCHEMES,
        link_rel="noopener noreferrer",
        strip_comments=True,
    )
    return mark_safe(cleaned)


def _validate_ipynb_image_b64(raw_b64, expected_sig: bytes, mime: str) -> str | None:
    if isinstance(raw_b64, list):
        raw_b64 = "".join(str(x) for x in raw_b64)
    if not isinstance(raw_b64, str) or not raw_b64.strip():
        return None
    compact = "".join(raw_b64.split())
    if len(compact) > (PREVIEW_IPYNB_MAX_IMAGE_BYTES * 4) // 3 + 16:
        return None
    try:
        decoded = base64.b64decode(compact, validate=True)
    except (ValueError, TypeError):
        return None
    if len(decoded) > PREVIEW_IPYNB_MAX_IMAGE_BYTES or not decoded.startswith(expected_sig):
        return None
    clean_b64 = base64.b64encode(decoded).decode("ascii")
    return f"data:{mime};base64,{clean_b64}"


def parse_bounded_ipynb(
    raw_text: str,
    *,
    diagram_frame_url: str = "",
    version_id: int | None = None,
) -> dict:
    """Parse a Jupyter Notebook (.ipynb) safely with sanitized Markdown, Pygments code, and bounded outputs."""
    data = json.loads(raw_text)
    if not isinstance(data, dict) or not isinstance(data.get("cells"), list):
        raise ValueError("Invalid Jupyter Notebook structure")

    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    kernelspec = meta.get("kernelspec") if isinstance(meta.get("kernelspec"), dict) else {}
    lang_info = meta.get("language_info") if isinstance(meta.get("language_info"), dict) else {}
    language = str(kernelspec.get("language") or lang_info.get("name") or "python").strip().lower() or "python"
    lang_ext = {
        "python": ".py",
        "r": ".r",
        "julia": ".jl",
        "javascript": ".js",
        "typescript": ".ts",
        "bash": ".sh",
        "sh": ".sh",
        "sql": ".sql",
        "c++": ".cpp",
        "c": ".c",
        "rust": ".rs",
        "go": ".go",
    }.get(language, f".{language}" if language.isalnum() else ".py")

    raw_cells = data["cells"]
    cells_truncated = len(raw_cells) > PREVIEW_IPYNB_MAX_CELLS
    cells: list[dict] = []
    mermaid_offset = 0

    for idx, cell in enumerate(raw_cells[:PREVIEW_IPYNB_MAX_CELLS]):
        if not isinstance(cell, dict):
            continue
        cell_type = str(cell.get("cell_type") or "raw").strip().lower()
        src_raw = cell.get("source")
        source_text = ("".join(str(x) for x in src_raw) if isinstance(src_raw, list) else str(src_raw or "")).replace(
            "\x00", ""
        )

        if cell_type == "markdown":
            md_res = render_markdown_preview(
                source_text,
                diagram_frame_url=diagram_frame_url,
                version_id=version_id,
                mermaid_offset=mermaid_offset,
            )
            mermaid_offset += md_res["mermaid_count"]
            cells.append(
                {
                    "index": idx + 1,
                    "cell_type": "markdown",
                    "html": md_res["html"],
                }
            )
        elif cell_type == "code":
            exec_count = cell.get("execution_count")
            normalized_code = source_text.replace("\r\n", "\n").replace("\r", "\n")
            code_lines = normalized_code.split("\n")
            highlighted = highlight_code_lines(normalized_code, extension=lang_ext)
            outputs_out: list[dict] = []
            raw_outputs = cell.get("outputs") if isinstance(cell.get("outputs"), list) else []
            for out in raw_outputs[:PREVIEW_IPYNB_MAX_OUTPUTS]:
                if not isinstance(out, dict):
                    continue
                out_type = str(out.get("output_type") or "")
                if out_type == "stream":
                    txt = out.get("text")
                    stream_text = ("".join(str(x) for x in txt) if isinstance(txt, list) else str(txt or "")).replace(
                        "\x00", ""
                    )
                    if stream_text:
                        outputs_out.append({"kind": "text", "text": stream_text[:50_000]})
                elif out_type == "error":
                    ename = str(out.get("ename") or "Error")
                    evalue = str(out.get("evalue") or "")
                    tb_list = out.get("traceback") if isinstance(out.get("traceback"), list) else []
                    tb_text = _ANSI_ESCAPE_RE.sub("", "\n".join(str(x) for x in tb_list))
                    err_body = f"{ename}: {evalue}".strip()
                    if tb_text:
                        err_body = f"{err_body}\n{tb_text}" if err_body else tb_text
                    outputs_out.append({"kind": "error", "text": err_body[:20_000]})
                elif out_type in {"execute_result", "display_data"}:
                    bundle = out.get("data") if isinstance(out.get("data"), dict) else {}
                    png_uri = _validate_ipynb_image_b64(bundle.get("image/png"), b"\x89PNG\r\n\x1a\n", "image/png")
                    if png_uri:
                        outputs_out.append({"kind": "image", "src": png_uri})
                        continue
                    jpg_uri = _validate_ipynb_image_b64(bundle.get("image/jpeg"), b"\xff\xd8\xff", "image/jpeg")
                    if jpg_uri:
                        outputs_out.append({"kind": "image", "src": jpg_uri})
                        continue
                    if "text/html" in bundle:
                        raw_out_html = bundle["text/html"]
                        html_str = (
                            "".join(str(x) for x in raw_out_html)
                            if isinstance(raw_out_html, list)
                            else str(raw_out_html or "")
                        )
                        outputs_out.append({"kind": "html", "html": _sanitize_ipynb_html(html_str[:100_000])})
                        continue
                    if "text/plain" in bundle:
                        raw_plain = bundle["text/plain"]
                        plain_str = (
                            "".join(str(x) for x in raw_plain) if isinstance(raw_plain, list) else str(raw_plain or "")
                        ).replace("\x00", "")
                        if plain_str:
                            outputs_out.append({"kind": "text", "text": plain_str[:50_000]})
            cells.append(
                {
                    "index": idx + 1,
                    "cell_type": "code",
                    "execution_count": exec_count,
                    "language": language,
                    "text": source_text,
                    "lines": code_lines if len(code_lines) <= PREVIEW_CODE_MAX_LINES else None,
                    "highlighted_lines": highlighted,
                    "outputs": outputs_out,
                }
            )
        else:
            cells.append(
                {
                    "index": idx + 1,
                    "cell_type": "raw",
                    "text": source_text[:50_000],
                }
            )

    return {
        "language": language,
        "cell_count": len(raw_cells),
        "cells": cells,
        "cells_truncated": cells_truncated,
        "max_cells": PREVIEW_IPYNB_MAX_CELLS,
    }


def _extract_version_text(version, extension: str) -> tuple[str, bool]:
    stored_text = (version.extracted_text or "").replace("\x00", "")
    if stored_text:
        return stored_text, len(stored_text) >= 1_000_000
    if extension in TEXT_PREVIEW_EXTENSIONS and version.original_file:
        try:
            text, truncated, _ = read_bounded_text(version.original_file)
            return text, truncated
        except (OSError, ValueError):
            return "", False
    return "", False


def get_extracted_text_summary(version) -> tuple[int, bool]:
    if not version or not getattr(version, "pk", None):
        return 0, False
    from ..models import MaterialVersion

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
    from .archives import detect_archive_format, inspect_archive

    if not version or not version.original_file:
        return {
            "preview_kind": "unavailable",
            "preview_payload": {},
            "preview_content_url": preview_url,
            "extracted_text": "",
            "extracted_truncated": False,
            "has_extracted_text": False,
        }

    extension = (version.extension or "").lower()
    archive_fmt = detect_archive_format(getattr(version, "original_name", "") or "", extension)
    extracted_text = ""
    extracted_truncated = False
    if include_extracted_text and extension not in TEXT_PREVIEW_EXTENSIONS:
        extracted_text, extracted_truncated = _extract_version_text(version, extension)
    max_bytes = int(getattr(settings, "PREVIEW_TEXT_MAX_BYTES", 2 * 1024 * 1024))
    max_bytes_mb = max(1, round(max_bytes / (1024 * 1024)))

    if extension in TIFF_PREVIEW_EXTENSIONS:
        try:
            tiff_info = inspect_tiff_pages(version.original_file, sha256=getattr(version, "sha256", "") or "")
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
            xlsx_data = parse_bounded_xlsx(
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
            raw_text, truncated, total_size = read_bounded_text(version.original_file)
            md_rendered = render_markdown_preview(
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
            raw_text, truncated, total_size = read_bounded_text(version.original_file)
            nb_data = parse_bounded_ipynb(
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
            raw_text, truncated, total_size = read_bounded_text(version.original_file)
            csv_data = parse_bounded_csv(raw_text, delimiter="\t" if is_tsv else ",")
            csv_data = paginate_table_rows(csv_data, page=table_page, page_size=PREVIEW_TABLE_PAGE_SIZE)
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
            raw_text, truncated, total_size = read_bounded_text(version.original_file)
            normalized_text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
            raw_lines = normalized_text.split("\n")
            highlighted = highlight_code_lines(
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
                zip_data = inspect_zip_archive(version.original_file)
            else:
                zip_data = inspect_archive(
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
    context = build_preview_context(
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
        text_len, has_text = get_extracted_text_summary(version)
        context["extracted_text"] = ""
        context["extracted_text_length"] = text_len
        context["extracted_truncated"] = text_len >= 1_000_000
        context["has_extracted_text"] = has_text
    return context
