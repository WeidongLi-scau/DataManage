from io import BytesIO
import logging
import os
from pathlib import Path
import re
import socket
import struct
import zipfile

from django.conf import settings

from ..models import AuditLog

logger = logging.getLogger(__name__)

_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGIC = b"PK\x03\x04"

_OOXML_OR_ZIP_EXTS = frozenset(
    {
        ".docx",
        ".docm",
        ".xlsx",
        ".xlsm",
        ".pptx",
        ".pptm",
        ".dotm",
        ".xltm",
        ".potm",
        ".zip",
    }
)
_OLE2_EXTS = frozenset({".doc", ".xls", ".ppt"})

_PDF_JS_RE = re.compile(rb"/(?:JavaScript|JS)(?![A-Za-z0-9_])")
_PDF_LAUNCH_RE = re.compile(rb"/Launch(?![A-Za-z0-9_])")
_MAX_SCAN_BYTES = 50 * 1024 * 1024
_CHUNK_SIZE = 65536


def _scan_zip_for_macros(source) -> bool:
    try:
        with zipfile.ZipFile(source, "r") as archive:
            for idx, name in enumerate(archive.namelist()):
                if idx >= 5000:
                    break
                lowered = (name or "").replace("\\", "/").strip().lower()
                base = lowered.rsplit("/", 1)[-1]
                if base in {"vbaproject.bin", "vbadata.xml"}:
                    return True
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile):
        return False
    return False


def _scan_ole2_for_macros(head_bytes: bytes) -> bool:
    return (
        b"_VBA_PROJECT" in head_bytes
        or b"VBA\x00" in head_bytes
        or b"V\x00B\x00A\x00" in head_bytes
        or b"vbaProject" in head_bytes
    )


def _scan_pdf_objects_recursive(obj, *, visited: set[int], budget: list[int]) -> tuple[bool, bool]:
    if budget[0] <= 0:
        return False, False
    budget[0] -= 1
    try:
        resolved = obj.get_object() if hasattr(obj, "get_object") else obj
    except Exception:
        return False, False
    obj_id = id(resolved)
    if obj_id in visited:
        return False, False
    visited.add(obj_id)

    has_js = False
    has_launch = False
    if isinstance(resolved, dict):
        action_val = str(resolved.get("/S", "") or "")
        if action_val in {"/JavaScript", "/JS"} or "/JS" in resolved or "/JavaScript" in resolved:
            has_js = True
        if action_val == "/Launch" or "/Launch" in resolved:
            has_launch = True
        if has_js and has_launch:
            return True, True
        for key in ("/Names", "/JavaScript", "/OpenAction", "/AA", "/A", "/Next", "/Kids", "/Annots"):
            if key in resolved:
                sub_js, sub_launch = _scan_pdf_objects_recursive(resolved[key], visited=visited, budget=budget)
                has_js = has_js or sub_js
                has_launch = has_launch or sub_launch
                if has_js and has_launch:
                    return True, True
    elif isinstance(resolved, list):
        for item in resolved[:200]:
            sub_js, sub_launch = _scan_pdf_objects_recursive(item, visited=visited, budget=budget)
            has_js = has_js or sub_js
            has_launch = has_launch or sub_launch
            if has_js and has_launch:
                return True, True
    return has_js, has_launch


def _scan_pdf_bytes(raw_stream) -> tuple[bool, bool]:
    has_js = False
    has_launch = False
    overlap = b""
    scanned = 0
    while scanned < _MAX_SCAN_BYTES:
        chunk = raw_stream.read(_CHUNK_SIZE)
        if not chunk:
            break
        scanned += len(chunk)
        buf = overlap + chunk
        if not has_js and _PDF_JS_RE.search(buf):
            has_js = True
        if not has_launch and _PDF_LAUNCH_RE.search(buf):
            has_launch = True
        if has_js and has_launch:
            return True, True
        overlap = buf[-32:]

    if not (has_js and has_launch):
        try:
            from pypdf import PdfReader

            raw_stream.seek(0)
            reader = PdfReader(raw_stream, strict=False)
            trailer_root = reader.trailer.get("/Root")
            if trailer_root is not None:
                visited: set[int] = set()
                budget = [400]
                obj_js, obj_launch = _scan_pdf_objects_recursive(trailer_root, visited=visited, budget=budget)
                has_js = has_js or obj_js
                has_launch = has_launch or obj_launch
                for page in list(getattr(reader, "pages", []) or [])[:50]:
                    if budget[0] <= 0 or (has_js and has_launch):
                        break
                    p_js, p_launch = _scan_pdf_objects_recursive(page, visited=visited, budget=budget)
                    has_js = has_js or p_js
                    has_launch = has_launch or p_launch
        except Exception:
            pass
    return has_js, has_launch


def _scan_clamav_instream(raw_stream) -> tuple[str, str]:
    host = (getattr(settings, "CLAMAV_HOST", "") or "").strip()
    if not host:
        return "skipped", ""
    port = max(1, int(getattr(settings, "CLAMAV_PORT", 3310) or 3310))
    try:
        raw_stream.seek(0)
        with socket.create_connection((host, port), timeout=5) as sock:
            sock.settimeout(10)
            sock.sendall(b"zINSTREAM\x00")
            total = 0
            while total < _MAX_SCAN_BYTES:
                chunk = raw_stream.read(_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                sock.sendall(struct.pack("!I", len(chunk)) + chunk)
            sock.sendall(b"\x00\x00\x00\x00")
            reply_chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                reply_chunks.append(data)
                if b"\x00" in data or b"\n" in data:
                    break
        reply = b"".join(reply_chunks).replace(b"\x00", b"").decode("utf-8", errors="replace").strip()
        if "FOUND" in reply:
            sig = reply.split(":", 1)[-1].rsplit("FOUND", 1)[0].strip()
            return "infected", sig[:160]
        if reply.endswith("OK") or "stream: OK" in reply:
            return "clean", ""
        return "error", ""
    except OSError:
        logger.warning("ClamAV scan failed host=%s port=%s", host, port, exc_info=True)
        return "error", ""


def scan_file_content_security(
    source,
    *,
    filename: str = "",
    extension: str = "",
    content_type: str = "",
) -> dict:
    ext = (extension or Path(filename or "").suffix or "").lower()
    has_macro = False
    pdf_js = False
    pdf_launch = False
    clamav_status = "skipped"
    clamav_signature = ""
    reasons: list[str] = []

    close_needed = False
    if isinstance(source, (bytes, bytearray)):
        stream = BytesIO(bytes(source))
        close_needed = True
    elif isinstance(source, (str, os.PathLike)):
        stream = open(source, "rb")  # noqa: SIM115
        close_needed = True
    else:
        stream = source

    try:
        stream.seek(0)
        head = stream.read(16)
        stream.seek(0)

        if ext in _OOXML_OR_ZIP_EXTS or head.startswith(_ZIP_MAGIC):
            has_macro = _scan_zip_for_macros(stream)
            stream.seek(0)
        elif ext in _OLE2_EXTS or head.startswith(_OLE2_MAGIC):
            ole_head = stream.read(5 * 1024 * 1024)
            has_macro = _scan_ole2_for_macros(ole_head)
            stream.seek(0)

        if ext == ".pdf" or head.startswith(b"%PDF-"):
            pdf_js, pdf_launch = _scan_pdf_bytes(stream)
            stream.seek(0)

        clamav_status, clamav_signature = _scan_clamav_instream(stream)
    finally:
        if close_needed:
            stream.close()

    if has_macro:
        reasons.append("ooxml_or_ole2_macro")
    if pdf_js:
        reasons.append("pdf_javascript")
    if pdf_launch:
        reasons.append("pdf_launch_action")
    if clamav_status == "infected":
        reasons.append(f"clamav_infected:{clamav_signature}" if clamav_signature else "clamav_infected")

    block_macros = bool(getattr(settings, "UPLOAD_BLOCK_MACROS", False))
    block_malware = bool(getattr(settings, "UPLOAD_BLOCK_MALWARE", True))

    if clamav_status == "infected" and block_malware:
        risk_level = "blocked"
    elif (has_macro or pdf_js or pdf_launch) and block_macros:
        risk_level = "blocked"
    elif has_macro or pdf_js or pdf_launch or clamav_status == "infected":
        risk_level = "warning"
    else:
        risk_level = "clean"

    result = {
        "has_macro": has_macro,
        "pdf_js": pdf_js,
        "pdf_launch": pdf_launch,
        "clamav_status": clamav_status,
        "risk_level": risk_level,
        "reasons": reasons,
    }
    if clamav_signature:
        result["clamav_signature"] = clamav_signature
    return result


def apply_content_security_scan(version, file_path=None, *, actor=None) -> dict:
    target_path = file_path
    if target_path is None and getattr(version, "original_file", None):
        target_path = version.original_file.path
    if target_path is None:
        return {
            "has_macro": False,
            "pdf_js": False,
            "pdf_launch": False,
            "clamav_status": "skipped",
            "risk_level": "clean",
            "reasons": [],
        }

    flags = scan_file_content_security(
        target_path,
        filename=getattr(version, "original_name", "") or "",
        extension=getattr(version, "extension", "") or "",
        content_type=getattr(version, "content_type", "") or "",
    )
    version.security_flags = flags
    version.save(update_fields=["security_flags", "updated_at"])

    if flags["risk_level"] in {"warning", "blocked"}:
        AuditLog.objects.create(
            actor=actor or getattr(version, "created_by", None),
            action="material.security.flagged",
            object_type="MaterialVersion",
            object_id=str(version.pk),
            details={
                "material_id": version.material_id,
                "version_number": version.version_number,
                "filename": version.original_name,
                **flags,
            },
        )
    return flags
