from collections import Counter
from collections.abc import Iterator
import io
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import zipfile
import zlib

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.http import HttpResponse
from django.utils.http import content_disposition_header

ARCHIVE_MIME_TYPES: dict[str, str] = {
    "zip": "application/zip",
    "tar": "application/x-tar",
    "tar.gz": "application/gzip",
    "tar.bz2": "application/x-bzip2",
    "tar.xz": "application/x-xz",
    "7z": "application/x-7z-compressed",
    "rar": "application/vnd.rar",
}

MULTI_ARCHIVE_EXTENSIONS: frozenset[str] = frozenset(
    {".zip", ".tar", ".tgz", ".tar.gz", ".tbz2", ".tar.bz2", ".txz", ".tar.xz", ".7z", ".rar"}
)
EXTRACTABLE_ARCHIVE_FORMATS: frozenset[str] = frozenset({"zip", "tar", "tar.gz", "tar.bz2", "tar.xz", "7z"})
CONVERTIBLE_TO_ZIP_FORMATS: frozenset[str] = frozenset({"rar", "7z", "tar", "tar.gz", "tar.bz2", "tar.xz"})

_ARCHIVE_MEMBER_SANDBOX_CSP = "default-src 'none'; sandbox; object-src 'none'; base-uri 'none'"
_ARCHIVE_ACTIVE_WEB_EXTENSIONS = frozenset({".html", ".htm", ".xhtml", ".svg", ".svgz", ".xml", ".js", ".mjs", ".cjs"})
_CLI_TIMEOUT_SECONDS = 30
_TAR_MAGIC_CHECK_FORMATS = {"tar", "tar.gz", "tar.bz2", "tar.xz"}
_SEVENZ_MAGIC = b"7z\xbc\xaf\x27\x1c"
_RAR_MAGIC_PREFIXES = (b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00")


def archive_limits() -> tuple[int, int, int, int]:
    max_entries = max(1, int(getattr(settings, "PREVIEW_ZIP_MAX_ENTRIES", getattr(settings, "MAX_UPLOAD_FILES", 500))))
    max_single_size = max(1, int(getattr(settings, "MAX_UPLOAD_SIZE", 100 * 1024 * 1024)))
    max_total_size = max(1, int(getattr(settings, "MAX_BATCH_UPLOAD_SIZE", 1024 * 1024 * 1024)))
    max_ratio = max(1, int(getattr(settings, "PREVIEW_ZIP_MAX_COMPRESSION_RATIO", 100)))
    return max_entries, max_single_size, max_total_size, max_ratio


def detect_archive_format(filename: str = "", extension: str = "") -> str | None:
    lower_name = (filename or "").strip().lower()
    ext = (extension or "").strip().lower()
    if (
        lower_name.endswith((".tar.gz", ".tgz"))
        or ext in {".tar.gz", ".tgz"}
        or (ext == ".gz" and lower_name.endswith(".tar.gz"))
    ):
        return "tar.gz"
    if (
        lower_name.endswith((".tar.bz2", ".tbz2"))
        or ext in {".tar.bz2", ".tbz2"}
        or (ext == ".bz2" and lower_name.endswith(".tar.bz2"))
    ):
        return "tar.bz2"
    if (
        lower_name.endswith((".tar.xz", ".txz"))
        or ext in {".tar.xz", ".txz"}
        or (ext == ".xz" and lower_name.endswith(".tar.xz"))
    ):
        return "tar.xz"
    if ext == ".tar" or lower_name.endswith(".tar"):
        return "tar"
    if ext == ".zip" or lower_name.endswith(".zip"):
        return "zip"
    if ext == ".7z" or lower_name.endswith(".7z"):
        return "7z"
    if ext == ".rar" or lower_name.endswith(".rar"):
        return "rar"
    return None


def is_supported_archive(version) -> bool:
    if not version or not getattr(version, "original_file", None):
        return False
    return (
        detect_archive_format(
            getattr(version, "original_name", "") or "",
            getattr(version, "extension", "") or "",
        )
        is not None
    )


def is_extractable_archive(filename: str = "", extension: str = "") -> bool:
    fmt = detect_archive_format(filename, extension)
    return fmt in EXTRACTABLE_ARCHIVE_FORMATS


def validate_archive_member_path(raw_path: str, *, allow_dir: bool = False) -> tuple[str, tuple[str, ...], str]:
    """Strictly validate an archive member path against traversal, backslashes, absolute paths, and control chars."""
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
    if stripped.startswith("./"):
        stripped = stripped[2:]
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


def _file_field_size(file_field) -> int:
    try:
        return max(0, int(os.path.getsize(file_field.path)))
    except (AttributeError, NotImplementedError, OSError):
        try:
            return max(0, int(file_field.size or 0))
        except (OSError, ValueError, TypeError, AttributeError):
            return 0


def _normalize_tar_raw_name(name: str) -> str:
    cleaned = (name or "").replace("\x00", "")
    while cleaned.startswith("./") and len(cleaned) > 2:
        cleaned = cleaned[2:]
    return cleaned


def _inspect_tar_archive(file_field, archive_format: str, max_entries: int) -> dict:
    _, max_single_size, max_total_size, max_ratio = archive_limits()
    archive_size = _file_field_size(file_field)
    file_rows: list[dict] = []
    dir_count = 0
    total_uncompressed = 0
    ext_counter: Counter[str] = Counter()
    limit_exceeded = False

    try:
        with file_field.open("rb") as source:
            with tarfile.open(fileobj=source, mode="r:*") as tf:
                for member in tf:
                    raw_name = _normalize_tar_raw_name(member.name)
                    if not raw_name or raw_name in {".", "./"}:
                        continue
                    is_symlink = bool(member.issym() or member.islnk())
                    is_special = bool(member.ischr() or member.isblk() or member.isfifo() or member.isdev())
                    is_dir = bool(member.isdir()) and not is_symlink and not is_special
                    if is_dir:
                        dir_count += 1
                        continue
                    size = max(0, int(member.size or 0))
                    is_safe = True
                    unsafe_reason = ""
                    if is_symlink:
                        is_safe = False
                        unsafe_reason = "symlink" if member.issym() else "hardlink"
                    elif is_special:
                        is_safe = False
                        unsafe_reason = "special_file"
                    elif not member.isreg():
                        is_safe = False
                        unsafe_reason = "unsupported_entry"
                    else:
                        try:
                            validate_archive_member_path(raw_name, allow_dir=False)
                        except ValueError as exc:
                            is_safe = False
                            unsafe_reason = str(exc)
                        if is_safe and size > max_single_size:
                            is_safe = False
                            unsafe_reason = "单个文件超过大小限制"

                    display_path = raw_name.replace("\x00", "").replace("\\", "/")
                    total_uncompressed += size
                    if total_uncompressed > max_total_size or (
                        archive_format != "tar"
                        and total_uncompressed > 64 * 1024
                        and archive_size > 0
                        and (total_uncompressed / archive_size) > max_ratio
                    ):
                        is_safe = False
                        unsafe_reason = "压缩包总大小或压缩比超出安全限制"
                        limit_exceeded = True
                    ext = PurePosixPath(display_path).suffix.lower()
                    ext_counter[ext if ext else "(无扩展名)"] += 1
                    file_rows.append(
                        {
                            "path": display_path,
                            "size": size,
                            "compress_size": 0,
                            "ext": ext.lstrip(".") or "file",
                            "is_symlink": is_symlink,
                            "is_safe": is_safe,
                            "unsafe_reason": unsafe_reason,
                        }
                    )
                    if limit_exceeded or len(file_rows) > max_entries + 1000:
                        break
    except (OSError, tarfile.TarError, EOFError, zlib.error, ValueError) as exc:
        raise ValueError(f"Invalid {archive_format} archive") from exc

    if (
        limit_exceeded
        or total_uncompressed > max_total_size
        or (
            archive_format != "tar"
            and total_uncompressed > 64 * 1024
            and archive_size > 0
            and (total_uncompressed / archive_size) > max_ratio
        )
    ):
        for row in file_rows:
            if row["is_safe"]:
                row["is_safe"] = False
                row["unsafe_reason"] = "压缩包总大小或压缩比超出安全限制"

    file_rows.sort(key=lambda item: item["path"].casefold())
    total_files = len(file_rows)
    return {
        "archive_format": archive_format,
        "total_files": total_files,
        "dir_count": dir_count,
        "total_uncompressed_size": total_uncompressed,
        "total_compressed_size": archive_size,
        "truncated": total_files > max_entries,
        "max_entries": max_entries,
        "top_extensions": [{"ext": ext, "count": count} for ext, count in ext_counter.most_common(5)],
        "entries": file_rows[:max_entries],
        "can_extract": archive_format in EXTRACTABLE_ARCHIVE_FORMATS,
        "can_convert_to_zip": archive_format in CONVERTIBLE_TO_ZIP_FORMATS,
        "tool_unavailable": False,
        "error_detail": "",
    }


def _open_local_path_for_cli(file_field):
    """Yield a local filesystem path for CLI tools like 7z/bsdtar."""
    try:
        path = Path(file_field.path)
        if path.is_file():
            return path, None
    except (AttributeError, NotImplementedError):
        pass
    tmp = tempfile.NamedTemporaryFile(delete=False)
    try:
        if hasattr(file_field, "chunks"):
            for chunk in file_field.chunks():
                tmp.write(chunk)
        else:
            with file_field.open("rb") as src:
                for chunk in iter(lambda: src.read(65536), b""):
                    tmp.write(chunk)
        tmp.flush()
    finally:
        tmp.close()
    return Path(tmp.name), Path(tmp.name)


def _inspect_cli_path(local_path: Path, fmt: str, limit: int) -> dict:
    with local_path.open("rb") as src:
        sig = src.read(16)
    if fmt == "7z":
        if not sig.startswith(_SEVENZ_MAGIC):
            raise ValueError("文件签名与 7z 格式不匹配。")
        try:
            return _inspect_7z_cli(local_path, "7z", limit)
        except RuntimeError as exc:
            raise ValueError("当前环境缺少 7z 解析工具，暂无法预览 .7z 内容，请直接下载原件。") from exc
    if fmt == "rar":
        if not any(sig.startswith(p) for p in _RAR_MAGIC_PREFIXES):
            raise ValueError("文件签名与 RAR 格式不匹配。")
        try:
            return _inspect_rar_cli(local_path, limit)
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc
    raise ValueError("不支持的压缩包格式。")


def _parse_7z_slt_output(stdout: str) -> list[dict]:
    records: list[dict] = []
    current: dict[str, str] = {}
    for raw_line in stdout.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line.strip():
            if current and "Path" in current:
                records.append(current)
            current = {}
            continue
        if " = " in line:
            key, val = line.split(" = ", 1)
            current[key.strip()] = val.strip()
        elif line.endswith(" ="):
            current[line[:-2].strip()] = ""
    if current and "Path" in current:
        records.append(current)
    return records


def _inspect_7z_cli(local_path: Path, archive_format: str, max_entries: int) -> dict:
    cli_7z = shutil.which("7z")
    if not cli_7z:
        raise RuntimeError("7z_unavailable")
    _, max_single_size, _, max_ratio = archive_limits()
    try:
        proc = subprocess.run(
            [cli_7z, "l", "-slt", "-ba", "-p", "--", str(local_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_CLI_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("无法读取 7z 压缩包。") from exc
    if proc.returncode != 0:
        raise ValueError("7z 压缩包损坏、加密或格式不受支持。")

    records = _parse_7z_slt_output(proc.stdout)
    file_rows: list[dict] = []
    dir_count = 0
    total_uncompressed = 0
    total_compressed = 0
    ext_counter: Counter[str] = Counter()

    for rec in records:
        raw_path = (rec.get("Path") or "").replace("\x00", "")
        if not raw_path:
            continue
        attrs = rec.get("Attributes") or ""
        mode_str = rec.get("Mode") or ""
        is_dir = rec.get("Folder") == "+" or attrs.startswith("D") or ("d" in mode_str[:1])
        is_symlink = (
            bool(rec.get("Symbolic Link")) or ("l" in mode_str[:1]) or ("L" in attrs.split()[0] if attrs else False)
        )
        is_hardlink = bool(rec.get("Hard Link"))
        is_encrypted = rec.get("Encrypted") == "+"
        try:
            size = max(0, int(rec.get("Size") or 0))
        except ValueError:
            size = 0
        try:
            comp_size = max(0, int(rec.get("Packed Size") or 0))
        except ValueError:
            comp_size = 0

        if is_dir and not is_symlink and not is_hardlink:
            dir_count += 1
            continue

        is_safe = True
        unsafe_reason = ""
        if is_symlink:
            is_safe = False
            unsafe_reason = "symlink"
        elif is_hardlink:
            is_safe = False
            unsafe_reason = "hardlink"
        elif is_encrypted:
            is_safe = False
            unsafe_reason = "encrypted"
        else:
            try:
                validate_archive_member_path(raw_path, allow_dir=False)
            except ValueError as exc:
                is_safe = False
                unsafe_reason = str(exc)
            if is_safe and size > max_single_size:
                is_safe = False
                unsafe_reason = "单个文件超过大小限制"
            if is_safe and size > 64 * 1024 and comp_size > 0 and (size / comp_size) > max_ratio:
                is_safe = False
                unsafe_reason = "压缩比异常"

        display_path = raw_path.replace("\\", "/")
        total_uncompressed += size
        total_compressed += comp_size
        ext = PurePosixPath(display_path).suffix.lower()
        ext_counter[ext if ext else "(无扩展名)"] += 1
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
    return {
        "archive_format": archive_format,
        "total_files": total_files,
        "dir_count": dir_count,
        "total_uncompressed_size": total_uncompressed,
        "total_compressed_size": total_compressed or _file_field_size_path(local_path),
        "truncated": total_files > max_entries,
        "max_entries": max_entries,
        "top_extensions": [{"ext": ext, "count": count} for ext, count in ext_counter.most_common(5)],
        "entries": file_rows[:max_entries],
        "can_extract": archive_format in EXTRACTABLE_ARCHIVE_FORMATS,
        "can_convert_to_zip": archive_format in CONVERTIBLE_TO_ZIP_FORMATS,
        "tool_unavailable": False,
        "error_detail": "",
    }


def _file_field_size_path(path: Path) -> int:
    try:
        return max(0, int(path.stat().st_size))
    except OSError:
        return 0


_BSDTAR_LINE_RE = re.compile(r"^([\-dlcbpsrwxsStT]{10})\s+\S+\s+\S+\s+\S+\s+(\d+)\s+\S+\s+\S+\s+\S+\s+(.+)$")


def _inspect_rar_cli(local_path: Path, max_entries: int) -> dict:
    # Prefer bsdtar (libarchive supports RAR/RAR5), fallback to 7z/unrar if present.
    bsdtar = shutil.which("bsdtar")
    unrar = shutil.which("unrar")
    cli_7z = shutil.which("7z")

    if bsdtar:
        try:
            proc = subprocess.run(
                [bsdtar, "-tvf", str(local_path)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_CLI_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None and proc.returncode == 0:
            _, max_single_size, _, _ = archive_limits()
            file_rows: list[dict] = []
            dir_count = 0
            total_uncompressed = 0
            ext_counter: Counter[str] = Counter()
            for raw_line in proc.stdout.splitlines():
                line = raw_line.rstrip("\r\n")
                if not line.strip():
                    continue
                m = _BSDTAR_LINE_RE.match(line)
                if not m:
                    continue
                mode_str, size_str, name_part = m.groups()
                if " -> " in name_part and mode_str.startswith("l"):
                    name_part = name_part.split(" -> ", 1)[0]
                elif " link to " in name_part:
                    name_part = name_part.split(" link to ", 1)[0]
                is_symlink = mode_str.startswith("l")
                is_special = mode_str[0] in {"c", "b", "p", "s"}
                is_dir = mode_str.startswith("d") or name_part.endswith("/")
                if is_dir and not is_symlink and not is_special:
                    dir_count += 1
                    continue
                size = max(0, int(size_str))
                is_safe = True
                unsafe_reason = ""
                if is_symlink:
                    is_safe = False
                    unsafe_reason = "symlink"
                elif is_special:
                    is_safe = False
                    unsafe_reason = "special_file"
                else:
                    try:
                        validate_archive_member_path(name_part, allow_dir=False)
                    except ValueError as exc:
                        is_safe = False
                        unsafe_reason = str(exc)
                    if is_safe and size > max_single_size:
                        is_safe = False
                        unsafe_reason = "单个文件超过大小限制"
                display_path = name_part.replace("\x00", "").replace("\\", "/")
                total_uncompressed += size
                ext = PurePosixPath(display_path).suffix.lower()
                ext_counter[ext if ext else "(无扩展名)"] += 1
                file_rows.append(
                    {
                        "path": display_path,
                        "size": size,
                        "compress_size": 0,
                        "ext": ext.lstrip(".") or "file",
                        "is_symlink": is_symlink,
                        "is_safe": is_safe,
                        "unsafe_reason": unsafe_reason,
                    }
                )
            file_rows.sort(key=lambda item: item["path"].casefold())
            total_files = len(file_rows)
            return {
                "archive_format": "rar",
                "total_files": total_files,
                "dir_count": dir_count,
                "total_uncompressed_size": total_uncompressed,
                "total_compressed_size": _file_field_size_path(local_path),
                "truncated": total_files > max_entries,
                "max_entries": max_entries,
                "top_extensions": [{"ext": ext, "count": count} for ext, count in ext_counter.most_common(5)],
                "entries": file_rows[:max_entries],
                "can_extract": False,
                "can_convert_to_zip": True,
                "tool_unavailable": False,
                "error_detail": "",
            }

    if cli_7z:
        try:
            res = _inspect_7z_cli(local_path, "rar", max_entries)
            res["can_extract"] = False
            res["can_convert_to_zip"] = True
            return res
        except ValueError:
            pass

    if not bsdtar and not unrar and not cli_7z:
        raise RuntimeError("当前环境未安装 RAR 解析工具（bsdtar/unrar/7z），暂无法在线查看 RAR 内容，请直接下载原件。")
    raise ValueError("无法读取 RAR 压缩包（可能已加密、损坏或使用了暂不支持的 RAR 压缩算法）。")


def inspect_archive(
    file_field,
    *,
    filename: str = "",
    extension: str = "",
    max_entries: int | None = None,
) -> dict:
    """Inspect .zip, .tar*, .7z, or .rar archive safely without extracting files to disk."""
    from .preview import inspect_zip_archive

    fmt = detect_archive_format(filename or getattr(file_field, "name", ""), extension)
    if fmt is None:
        raise ValueError("不支持的压缩包格式。")
    limit = max(1, int(max_entries if max_entries is not None else getattr(settings, "PREVIEW_ZIP_MAX_ENTRIES", 500)))

    if fmt == "zip":
        data = inspect_zip_archive(file_field, max_entries=limit)
        data.setdefault("archive_format", "zip")
        data.setdefault("can_extract", True)
        data.setdefault("can_convert_to_zip", False)
        data.setdefault("tool_unavailable", False)
        data.setdefault("error_detail", "")
        return data

    if fmt in _TAR_MAGIC_CHECK_FORMATS:
        return _inspect_tar_archive(file_field, fmt, limit)

    local_path, tmp_to_remove = _open_local_path_for_cli(file_field)
    try:
        return _inspect_cli_path(local_path, fmt, limit)
    finally:
        if tmp_to_remove is not None:
            tmp_to_remove.unlink(missing_ok=True)


def _read_cli_member_bytes(
    local_path: Path,
    fmt: str,
    norm_path: str,
    *,
    max_single_size: int,
) -> bytes:
    bsdtar = shutil.which("bsdtar")
    cli_7z = shutil.which("7z")

    if any(ch in norm_path for ch in "*?[]"):
        raise ValueError("压缩包成员路径包含不支持的通配符。")

    # Prefer bsdtar for RAR (and fallback for 7z); prefer 7z for 7z.
    cmd: list[str] | None = None
    if fmt == "7z" and cli_7z:
        cmd = [cli_7z, "x", "-so", "-p", "--", str(local_path), norm_path]
    elif bsdtar:
        cmd = [bsdtar, "-xOf", str(local_path), "--", norm_path]
    elif cli_7z:
        cmd = [cli_7z, "x", "-so", "-p", "--", str(local_path), norm_path]

    if cmd is not None:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        buf = io.BytesIO()
        total_read = 0
        deadline = time.monotonic() + _CLI_TIMEOUT_SECONDS
        try:
            assert proc.stdout is not None
            while True:
                if time.monotonic() > deadline:
                    proc.kill()
                    raise ValueError("读取压缩包成员超时。")
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                total_read += len(chunk)
                if total_read > max_single_size:
                    proc.kill()
                    raise ValueError("压缩包成员实际解压大小超出安全限制。")
                buf.write(chunk)
            remaining = max(0.1, deadline - time.monotonic())
            try:
                _, stderr_bytes = proc.communicate(timeout=remaining)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                proc.communicate()
                raise ValueError("读取压缩包成员超时。") from exc
            if proc.returncode != 0:
                err_txt = (stderr_bytes or b"").decode("utf-8", errors="ignore").strip()
                if "not found" in err_txt.lower():
                    raise FileNotFoundError(norm_path)
                raise ValueError("无法读取压缩包内的目标文件。")
            return buf.getvalue()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    raise ValueError("当前环境缺少读取该压缩格式成员的工具。")


def _content_type_for_member(filename: str, payload: bytes, *, download: bool) -> str:
    from .preview import IMAGE_PREVIEW_FORMATS, TEXT_PREVIEW_EXTENSIONS, validate_image_stream

    ext = PurePosixPath(filename).suffix.lower()
    if download:
        return "application/octet-stream"
    if ext in IMAGE_PREVIEW_FORMATS:
        try:
            return validate_image_stream(io.BytesIO(payload), ext, full_decode=True)
        except ValueError:
            return "application/octet-stream"
    if ext == ".pdf":
        return "application/pdf" if payload.startswith(b"%PDF-") else "application/octet-stream"
    if ext in _ARCHIVE_ACTIVE_WEB_EXTENSIONS:
        return "text/plain; charset=utf-8"
    if ext in TEXT_PREVIEW_EXTENSIONS:
        return "text/plain; charset=utf-8"
    return "application/octet-stream"


def read_archive_member_bytes(
    file_field,
    member_path: str,
    *,
    filename: str = "",
    extension: str = "",
    max_bytes: int | None = None,
    download: bool = False,
) -> dict:
    """Safely read a single member from .zip, .tar*, .7z, or .rar with strict security limits."""
    from .preview import read_zip_member_bytes

    fmt = detect_archive_format(filename or getattr(file_field, "name", ""), extension)
    if fmt is None:
        raise ValueError("不支持的压缩包格式。")

    if fmt == "zip":
        return read_zip_member_bytes(file_field, member_path, max_bytes=max_bytes, download=download)

    norm_path, _, member_filename = validate_archive_member_path(member_path, allow_dir=False)
    _, max_single_size, _, max_ratio = archive_limits()
    effective_limit = max_single_size if max_bytes is None else max(1, min(int(max_bytes), max_single_size))

    if fmt in _TAR_MAGIC_CHECK_FORMATS:
        archive_size = _file_field_size(file_field)
        payload = None
        try:
            with file_field.open("rb") as source:
                with tarfile.open(fileobj=source, mode="r:*") as tf:
                    target_member = None
                    for member in tf:
                        if _normalize_tar_raw_name(member.name) == norm_path:
                            target_member = member
                            break
                    if target_member is None:
                        raise FileNotFoundError(f"Archive entry not found: {norm_path}")
                    if target_member.issym() or target_member.islnk():
                        raise ValueError("拒绝访问压缩包内的符号链接或硬链接。")
                    if target_member.isdir():
                        raise ValueError("目标条目是目录而非文件。")
                    if not target_member.isreg():
                        raise ValueError("目标条目不是有效文件。")
                    if (target_member.size or 0) > effective_limit:
                        raise ValueError("压缩包成员大小超出安全限制。")
                    stream = tf.extractfile(target_member)
                    if stream is None:
                        raise ValueError("无法读取目标文件。")
                    buf = io.BytesIO()
                    total_read = 0
                    with stream:
                        while True:
                            chunk = stream.read(65536)
                            if not chunk:
                                break
                            total_read += len(chunk)
                            if total_read > effective_limit:
                                raise ValueError("压缩包成员实际解压大小超出安全限制。")
                            if (
                                fmt != "tar"
                                and total_read > 64 * 1024
                                and archive_size > 0
                                and (total_read / archive_size) > max_ratio
                            ):
                                raise ValueError("检测到异常压缩比。")
                            buf.write(chunk)
                    payload = buf.getvalue()
        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except (OSError, tarfile.TarError, EOFError, zlib.error) as exc:
            raise ValueError("无法读取压缩包内的目标文件。") from exc
    else:
        local_path, tmp_to_remove = _open_local_path_for_cli(file_field)
        try:
            listing = _inspect_cli_path(local_path, fmt, 10_000)
            entry_meta = next((row for row in listing["entries"] if row["path"] == norm_path), None)
            if entry_meta is None:
                raise FileNotFoundError(f"Archive entry not found: {norm_path}")
            if not entry_meta.get("is_safe"):
                raise ValueError(f"拒绝访问不安全的压缩包成员：{entry_meta.get('unsafe_reason') or 'unsafe'}")
            if entry_meta["size"] > effective_limit:
                raise ValueError("压缩包成员大小超出安全限制。")
            payload = _read_cli_member_bytes(local_path, fmt, norm_path, max_single_size=effective_limit)
        finally:
            if tmp_to_remove is not None:
                tmp_to_remove.unlink(missing_ok=True)

    content_type = _content_type_for_member(member_filename, payload, download=download)
    return {
        "path": norm_path,
        "filename": member_filename,
        "size": len(payload),
        "data": payload,
        "content_type": content_type,
        "headers": {
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": _ARCHIVE_MEMBER_SANDBOX_CSP,
            "Cache-Control": "private, no-store",
        },
    }


def build_archive_member_response(
    file_field,
    member_path: str,
    *,
    filename: str = "",
    extension: str = "",
    download: bool = False,
    max_bytes: int | None = None,
) -> HttpResponse:
    member = read_archive_member_bytes(
        file_field,
        member_path,
        filename=filename,
        extension=extension,
        max_bytes=max_bytes,
        download=download,
    )
    force_attachment = download or member["content_type"] == "application/octet-stream"
    response = HttpResponse(member["data"], content_type=member["content_type"])
    response["Content-Disposition"] = content_disposition_header(force_attachment, member["filename"])
    for key, value in member["headers"].items():
        response[key] = value
    return response


def _preflight_non_zip_archive(
    file_field,
    *,
    fmt: str,
    filename: str = "",
    extension: str = "",
    target_folder=None,
    max_depth: int = 20,
    max_path_length: int = 2048,
    allow_rar: bool = False,
) -> dict:
    from .folders import clean_name, folder_depth_and_path

    if fmt == "rar" and not allow_rar:
        raise ValidationError("RAR 归档包仅支持只读预览或先转换为标准 ZIP 新版本，不支持直接解包导入。")

    max_entries, max_single_size, max_total_size, _ = archive_limits()
    if target_folder is not None:
        base_depth, base_rel = folder_depth_and_path(target_folder.parent, target_folder.name)
    else:
        base_depth, base_rel = 0, ""

    try:
        listing = inspect_archive(file_field, filename=filename, extension=extension, max_entries=max_entries + 1)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    if listing["total_files"] > max_entries:
        raise ValidationError(f"压缩包内文件数超出限制（最多 {max_entries} 个）。")

    dir_set: set[tuple[str, ...]] = set()
    files: list[dict] = []
    seen_paths_cf: set[str] = set()
    total_uncompressed = 0

    for entry in listing["entries"]:
        if not entry.get("is_safe"):
            raise ValidationError(f"压缩包包含不安全成员（{entry.get('unsafe_reason') or 'unsafe'}），已拒绝。")
        try:
            norm_path, dir_parts, item_name = validate_archive_member_path(entry["path"], allow_dir=False)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        cleaned_dirs = [clean_name(seg) for seg in dir_parts]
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

        if any(ord(ch) < 32 for ch in item_name) or item_name in {".", ".."}:
            raise ValidationError(f"压缩包包含无效文件名：{item_name}")

        size = max(0, int(entry.get("size") or 0))
        if size > max_single_size:
            raise ValidationError("压缩包内单个文件超过大小限制。")
        total_uncompressed += size
        if total_uncompressed > max_total_size:
            raise ValidationError("压缩包解压总大小超出批量上传限制。")

        norm_key = "/".join((*dir_tuple, item_name)).casefold()
        if norm_key in seen_paths_cf:
            raise ValidationError(f"压缩包存在大小写冲突或重复路径：{norm_path}")
        seen_paths_cf.add(norm_key)

        files.append(
            {
                "archive_name": entry["path"],
                "norm_path": norm_path,
                "rel_dirs": dir_tuple,
                "filename": item_name,
                "declared_size": size,
            }
        )

    if not files:
        raise ValidationError("压缩包内没有可导入的文件。")

    ordered_dirs = sorted(dir_set, key=lambda parts: (len(parts), [p.casefold() for p in parts]))
    return {
        "archive_format": fmt,
        "dirs": ordered_dirs,
        "files": files,
        "file_count": len(files),
        "total_uncompressed_size": total_uncompressed,
    }


def extract_archive_entries(
    file_field,
    *,
    filename: str = "",
    extension: str = "",
    target_folder=None,
    max_depth: int = 20,
    max_path_length: int = 2048,
    allow_rar: bool = False,
) -> tuple[dict, Iterator[tuple[dict, bytes]]]:
    """Preflight an archive and return (plan, entry_bytes_iterator)."""
    from .preview import decode_zip_entry_name, preflight_zip_extraction

    fmt = detect_archive_format(filename or getattr(file_field, "name", ""), extension)
    if fmt is None:
        raise ValidationError("不支持的压缩包格式。")

    _, max_single_size, max_total_size, max_ratio = archive_limits()

    if fmt == "zip":
        plan = preflight_zip_extraction(
            file_field,
            target_folder=target_folder,
            max_depth=max_depth,
            max_path_length=max_path_length,
        )
        plan["archive_format"] = "zip"

        def _iter_zip() -> Iterator[tuple[dict, bytes]]:
            actual_total = 0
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
                                actual_total += len(chunk)
                                if entry_bytes > max_single_size or actual_total > max_total_size:
                                    raise ValidationError("压缩包实际解压大小超出安全限制。")
                                buf.write(chunk)
                        _ = decode_zip_entry_name(info)
                        yield entry, buf.getvalue()

        return plan, _iter_zip()

    plan = _preflight_non_zip_archive(
        file_field,
        fmt=fmt,
        filename=filename,
        extension=extension,
        target_folder=target_folder,
        max_depth=max_depth,
        max_path_length=max_path_length,
        allow_rar=allow_rar,
    )

    if fmt in _TAR_MAGIC_CHECK_FORMATS:
        archive_size = _file_field_size(file_field)

        def _iter_tar() -> Iterator[tuple[dict, bytes]]:
            actual_total = 0
            want_map = {entry["norm_path"]: entry for entry in plan["files"]}
            with file_field.open("rb") as source:
                with tarfile.open(fileobj=source, mode="r:*") as tf:
                    for member in tf:
                        norm = _normalize_tar_raw_name(member.name)
                        if norm not in want_map:
                            continue
                        if member.issym() or member.islnk() or not member.isreg():
                            raise ValidationError("压缩包包含不安全的链接或特殊文件，已拒绝。")
                        stream = tf.extractfile(member)
                        if stream is None:
                            raise ValidationError("无法读取压缩包内的文件。")
                        buf = io.BytesIO()
                        entry_bytes = 0
                        with stream:
                            while True:
                                chunk = stream.read(65536)
                                if not chunk:
                                    break
                                entry_bytes += len(chunk)
                                actual_total += len(chunk)
                                if entry_bytes > max_single_size or actual_total > max_total_size:
                                    raise ValidationError("压缩包实际解压大小超出安全限制。")
                                if (
                                    fmt != "tar"
                                    and actual_total > 64 * 1024
                                    and archive_size > 0
                                    and (actual_total / archive_size) > max_ratio
                                ):
                                    raise ValidationError("检测到异常压缩比，已拒绝。")
                                buf.write(chunk)
                        yield want_map[norm], buf.getvalue()

        return plan, _iter_tar()

    def _iter_cli() -> Iterator[tuple[dict, bytes]]:
        local_path, tmp_to_remove = _open_local_path_for_cli(file_field)
        actual_total = 0
        try:
            for entry in plan["files"]:
                payload = _read_cli_member_bytes(local_path, fmt, entry["norm_path"], max_single_size=max_single_size)
                actual_total += len(payload)
                if actual_total > max_total_size:
                    raise ValidationError("压缩包实际解压大小超出安全限制。")
                yield entry, payload
        finally:
            if tmp_to_remove is not None:
                tmp_to_remove.unlink(missing_ok=True)

    return plan, _iter_cli()


def iter_archive_entries(
    file_field, *, filename: str = "", extension: str = ""
) -> Iterator[tuple[str, tuple[str, ...], str, bytes]]:
    """Yield validated (norm_path, rel_dirs, filename, raw_bytes) tuples from any extractable archive."""
    plan, iterator = extract_archive_entries(file_field, filename=filename, extension=extension)
    _ = plan
    for entry, payload in iterator:
        yield entry["norm_path"], entry["rel_dirs"], entry["filename"], payload


def extract_archive_to_folder(
    user,
    file_field,
    *,
    filename: str = "",
    extension: str = "",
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
    """Atomically extract .zip/.tar*/.7z into group/target_folder preserving directory tree."""
    from ..models import ArchiveGroup, AuditLog, Folder, Material
    from ..permissions import (
        ROLE_MANAGER,
        can_create_folder_in_group,
        can_publish_to_group,
        can_write_folder,
        is_folder_tree_locked,
        is_unrestricted_staff,
        user_group_role,
    )
    from .folders import MAX_FOLDER_DEPTH, MAX_FOLDER_PATH_LENGTH, get_or_create_folder
    from .material_ops import normalize_tags_value
    from .preview import extract_zip_to_folder
    from .uploads import create_version, rollback_blob_cleanup

    fmt = detect_archive_format(filename or getattr(file_field, "name", ""), extension)
    if fmt == "zip":
        return extract_zip_to_folder(
            user,
            file_field,
            group=group,
            target_folder=target_folder,
            tags=tags,
            category=category,
            record_type=record_type,
            lifecycle_status=lifecycle_status,
            title_prefix=title_prefix,
            token=token,
            enqueue_index_fn=enqueue_index_fn,
        )

    if not can_publish_to_group(user, group, token=token):
        raise PermissionDenied("你没有权限向该项目组上传或解包资料。")
    if target_folder is not None:
        if target_folder.group_id != group.pk or target_folder.deleted_at is not None:
            raise ValidationError("目标目录不属于当前项目或已删除。")
        if not can_write_folder(user, target_folder, token=token):
            raise PermissionDenied("目标目录已锁定或你没有写入权限。")

    plan, entry_iterator = extract_archive_entries(
        file_field,
        filename=filename,
        extension=extension,
        target_folder=target_folder,
        max_depth=MAX_FOLDER_DEPTH,
        max_path_length=MAX_FOLDER_PATH_LENGTH,
        allow_rar=False,
    )
    cleaned_tags = normalize_tags_value(tags) if tags else ""
    final_record_type = record_type or Material.RecordType.MATERIAL
    if final_record_type not in Material.RecordType.values:
        raise ValidationError("无效的资料类型。")
    final_lifecycle = lifecycle_status or (group.default_lifecycle_status or Material.LifecycleStatus.DRAFT)
    if final_lifecycle not in Material.LifecycleStatus.values:
        raise ValidationError("无效的生命周期状态。")

    is_manager_or_staff = bool(
        is_unrestricted_staff(user, token=token) or user_group_role(user, group, token=token) == ROLE_MANAGER
    )
    created_folders: list[Folder] = []
    created_materials: list[Material] = []
    created_version_ids: list[int] = []
    actual_total_bytes = 0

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
            if parent_folder is not None and is_folder_tree_locked(parent_folder) and not is_manager_or_staff:
                raise PermissionDenied(f"上级目录“{parent_folder.name}”已锁定，禁止写入或创建子目录。")
            folder_obj, was_created = get_or_create_folder(
                group,
                parent_folder,
                dir_tuple[-1],
                user,
                allow_public_root_inbox=False,
            )
            if was_created and not can_create_folder_in_group(user, group, parent=parent_folder, token=token):
                raise PermissionDenied("你没有权限在该项目组创建目录。")
            if not was_created and (
                not can_write_folder(user, folder_obj, token=token)
                or (is_folder_tree_locked(folder_obj) and not is_manager_or_staff)
            ):
                raise PermissionDenied(f"子目录“{folder_obj.name}”已锁定，禁止写入。")
            dir_map[dir_tuple] = folder_obj
            if was_created:
                created_folders.append(folder_obj)

        for entry, raw_payload in entry_iterator:
            actual_total_bytes += len(raw_payload)
            dest_folder = dir_map[entry["rel_dirs"]]
            if dest_folder is not None and (
                not can_write_folder(user, dest_folder, token=token)
                or (is_folder_tree_locked(dest_folder) and not is_manager_or_staff)
            ):
                raise PermissionDenied(f"目录“{dest_folder.name}”已锁定，禁止写入。")
            item_name = entry["filename"]
            base_title = Path(item_name).stem[:220] or item_name[:220]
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
            uploaded = SimpleUploadedFile(item_name, raw_payload, content_type="application/octet-stream")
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
                "archive_format": fmt,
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


def _strip_archive_suffix(filename: str) -> str:
    lower = filename.lower()
    for suffix in (".tar.gz", ".tar.bz2", ".tar.xz", ".tgz", ".tbz2", ".txz", ".tar", ".7z", ".rar", ".zip"):
        if lower.endswith(suffix):
            stem = filename[: -len(suffix)]
            return stem or "archive"
    return Path(filename).stem or "archive"


def convert_archive_to_zip_bytes(file_field, *, filename: str = "", extension: str = "") -> tuple[str, bytes]:
    """Convert a validated .rar / .7z / .tar* archive into a safe standard .zip payload."""
    fmt = detect_archive_format(filename or getattr(file_field, "name", ""), extension)
    if fmt is None:
        raise ValidationError("不支持的压缩包格式。")
    if fmt == "zip":
        raise ValidationError("当前版本已经是标准 ZIP 压缩包。")

    plan, iterator = extract_archive_entries(
        file_field,
        filename=filename,
        extension=extension,
        allow_rar=True,
    )
    _ = plan
    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, mode="w", compression=zipfile.ZIP_DEFLATED, allowZip64=False) as zf:
        for entry, payload in iterator:
            info = zipfile.ZipInfo(entry["norm_path"])
            info.compress_type = zipfile.ZIP_DEFLATED
            info.flag_bits |= 0x800
            info.external_attr = (0o644 & 0xFFFF) << 16
            zf.writestr(info, payload)

    zip_bytes = out_buf.getvalue()
    max_single_size = max(1, int(getattr(settings, "MAX_UPLOAD_SIZE", 100 * 1024 * 1024)))
    if len(zip_bytes) > max_single_size:
        raise ValidationError("转换后的 ZIP 文件超过单文件上传大小限制。")

    base_name = _strip_archive_suffix(filename or "archive")
    return f"{base_name}.zip", zip_bytes
