from io import BytesIO
import logging
from pathlib import Path

from django.utils import timezone
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter, Transformation

from ..models import ArchiveGroup

logger = logging.getLogger(__name__)

WATERMARK_SENSITIVITIES = frozenset(
    {
        ArchiveGroup.Sensitivity.CONFIDENTIAL,
        ArchiveGroup.Sensitivity.SECRET,
    }
)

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


def _find_font_path() -> str | None:
    global _CACHED_FONT_PATH
    if _CACHED_FONT_PATH is not _FONT_PATH_UNSET:
        return _CACHED_FONT_PATH
    for candidate in _FONT_CANDIDATES:
        if Path(candidate).is_file():
            _CACHED_FONT_PATH = candidate
            return candidate
    _CACHED_FONT_PATH = None
    return None


def _load_watermark_font(size: int):
    font_path = _find_font_path()
    if font_path:
        try:
            return ImageFont.truetype(font_path, size=size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _render_watermark_overlay_page(width_pt: float, height_pt: float, text: str):
    safe_w = max(72.0, float(width_pt))
    safe_h = max(72.0, float(height_pt))
    max_dim = 1400.0
    scale = min(1.0, max_dim / max(safe_w, safe_h))
    px_w = max(120, int(round(safe_w * scale)))
    px_h = max(120, int(round(safe_h * scale)))

    font_size = max(14, min(32, int(round(min(px_w, px_h) * 0.036))))
    font = _load_watermark_font(font_size)

    # Measure text on a scratch draw object
    probe = Image.new("RGBA", (16, 16), (255, 255, 255, 0))
    probe_draw = ImageDraw.Draw(probe)
    try:
        bbox = probe_draw.textbbox((0, 0), text, font=font)
        text_w = max(20, bbox[2] - bbox[0])
        text_h = max(12, bbox[3] - bbox[1])
    except Exception:
        text_w = max(20, len(text) * font_size)
        text_h = max(12, int(font_size * 1.4))

    stamp_w = text_w + 48
    stamp_h = text_h + 32
    stamp = Image.new("RGBA", (stamp_w, stamp_h), (255, 255, 255, 0))
    stamp_draw = ImageDraw.Draw(stamp)
    stamp_draw.text((24, 16), text, font=font, fill=(96, 102, 112, 72))
    rotated = stamp.rotate(30, expand=True, resample=Image.Resampling.BICUBIC)

    canvas = Image.new("RGBA", (px_w, px_h), (255, 255, 255, 0))
    step_x = max(rotated.width + 60, px_w // 2)
    step_y = max(rotated.height + 60, px_h // 3)
    y = max(0, (px_h % step_y) // 4)
    row_idx = 0
    while y < px_h:
        x_offset = (step_x // 3) if (row_idx % 2 == 1) else 0
        x = x_offset
        while x < px_w:
            canvas.alpha_composite(rotated, dest=(x, y))
            x += step_x
        y += step_y
        row_idx += 1

    # Also ensure at least one centered stamp for very small pages
    if row_idx == 0:
        cx = max(0, (px_w - rotated.width) // 2)
        cy = max(0, (px_h - rotated.height) // 2)
        canvas.alpha_composite(rotated, dest=(cx, cy))

    pdf_buf = BytesIO()
    canvas.save(pdf_buf, format="PDF", resolution=72.0)
    overlay_reader = PdfReader(BytesIO(pdf_buf.getvalue()), strict=False)
    return overlay_reader.pages[0], float(px_w), float(px_h)


def apply_pdf_watermark(
    pdf_bytes: bytes,
    *,
    username: str,
    timestamp=None,
    request_id: str = "",
) -> bytes:
    if not pdf_bytes:
        raise ValueError("Empty PDF payload")
    reader = PdfReader(BytesIO(pdf_bytes), strict=False)
    if getattr(reader, "is_encrypted", False):
        try:
            res = reader.decrypt("")
            if not res:
                raise ValueError("Cannot watermark encrypted PDF")
        except Exception as exc:
            raise ValueError("Cannot watermark encrypted PDF") from exc
    if not reader.pages:
        raise ValueError("PDF contains no pages")

    text = format_watermark_text(username=username, timestamp=timestamp, request_id=request_id)
    writer = PdfWriter()
    overlay_cache: dict[tuple[float, float], tuple] = {}

    for page in reader.pages:
        mediabox = page.mediabox
        left = float(mediabox.left)
        bottom = float(mediabox.bottom)
        width_pt = max(1.0, float(mediabox.width))
        height_pt = max(1.0, float(mediabox.height))
        cache_key = (round(width_pt, 1), round(height_pt, 1))
        cached = overlay_cache.get(cache_key)
        if cached is None:
            cached = _render_watermark_overlay_page(width_pt, height_pt, text)
            overlay_cache[cache_key] = cached
        overlay_page, overlay_w, overlay_h = cached
        sx = width_pt / overlay_w
        sy = height_pt / overlay_h
        transform = Transformation().scale(sx=sx, sy=sy).translate(tx=left, ty=bottom)
        page.merge_transformed_page(overlay_page, transform, over=True)
        writer.add_page(page)

    output = BytesIO()
    writer.write(output)
    return output.getvalue()
