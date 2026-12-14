from collections import Counter
import io
from pathlib import Path, PurePosixPath
import stat
import struct
import zipfile
import zlib

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.http import HttpResponse
from django.utils.http import content_disposition_header

from .constants import (
    _ZIP_ACTIVE_WEB_EXTENSIONS,
    _ZIP_MEMBER_SANDBOX_CSP,
    IMAGE_PREVIEW_FORMATS,
    TEXT_PREVIEW_EXTENSIONS,
    _pkg_attr,
)
from .media import validate_image_stream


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
    cfg = _pkg_attr("settings", settings)
    max_entries = max(1, int(getattr(cfg, "MAX_UPLOAD_FILES", 500)))
    max_single_size = max(1, int(getattr(cfg, "MAX_UPLOAD_SIZE", 100 * 1024 * 1024)))
    max_total_size = max(1, int(getattr(cfg, "MAX_BATCH_UPLOAD_SIZE", 1024 * 1024 * 1024)))
    max_ratio = max(1, int(getattr(cfg, "PREVIEW_ZIP_MAX_COMPRESSION_RATIO", 100)))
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
    cfg = _pkg_attr("settings", settings)
    limit = max(1, int(max_entries if max_entries is not None else getattr(cfg, "PREVIEW_ZIP_MAX_ENTRIES", 500)))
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
            content_type = _pkg_attr("validate_image_stream", validate_image_stream)(
                io.BytesIO(payload), ext, full_decode=True
            )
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
    member = _pkg_attr("read_zip_member_bytes", read_zip_member_bytes)(
        file_field, member_path, max_bytes=max_bytes, download=download
    )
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
    from ..folders import clean_name, folder_depth_and_path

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
    from ...models import ArchiveGroup, AuditLog, Folder, Material
    from ...permissions import can_publish_to_group, can_write_folder
    from ..folders import MAX_FOLDER_DEPTH, MAX_FOLDER_PATH_LENGTH, get_or_create_folder
    from ..material_ops import normalize_tags_value
    from ..uploads import create_version, rollback_blob_cleanup

    if not can_publish_to_group(user, group, token=token):
        raise PermissionDenied("你没有权限向该项目组上传或解包资料。")
    if target_folder is not None:
        if target_folder.group_id != group.pk or target_folder.deleted_at is not None:
            raise ValidationError("目标目录不属于当前项目或已删除。")
        if not can_write_folder(user, target_folder, token=token):
            raise PermissionDenied("目标目录已锁定或你没有写入权限。")

    plan = _pkg_attr("preflight_zip_extraction", preflight_zip_extraction)(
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
            folder_obj, was_created = get_or_create_folder(
                group,
                parent_folder,
                dir_tuple[-1],
                user,
                allow_public_root_inbox=False,
            )
            if not was_created and not can_write_folder(user, folder_obj, token=token):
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
                    if dest_folder is not None and not can_write_folder(user, dest_folder, token=token):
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


__all__ = [
    "_check_zip_bomb_entry",
    "_is_zip_symlink",
    "_zip_limits",
    "build_zip_member_response",
    "decode_zip_entry_name",
    "extract_zip_to_folder",
    "inspect_zip_archive",
    "list_zip_entries",
    "preflight_zip_extraction",
    "read_zip_member_bytes",
    "validate_zip_member_path",
]
