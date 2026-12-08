from collections import Counter
import csv
import io
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import tempfile
import time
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

IMAGE_PREVIEW_FORMATS = {
    ".png": ("PNG", "image/png"),
    ".jpg": ("JPEG", "image/jpeg"),
    ".jpeg": ("JPEG", "image/jpeg"),
    ".webp": ("WEBP", "image/webp"),
}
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

MARKDOWN_PREVIEW_EXTENSIONS = {".md"}
CSV_PREVIEW_EXTENSIONS = {".csv"}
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
TEXT_PREVIEW_EXTENSIONS = MARKDOWN_PREVIEW_EXTENSIONS | CSV_PREVIEW_EXTENSIONS | CODE_TEXT_PREVIEW_EXTENSIONS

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
    | ARCHIVE_PREVIEW_EXTENSIONS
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
    if extension in IMAGE_PREVIEW_FORMATS:
        return True
    if extension in TEXT_PREVIEW_EXTENSIONS:
        return True
    if extension in ARCHIVE_PREVIEW_EXTENSIONS:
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
    final_lifecycle = lifecycle_status or Material.LifecycleStatus.APPROVED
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
                    if has_alpha:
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


def render_safe_markdown(text: str) -> str:
    raw_html = markdown.markdown(text or "", extensions=["fenced_code", "tables", "sane_lists"])
    cleaned = nh3.clean(
        raw_html,
        tags=_SAFE_MD_TAGS,
        clean_content_tags=_SAFE_MD_CLEAN_CONTENT_TAGS,
        attributes=_SAFE_MD_ATTRIBUTES,
        url_schemes=_SAFE_MD_URL_SCHEMES,
        link_rel="noopener noreferrer",
        strip_comments=True,
    )
    return mark_safe(cleaned)


def parse_bounded_csv(text: str, max_rows: int | None = None, max_cols: int | None = None) -> dict:
    row_limit = max(1, int(max_rows if max_rows is not None else getattr(settings, "PREVIEW_CSV_MAX_ROWS", 500)))
    col_limit = max(1, int(max_cols if max_cols is not None else getattr(settings, "PREVIEW_CSV_MAX_COLS", 100)))

    cleaned_text = (text or "").replace("\x00", "")
    parsed_rows = []
    rows_truncated = False
    cols_truncated = False

    try:
        reader = csv.reader(io.StringIO(cleaned_text, newline=""))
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
            cells = line.split(",")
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

    extension = (version.extension or "").lower()
    extracted_text = ""
    extracted_truncated = False
    if include_extracted_text and extension not in TEXT_PREVIEW_EXTENSIONS:
        extracted_text, extracted_truncated = _extract_version_text(version, extension)
    max_bytes = int(getattr(settings, "PREVIEW_TEXT_MAX_BYTES", 2 * 1024 * 1024))
    max_bytes_mb = max(1, round(max_bytes / (1024 * 1024)))

    if content_type == "application/pdf":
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
    elif extension == ".pdf" or (extension in OFFICE_PREVIEW_EXTENSIONS and bool(version.preview_file)):
        preview_kind = "pdf"
        preview_payload = {
            "content_type": "application/pdf",
            "is_office_converted": extension in OFFICE_PREVIEW_EXTENSIONS,
        }
    elif extension in MARKDOWN_PREVIEW_EXTENSIONS:
        try:
            raw_text, truncated, total_size = read_bounded_text(version.original_file)
            preview_kind = "markdown"
            preview_payload = {
                "html": render_safe_markdown(raw_text),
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
    elif extension in CSV_PREVIEW_EXTENSIONS:
        try:
            raw_text, truncated, total_size = read_bounded_text(version.original_file)
            csv_data = parse_bounded_csv(raw_text)
            preview_kind = "csv"
            preview_payload = {
                **csv_data,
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
            preview_kind = "text"
            preview_payload = {
                "text": raw_text,
                "lines": raw_lines if len(raw_lines) <= PREVIEW_CODE_MAX_LINES else None,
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
    elif extension in ARCHIVE_PREVIEW_EXTENSIONS:
        try:
            zip_data = precomputed_zip if precomputed_zip is not None else inspect_zip_archive(version.original_file)
            preview_kind = "zip"
            preview_payload = zip_data
        except (OSError, ValueError):
            preview_kind = "unavailable"
            preview_payload = {"error": "压缩包无法解析或已损坏，请直接下载原件检查。"}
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


def build_detail_preview_context(version, *, view_mode: str = "original", preview_url: str = "") -> dict:
    active_mode = "text" if view_mode == "text" else "original"
    include_text = active_mode == "text"
    context = build_preview_context(version, preview_url=preview_url, include_extracted_text=include_text)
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
