from dataclasses import dataclass
import logging
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading

from django.conf import settings
from PIL import Image
import requests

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

    def to_extraction_meta(self) -> dict:
        return {
            "ocr_applied": bool(self.ocr_applied),
            "ocr_backend": self.backend_used,
            "ocr_status": self.status,
            "page_count": self.page_count,
            "avg_chars_per_page": round(self.avg_chars_per_page, 2),
        }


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


def _run_http_ocr(
    file_path: Path,
    *,
    extension: str,
    url: str,
    token: str,
    timeout: int,
) -> list[tuple[int, str]] | None:
    lowered_url = (url or "").strip()
    if not lowered_url.startswith(("http://", "https://")):
        return None
    mime = "application/pdf" if extension == ".pdf" else _IMAGE_MIME_TYPES.get(extension, "application/octet-stream")
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with file_path.open("rb") as fh:
            resp = requests.post(
                lowered_url,
                files={"file": (file_path.name, fh, mime)},
                headers=headers,
                timeout=timeout,
            )
        if resp.status_code >= 400:
            logger.warning("ocr.http_failed status=%s", resp.status_code)
            return None
        return _parse_http_ocr_payload(resp.json())
    except Exception as exc:
        logger.warning("ocr.http_error err=%s", type(exc).__name__)
        return None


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


def _run_rapidocr_images(image_pages: list[tuple[int, Path]]) -> list[tuple[int, str]] | None:
    engine = _get_rapidocr_engine()
    if engine is None:
        return None
    pages: list[tuple[int, str]] = []
    for page_num, img_path in image_pages:
        try:
            result, _ = engine(str(img_path))
        except Exception as exc:
            logger.warning("ocr.rapidocr_page_error page=%s err=%s", page_num, type(exc).__name__)
            return None
        lines = []
        for row in result or []:
            if isinstance(row, (list, tuple)) and len(row) >= 2 and row[1]:
                lines.append(str(row[1]).strip())
        pages.append((page_num, "\n".join(line for line in lines if line)))
    return pages


def _run_tesseract_images(image_pages: list[tuple[int, Path]], *, timeout: int) -> list[tuple[int, str]] | None:
    tesseract_bin = shutil.which("tesseract")
    if not tesseract_bin:
        return None
    pages: list[tuple[int, str]] = []
    for page_num, img_path in image_pages:
        try:
            proc = subprocess.run(
                [tesseract_bin, str(img_path), "stdout", "-l", "chi_sim+eng"],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if proc.returncode != 0:
                proc = subprocess.run(
                    [tesseract_bin, str(img_path), "stdout", "-l", "eng"],
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            if proc.returncode != 0:
                logger.warning("ocr.tesseract_nonzero page=%s rc=%s", page_num, proc.returncode)
                return None
            pages.append((page_num, (proc.stdout or "").strip()))
        except Exception as exc:
            logger.warning("ocr.tesseract_error page=%s err=%s", page_num, type(exc).__name__)
            return None
    return pages


def _render_pdf_pages(pdf_path: Path, output_dir: Path, *, max_pages: int, timeout: int) -> list[tuple[int, Path]]:
    pdftoppm_bin = shutil.which("pdftoppm")
    if not pdftoppm_bin:
        return []
    prefix = output_dir / "page"
    try:
        proc = subprocess.run(
            [pdftoppm_bin, "-png", "-r", "150", "-l", str(max_pages), str(pdf_path), str(prefix)],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            logger.warning("ocr.pdftoppm_nonzero rc=%s", proc.returncode)
            return []
    except Exception as exc:
        logger.warning("ocr.pdftoppm_error err=%s", type(exc).__name__)
        return []

    rendered: list[tuple[int, Path]] = []
    for png_path in output_dir.glob("page-*.png"):
        match = _PAGE_PNG_RE.search(png_path.name)
        page_num = int(match.group(1)) if match else len(rendered) + 1
        rendered.append((page_num, png_path))
    rendered.sort(key=lambda item: item[0])
    return rendered[:max_pages]


def _prepare_image_pages(
    image_path: Path, extension: str, output_dir: Path, *, max_pages: int
) -> list[tuple[int, Path]]:
    ext = extension.lower()
    if ext in {".png", ".jpg", ".jpeg"}:
        return [(1, image_path)]
    try:
        with Image.open(image_path) as img:
            n_frames = min(max_pages, max(1, int(getattr(img, "n_frames", 1) or 1)))
            prepared: list[tuple[int, Path]] = []
            for frame_idx in range(n_frames):
                if n_frames > 1:
                    img.seek(frame_idx)
                rgb = img.convert("RGB")
                out_path = output_dir / f"img-{frame_idx + 1}.png"
                rgb.save(out_path, format="PNG")
                prepared.append((frame_idx + 1, out_path))
            return prepared
    except Exception as exc:
        logger.warning("ocr.image_prepare_error ext=%s err=%s", ext, type(exc).__name__)
        return [(1, image_path)]


def _build_result(pages: list[tuple[int, str]], *, backend_used: str, ocr_applied: bool, status: str) -> OCRResult:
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
    )


def run_ocr(
    file_path,
    extension: str,
    *,
    backend: str | None = None,
    max_pages: int | None = None,
    timeout: int | None = None,
) -> OCRResult:
    enabled, resolved_backend = _ocr_enabled_and_backend(backend)
    if not enabled:
        return _build_result([], backend_used="none", ocr_applied=False, status="disabled")

    path = Path(file_path)
    ext = (extension or path.suffix or "").lower()
    if ext != ".pdf" and ext not in OCR_IMAGE_EXTENSIONS:
        return _build_result([], backend_used="none", ocr_applied=False, status="skipped")
    if not path.is_file():
        return _build_result([], backend_used="unavailable", ocr_applied=False, status="unavailable")

    http_url = str(getattr(settings, "OCR_HTTP_URL", "") or "").strip()
    http_token = str(getattr(settings, "OCR_HTTP_TOKEN", "") or "").strip()
    eff_timeout = max(1, int(timeout if timeout is not None else getattr(settings, "OCR_TIMEOUT_SECONDS", 120)))
    eff_max_pages = max(1, int(max_pages if max_pages is not None else getattr(settings, "OCR_MAX_PAGES", 100)))

    chain = _resolve_backend_chain(resolved_backend, http_url=http_url)
    if not chain:
        return _build_result([], backend_used="unavailable", ocr_applied=False, status="unavailable")

    with tempfile.TemporaryDirectory(prefix="teaminfo-ocr-") as tmpdir:
        tmp_path = Path(tmpdir)
        rendered_pages: list[tuple[int, Path]] | None = None

        for candidate in chain:
            if candidate == "http":
                http_pages = _run_http_ocr(
                    path,
                    extension=ext,
                    url=http_url,
                    token=http_token,
                    timeout=eff_timeout,
                )
                if http_pages is not None:
                    return _build_result(http_pages, backend_used="http", ocr_applied=True, status="ok")
                continue

            if rendered_pages is None:
                if ext == ".pdf":
                    rendered_pages = _render_pdf_pages(path, tmp_path, max_pages=eff_max_pages, timeout=eff_timeout)
                else:
                    rendered_pages = _prepare_image_pages(path, ext, tmp_path, max_pages=eff_max_pages)

            if not rendered_pages:
                break

            if candidate == "rapidocr":
                pages = _run_rapidocr_images(rendered_pages)
                if pages is not None:
                    return _build_result(pages, backend_used="rapidocr", ocr_applied=True, status="ok")
            elif candidate == "tesseract":
                pages = _run_tesseract_images(rendered_pages, timeout=eff_timeout)
                if pages is not None:
                    return _build_result(pages, backend_used="tesseract", ocr_applied=True, status="ok")

    return _build_result([], backend_used="unavailable", ocr_applied=False, status="unavailable")
