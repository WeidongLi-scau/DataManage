import io
import os
from pathlib import Path
import struct
import tempfile
import time
import zlib

from django.conf import settings
from django.core.cache import cache
from PIL import Image, ImageOps

from .constants import (
    _SHA256_HEX_RE,
    IMAGE_PREVIEW_FORMATS,
    MAX_IMAGE_PIXELS,
    MEDIA_PREVIEW_MIME_TYPES,
    TIFF_MAX_PAGES,
    PreviewRateLimitError,
    _pkg_attr,
)


def _max_image_pixels() -> int:
    cfg = _pkg_attr("settings", settings)
    try:
        limit = int(getattr(cfg, "MAX_IMAGE_PIXELS", MAX_IMAGE_PIXELS))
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

    image_mod = _pkg_attr("Image", Image)
    try:
        with image_mod.open(stream) as image:
            if image.format != expected_format:
                raise ValueError("Image format mismatch")
            _check_image_pixel_limit(image, max_pixels)
            if full_decode:
                image.verify()
        if full_decode:
            stream.seek(0)
            with image_mod.open(stream) as image_decoded:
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


_THUMBNAIL_FORMATS = (("webp", "image/webp"), ("png", "image/png"), ("jpg", "image/jpeg"))


def resolve_cached_thumbnail(sha256: str, *, max_size=(480, 300)) -> tuple[Path, str, str] | None:
    """Return (disk_path, relative_media_path, content_type) for an existing cached thumbnail, if any."""
    cfg = _pkg_attr("settings", settings)
    norm_sha = (sha256 or "").strip().lower()
    if not _SHA256_HEX_RE.fullmatch(norm_sha):
        return None
    thumb_w = max(1, int(max_size[0]))
    thumb_h = max(1, int(max_size[1]))
    thumb_dir = Path(cfg.MEDIA_ROOT) / "thumbnails" / norm_sha[:2]
    for thumb_ext, ctype in _THUMBNAIL_FORMATS:
        filename = f"{norm_sha}_{thumb_w}x{thumb_h}.{thumb_ext}"
        candidate = thumb_dir / filename
        try:
            if candidate.is_file():
                return candidate, f"thumbnails/{norm_sha[:2]}/{filename}", ctype
        except OSError:
            pass
    return None


def render_image_thumbnail(file_field, extension: str, *, sha256: str = "", max_size=(480, 300)):
    """Generate and cache a metadata-stripped, EXIF-oriented thumbnail for an image version."""
    ext = (extension or "").lower()
    if ext not in IMAGE_PREVIEW_FORMATS or not file_field:
        raise ValueError("Unsupported thumbnail format")

    cfg = _pkg_attr("settings", settings)
    image_mod = _pkg_attr("Image", Image)
    image_ops_mod = _pkg_attr("ImageOps", ImageOps)
    validate_fn = _pkg_attr("validate_image_stream", validate_image_stream)

    norm_sha = (sha256 or "").strip().lower()
    valid_sha = norm_sha if _SHA256_HEX_RE.fullmatch(norm_sha) else ""
    thumb_w = max(1, int(max_size[0]))
    thumb_h = max(1, int(max_size[1]))
    thumb_dir = None
    if valid_sha:
        thumb_dir = Path(cfg.MEDIA_ROOT) / "thumbnails" / valid_sha[:2]
        for thumb_ext, ctype in _THUMBNAIL_FORMATS:
            candidate = thumb_dir / f"{valid_sha}_{thumb_w}x{thumb_h}.{thumb_ext}"
            try:
                if candidate.is_file():
                    return candidate.read_bytes(), ctype
            except OSError:
                pass

    with file_field.open("rb") as source:
        validate_fn(source, ext, full_decode=False)
        source.seek(0)
        max_pixels = _max_image_pixels()
        try:
            with image_mod.open(source) as img:
                _check_image_pixel_limit(img, max_pixels)
                img = image_ops_mod.exif_transpose(img)
                _check_image_pixel_limit(img, max_pixels)
                has_alpha = img.mode in {"RGBA", "LA"} or (img.mode == "P" and "transparency" in img.info)
                if img.mode.startswith("I;16"):
                    img = img.point(lambda val: val * (1.0 / 256.0)).convert("RGB")
                elif has_alpha:
                    img = img.convert("RGBA")
                elif img.mode != "RGB":
                    img = img.convert("RGB")
                img.thumbnail(max_size, image_mod.Resampling.LANCZOS)
                buf = io.BytesIO()
                if has_alpha:
                    try:
                        img.save(buf, format="WEBP", quality=82, method=4)
                        content_type = "image/webp"
                        thumb_ext = "webp"
                    except (OSError, ValueError, KeyError):
                        buf = io.BytesIO()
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


def check_preview_rate_limit(user_id, *, bucket: str = "preview") -> None:
    cfg = _pkg_attr("settings", settings)
    cache_backend = _pkg_attr("cache", cache)
    base_limit = int(getattr(cfg, "PREVIEW_RATE_LIMIT", 120))
    window = int(getattr(cfg, "PREVIEW_RATE_WINDOW_SECONDS", 60))
    if base_limit <= 0 or window <= 0 or not user_id:
        return
    normalized_bucket = "range" if bucket == "range" else "preview"
    if normalized_bucket == "range":
        range_limit = getattr(cfg, "PREVIEW_RANGE_RATE_LIMIT", None)
        limit = int(range_limit) if range_limit is not None else max(1, base_limit * 5)
        if limit <= 0:
            return
        key_prefix = f"preview_rl:range:{user_id}"
    else:
        limit = base_limit
        key_prefix = f"preview_rl:{user_id}"
    window_slot = int(time.time() // window)
    key = f"{key_prefix}:{window_slot}"
    count = None
    try:
        if cache_backend.add(key, 1, timeout=window):
            count = 1
        else:
            try:
                count = cache_backend.incr(key)
            except ValueError:
                cache_backend.set(key, 1, timeout=window)
                count = 1
    except Exception:
        return
    if count is not None and count > limit:
        raise PreviewRateLimitError("预览请求过于频繁，请稍后再试。")


def inspect_tiff_pages(file_field, *, sha256: str = "") -> dict:
    """Inspect multi-page TIFF frame count safely without rendering every page."""
    _ = sha256
    cfg = _pkg_attr("settings", settings)
    image_mod = _pkg_attr("Image", Image)
    validate_fn = _pkg_attr("validate_image_stream", validate_image_stream)
    max_pages = max(1, int(getattr(cfg, "PREVIEW_TIFF_MAX_PAGES", TIFF_MAX_PAGES)))
    max_pixels = _max_image_pixels()
    with file_field.open("rb") as source:
        validate_fn(source, ".tiff", full_decode=False)
        source.seek(0)
        try:
            with image_mod.open(source) as img:
                _check_image_pixel_limit(img, max_pixels)
                n_frames = max(1, int(getattr(img, "n_frames", 1) or 1))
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
            raise ValueError("Invalid TIFF payload") from exc
    return {
        "page_count": min(n_frames, max_pages),
        "total_pages": n_frames,
        "truncated": n_frames > max_pages,
        "max_pages": max_pages,
    }


def render_tiff_page_png(file_field, page_index: int = 1, *, sha256: str = "") -> bytes:
    """Render and cache a single 1-based page of a TIFF file as PNG bytes."""
    cfg = _pkg_attr("settings", settings)
    image_mod = _pkg_attr("Image", Image)
    image_ops_mod = _pkg_attr("ImageOps", ImageOps)
    validate_fn = _pkg_attr("validate_image_stream", validate_image_stream)
    max_pages = max(1, int(getattr(cfg, "PREVIEW_TIFF_MAX_PAGES", TIFF_MAX_PAGES)))
    page_num = max(1, int(page_index or 1))
    if page_num > max_pages:
        raise ValueError("TIFF page index exceeds limit")

    norm_sha = (sha256 or "").strip().lower()
    valid_sha = norm_sha if _SHA256_HEX_RE.fullmatch(norm_sha) else ""
    cache_dir = None
    if valid_sha:
        cache_dir = Path(cfg.MEDIA_ROOT) / "tiff_pages" / valid_sha[:2]
        cached = cache_dir / f"{valid_sha}_p{page_num}.png"
        try:
            if cached.is_file():
                return cached.read_bytes()
        except OSError:
            pass

    max_pixels = _max_image_pixels()
    with file_field.open("rb") as source:
        validate_fn(source, ".tiff", full_decode=False)
        source.seek(0)
        try:
            with image_mod.open(source) as img:
                n_frames = max(1, int(getattr(img, "n_frames", 1) or 1))
                if page_num > n_frames:
                    raise ValueError("TIFF page out of range")
                img.seek(page_num - 1)
                _check_image_pixel_limit(img, max_pixels)
                frame = image_ops_mod.exif_transpose(img)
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


__all__ = [
    "_check_image_pixel_limit",
    "_max_image_pixels",
    "check_preview_rate_limit",
    "inspect_tiff_pages",
    "render_image_thumbnail",
    "render_tiff_page_png",
    "resolve_cached_thumbnail",
    "validate_image_stream",
    "validate_media_stream",
]
