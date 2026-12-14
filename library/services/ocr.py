from collections.abc import Sequence
from dataclasses import dataclass, field
import inspect
import json
import logging
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time

from django.conf import settings
from PIL import Image, ImageChops, ImageFilter, ImageOps
from pypdf import PdfReader
import requests

from .telemetry import record_ocr_metric

logger = logging.getLogger(__name__)

OCR_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"})
PAGE_BREAK_SEPARATOR = "\n\f\n"
_PAGE_PNG_RE = re.compile(r"(\d+)\.png$")
_WHITESPACE_RE = re.compile(r"\s+")

_RAPIDOCR_LOCK = threading.Lock()
_RAPIDOCR_ENGINE = None
_RAPIDOCR_UNAVAILABLE = False

_IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}


@dataclass(slots=True)
class OCRResult:
    pages: list[tuple[int, str]]
    combined_text: str
    backend_used: str
    ocr_applied: bool
    page_count: int
    avg_chars_per_page: float
    status: str = "ok"
    attempted_pages: int = 0
    succeeded_pages: int = 0
    failed_pages: list[int] = field(default_factory=list)
    timed_out: bool = False
    skipped_pages_over_limit: int = 0

    def to_extraction_meta(self) -> dict:
        failed = list(self.failed_pages or [])
        return {
            "ocr_applied": bool(self.ocr_applied),
            "ocr_backend": self.backend_used,
            "ocr_status": self.status,
            "page_count": self.page_count,
            "avg_chars_per_page": round(self.avg_chars_per_page, 2),
            "ocr_attempted_pages": int(self.attempted_pages or 0),
            "ocr_succeeded_pages": int(self.succeeded_pages or 0),
            "ocr_failed_pages": failed[:50],
            "ocr_failed_page_count": len(failed),
            "ocr_timed_out": bool(self.timed_out),
        }


def _call_with_supported_kwargs(fn, *args, **kwargs):
    target = fn
    side_effect = getattr(fn, "side_effect", None)
    if callable(side_effect):
        target = side_effect
    try:
        sig = inspect.signature(target)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(*args, **filtered)


def effective_char_count(text: str) -> int:
    if not text:
        return 0
    return len(_WHITESPACE_RE.sub("", str(text)))


def combine_ocr_pages(pages: list[tuple[int, str]], *, max_chars: int = 1_000_000) -> str:
    if not pages:
        return ""
    cleaned_pages = [(int(num), (txt or "").replace("\x00", "").strip()) for num, txt in pages]
    if len(cleaned_pages) == 1:
        return cleaned_pages[0][1][:max_chars]
    if not any(txt for _, txt in cleaned_pages):
        return ""
    pieces: list[str] = []
    total = 0
    sep_len = len(PAGE_BREAK_SEPARATOR)
    for idx, (_, txt) in enumerate(cleaned_pages):
        prefix = PAGE_BREAK_SEPARATOR if idx > 0 else ""
        remaining = max_chars - total - len(prefix)
        if remaining <= 0:
            break
        if len(txt) > remaining:
            txt = txt[:remaining]
        if prefix:
            pieces.append(prefix)
            total += sep_len
        pieces.append(txt)
        total += len(txt)
        if total >= max_chars:
            break
    return "".join(pieces)[:max_chars]


def _ocr_enabled_and_backend(backend_override: str | None = None) -> tuple[bool, str]:
    enabled = bool(getattr(settings, "OCR_ENABLED", True))
    backend = (backend_override or getattr(settings, "OCR_BACKEND", "auto") or "auto").strip().lower()
    if not enabled or backend == "none":
        return False, "none"
    return True, backend


def should_run_ocr(
    extension: str,
    extracted_text: str,
    page_count: int = 1,
    *,
    min_chars_per_page: int | None = None,
) -> bool:
    enabled, _ = _ocr_enabled_and_backend()
    if not enabled:
        return False
    ext = (extension or "").lower()
    if ext in OCR_IMAGE_EXTENSIONS:
        return True
    if ext == ".pdf":
        threshold = (
            max(1, int(min_chars_per_page))
            if min_chars_per_page is not None
            else max(1, int(getattr(settings, "OCR_MIN_CHARS_PER_PAGE", 30)))
        )
        pages = max(1, int(page_count or 1))
        avg = effective_char_count(extracted_text) / pages
        return avg < threshold
    return False


def select_pdf_pages_for_ocr(
    pages_text: Sequence[str],
    *,
    min_chars_per_page: int | None = None,
    max_pages: int | None = None,
    evaluated_pages: int | None = None,
) -> tuple[list[int], int]:
    eff_min_chars = (
        max(1, int(min_chars_per_page))
        if min_chars_per_page is not None
        else max(1, int(getattr(settings, "OCR_MIN_CHARS_PER_PAGE", 30)))
    )
    eff_max_pages = (
        max(1, int(max_pages)) if max_pages is not None else max(1, int(getattr(settings, "OCR_MAX_PAGES", 100)))
    )
    total_pages = len(pages_text)
    scan_limit = min(total_pages, eff_max_pages)
    if evaluated_pages is not None:
        scan_limit = min(scan_limit, max(0, int(evaluated_pages)))
    low_pages = [
        page_no for page_no in range(1, scan_limit + 1) if effective_char_count(pages_text[page_no - 1]) < eff_min_chars
    ]
    skipped_over_limit = max(0, total_pages - eff_max_pages)
    return low_pages, skipped_over_limit


def merge_pdf_page_texts(
    existing_pages: Sequence[str],
    ocr_pages: Sequence[tuple[int, str]],
    *,
    max_chars: int = 1_000_000,
) -> str:
    merged = [(page or "").replace("\x00", "").strip() for page in existing_pages]
    for page_no, ocr_text in ocr_pages:
        try:
            page_idx = int(page_no)
        except (TypeError, ValueError):
            continue
        if page_idx < 1:
            continue
        while len(merged) < page_idx:
            merged.append("")
        cleaned_ocr = (ocr_text or "").replace("\x00", "").strip()
        if effective_char_count(cleaned_ocr) > effective_char_count(merged[page_idx - 1]):
            merged[page_idx - 1] = cleaned_ocr
    if not any(merged):
        return ""
    return combine_ocr_pages([(idx, txt) for idx, txt in enumerate(merged, start=1)], max_chars=max_chars)


def _resolve_backend_chain(backend: str, *, http_url: str) -> list[str]:
    if backend == "auto":
        chain: list[str] = []
        if http_url:
            chain.append("http")
        chain.extend(["rapidocr", "tesseract"])
        return chain
    if backend in {"http", "rapidocr", "tesseract"}:
        return [backend]
    return []


def _parse_http_ocr_payload(payload) -> list[tuple[int, str]] | None:
    if not isinstance(payload, dict):
        return None
    raw_pages = payload.get("pages")
    if isinstance(raw_pages, list) and raw_pages:
        parsed: list[tuple[int, str]] = []
        for idx, item in enumerate(raw_pages, start=1):
            if isinstance(item, dict):
                page_num = item.get("page") or item.get("page_number") or idx
                try:
                    page_num_int = max(1, int(page_num))
                except (TypeError, ValueError):
                    page_num_int = idx
                text = str(item.get("text") or item.get("markdown") or item.get("content") or "").strip()
                parsed.append((page_num_int, text))
            elif isinstance(item, str):
                parsed.append((idx, item.strip()))
        if parsed:
            return parsed
    for key in ("text", "markdown", "content", "result"):
        val = payload.get(key)
        if isinstance(val, str):
            return [(1, val.strip())]
    return None


def _read_http_ocr_json(resp, *, max_bytes: int):
    raw_headers = getattr(resp, "headers", None)
    if raw_headers is not None and hasattr(raw_headers, "get"):
        cl_val = raw_headers.get("Content-Length")
        if isinstance(cl_val, (str, int)) and str(cl_val).strip().isdigit():
            if int(str(cl_val).strip()) > max_bytes:
                logger.warning("ocr.http_response_too_large content_length=%s", cl_val)
                return None

    chunks: list[bytes] = []
    total_bytes = 0
    saw_bytes = False
    iter_fn = getattr(resp, "iter_content", None)
    if callable(iter_fn):
        for chunk in iter_fn(chunk_size=65536):
            if isinstance(chunk, (bytes, bytearray)):
                saw_bytes = True
                if not chunk:
                    continue
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    logger.warning("ocr.http_response_too_large bytes=%s", total_bytes)
                    return None
                chunks.append(bytes(chunk))

    if saw_bytes and chunks:
        return json.loads(b"".join(chunks).decode("utf-8", errors="replace"))

    raw_content = getattr(resp, "content", None)
    if isinstance(raw_content, (bytes, bytearray)):
        if len(raw_content) > max_bytes:
            logger.warning("ocr.http_response_too_large content_bytes=%s", len(raw_content))
            return None
        if raw_content:
            return json.loads(bytes(raw_content).decode("utf-8", errors="replace"))

    return resp.json()


def _run_http_ocr(
    file_path: Path,
    *,
    extension: str,
    url: str,
    token: str,
    timeout: int,
    page_numbers: Sequence[int] | None = None,
    max_pages: int | None = None,
    deadline: float | None = None,
) -> list[tuple[int, str]] | None:
    lowered_url = (url or "").strip()
    if not lowered_url.startswith(("http://", "https://")):
        return None
    eff_timeout = float(max(1, int(timeout)))
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        eff_timeout = max(1.0, min(eff_timeout, remaining))
    max_bytes = max(1024, int(getattr(settings, "OCR_HTTP_MAX_RESPONSE_BYTES", 16 * 1024 * 1024)))
    mime = "application/pdf" if extension == ".pdf" else _IMAGE_MIME_TYPES.get(extension, "application/octet-stream")
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = None
    try:
        with file_path.open("rb") as fh:
            resp = requests.post(
                lowered_url,
                files={"file": (file_path.name, fh, mime)},
                headers=headers,
                timeout=eff_timeout,
                allow_redirects=False,
                stream=True,
            )
        if 300 <= resp.status_code < 400:
            logger.warning("ocr.http_redirect_rejected status=%s", resp.status_code)
            return None
        if resp.status_code >= 400:
            logger.warning("ocr.http_failed status=%s", resp.status_code)
            return None
        payload = _read_http_ocr_json(resp, max_bytes=max_bytes)
        parsed = _parse_http_ocr_payload(payload)
        if parsed is None:
            return None
        if max_pages is not None:
            parsed = [(p, t) for p, t in parsed if 1 <= p <= max_pages]
        if page_numbers is not None:
            allowed = {int(p) for p in page_numbers}
            parsed = [(p, t) for p, t in parsed if p in allowed]
        if not parsed:
            return None
        return parsed
    except Exception as exc:
        logger.warning("ocr.http_error err=%s", type(exc).__name__)
        return None
    finally:
        if resp is not None:
            close_fn = getattr(resp, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass


def _get_rapidocr_engine():
    global _RAPIDOCR_ENGINE, _RAPIDOCR_UNAVAILABLE
    if _RAPIDOCR_UNAVAILABLE:
        return None
    if _RAPIDOCR_ENGINE is not None:
        return _RAPIDOCR_ENGINE
    with _RAPIDOCR_LOCK:
        if _RAPIDOCR_ENGINE is not None:
            return _RAPIDOCR_ENGINE
        if _RAPIDOCR_UNAVAILABLE:
            return None
        try:
            from rapidocr_onnxruntime import RapidOCR

            _RAPIDOCR_ENGINE = RapidOCR()
        except Exception:
            _RAPIDOCR_UNAVAILABLE = True
            return None
        return _RAPIDOCR_ENGINE


def _run_rapidocr_images(
    image_pages: list[tuple[int, Path]],
    *,
    deadline: float | None = None,
    stats: dict | None = None,
) -> list[tuple[int, str]] | None:
    engine = _get_rapidocr_engine()
    if engine is None:
        return None
    pages: list[tuple[int, str]] = []
    failed_pages: list[int] = []
    attempted = 0
    timed_out = False
    for page_num, img_path in image_pages:
        if deadline is not None and (deadline - time.monotonic()) <= 0:
            timed_out = True
            break
        attempted += 1
        try:
            result, _ = engine(str(img_path))
        except Exception as exc:
            logger.warning("ocr.rapidocr_page_error page=%s err=%s", page_num, type(exc).__name__)
            failed_pages.append(int(page_num))
            continue
        lines = []
        for row in result or []:
            if isinstance(row, (list, tuple)) and len(row) >= 2 and row[1]:
                lines.append(str(row[1]).strip())
        pages.append((page_num, "\n".join(line for line in lines if line)))
    if stats is not None:
        stats["attempted_pages"] = attempted
        stats["succeeded_pages"] = len(pages)
        stats["failed_pages"] = failed_pages
        stats["timed_out"] = timed_out
    if not pages:
        return None
    return pages


def _flatten_shaded_background(src_path: Path, dst_path: Path) -> Path:
    with Image.open(src_path) as im:
        gray = im.convert("L")
        bg = gray.filter(ImageFilter.BoxBlur(18))
        flat = ImageOps.autocontrast(ImageChops.invert(ImageChops.subtract(bg, gray)), cutoff=0.5)
        flat.save(dst_path, format="PNG")
    return dst_path


def _invoke_tesseract(
    tesseract_bin: str,
    img_path: Path,
    *,
    timeout: int,
    psm: int | None = None,
) -> tuple[int, str]:
    extra = ["--psm", str(psm)] if psm is not None else []
    proc = subprocess.run(
        [tesseract_bin, str(img_path), "stdout", "-l", "chi_sim+eng", *extra],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        proc = subprocess.run(
            [tesseract_bin, str(img_path), "stdout", "-l", "eng", *extra],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    return proc.returncode, (proc.stdout or "").strip()


def _run_tesseract_images(
    image_pages: list[tuple[int, Path]],
    *,
    timeout: int,
    deadline: float | None = None,
    stats: dict | None = None,
) -> list[tuple[int, str]] | None:
    tesseract_bin = shutil.which("tesseract")
    if not tesseract_bin:
        return None
    pages: list[tuple[int, str]] = []
    failed_pages: list[int] = []
    attempted = 0
    timed_out = False
    for page_num, img_path in image_pages:
        call_timeout = max(1.0, float(timeout))
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            call_timeout = max(1.0, min(call_timeout, remaining))
        attempted += 1
        try:
            rc, best_text = _invoke_tesseract(tesseract_bin, img_path, timeout=call_timeout)
            if rc != 0:
                logger.warning("ocr.tesseract_nonzero page=%s rc=%s", page_num, rc)
                failed_pages.append(int(page_num))
                continue
            if effective_char_count(best_text) < 15:
                flat_timeout = call_timeout
                can_flatten = True
                if deadline is not None:
                    rem_flat = deadline - time.monotonic()
                    if rem_flat <= 1.0:
                        can_flatten = False
                    else:
                        flat_timeout = max(1.0, min(call_timeout, rem_flat))
                if can_flatten:
                    try:
                        with tempfile.TemporaryDirectory(prefix="teaminfo-tess-flat-") as flat_dir:
                            flat_path = _flatten_shaded_background(img_path, Path(flat_dir) / "flat.png")
                            rc2, flat_text = _invoke_tesseract(tesseract_bin, flat_path, timeout=flat_timeout, psm=6)
                            if rc2 == 0 and effective_char_count(flat_text) > effective_char_count(best_text):
                                best_text = flat_text
                    except Exception as exc:
                        logger.debug("ocr.tesseract_flatten_skip page=%s err=%s", page_num, type(exc).__name__)
            pages.append((page_num, best_text))
        except Exception as exc:
            logger.warning("ocr.tesseract_error page=%s err=%s", page_num, type(exc).__name__)
            failed_pages.append(int(page_num))
    if stats is not None:
        stats["attempted_pages"] = attempted
        stats["succeeded_pages"] = len(pages)
        stats["failed_pages"] = failed_pages
        stats["timed_out"] = timed_out
    if not pages:
        return None
    return pages


def _collect_rendered_pngs(
    output_dir: Path, *, max_pages: int, allowed_pages: set[int] | None = None
) -> list[tuple[int, Path]]:
    rendered: list[tuple[int, Path]] = []
    for png_path in output_dir.glob("page-*.png"):
        match = _PAGE_PNG_RE.search(png_path.name)
        page_num = int(match.group(1)) if match else len(rendered) + 1
        if allowed_pages is not None and page_num not in allowed_pages:
            continue
        rendered.append((page_num, png_path))
    rendered.sort(key=lambda item: item[0])
    return rendered[:max_pages]


def _group_contiguous_pages(page_numbers: Sequence[int]) -> list[tuple[int, int]]:
    ordered = sorted({int(p) for p in page_numbers if int(p) >= 1})
    if not ordered:
        return []
    runs: list[tuple[int, int]] = []
    start = prev = ordered[0]
    for p in ordered[1:]:
        if p == prev + 1:
            prev = p
        else:
            runs.append((start, prev))
            start = prev = p
    runs.append((start, prev))
    return runs


def _infer_pdf_page_count(pdf_path: Path, *, max_pages: int) -> int:
    try:
        reader = PdfReader(str(pdf_path), strict=False)
        count = len(reader.pages)
        if count > 0:
            return min(max_pages, count)
    except Exception:
        pass
    pdfinfo_bin = shutil.which("pdfinfo")
    if pdfinfo_bin:
        try:
            proc = subprocess.run(
                [pdfinfo_bin, str(pdf_path)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0:
                m = re.search(r"^Pages:\s*(\d+)", proc.stdout or "", re.MULTILINE)
                if m:
                    return min(max_pages, max(1, int(m.group(1))))
        except Exception:
            pass
    return min(max_pages, 50)


def _render_pdf_pages(
    pdf_path: Path,
    output_dir: Path,
    *,
    max_pages: int,
    timeout: int,
    dpi: int = 150,
    first_page: int | None = None,
    last_page: int | None = None,
    page_numbers: Sequence[int] | None = None,
    deadline: float | None = None,
) -> list[tuple[int, Path]]:
    pdftoppm_bin = shutil.which("pdftoppm")
    if not pdftoppm_bin:
        return []
    output_dir.mkdir(parents=True, exist_ok=True)
    prefix = output_dir / "page"
    eff_dpi = max(72, int(dpi))

    if page_numbers is not None:
        target_pages = sorted({int(p) for p in page_numbers if 1 <= int(p) <= max_pages})[:max_pages]
        if not target_pages:
            return []
        runs = _group_contiguous_pages(target_pages)
        eff_deadline = deadline if deadline is not None else (time.monotonic() + max(1, int(timeout)))
        for run_start, run_end in runs:
            remaining = eff_deadline - time.monotonic()
            if remaining <= 0:
                break
            call_timeout = max(1.0, min(float(timeout), remaining))
            run_ok = False
            try:
                proc = subprocess.run(
                    [
                        pdftoppm_bin,
                        "-png",
                        "-r",
                        str(eff_dpi),
                        "-f",
                        str(run_start),
                        "-l",
                        str(run_end),
                        str(pdf_path),
                        str(prefix),
                    ],
                    capture_output=True,
                    timeout=call_timeout,
                    check=False,
                )
                if proc.returncode == 0:
                    run_ok = True
                else:
                    logger.warning("ocr.pdftoppm_nonzero rc=%s f=%s l=%s", proc.returncode, run_start, run_end)
            except Exception as exc:
                logger.warning("ocr.pdftoppm_error err=%s f=%s l=%s", type(exc).__name__, run_start, run_end)
            if not run_ok and run_end > run_start:
                for page_num in range(run_start, run_end + 1):
                    rem_page = eff_deadline - time.monotonic()
                    if rem_page <= 0:
                        break
                    per_timeout = max(1.0, min(30.0, rem_page))
                    try:
                        subprocess.run(
                            [
                                pdftoppm_bin,
                                "-png",
                                "-r",
                                str(eff_dpi),
                                "-f",
                                str(page_num),
                                "-l",
                                str(page_num),
                                str(pdf_path),
                                str(prefix),
                            ],
                            capture_output=True,
                            timeout=per_timeout,
                            check=False,
                        )
                    except Exception:
                        pass
        return _collect_rendered_pngs(output_dir, max_pages=max_pages, allowed_pages=set(target_pages))

    eff_last = int(last_page if last_page is not None else max_pages)
    cmd = [pdftoppm_bin, "-png", "-r", str(eff_dpi)]
    if first_page is not None:
        cmd.extend(["-f", str(int(first_page))])
    cmd.extend(["-l", str(eff_last), str(pdf_path), str(prefix)])

    batch_ok = False
    started = time.monotonic()
    eff_deadline = deadline if deadline is not None else (started + max(1, int(timeout)))
    remaining_batch = eff_deadline - time.monotonic()
    if remaining_batch <= 0:
        return []
    batch_timeout = max(1.0, min(float(timeout), remaining_batch))
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=batch_timeout,
            check=False,
        )
        if proc.returncode == 0:
            batch_ok = True
        else:
            logger.warning("ocr.pdftoppm_nonzero rc=%s", proc.returncode)
    except Exception as exc:
        logger.warning("ocr.pdftoppm_error err=%s", type(exc).__name__)

    if batch_ok:
        return _collect_rendered_pngs(output_dir, max_pages=max_pages)

    if first_page is not None:
        return []

    # Per-page fallback so a single corrupt page does not discard all remaining PDF pages
    total_pages = _infer_pdf_page_count(pdf_path, max_pages=max_pages)
    consecutive_failures = 0
    for page_num in range(1, total_pages + 1):
        remaining = eff_deadline - time.monotonic()
        if remaining <= 0:
            break
        per_timeout = max(1.0, min(30.0, remaining))
        try:
            proc = subprocess.run(
                [
                    pdftoppm_bin,
                    "-png",
                    "-r",
                    str(eff_dpi),
                    "-f",
                    str(page_num),
                    "-l",
                    str(page_num),
                    str(pdf_path),
                    str(prefix),
                ],
                capture_output=True,
                timeout=per_timeout,
                check=False,
            )
            if proc.returncode == 0:
                consecutive_failures = 0
            else:
                consecutive_failures += 1
        except Exception:
            consecutive_failures += 1
        if consecutive_failures >= 5 and not any(output_dir.glob("page-*.png")):
            break

    return _collect_rendered_pngs(output_dir, max_pages=max_pages)


def _to_rgb_white_bg(frame: Image.Image) -> Image.Image:
    if frame.mode.startswith("I;16"):
        return frame.point(lambda val: val * (1.0 / 256.0)).convert("RGB")
    has_alpha = frame.mode in {"RGBA", "LA"} or (frame.mode == "P" and "transparency" in frame.info)
    if has_alpha:
        rgba = frame.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    if frame.mode != "RGB":
        return frame.convert("RGB")
    return frame


def _max_ocr_image_pixels() -> int:
    try:
        limit = int(getattr(settings, "MAX_IMAGE_PIXELS", 25_000_000))
    except (TypeError, ValueError):
        limit = 25_000_000
    return max(1, limit)


def _prepare_image_pages(
    image_path: Path, extension: str, output_dir: Path, *, max_pages: int
) -> list[tuple[int, Path]]:
    ext = extension.lower()
    output_dir.mkdir(parents=True, exist_ok=True)
    max_pixels = _max_ocr_image_pixels()
    try:
        with Image.open(image_path) as img:
            width, height = img.size
            if width <= 0 or height <= 0 or width * height > max_pixels:
                raise Image.DecompressionBombError("Image exceeds OCR pixel budget")
            n_frames = min(max_pages, max(1, int(getattr(img, "n_frames", 1) or 1)))
            prepared: list[tuple[int, Path]] = []
            for frame_idx in range(n_frames):
                if n_frames > 1:
                    img.seek(frame_idx)
                    fw, fh = img.size
                    if fw <= 0 or fh <= 0 or fw * fh > max_pixels:
                        raise Image.DecompressionBombError("Image exceeds OCR pixel budget")
                    frame = ImageOps.exif_transpose(img.copy())
                else:
                    frame = ImageOps.exif_transpose(img)
                fw2, fh2 = frame.size
                if fw2 <= 0 or fh2 <= 0 or fw2 * fh2 > max_pixels:
                    raise Image.DecompressionBombError("Image exceeds OCR pixel budget")
                rgb = _to_rgb_white_bg(frame)
                out_path = output_dir / f"img-{frame_idx + 1}.png"
                rgb.save(out_path, format="PNG")
                prepared.append((frame_idx + 1, out_path))
            return prepared
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        logger.warning("ocr.image_bomb_rejected ext=%s err=%s", ext, type(exc).__name__)
        return []
    except Exception as exc:
        logger.warning("ocr.image_prepare_error ext=%s err=%s", ext, type(exc).__name__)
        return []


def _build_result(
    pages: list[tuple[int, str]],
    *,
    backend_used: str,
    ocr_applied: bool,
    status: str,
    attempted_pages: int = 0,
    succeeded_pages: int = 0,
    failed_pages: list[int] | None = None,
    timed_out: bool = False,
    skipped_pages_over_limit: int = 0,
) -> OCRResult:
    combined = combine_ocr_pages(pages) if pages else ""
    page_count = len(pages)
    avg = (effective_char_count(combined) / page_count) if page_count > 0 else 0.0
    return OCRResult(
        pages=pages,
        combined_text=combined,
        backend_used=backend_used,
        ocr_applied=ocr_applied,
        page_count=page_count,
        avg_chars_per_page=avg,
        status=status,
        attempted_pages=attempted_pages,
        succeeded_pages=succeeded_pages,
        failed_pages=list(failed_pages or []),
        timed_out=timed_out,
        skipped_pages_over_limit=skipped_pages_over_limit,
    )


def run_ocr(
    file_path,
    extension: str,
    *,
    backend: str | None = None,
    max_pages: int | None = None,
    timeout: int | None = None,
    page_numbers: Sequence[int] | None = None,
) -> OCRResult:
    enabled, resolved_backend = _ocr_enabled_and_backend(backend)
    if not enabled:
        return _build_result([], backend_used="none", ocr_applied=False, status="disabled")

    path = Path(file_path)
    ext = (extension or path.suffix or "").lower()
    if ext != ".pdf" and ext not in OCR_IMAGE_EXTENSIONS:
        return _build_result([], backend_used="none", ocr_applied=False, status="skipped")
    if not path.is_file():
        res = _build_result([], backend_used="unavailable", ocr_applied=False, status="unavailable")
        record_ocr_metric(res.status)
        return res

    http_url = str(getattr(settings, "OCR_HTTP_URL", "") or "").strip()
    http_token = str(getattr(settings, "OCR_HTTP_TOKEN", "") or "").strip()
    eff_timeout = max(1, int(timeout if timeout is not None else getattr(settings, "OCR_TIMEOUT_SECONDS", 120)))
    eff_max_pages = max(1, int(max_pages if max_pages is not None else getattr(settings, "OCR_MAX_PAGES", 100)))

    target_pages: list[int] | None = None
    if ext == ".pdf" and page_numbers is not None:
        target_pages = sorted({int(p) for p in page_numbers if 1 <= int(p) <= eff_max_pages})[:eff_max_pages]
        if not target_pages:
            return _build_result([], backend_used="none", ocr_applied=False, status="skipped")

    chain = _resolve_backend_chain(resolved_backend, http_url=http_url)
    if not chain:
        res = _build_result([], backend_used="unavailable", ocr_applied=False, status="unavailable")
        record_ocr_metric(res.status)
        return res

    deadline = time.monotonic() + eff_timeout
    last_attempted = 0
    last_failed: list[int] = []
    any_timed_out = False

    with tempfile.TemporaryDirectory(prefix="teaminfo-ocr-") as tmpdir:
        tmp_path = Path(tmpdir)
        rendered_pages: list[tuple[int, Path]] | None = None

        for candidate in chain:
            remaining_budget = deadline - time.monotonic()
            if remaining_budget <= 0:
                any_timed_out = True
                break

            if candidate == "http":
                http_pages = _call_with_supported_kwargs(
                    _run_http_ocr,
                    path,
                    extension=ext,
                    url=http_url,
                    token=http_token,
                    timeout=eff_timeout,
                    page_numbers=target_pages,
                    max_pages=eff_max_pages,
                    deadline=deadline,
                )
                if http_pages is not None:
                    res = _build_result(
                        http_pages,
                        backend_used="http",
                        ocr_applied=True,
                        status="ok",
                        attempted_pages=len(http_pages),
                        succeeded_pages=len(http_pages),
                    )
                    record_ocr_metric(res.status)
                    return res
                continue

            if rendered_pages is None:
                if ext == ".pdf":
                    rendered_pages = _call_with_supported_kwargs(
                        _render_pdf_pages,
                        path,
                        tmp_path,
                        max_pages=eff_max_pages,
                        timeout=eff_timeout,
                        page_numbers=target_pages,
                        deadline=deadline,
                    )
                else:
                    rendered_pages = _prepare_image_pages(path, ext, tmp_path, max_pages=eff_max_pages)

            if not rendered_pages:
                if (deadline - time.monotonic()) <= 0:
                    any_timed_out = True
                break

            if candidate == "rapidocr":
                stats: dict = {}
                pages = _call_with_supported_kwargs(
                    _run_rapidocr_images,
                    rendered_pages,
                    deadline=deadline,
                    stats=stats,
                )
                if stats:
                    last_attempted = max(last_attempted, int(stats.get("attempted_pages") or 0))
                    last_failed = list(stats.get("failed_pages") or [])
                    any_timed_out = any_timed_out or bool(stats.get("timed_out"))
                if pages is not None:
                    failed = list(stats.get("failed_pages") or [])
                    timed_out = bool(stats.get("timed_out"))
                    attempted = int(stats.get("attempted_pages") or len(pages))
                    succeeded = int(stats.get("succeeded_pages") or len(pages))
                    status = "partial" if (failed or timed_out) else "ok"
                    res = _build_result(
                        pages,
                        backend_used="rapidocr",
                        ocr_applied=True,
                        status=status,
                        attempted_pages=attempted,
                        succeeded_pages=succeeded,
                        failed_pages=failed,
                        timed_out=timed_out,
                    )
                    record_ocr_metric(res.status)
                    return res
            elif candidate == "tesseract":
                stats = {}
                pages = _call_with_supported_kwargs(
                    _run_tesseract_images,
                    rendered_pages,
                    timeout=eff_timeout,
                    deadline=deadline,
                    stats=stats,
                )
                if stats:
                    last_attempted = max(last_attempted, int(stats.get("attempted_pages") or 0))
                    last_failed = list(stats.get("failed_pages") or [])
                    any_timed_out = any_timed_out or bool(stats.get("timed_out"))
                if pages is not None:
                    failed = list(stats.get("failed_pages") or [])
                    timed_out = bool(stats.get("timed_out"))
                    attempted = int(stats.get("attempted_pages") or len(pages))
                    succeeded = int(stats.get("succeeded_pages") or len(pages))
                    if ext == ".pdf" and not timed_out:
                        page_map = dict(pages)
                        low_pages = [p_num for p_num, p_txt in pages if effective_char_count(p_txt) < 15]
                        for low_page in low_pages:
                            remaining = deadline - time.monotonic()
                            if remaining <= 1.0:
                                break
                            rem_timeout = max(5, int(remaining))
                            rescue_dir = tmp_path / f"highdpi-{low_page}"
                            high_dpi_pages = _call_with_supported_kwargs(
                                _render_pdf_pages,
                                path,
                                rescue_dir,
                                max_pages=eff_max_pages,
                                timeout=rem_timeout,
                                dpi=220,
                                first_page=low_page,
                                last_page=low_page,
                                deadline=deadline,
                            )
                            if not high_dpi_pages:
                                continue
                            rescued = _call_with_supported_kwargs(
                                _run_tesseract_images,
                                high_dpi_pages,
                                timeout=rem_timeout,
                                deadline=deadline,
                            )
                            if rescued:
                                for r_num, r_txt in rescued:
                                    if effective_char_count(r_txt) > effective_char_count(page_map.get(r_num, "")):
                                        page_map[r_num] = r_txt
                        pages = sorted(page_map.items(), key=lambda item: item[0])
                    status = "partial" if (failed or timed_out) else "ok"
                    res = _build_result(
                        pages,
                        backend_used="tesseract",
                        ocr_applied=True,
                        status=status,
                        attempted_pages=attempted,
                        succeeded_pages=succeeded,
                        failed_pages=failed,
                        timed_out=timed_out,
                    )
                    record_ocr_metric(res.status)
                    return res

    res = _build_result(
        [],
        backend_used="unavailable",
        ocr_applied=False,
        status="unavailable",
        attempted_pages=last_attempted,
        succeeded_pages=0,
        failed_pages=last_failed,
        timed_out=any_timed_out,
    )
    record_ocr_metric(res.status)
    return res
