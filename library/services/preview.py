from collections import Counter
import csv
import io
import os
from pathlib import Path, PurePosixPath
import re
import struct
import tempfile
import time
import warnings
import zipfile
import zlib

from django.conf import settings
from django.core.cache import cache
from django.db.models.functions import Length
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
    return name.replace("\x00", "")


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
        decoded_path = decode_zip_entry_name(info).replace("\\", "/")
        if not decoded_path:
            continue
        is_dir = info.is_dir() or decoded_path.endswith("/")
        size = max(0, int(info.file_size or 0))
        comp_size = max(0, int(info.compress_size or 0))
        if is_dir:
            dir_count += 1
            continue
        total_uncompressed += size
        total_compressed += comp_size
        ext = PurePosixPath(decoded_path).suffix.lower()
        ext_label = ext if ext else "(无扩展名)"
        ext_counter[ext_label] += 1
        file_rows.append(
            {
                "path": decoded_path,
                "size": size,
                "compress_size": comp_size,
                "ext": ext.lstrip(".") or "file",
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
