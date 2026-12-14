from datetime import UTC, datetime
import fcntl
import hashlib
from io import BytesIO
import logging
import os
from pathlib import Path
import tempfile
import time
import zlib

from django.conf import settings
from django.utils import timezone
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    StreamObject,
)

from ..models import ArchiveGroup

logger = logging.getLogger(__name__)

WATERMARK_SENSITIVITIES = frozenset(
    {
        ArchiveGroup.Sensitivity.CONFIDENTIAL,
        ArchiveGroup.Sensitivity.SECRET,
    }
)

WATERMARK_DISK_CACHE_TTL_SECONDS = 300
WATERMARK_DISK_CACHE_BUCKET_SECONDS = 300
WATERMARK_DISK_CACHE_MAX_BYTES = 2 * 1024 * 1024 * 1024

_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
    "/usr/share/fonts/truetype/arphic/ukai.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)

_FONT_PATH_UNSET = object()
_CACHED_FONT_PATH: str | None | object = _FONT_PATH_UNSET


class EncryptedPdfWatermarkError(ValueError):
    """Raised when an encrypted PDF requires a user password and cannot be watermarked."""


def is_watermark_required_for_material(material) -> bool:
    if material is None:
        return False
    if material.folder_id and getattr(material, "folder", None) is not None:
        folder_group = getattr(material.folder, "group", None)
        if (
            folder_group is not None
            and getattr(folder_group, "is_active", True)
            and getattr(folder_group, "sensitivity", None) in WATERMARK_SENSITIVITIES
        ):
            return True
    if "groups" in getattr(material, "_prefetched_objects_cache", {}):
        groups = material.groups.all()
        return any(
            getattr(grp, "is_active", True) and getattr(grp, "sensitivity", None) in WATERMARK_SENSITIVITIES
            for grp in groups
        )
    return material.groups.filter(is_active=True, sensitivity__in=WATERMARK_SENSITIVITIES).exists()


def format_watermark_text(*, username: str, timestamp=None, request_id: str = "") -> str:
    clean_user = " ".join(str(username or "").replace("\x00", "").split()).strip() or "user"
    ts = timestamp or timezone.now()
    if timezone.is_aware(ts):
        ts = timezone.localtime(ts)
    ts_str = ts.strftime("%Y-%m-%d %H:%M")
    req_short = str(request_id or "").replace("\x00", "").strip()[:8]
    if req_short:
        return f"{clean_user} | {ts_str} | {req_short}"
    return f"{clean_user} | {ts_str}"


def _resolve_cjk_font_path() -> str | None:
    global _CACHED_FONT_PATH
    if _CACHED_FONT_PATH is not _FONT_PATH_UNSET:
        return _CACHED_FONT_PATH
    for candidate in _FONT_CANDIDATES:
        if Path(candidate).is_file():
            _CACHED_FONT_PATH = candidate
            return candidate
    _CACHED_FONT_PATH = None
    return None


_find_font_path = _resolve_cjk_font_path


def _load_watermark_font(size: int):
    font_path = _resolve_cjk_font_path()
    if font_path:
        try:
            return ImageFont.truetype(font_path, size=size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _is_printable_ascii(text: str) -> bool:
    return bool(text) and all(0x20 <= ord(ch) <= 0x7E for ch in text)


def _escape_pdf_literal(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _build_ascii_tile_form_xobject(writer: PdfWriter, text: str) -> tuple[object, float, float]:
    font_size = 13.0
    approx_text_w = max(72.0, len(text) * font_size * 0.54)
    # 30-degree diagonal text projection inside tile
    cos_a = 0.866025
    sin_a = 0.5
    tile_w = round(max(220.0, approx_text_w * cos_a + font_size * sin_a + 64.0), 2)
    tile_h = round(max(140.0, approx_text_w * sin_a + font_size * cos_a + 56.0), 2)
    tx = round((tile_w - approx_text_w * cos_a + font_size * sin_a) * 0.5, 2)
    ty = round((tile_h - approx_text_w * sin_a - font_size * cos_a) * 0.5, 2)

    font_dict = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    ext_gstate = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/ExtGState"),
            NameObject("/ca"): FloatObject(0.16),
            NameObject("/CA"): FloatObject(0.16),
        }
    )
    resources = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_dict}),
            NameObject("/ExtGState"): DictionaryObject({NameObject("/GS1"): ext_gstate}),
        }
    )

    escaped = _escape_pdf_literal(text)
    stream_ops = (
        f"q /GS1 gs 0.38 0.40 0.44 rg BT /F1 {font_size:.1f} Tf "
        f"{cos_a:.6f} {sin_a:.6f} {-sin_a:.6f} {cos_a:.6f} {tx:.2f} {ty:.2f} Tm "
        f"({escaped}) Tj ET Q"
    ).encode("latin-1")

    form_xobj = DecodedStreamObject()
    form_xobj.set_data(stream_ops)
    form_xobj.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/FormType"): NumberObject(1),
            NameObject("/BBox"): ArrayObject(
                [FloatObject(0), FloatObject(0), FloatObject(tile_w), FloatObject(tile_h)]
            ),
            NameObject("/Resources"): resources,
        }
    )
    wm_ref = writer._add_object(form_xobj)
    return wm_ref, tile_w, tile_h


def _build_cjk_tile_form_xobject(writer: PdfWriter, text: str) -> tuple[object, float, float]:
    font_size = 20
    font = _load_watermark_font(font_size)

    probe = Image.new("RGBA", (16, 16), (255, 255, 255, 0))
    probe_draw = ImageDraw.Draw(probe)
    try:
        bbox = probe_draw.textbbox((0, 0), text, font=font)
        text_w = max(24, bbox[2] - bbox[0])
        text_h = max(14, bbox[3] - bbox[1])
    except Exception:
        text_w = max(24, len(text) * font_size)
        text_h = max(14, int(font_size * 1.4))

    stamp = Image.new("RGBA", (text_w + 24, text_h + 18), (255, 255, 255, 0))
    stamp_draw = ImageDraw.Draw(stamp)
    stamp_draw.text((12, 9), text, font=font, fill=(96, 102, 112, 76))
    rotated = stamp.rotate(30, expand=True, resample=Image.Resampling.BICUBIC)

    # Keep tile memory compact O(1) regardless of text length or page count
    max_tile_w, max_tile_h = 320, 200
    if rotated.width > max_tile_w or rotated.height > max_tile_h:
        ratio = min(max_tile_w / rotated.width, max_tile_h / rotated.height)
        new_size = (max(32, int(round(rotated.width * ratio))), max(24, int(round(rotated.height * ratio))))
        rotated = rotated.resize(new_size, resample=Image.Resampling.LANCZOS)

    tile_img = Image.new("RGBA", (rotated.width + 24, rotated.height + 24), (255, 255, 255, 0))
    tile_img.alpha_composite(rotated, dest=(12, 12))

    px_w, px_h = tile_img.size
    rgb_compressed = zlib.compress(tile_img.convert("RGB").tobytes(), level=6)
    alpha_compressed = zlib.compress(tile_img.getchannel("A").tobytes(), level=6)

    smask_obj = StreamObject()
    smask_obj._data = alpha_compressed
    smask_obj.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(px_w),
            NameObject("/Height"): NumberObject(px_h),
            NameObject("/ColorSpace"): NameObject("/DeviceGray"),
            NameObject("/BitsPerComponent"): NumberObject(8),
            NameObject("/Filter"): NameObject("/FlateDecode"),
        }
    )
    smask_ref = writer._add_object(smask_obj)

    img_obj = StreamObject()
    img_obj._data = rgb_compressed
    img_obj.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(px_w),
            NameObject("/Height"): NumberObject(px_h),
            NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
            NameObject("/BitsPerComponent"): NumberObject(8),
            NameObject("/Filter"): NameObject("/FlateDecode"),
            NameObject("/SMask"): smask_ref,
        }
    )
    img_ref = writer._add_object(img_obj)

    tile_w = float(px_w)
    tile_h = float(px_h)
    form_ops = f"q {tile_w:.2f} 0 0 {tile_h:.2f} 0 0 cm /Im1 Do Q".encode("ascii")
    form_xobj = DecodedStreamObject()
    form_xobj.set_data(form_ops)
    form_xobj.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/FormType"): NumberObject(1),
            NameObject("/BBox"): ArrayObject(
                [FloatObject(0), FloatObject(0), FloatObject(tile_w), FloatObject(tile_h)]
            ),
            NameObject("/Resources"): DictionaryObject(
                {
                    NameObject("/XObject"): DictionaryObject({NameObject("/Im1"): img_ref}),
                }
            ),
        }
    )
    wm_ref = writer._add_object(form_xobj)
    return wm_ref, tile_w, tile_h


def _build_page_tile_stream(
    *,
    left: float,
    bottom: float,
    width_pt: float,
    height_pt: float,
    tile_w: float,
    tile_h: float,
) -> bytes:
    scale = min(1.0, (width_pt * 0.9) / tile_w, (height_pt * 0.9) / tile_h)
    scale = max(0.25, scale)
    draw_w = tile_w * scale
    draw_h = tile_h * scale

    step_x = max(draw_w + 48.0, width_pt / 2.2)
    step_y = max(draw_h + 48.0, height_pt / 3.2)

    # Cap per-page tile draws on huge poster pages to keep stream tiny and fast
    cols = max(1, min(4, int((width_pt + step_x - 1) // step_x)))
    rows = max(1, min(5, int((height_pt + step_y - 1) // step_y)))
    if cols > 1:
        step_x = max(draw_w + 24.0, width_pt / cols)
    if rows > 1:
        step_y = max(draw_h + 24.0, height_pt / rows)

    lines: list[str] = ["q"]
    y_start = bottom + max(0.0, (height_pt - rows * draw_h) / (rows + 1))
    drawn = 0
    for row_idx in range(rows):
        ty = y_start + row_idx * step_y
        if ty >= bottom + height_pt:
            continue
        x_stagger = (step_x * 0.3) if (row_idx % 2 == 1 and cols > 1) else 0.0
        for col_idx in range(cols):
            tx = left + x_stagger + col_idx * step_x
            if tx >= left + width_pt:
                continue
            lines.append(f"q {scale:.4f} 0 0 {scale:.4f} {tx:.2f} {ty:.2f} cm /Wm Do Q")
            drawn += 1

    if drawn == 0:
        cx = left + max(0.0, (width_pt - draw_w) * 0.5)
        cy = bottom + max(0.0, (height_pt - draw_h) * 0.5)
        lines.append(f"q {scale:.4f} 0 0 {scale:.4f} {cx:.2f} {cy:.2f} cm /Wm Do Q")

    lines.append("Q")
    return ("\n".join(lines) + "\n").encode("ascii")


def _apply_watermark_to_reader(
    reader: PdfReader,
    *,
    username: str,
    timestamp=None,
    request_id: str = "",
) -> PdfWriter:
    if getattr(reader, "is_encrypted", False):
        try:
            res = reader.decrypt("")
            if not res:
                raise EncryptedPdfWatermarkError("Encrypted PDF cannot be watermarked")
        except EncryptedPdfWatermarkError:
            raise
        except Exception as exc:
            raise EncryptedPdfWatermarkError("Encrypted PDF cannot be watermarked") from exc

    try:
        pages = list(reader.pages)
    except (PdfReadError, NotImplementedError, Exception) as exc:
        if getattr(reader, "is_encrypted", False):
            raise EncryptedPdfWatermarkError("Encrypted PDF cannot be watermarked") from exc
        raise ValueError("Unable to read PDF pages") from exc

    if not pages:
        raise ValueError("PDF contains no pages")

    text = format_watermark_text(username=username, timestamp=timestamp, request_id=request_id)
    writer = PdfWriter()

    if _is_printable_ascii(text):
        wm_ref, tile_w, tile_h = _build_ascii_tile_form_xobject(writer, text)
    else:
        wm_ref, tile_w, tile_h = _build_cjk_tile_form_xobject(writer, text)

    q_stream = DecodedStreamObject()
    q_stream.set_data(b"q\n")
    q_ref = writer._add_object(q_stream)

    end_q_stream = DecodedStreamObject()
    end_q_stream.set_data(b"\nQ\n")
    end_q_ref = writer._add_object(end_q_stream)

    tile_stream_cache: dict[tuple[float, float, float, float], object] = {}

    for page in pages:
        out_page = writer.add_page(page)
        mediabox = out_page.mediabox
        left = float(mediabox.left)
        bottom = float(mediabox.bottom)
        width_pt = max(1.0, float(mediabox.width))
        height_pt = max(1.0, float(mediabox.height))

        # Attach shared /Wm Form XObject without mutating shared resource dicts across pages
        raw_res = out_page.get("/Resources")
        res_obj = raw_res.get_object() if raw_res is not None else None
        res_dict = DictionaryObject(res_obj) if isinstance(res_obj, DictionaryObject) else DictionaryObject()
        raw_xobj = res_dict.get("/XObject")
        xobj_obj = raw_xobj.get_object() if raw_xobj is not None else None
        xobj_dict = DictionaryObject(xobj_obj) if isinstance(xobj_obj, DictionaryObject) else DictionaryObject()
        xobj_dict[NameObject("/Wm")] = wm_ref
        res_dict[NameObject("/XObject")] = xobj_dict
        out_page[NameObject("/Resources")] = res_dict

        cache_key = (round(left, 1), round(bottom, 1), round(width_pt, 1), round(height_pt, 1))
        wm_ops_ref = tile_stream_cache.get(cache_key)
        if wm_ops_ref is None:
            wm_ops = DecodedStreamObject()
            wm_ops.set_data(
                _build_page_tile_stream(
                    left=left,
                    bottom=bottom,
                    width_pt=width_pt,
                    height_pt=height_pt,
                    tile_w=tile_w,
                    tile_h=tile_h,
                )
            )
            wm_ops_ref = writer._add_object(wm_ops)
            tile_stream_cache[cache_key] = wm_ops_ref

        orig_contents = out_page.get("/Contents")
        if orig_contents is None:
            new_contents = ArrayObject([wm_ops_ref])
        else:
            resolved = orig_contents.get_object()
            if isinstance(resolved, ArrayObject):
                new_contents = ArrayObject([q_ref, *list(resolved), end_q_ref, wm_ops_ref])
            else:
                new_contents = ArrayObject([q_ref, orig_contents, end_q_ref, wm_ops_ref])
        out_page[NameObject("/Contents")] = new_contents

    return writer


def apply_pdf_watermark_to_file(
    source_path: str | Path,
    output_path: str | Path,
    *,
    username: str,
    timestamp=None,
    request_id: str = "",
) -> Path:
    src = Path(source_path)
    dst = Path(output_path)
    if not src.is_file() or src.stat().st_size == 0:
        raise ValueError("Empty PDF payload")
    try:
        reader = PdfReader(str(src), strict=False)
    except PdfReadError as exc:
        raise ValueError("Invalid PDF payload") from exc

    writer = _apply_watermark_to_reader(
        reader,
        username=username,
        timestamp=timestamp,
        request_id=request_id,
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    with dst.open("wb") as out_fh:
        writer.write(out_fh)
    return dst


def apply_pdf_watermark(
    pdf_bytes: bytes,
    *,
    username: str,
    timestamp=None,
    request_id: str = "",
) -> bytes:
    if not pdf_bytes:
        raise ValueError("Empty PDF payload")
    try:
        reader = PdfReader(BytesIO(pdf_bytes), strict=False)
    except PdfReadError as exc:
        raise ValueError("Invalid PDF payload") from exc

    writer = _apply_watermark_to_reader(
        reader,
        username=username,
        timestamp=timestamp,
        request_id=request_id,
    )
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def resolve_watermark_cache_dir() -> Path:
    configured = str(getattr(settings, "WATERMARK_DISK_CACHE_DIR", "") or "").strip()
    if configured:
        return Path(configured)
    return Path(settings.MEDIA_ROOT) / "_watermark_cache"


_ORIG_RESOLVE_WATERMARK_CACHE_DIR = resolve_watermark_cache_dir


def _watermark_cache_dir() -> Path:
    return resolve_watermark_cache_dir()


_ORIG_WATERMARK_CACHE_DIR = _watermark_cache_dir


def _effective_watermark_cache_dir() -> Path:
    if _watermark_cache_dir is not _ORIG_WATERMARK_CACHE_DIR:
        return _watermark_cache_dir()
    return resolve_watermark_cache_dir()


def is_watermark_disk_cache_enabled() -> bool:
    ttl = max(
        0,
        int(
            getattr(
                settings,
                "WATERMARK_DISK_CACHE_TTL_SECONDS",
                WATERMARK_DISK_CACHE_TTL_SECONDS,
            )
            or 0
        ),
    )
    if ttl <= 0:
        return False
    try:
        return bool(str(resolve_watermark_cache_dir()).strip())
    except Exception:
        return False


def _compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def get_or_build_watermarked_pdf_file(
    source_path: str | Path,
    *,
    file_sha256: str = "",
    watermark_identity: str,
    username: str = "",
    watermark_username: str = "",
    request_id: str = "",
    ttl_seconds: int | None = None,
) -> Path:
    src = Path(source_path)
    if not src.is_file():
        raise OSError(f"Source PDF not found: {src}")

    effective_sha = (file_sha256 or "").strip().lower() or _compute_file_sha256(src)
    effective_user = (username or watermark_username or "").strip() or "user"
    effective_ttl = max(
        0,
        int(
            ttl_seconds
            if ttl_seconds is not None
            else getattr(settings, "WATERMARK_DISK_CACHE_TTL_SECONDS", WATERMARK_DISK_CACHE_TTL_SECONDS)
        ),
    )
    bucket_seconds = max(
        1,
        int(getattr(settings, "WATERMARK_DISK_CACHE_BUCKET_SECONDS", WATERMARK_DISK_CACHE_BUCKET_SECONDS)),
    )
    now_ts = time.time()
    bucket = int(now_ts // bucket_seconds)
    bucket_ts = datetime.fromtimestamp(bucket * bucket_seconds, tz=UTC)

    cache_key = hashlib.sha256(
        f"v1|{effective_sha}|{watermark_identity}|{effective_user}|{bucket}".encode()
    ).hexdigest()
    cache_dir = _effective_watermark_cache_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)
    target_path = cache_dir / f"{cache_key}.pdf"

    def _try_cache_hit() -> Path | None:
        if effective_ttl <= 0:
            return None
        check_ts = time.time()
        try:
            if target_path.is_file() and not target_path.is_symlink():
                st = target_path.stat()
                if st.st_size > 0 and (check_ts - st.st_mtime) <= effective_ttl:
                    return target_path
        except OSError:
            pass
        return None

    hit = _try_cache_hit()
    if hit is not None:
        return hit

    lock_path = cache_dir / f"{cache_key}.lock"
    tmp_path: Path | None = None
    lock_fd: int | None = None
    try:
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

        hit = _try_cache_hit()
        if hit is not None:
            return hit

        with tempfile.NamedTemporaryFile(
            dir=cache_dir,
            prefix=f".wm_{cache_key[:12]}_",
            suffix=".pdf.tmp",
            delete=False,
        ) as tmp_fh:
            tmp_path = Path(tmp_fh.name)
        # Always omit request_id in cached watermark builds so concurrent Range requests match byte-for-byte
        apply_pdf_watermark_to_file(
            src,
            tmp_path,
            username=effective_user,
            timestamp=bucket_ts,
            request_id="",
        )
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target_path)
        tmp_path = None
        return target_path
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(lock_fd)
            except OSError:
                pass


def prune_watermark_disk_cache(
    *,
    ttl_seconds: int | None = None,
    max_age_seconds: int | None = None,
    max_bytes: int | None = None,
) -> dict[str, int]:
    cache_dir = _effective_watermark_cache_dir()
    if not cache_dir.is_dir():
        return {"removed_files": 0, "reclaimed_bytes": 0}

    eff_ttl = max(
        0,
        int(
            ttl_seconds
            if ttl_seconds is not None
            else (
                max_age_seconds
                if max_age_seconds is not None
                else getattr(settings, "WATERMARK_DISK_CACHE_TTL_SECONDS", WATERMARK_DISK_CACHE_TTL_SECONDS)
            )
        ),
    )
    eff_max_bytes = max(
        0,
        int(
            max_bytes
            if max_bytes is not None
            else getattr(settings, "WATERMARK_DISK_CACHE_MAX_BYTES", WATERMARK_DISK_CACHE_MAX_BYTES)
        ),
    )

    now_ts = time.time()
    removed_files = 0
    reclaimed_bytes = 0
    surviving: list[tuple[float, int, Path]] = []

    try:
        entries = list(cache_dir.iterdir())
    except OSError:
        return {"removed_files": 0, "reclaimed_bytes": 0}

    for entry in entries:
        if entry.is_symlink():
            continue
        try:
            if not entry.is_file():
                continue
            st = entry.stat()
        except OSError:
            continue

        age = now_ts - st.st_mtime
        if entry.name.endswith(".lock"):
            if age > max(300, eff_ttl):
                try:
                    entry.unlink()
                except OSError:
                    pass
            continue
        if entry.name.endswith(".pdf.tmp"):
            if age > max(300, eff_ttl):
                try:
                    entry.unlink()
                    removed_files += 1
                    reclaimed_bytes += st.st_size
                except OSError:
                    pass
            continue

        if age > eff_ttl:
            try:
                entry.unlink()
                removed_files += 1
                reclaimed_bytes += st.st_size
            except OSError:
                pass
        else:
            surviving.append((st.st_mtime, st.st_size, entry))

    total_bytes = sum(size for _, size, _ in surviving)
    if total_bytes > eff_max_bytes:
        surviving.sort(key=lambda item: item[0])
        for _, size, entry in surviving:
            if total_bytes <= eff_max_bytes:
                break
            try:
                entry.unlink()
                removed_files += 1
                reclaimed_bytes += size
                total_bytes -= size
            except OSError:
                pass

    return {"removed_files": removed_files, "reclaimed_bytes": reclaimed_bytes}
