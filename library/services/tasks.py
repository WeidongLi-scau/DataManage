from datetime import timedelta
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib

from django.conf import settings
from django.core.files import File
from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone
from docx import Document as DocxDocument  # noqa: F401
from PIL import Image
from pypdf import PdfReader
from rq import Retry, get_current_job

try:
    import openpyxl
except ImportError:  # pragma: no cover
    openpyxl = None

from ..models import AuditLog, MaterialVersion, UploadBatchItem
from .content_security import scan_file_content_security
from .metadata_extract import extract_ooxml_metadata, extract_pdf_metadata
from .ocr import OCR_IMAGE_EXTENSIONS, PAGE_BREAK_SEPARATOR, effective_char_count, run_ocr, should_run_ocr
from .preview import (
    ARCHIVE_PREVIEW_EXTENSIONS,
    ARCHIVE_PREVIEW_MIME_TYPES,
    IMAGE_PREVIEW_FORMATS,
    LEGACY_OFFICE_PREVIEW_EXTENSIONS,
    OFFICE_MIME_TYPES,
    OFFICE_PREVIEW_EXTENSIONS,
    TEXT_PREVIEW_EXTENSIONS,
    TEXT_PREVIEW_MIME_TYPES,
    decode_text_bytes,
    decode_zip_entry_name,
    validate_image_stream,
)
from .search import (
    delete_materials_from_index,
    index_materials,
    index_version,
    index_versions,
    rebuild_search_index_all,
    sync_version_text_chunks,
)

logger = logging.getLogger(__name__)
_LOG_CTRL_RE = re.compile(r"[\r\n\t\x00-\x1f\x7f]")


def _sanitize_log(value, max_len=64):
    cleaned = _LOG_CTRL_RE.sub(" ", str(value or "")).strip()
    return cleaned[:max_len]


def _notify_processing_failed_safe(version, error_message: str = "") -> None:
    if version is None or not getattr(version, "pk", None):
        return
    material = getattr(version, "material", None)
    if material is None:
        return
    try:
        from . import notifications as notifications_service

        fn = getattr(notifications_service, "notify_processing_failed", None)
        if not callable(fn):
            return
        try:
            fn(material, version, error_message)
        except TypeError:
            fn(material, version)
    except Exception:
        logger.debug("notify_processing_failed skipped", exc_info=True)


def _sanitize_extracted_text(text, *, max_chars=1_000_000):
    """Strip NUL bytes and repair/drop UTF-16 surrogates so PostgreSQL UTF-8 saves never fail."""
    if not text:
        return ""
    cleaned = str(text).replace("\x00", "")
    # Recombine valid UTF-16 surrogate pairs (e.g. pypdf math glyphs) and drop unpaired lone surrogates.
    cleaned = cleaned.encode("utf-16", errors="surrogatepass").decode("utf-16", errors="ignore")
    cleaned = cleaned.encode("utf-8", errors="ignore").decode("utf-8")
    return cleaned[:max_chars]


def _compat(name, local_obj, orig_obj, extra_modules=()):
    if local_obj is not orig_obj:
        return local_obj
    for mod_name in ("library.tasks", *extra_modules):
        shim = sys.modules.get(mod_name)
        if shim is not None:
            shim_obj = getattr(shim, name, orig_obj)
            if shim_obj is not orig_obj:
                return shim_obj
    return local_obj


_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

_OFFICE_MARKERS = {
    ".docx": "word/document.xml",
    ".docm": "word/document.xml",
    ".pptx": "ppt/presentation.xml",
    ".xlsx": "xl/workbook.xml",
}
_ZIP_INDEX_MAX_ENTRIES = 500
_ZIP_README_MAX_BYTES = 128 * 1024
_ZIP_README_MAX_RATIO = 100
_ZIP_README_NAMES = {"archive_readme.md", "readme.md"}
_PPTX_SLIDE_RE = re.compile(r"^ppt/slides/slide(\d+)\.xml$")
_PPTX_NOTES_RE = re.compile(r"^ppt/notesSlides/notesSlide(\d+)\.xml$")
_XLSX_SHEET_RE = re.compile(r"^xl/worksheets/sheet(\d+)\.xml$")
_DOCX_HEADER_RE = re.compile(r"^word/header(\d*)\.xml$")
_DOCX_FOOTER_RE = re.compile(r"^word/footer(\d*)\.xml$")


_OFFICE_ZIP_MAX_ENTRIES = 5000
_OFFICE_ZIP_MAX_UNCOMPRESSED = 250_000_000
_OFFICE_ZIP_RATIO_MIN_BYTES = 50_000_000
_OFFICE_ZIP_MAX_RATIO = 100
_OFFICE_ZIP_CHUNK_SIZE = 65536


def _is_safe_office_zip(path, marker):
    try:
        archive_file_size = os.path.getsize(path) if isinstance(path, (str, os.PathLike)) else 0
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) > _OFFICE_ZIP_MAX_ENTRIES:
                return False
            declared_uncompressed = sum(item.file_size for item in entries if isinstance(item.file_size, int))
            total_compressed = sum(item.compress_size for item in entries if isinstance(item.compress_size, int))
            if declared_uncompressed > _OFFICE_ZIP_MAX_UNCOMPRESSED:
                return False
            effective_compressed = (
                min(total_compressed, archive_file_size) if archive_file_size > 0 else total_compressed
            )
            if (
                declared_uncompressed > _OFFICE_ZIP_RATIO_MIN_BYTES
                and effective_compressed > 0
                and (declared_uncompressed / effective_compressed) > _OFFICE_ZIP_MAX_RATIO
            ):
                return False
            if not any(item.filename == marker for item in entries):
                return False

            raw_fp = archive.fp
            if raw_fp is None:
                return False
            actual_uncompressed = 0
            for item in entries:
                if getattr(item, "flag_bits", 0) & 0x01:
                    return False
                if item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    return False
                declared_size = item.file_size if isinstance(item.file_size, int) and item.file_size >= 0 else None
                entry_bytes = 0
                running_crc = 0

                raw_fp.seek(item.header_offset)
                local_header = raw_fp.read(30)
                if len(local_header) != 30:
                    return False
                sig, _, _, _, _, _, _, _, _, fname_len, extra_len = struct.unpack("<IHHHHHIIIHH", local_header)
                if sig != 0x04034B50:
                    return False
                raw_fp.seek(item.header_offset + 30 + fname_len + extra_len)

                if item.compress_type == zipfile.ZIP_STORED:
                    if item.compress_size != item.file_size:
                        return False
                    remaining = item.compress_size
                    while remaining > 0:
                        chunk = raw_fp.read(min(_OFFICE_ZIP_CHUNK_SIZE, remaining))
                        if not chunk:
                            return False
                        chunk_len = len(chunk)
                        remaining -= chunk_len
                        entry_bytes += chunk_len
                        actual_uncompressed += chunk_len
                        running_crc = zlib.crc32(chunk, running_crc)
                        if declared_size is not None and entry_bytes > declared_size:
                            return False
                        if actual_uncompressed > _OFFICE_ZIP_MAX_UNCOMPRESSED:
                            return False
                        if (
                            actual_uncompressed > _OFFICE_ZIP_RATIO_MIN_BYTES
                            and effective_compressed > 0
                            and (actual_uncompressed / effective_compressed) > _OFFICE_ZIP_MAX_RATIO
                        ):
                            return False
                else:
                    decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                    while not decomp.eof:
                        if decomp.unconsumed_tail:
                            out = decomp.decompress(decomp.unconsumed_tail, _OFFICE_ZIP_CHUNK_SIZE)
                        else:
                            compressed_chunk = raw_fp.read(_OFFICE_ZIP_CHUNK_SIZE)
                            if not compressed_chunk:
                                return False
                            out = decomp.decompress(compressed_chunk, _OFFICE_ZIP_CHUNK_SIZE)
                        if out:
                            out_len = len(out)
                            entry_bytes += out_len
                            actual_uncompressed += out_len
                            running_crc = zlib.crc32(out, running_crc)
                            if declared_size is not None and entry_bytes > declared_size:
                                return False
                            if actual_uncompressed > _OFFICE_ZIP_MAX_UNCOMPRESSED:
                                return False
                            if (
                                actual_uncompressed > _OFFICE_ZIP_RATIO_MIN_BYTES
                                and effective_compressed > 0
                                and (actual_uncompressed / effective_compressed) > _OFFICE_ZIP_MAX_RATIO
                            ):
                                return False
                if (running_crc & 0xFFFFFFFF) != item.CRC:
                    return False

                if declared_size is not None and entry_bytes != declared_size:
                    return False
            if actual_uncompressed > 0 and effective_compressed <= 0:
                return False
            return True
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, EOFError, RuntimeError, struct.error):
        return False


def _is_docx(path):
    return _is_safe_office_zip(path, "word/document.xml")


def _is_legacy_ole2_office(path):
    try:
        with open(path, "rb") as source:
            return source.read(8) == _OLE2_MAGIC
    except OSError:
        return False


def _is_office_archive(path, extension):
    ext = (extension or "").lower()
    if ext == ".docx":
        return _compat("_is_docx", _is_docx, _ORIG_IS_DOCX)(path)
    if ext in LEGACY_OFFICE_PREVIEW_EXTENSIONS:
        return _is_legacy_ole2_office(path)
    marker = _OFFICE_MARKERS.get(ext)
    if not marker:
        return False
    return _is_safe_office_zip(path, marker)


def _extract_zip_index_text(
    path,
    *,
    max_entries=_ZIP_INDEX_MAX_ENTRIES,
    readme_max_bytes=_ZIP_README_MAX_BYTES,
    max_ratio=_ZIP_README_MAX_RATIO,
    max_chars=1_000_000,
):
    """Extract safe bounded directory listing + root ARCHIVE_README.md/README.md for ZIP indexing."""
    with open(path, "rb") as source:
        sig = source.read(4)
        if sig not in {b"PK\x03\x04", b"PK\x05\x06"}:
            raise ValueError("File signature does not match ZIP")

    entry_paths = []
    readme_candidates = []
    with zipfile.ZipFile(path, "r") as archive:
        infos = archive.infolist()
        for info in infos:
            decoded = decode_zip_entry_name(info).replace("\\", "/")
            if not decoded or info.is_dir() or decoded.endswith("/"):
                continue
            entry_paths.append(decoded)
            parts = [p for p in decoded.split("/") if p]
            if parts and len(parts) <= 2 and parts[-1].casefold() in _ZIP_README_NAMES:
                priority = (0 if len(parts) == 1 else 1, 0 if parts[-1].casefold() == "archive_readme.md" else 1)
                readme_candidates.append((priority, decoded, info))

        readme_text = ""
        if readme_candidates:
            readme_candidates.sort(key=lambda item: item[0])
            for _, _, best_info in readme_candidates:
                if getattr(best_info, "flag_bits", 0) & 0x01:
                    continue
                declared_size = max(0, int(best_info.file_size or 0))
                comp_size = max(0, int(best_info.compress_size or 0))
                ratio_ok = (
                    best_info.compress_type == zipfile.ZIP_STORED
                    or declared_size <= 4096
                    or (comp_size > 0 and (declared_size / comp_size) <= max_ratio)
                )
                if declared_size > readme_max_bytes or not ratio_ok:
                    continue
                try:
                    chunks = []
                    total_read = 0
                    with archive.open(best_info, "r") as member:
                        while total_read <= readme_max_bytes:
                            chunk = member.read(min(16384, readme_max_bytes - total_read + 1))
                            if not chunk:
                                break
                            chunks.append(chunk)
                            total_read += len(chunk)
                    actual_ratio_ok = (
                        best_info.compress_type == zipfile.ZIP_STORED
                        or total_read <= 4096
                        or (comp_size > 0 and (total_read / comp_size) <= max_ratio)
                    )
                    if total_read <= readme_max_bytes and actual_ratio_ok:
                        candidate_text = decode_text_bytes(b"".join(chunks)).strip()
                        if candidate_text:
                            readme_text = candidate_text
                            break
                except (OSError, zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError):
                    continue

    entry_paths.sort(key=str.casefold)
    listed = entry_paths[:max_entries]
    sections = []
    if readme_text:
        sections.append(readme_text)
    if listed:
        header = f"压缩包文件清单（共 {len(entry_paths)} 个文件"
        if len(entry_paths) > max_entries:
            header += f"，展示前 {max_entries} 项"
        header += "）："
        sections.append(header + "\n" + "\n".join(listed))
    return "\n\n".join(sections)[:max_chars]


def _decode_xml_for_guard(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return raw.decode("utf-32", errors="ignore")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="ignore")
    if raw.startswith(b"\x00\x00\x00<"):
        return raw.decode("utf-32-be", errors="ignore")
    if raw.startswith(b"<\x00\x00\x00"):
        return raw.decode("utf-32-le", errors="ignore")
    if raw.startswith(b"\x00<") or (len(raw) >= 4 and raw[0] == 0 and raw[2] == 0 and raw[1] != 0):
        return raw.decode("utf-16-be", errors="ignore")
    if raw.startswith(b"<\x00") or (len(raw) >= 4 and raw[1] == 0 and raw[3] == 0 and raw[0] != 0):
        return raw.decode("utf-16-le", errors="ignore")
    if b"\x00" in raw[:64]:
        return raw.replace(b"\x00", b"").decode("utf-8", errors="ignore")
    return raw.decode("utf-8", errors="ignore")


def _read_zip_xml_root(archive, filename, remaining_budget):
    with archive.open(filename, "r") as source:
        raw = source.read(remaining_budget + 1)
    if len(raw) > remaining_budget:
        raise ValueError("XML payload exceeds safety budget")
    decoded_lower = _decode_xml_for_guard(raw).lower()
    if "<!entity" in decoded_lower or "<!doctype" in decoded_lower:
        raise ValueError("XML DOCTYPE/ENTITY declarations are not allowed")
    return ET.fromstring(raw), remaining_budget - len(raw)


_DOCX_XML_MAX_BYTES = 20 * 1024 * 1024
_DOCX_XML_MAX_RATIO = 100


def _validate_docx_xml_parts(path, *, max_xml_bytes=_DOCX_XML_MAX_BYTES, max_ratio=_DOCX_XML_MAX_RATIO):
    total_xml_bytes = 0
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            lower_name = (info.filename or "").lower()
            if not (lower_name.endswith(".xml") or lower_name.endswith(".rels")):
                continue
            declared_size = max(0, int(info.file_size or 0))
            comp_size = max(0, int(info.compress_size or 0))
            if total_xml_bytes + declared_size > max_xml_bytes:
                raise ValueError("DOCX XML payload exceeds safety budget")
            if (
                info.compress_type != zipfile.ZIP_STORED
                and declared_size > 4096
                and (comp_size <= 0 or (declared_size / comp_size) > max_ratio)
            ):
                raise ValueError("DOCX XML compression ratio exceeds safety limit")
            chunks = []
            entry_actual = 0
            remaining_total = max_xml_bytes - total_xml_bytes
            with archive.open(info, "r") as source:
                while entry_actual <= remaining_total:
                    chunk = source.read(min(65536, remaining_total - entry_actual + 1))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    entry_actual += len(chunk)
            if entry_actual > remaining_total:
                raise ValueError("DOCX XML payload exceeds safety budget")
            total_xml_bytes += entry_actual
            if (
                info.compress_type != zipfile.ZIP_STORED
                and entry_actual > 4096
                and (comp_size <= 0 or (entry_actual / comp_size) > max_ratio)
            ):
                raise ValueError("DOCX XML compression ratio exceeds safety limit")
            decoded_lower = _decode_xml_for_guard(b"".join(chunks)).lower()
            if "<!entity" in decoded_lower or "<!doctype" in decoded_lower:
                raise ValueError("XML DOCTYPE/ENTITY declarations are not allowed")


def _word_xml_part_order(archive_names):
    names_set = set(archive_names)
    parts = []
    if "word/document.xml" in names_set:
        parts.append("word/document.xml")
    headers = sorted(
        ((int(m.group(1) or 0), name) for name in names_set if (m := _DOCX_HEADER_RE.match(name))),
        key=lambda item: (item[0], item[1]),
    )
    footers = sorted(
        ((int(m.group(1) or 0), name) for name in names_set if (m := _DOCX_FOOTER_RE.match(name))),
        key=lambda item: (item[0], item[1]),
    )
    parts.extend(name for _, name in headers)
    parts.extend(name for _, name in footers)
    for extra_part in ("word/footnotes.xml", "word/comments.xml"):
        if extra_part in names_set:
            parts.append(extra_part)
    return parts


def _extract_docx_text(
    path,
    *,
    max_xml_bytes=_DOCX_XML_MAX_BYTES,
    max_ratio=_DOCX_XML_MAX_RATIO,
    max_chars=1_000_000,
):
    """Validate .docx XML entries and stream-extract body, headers, footers, footnotes, and comments."""
    _validate_docx_xml_parts(path, max_xml_bytes=max_xml_bytes, max_ratio=max_ratio)
    lines = []
    total_chars = 0

    def _collect_paragraph_text(node, acc):
        for child in node:
            ctag = child.tag
            if ctag.endswith("}p") or ctag == "p":
                continue
            if (ctag.endswith("}t") or ctag == "t") and child.text:
                acc.append(child.text)
            elif ctag.endswith("}tab") or ctag == "tab":
                acc.append("\t")
            elif ctag.endswith("}br") or ctag == "br":
                acc.append("\n")
            else:
                _collect_paragraph_text(child, acc)

    with zipfile.ZipFile(path) as archive:
        if "word/document.xml" not in archive.namelist():
            return ""
        for part_name in _word_xml_part_order(archive.namelist()):
            if total_chars >= max_chars:
                break
            with archive.open(part_name, "r") as xml_stream:
                for _, elem in ET.iterparse(xml_stream, events=("end",)):
                    tag = elem.tag
                    if tag.endswith("}p") or tag == "p":
                        parts = []
                        _collect_paragraph_text(elem, parts)
                        elem.clear()
                        cleaned = "".join(parts).replace("\x00", "").strip()
                        if not cleaned:
                            continue
                        sep = 1 if lines else 0
                        remaining = max_chars - total_chars - sep
                        if remaining <= 0:
                            total_chars = max_chars
                            break
                        if len(cleaned) > remaining:
                            cleaned = cleaned[:remaining]
                        lines.append(cleaned)
                        total_chars += sep + len(cleaned)
                        if total_chars >= max_chars:
                            break
                    elif tag.endswith("}tbl") or tag == "tbl" or tag.endswith("}body") or tag == "body":
                        elem.clear()
    return "\n".join(lines)[:max_chars]


def _extract_word_xml_text(path, *, max_xml_bytes=20 * 1024 * 1024, max_chars=1_000_000):
    """Extract paragraph, table, header, footer, footnote, and comment text (supports .docm packages)."""
    lines = []
    total_chars = 0
    budget = max_xml_bytes

    def _collect_paragraph_text(node, acc):
        for child in node:
            ctag = child.tag
            if ctag.endswith("}p") or ctag == "p":
                continue
            if (ctag.endswith("}t") or ctag == "t") and child.text:
                acc.append(child.text)
            elif ctag.endswith("}tab") or ctag == "tab":
                acc.append("\t")
            elif ctag.endswith("}br") or ctag == "br":
                acc.append("\n")
            else:
                _collect_paragraph_text(child, acc)

    with zipfile.ZipFile(path) as archive:
        if "word/document.xml" not in archive.namelist():
            return ""
        for part_name in _word_xml_part_order(archive.namelist()):
            if budget <= 0 or total_chars >= max_chars:
                break
            root, budget = _read_zip_xml_root(archive, part_name, budget)
            for elem in root.iter():
                tag = elem.tag
                if tag.endswith("}p") or tag == "p":
                    parts = []
                    _collect_paragraph_text(elem, parts)
                    cleaned = "".join(parts).replace("\x00", "").strip()
                    if not cleaned:
                        continue
                    sep = 1 if lines else 0
                    remaining = max_chars - total_chars - sep
                    if remaining <= 0:
                        total_chars = max_chars
                        break
                    if len(cleaned) > remaining:
                        cleaned = cleaned[:remaining]
                    lines.append(cleaned)
                    total_chars += sep + len(cleaned)
                    if total_chars >= max_chars:
                        break
            root.clear()
    return "\n".join(lines)[:max_chars]


def _extract_pptx_text(path, *, max_xml_bytes=20 * 1024 * 1024, max_chars=1_000_000):
    chunks = []
    total_chars = 0
    budget = max_xml_bytes
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        slides = sorted(
            ((int(m.group(1)), name) for name in names if (m := _PPTX_SLIDE_RE.match(name))),
            key=lambda item: item[0],
        )
        notes = sorted(
            ((int(m.group(1)), name) for name in names if (m := _PPTX_NOTES_RE.match(name))),
            key=lambda item: item[0],
        )
        for _, name in [*slides, *notes]:
            if budget <= 0 or total_chars >= max_chars:
                break
            root, budget = _read_zip_xml_root(archive, name, budget)
            for elem in root.iter():
                if (elem.tag.endswith("}t") or elem.tag == "t") and elem.text:
                    cleaned = elem.text.replace("\x00", "").strip()
                    if not cleaned:
                        continue
                    sep = 1 if chunks else 0
                    remaining = max_chars - total_chars - sep
                    if remaining <= 0:
                        total_chars = max_chars
                        break
                    if len(cleaned) > remaining:
                        cleaned = cleaned[:remaining]
                    chunks.append(cleaned)
                    total_chars += sep + len(cleaned)
                    if total_chars >= max_chars:
                        break
            root.clear()
    return "\n".join(chunks)[:max_chars]


def _resolve_xlsx_sheet_names(archive, names, budget):
    sheet_names_by_path = {}
    rels_by_id = {}
    if "xl/_rels/workbook.xml.rels" in names and budget > 0:
        rels_root, budget = _read_zip_xml_root(archive, "xl/_rels/workbook.xml.rels", budget)
        for rel in rels_root:
            rid = rel.attrib.get("Id", "")
            target = (rel.attrib.get("Target", "") or "").lstrip("/")
            if rid and target:
                if not target.startswith("xl/"):
                    target = f"xl/{target}"
                rels_by_id[rid] = target
        rels_root.clear()
    if "xl/workbook.xml" in names and budget > 0:
        wb_root, budget = _read_zip_xml_root(archive, "xl/workbook.xml", budget)
        for elem in wb_root.iter():
            if elem.tag.endswith("}sheet") or elem.tag == "sheet":
                name = (elem.attrib.get("name") or "").replace("\x00", "").strip()
                rid = next((val for key, val in elem.attrib.items() if key.endswith("}id") or key == "r:id"), "")
                target = rels_by_id.get(rid, "")
                if name and target:
                    sheet_names_by_path[target] = name
        wb_root.clear()
    return sheet_names_by_path, budget


def _extract_xlsx_text_xml(path, *, max_xml_bytes=20 * 1024 * 1024, max_chars=1_000_000):
    lines = []
    total_chars = 0
    budget = max_xml_bytes
    shared_strings = []
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        sheet_names_by_path, budget = _resolve_xlsx_sheet_names(archive, names, budget)
        if "xl/sharedStrings.xml" in names and budget > 0:
            ss_root, budget = _read_zip_xml_root(archive, "xl/sharedStrings.xml", budget)
            for si in ss_root:
                if not (si.tag.endswith("}si") or si.tag == "si"):
                    continue
                parts = []
                si_len = 0
                for elem in si.iter():
                    if (elem.tag.endswith("}t") or elem.tag == "t") and elem.text:
                        piece = elem.text.replace("\x00", "")
                        if not piece:
                            continue
                        rem = max_chars - si_len
                        if rem <= 0:
                            break
                        if len(piece) > rem:
                            piece = piece[:rem]
                        parts.append(piece)
                        si_len += len(piece)
                        if si_len >= max_chars:
                            break
                shared_strings.append("".join(parts))
            ss_root.clear()

        sheets = sorted(
            ((int(m.group(1)), name) for name in names if (m := _XLSX_SHEET_RE.match(name))),
            key=lambda item: item[0],
        )
        for sheet_idx, name in sheets:
            if budget <= 0 or total_chars >= max_chars:
                break
            sheet_title = sheet_names_by_path.get(name, f"Sheet{sheet_idx}")
            if sheet_title:
                title_sep = 1 if lines else 0
                title_rem = max_chars - total_chars - title_sep
                if title_rem <= 0:
                    total_chars = max_chars
                    break
                title_piece = sheet_title[:title_rem]
                lines.append(title_piece)
                total_chars += title_sep + len(title_piece)
            sheet_root, budget = _read_zip_xml_root(archive, name, budget)
            for row in sheet_root.iter():
                if total_chars >= max_chars:
                    break
                if not (row.tag.endswith("}row") or row.tag == "row"):
                    continue
                line_sep = 1 if lines else 0
                if total_chars + line_sep >= max_chars:
                    total_chars = max_chars
                    break
                row_budget = max_chars - total_chars - line_sep
                row_cells = []
                row_chars = 0
                for cell in row:
                    if not (cell.tag.endswith("}c") or cell.tag == "c"):
                        continue
                    cell_type = cell.attrib.get("t", "")
                    value_text = ""
                    if cell_type == "inlineStr":
                        cell_budget = row_budget - row_chars - (1 if row_cells else 0)
                        if cell_budget <= 0:
                            break
                        parts = []
                        inline_len = 0
                        for elem in cell.iter():
                            if (elem.tag.endswith("}t") or elem.tag == "t") and elem.text:
                                piece = elem.text.replace("\x00", "")
                                if not piece:
                                    continue
                                rem = cell_budget - inline_len
                                if rem <= 0:
                                    break
                                if len(piece) > rem:
                                    piece = piece[:rem]
                                parts.append(piece)
                                inline_len += len(piece)
                                if inline_len >= cell_budget:
                                    break
                        value_text = "".join(parts)
                    else:
                        v_elem = next(
                            (child for child in cell if child.tag.endswith("}v") or child.tag == "v"),
                            None,
                        )
                        if v_elem is not None and v_elem.text:
                            raw_val = v_elem.text.replace("\x00", "").strip()
                            if cell_type == "s":
                                try:
                                    idx = int(raw_val)
                                    if 0 <= idx < len(shared_strings):
                                        value_text = shared_strings[idx]
                                except ValueError:
                                    value_text = ""
                            else:
                                value_text = raw_val
                    if value_text:
                        cell_sep = 1 if row_cells else 0
                        remaining = row_budget - row_chars - cell_sep
                        if remaining <= 0:
                            break
                        if len(value_text) > remaining:
                            value_text = value_text[:remaining]
                        row_cells.append(value_text)
                        row_chars += cell_sep + len(value_text)
                        if row_chars >= row_budget:
                            break
                if row_cells:
                    lines.append("\t".join(row_cells))
                    total_chars += line_sep + row_chars
                    if total_chars >= max_chars:
                        break
            sheet_root.clear()
    return "\n".join(lines)[:max_chars]


def _validate_office_xml_safety(path, *, max_xml_bytes=_DOCX_XML_MAX_BYTES):
    """Validate XML entries inside an OOXML package against XXE/DOCTYPE and total size budget."""
    total_xml_bytes = 0
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            lower_name = (info.filename or "").lower()
            if not (lower_name.endswith(".xml") or lower_name.endswith(".rels")):
                continue
            declared_size = max(0, int(info.file_size or 0))
            if total_xml_bytes + declared_size > max_xml_bytes:
                raise ValueError("OOXML XML payload exceeds safety budget")
            chunks = []
            entry_actual = 0
            remaining_total = max_xml_bytes - total_xml_bytes
            with archive.open(info, "r") as source:
                while entry_actual <= remaining_total:
                    chunk = source.read(min(65536, remaining_total - entry_actual + 1))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    entry_actual += len(chunk)
            if entry_actual > remaining_total:
                raise ValueError("OOXML XML payload exceeds safety budget")
            total_xml_bytes += entry_actual
            decoded_lower = _decode_xml_for_guard(b"".join(chunks)).lower()
            if "<!entity" in decoded_lower or "<!doctype" in decoded_lower:
                raise ValueError("XML DOCTYPE/ENTITY declarations are not allowed")


def _extract_xlsx_text(path, *, max_xml_bytes=20 * 1024 * 1024, max_chars=1_000_000):
    _validate_office_xml_safety(path, max_xml_bytes=max_xml_bytes)
    if openpyxl is not None:
        wb = None
        try:
            wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
            lines = []
            total_chars = 0
            for sheet in wb.worksheets:
                if total_chars >= max_chars:
                    break
                sheet_title = (sheet.title or "").replace("\x00", "").strip()
                if sheet_title:
                    sep = 1 if lines else 0
                    rem = max_chars - total_chars - sep
                    if rem <= 0:
                        break
                    piece = sheet_title[:rem]
                    lines.append(piece)
                    total_chars += sep + len(piece)
                for row in sheet.iter_rows(values_only=True):
                    if total_chars >= max_chars:
                        break
                    line_sep = 1 if lines else 0
                    if total_chars + line_sep >= max_chars:
                        total_chars = max_chars
                        break
                    row_budget = max_chars - total_chars - line_sep
                    row_cells = []
                    row_chars = 0
                    for val in row:
                        if val is None:
                            continue
                        cell_text = str(val).replace("\x00", "").strip()
                        if not cell_text:
                            continue
                        cell_sep = 1 if row_cells else 0
                        remaining = row_budget - row_chars - cell_sep
                        if remaining <= 0:
                            break
                        if len(cell_text) > remaining:
                            cell_text = cell_text[:remaining]
                        row_cells.append(cell_text)
                        row_chars += cell_sep + len(cell_text)
                        if row_chars >= row_budget:
                            break
                    if row_cells:
                        lines.append("\t".join(row_cells))
                        total_chars += line_sep + row_chars
            if lines:
                return "\n".join(lines)[:max_chars]
        except Exception as exc:
            logger.debug("task.xlsx_openpyxl_fallback err=%s", type(exc).__name__)
        finally:
            if wb is not None:
                try:
                    wb.close()
                except Exception:
                    pass
    return _extract_xlsx_text_xml(path, max_xml_bytes=max_xml_bytes, max_chars=max_chars)


def recover_stale_processing_versions(*, stale_minutes=None, now=None):
    """Self-heal zombie PROCESSING tasks that timed out or whose worker died."""
    minutes = stale_minutes if stale_minutes is not None else getattr(settings, "STALE_PROCESSING_MINUTES", 15)
    cutoff = (now or timezone.now()) - timedelta(minutes=max(1, int(minutes)))
    message = "后台处理超时，任务已自动释放，可点击重试。"
    recovered = 0
    with transaction.atomic():
        stale_versions = list(
            MaterialVersion.objects.select_for_update(of=("self",))
            .select_related("material")
            .defer("extracted_text")
            .filter(status=MaterialVersion.Status.PROCESSING, updated_at__lte=cutoff)
            .order_by("pk")
        )
        for version in stale_versions:
            version.status = MaterialVersion.Status.FAILED
            version.error_message = message
            version.save(update_fields=["status", "error_message", "updated_at"])
            UploadBatchItem.objects.filter(
                material_id=version.material_id,
                material__current_version_id=version.pk,
            ).update(
                status=MaterialVersion.Status.FAILED,
                error_message=message,
            )
            transaction.on_commit(lambda ver=version, msg=message: _notify_processing_failed_safe(ver, msg))
            recovered += 1
    if recovered:
        logger.warning("Recovered stale processing tasks count=%s cutoff_minutes=%s", recovered, minutes)
    return recovered


_ORIG_RECOVER_STALE_PROCESSING_VERSIONS = recover_stale_processing_versions

RQ_RETRY_INTERVALS = [10, 60, 300]
DEFAULT_RQ_RETRY = Retry(max=3, interval=RQ_RETRY_INTERVALS)


def _is_in_rq_worker() -> bool:
    try:
        return get_current_job() is not None
    except Exception:
        return False


def build_rq_retry(*, max_retries: int = 3, intervals=None) -> Retry:
    return Retry(max=max_retries, interval=list(intervals or RQ_RETRY_INTERVALS))


def enqueue_with_retry(
    func_or_path,
    *args,
    queue_name: str = "default",
    retry: Retry | None = None,
    job_timeout: int | None = None,
    **kwargs,
):
    import django_rq

    queue = django_rq.get_queue(queue_name)
    enqueue_kwargs = dict(kwargs)
    enqueue_kwargs["retry"] = retry if retry is not None else build_rq_retry()
    if job_timeout is not None:
        enqueue_kwargs["job_timeout"] = job_timeout
    return queue.enqueue(func_or_path, *args, **enqueue_kwargs)


def enqueue_process_version(version_id: int, *, retry: Retry | None = None):
    return enqueue_with_retry(
        "library.tasks.process_version",
        version_id,
        queue_name="default",
        retry=retry,
        job_timeout=getattr(settings, "RQ_PROCESS_TIMEOUT", 600),
    )


enqueue_processing = enqueue_process_version


def enqueue_index_versions_rq(version_ids, *, retry: Retry | None = None):
    queue_name = "search" if "search" in getattr(settings, "RQ_QUEUES", {}) else "default"
    return enqueue_with_retry(
        "library.tasks.index_versions_task",
        list(version_ids),
        queue_name=queue_name,
        retry=retry,
        job_timeout=300,
    )


def enqueue_index_materials_rq(material_ids, *, retry: Retry | None = None):
    queue_name = "search" if "search" in getattr(settings, "RQ_QUEUES", {}) else "default"
    return enqueue_with_retry(
        "library.tasks.index_materials_task",
        list(material_ids),
        queue_name=queue_name,
        retry=retry,
        job_timeout=300,
    )


def index_versions_task(version_ids):
    fn = _compat("index_versions", index_versions, _ORIG_INDEX_VERSIONS, ("library.search", "library.services.search"))
    try:
        return fn(version_ids)
    except Exception:
        if _is_in_rq_worker():
            raise
        logger.warning("task.index_versions_task failed outside RQ worker", exc_info=True)
        return None


def index_materials_task(material_ids):
    fn = _compat(
        "index_materials", index_materials, _ORIG_INDEX_MATERIALS, ("library.search", "library.services.search")
    )
    try:
        return fn(material_ids)
    except Exception:
        if _is_in_rq_worker():
            raise
        logger.warning("task.index_materials_task failed outside RQ worker", exc_info=True)
        return None


def delete_materials_from_index_task(material_ids):
    fn = _compat(
        "delete_materials_from_index",
        delete_materials_from_index,
        _ORIG_DELETE_MATERIALS_FROM_INDEX,
        ("library.search", "library.services.search"),
    )
    try:
        return fn(material_ids)
    except Exception:
        if _is_in_rq_worker():
            raise
        logger.warning("task.delete_materials_from_index_task failed outside RQ worker", exc_info=True)
        return None


_PDF_PREVIEWED_OFFICE_EXTENSIONS = frozenset({".docx", ".docm", ".doc", ".pptx", ".ppt", ".xls"})


def _run_pdftotext_bounded(
    pdf_path: Path,
    *,
    max_chars: int = 1_000_000,
    timeout: int = 30,
) -> tuple[str, int, str] | None:
    pdftotext_bin = shutil.which("pdftotext")
    if not pdftotext_bin or not pdf_path.is_file():
        return None
    try:
        proc = subprocess.run(
            [pdftotext_bin, "-enc", "UTF-8", str(pdf_path), "-"],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except Exception as exc:
        logger.debug("task.pdftotext_error err=%s", type(exc).__name__)
        return None
    if proc.returncode != 0:
        return None
    raw_text = proc.stdout.decode("utf-8", errors="replace").replace("\x00", "")
    pages_raw = raw_text.split("\f")
    if len(pages_raw) > 1 and pages_raw[-1] == "":
        pages_raw = pages_raw[:-1]
    page_count = len(pages_raw)
    if page_count == 0:
        return "", 0, ""
    if page_count == 1:
        single_text = pages_raw[0].strip()[:max_chars]
        return single_text, 1, single_text[:16_000]

    chunks: list[str] = []
    first_two: list[str] = []
    total = 0
    has_non_empty = False
    sep_len = len(PAGE_BREAK_SEPARATOR)
    for idx, raw_page in enumerate(pages_raw):
        page_text = raw_page.strip()
        if idx < 2 and page_text:
            first_two.append(page_text)
        if page_text:
            has_non_empty = True
        prefix = PAGE_BREAK_SEPARATOR if idx > 0 else ""
        remaining = max_chars - total - len(prefix)
        if remaining <= 0:
            break
        if len(page_text) > remaining:
            page_text = page_text[:remaining]
        if prefix:
            chunks.append(prefix)
            total += sep_len
        chunks.append(page_text)
        total += len(page_text)
        if total >= max_chars:
            break
    if not has_non_empty:
        return "", page_count, ""
    combined = "".join(chunks)[:max_chars]
    return combined, page_count, "\n".join(first_two)[:16_000]


def _extract_pdf_pages_bounded(
    reader,
    *,
    max_chars: int = 1_000_000,
    pdf_path: Path | None = None,
) -> tuple[str, int, str]:
    had_page_error = False
    try:
        pages = list(getattr(reader, "pages", None) or [])
    except Exception:
        pages = []
        had_page_error = True
    page_count = len(pages)
    combined = ""
    first_two_text = ""

    if page_count == 1:
        try:
            single_text = (pages[0].extract_text() or "").replace("\x00", "")[:max_chars]
        except Exception as exc:
            logger.debug("task.pypdf_page_error page=1 err=%s", type(exc).__name__)
            single_text = ""
            had_page_error = True
        combined = single_text
        first_two_text = single_text[:16_000]
    elif page_count > 1:
        chunks = []
        first_two = []
        total = 0
        has_non_empty = False
        sep_len = len(PAGE_BREAK_SEPARATOR)
        for idx, page in enumerate(pages):
            try:
                page_text = (page.extract_text() or "").replace("\x00", "")
            except Exception as exc:
                logger.debug("task.pypdf_page_error page=%s err=%s", idx + 1, type(exc).__name__)
                page_text = ""
                had_page_error = True
            if idx < 2 and page_text:
                first_two.append(page_text)
            if page_text.strip():
                has_non_empty = True
            prefix = PAGE_BREAK_SEPARATOR if idx > 0 else ""
            remaining = max_chars - total - len(prefix)
            if remaining <= 0:
                break
            if len(page_text) > remaining:
                page_text = page_text[:remaining]
            if prefix:
                chunks.append(prefix)
                total += sep_len
            chunks.append(page_text)
            total += len(page_text)
            if total >= max_chars:
                break
        if has_non_empty:
            combined = "".join(chunks)[:max_chars]
            first_two_text = "\n".join(first_two)[:16_000]

    if pdf_path is not None and (had_page_error or effective_char_count(combined) < 30):
        pt_res = _run_pdftotext_bounded(Path(pdf_path), max_chars=max_chars)
        if pt_res is not None:
            pt_combined, pt_pages, pt_first = pt_res
            if effective_char_count(pt_combined) > effective_char_count(combined):
                combined = pt_combined
                first_two_text = pt_first or first_two_text
                page_count = max(page_count, pt_pages) if page_count else pt_pages

    return combined, page_count, first_two_text


def _extract_pdf_text_bounded(reader, *, max_chars=1_000_000) -> str:
    combined, _, _ = _extract_pdf_pages_bounded(reader, max_chars=max_chars)
    return combined


def _enrich_office_text_from_preview_pdf(version) -> None:
    ext = (getattr(version, "extension", "") or "").lower()
    if ext not in _PDF_PREVIEWED_OFFICE_EXTENSIONS or not getattr(version, "preview_file", None):
        return
    xml_text = version.extracted_text or ""
    try:
        preview_path = Path(version.preview_file.path)
        if not preview_path.is_file():
            return
        with preview_path.open("rb") as preview_stream:
            if preview_stream.read(5) != b"%PDF-":
                return
        preview_reader = PdfReader(str(preview_path), strict=False)
        pdf_text, preview_page_count, _ = _extract_pdf_pages_bounded(
            preview_reader,
            pdf_path=None if xml_text.strip() else preview_path,
        )
    except Exception as exc:
        logger.debug("task.office_preview_pdf_extract_skip ext=%s err=%s", ext, type(exc).__name__)
        return
    if preview_page_count > 0:
        meta = dict(version.extraction_meta) if isinstance(version.extraction_meta, dict) else {}
        meta["page_count"] = preview_page_count
        version.extraction_meta = meta
    pdf_eff = effective_char_count(pdf_text)
    xml_eff = effective_char_count(xml_text)
    if pdf_text.strip() and (not xml_text.strip() or pdf_eff >= max(30, int(xml_eff * 0.5))):
        version.extracted_text = pdf_text


def rebuild_search_index_task():
    fn = _compat(
        "rebuild_search_index_all",
        rebuild_search_index_all,
        _ORIG_REBUILD_SEARCH_INDEX_ALL,
        ("library.search", "library.services.search"),
    )
    try:
        return fn()
    except Exception:
        if _is_in_rq_worker():
            raise
        logger.warning("task.rebuild_search_index_task failed outside RQ worker", exc_info=True)
        return 0


def _schedule_old_preview_cleanup(old_preview_name: str, new_preview_name: str) -> None:
    if not old_preview_name or old_preview_name == new_preview_name:
        return

    def _cleanup():
        if not MaterialVersion.objects.filter(preview_file=old_preview_name).exists():
            try:
                default_storage.delete(old_preview_name)
            except Exception:
                logger.warning(
                    "Could not delete replaced preview file %s",
                    _sanitize_log(old_preview_name),
                    exc_info=True,
                )

    transaction.on_commit(_cleanup)


def process_version(version_id, *, force=False):
    started = time.monotonic()
    stale_minutes = max(1, int(getattr(settings, "STALE_PROCESSING_MINUTES", 15)))
    stale_cutoff = timezone.now() - timedelta(minutes=stale_minutes)
    with transaction.atomic():
        version = (
            MaterialVersion.objects.select_for_update(of=("self",))
            .select_related("material", "stored_file")
            .defer("extracted_text")
            .get(pk=version_id)
        )
        ext = (version.extension or "").lower()
        if (
            not force
            and version.status == MaterialVersion.Status.READY
            and version.sha256
            and (ext not in OFFICE_PREVIEW_EXTENSIONS or bool(version.preview_file))
        ):
            logger.info(
                "task.process_version.idempotent_skip version_id=%s material_id=%s ext=%s",
                version.pk,
                version.material_id,
                _sanitize_log(version.extension),
            )
            already_ready = True
            already_processing = False
        elif (
            not force
            and version.status == MaterialVersion.Status.PROCESSING
            and version.updated_at
            and version.updated_at > stale_cutoff
        ):
            logger.info(
                "task.process_version.already_processing version_id=%s material_id=%s",
                version.pk,
                version.material_id,
            )
            already_ready = False
            already_processing = True
        else:
            already_ready = False
            already_processing = False
            version.status = MaterialVersion.Status.PROCESSING
            version.error_message = ""
            version.content_type = "application/octet-stream"
            version.save(update_fields=["status", "error_message", "content_type", "updated_at"])
    if already_processing:
        return version.status
    if already_ready:
        idx_fn = _compat(
            "index_version", index_version, _ORIG_INDEX_VERSION, ("library.search", "library.services.search")
        )
        try:
            idx_fn(version)
        except Exception:
            if _is_in_rq_worker():
                raise
            logger.warning("task.process_version.index_failed version_id=%s", version.pk, exc_info=True)
        return version.status
    version.extracted_text = ""
    version.extraction_meta = {}
    version.suggested_metadata = {}
    version.security_flags = {}
    old_preview_name = version.preview_file.name or ""
    try:
        path = _compat("Path", Path, _ORIG_PATH)(version.original_file.path)
        if not force and version.sha256:
            pass
        elif not force and version.stored_file_id and version.stored_file and version.stored_file.sha256:
            version.sha256 = version.stored_file.sha256
        else:
            digest = hashlib.sha256()
            with path.open("rb") as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(chunk)
            version.sha256 = digest.hexdigest()

        ext = (version.extension or "").lower()
        sec_flags = scan_file_content_security(
            path,
            filename=version.original_name or "",
            extension=ext,
            content_type=version.content_type or "",
        )
        version.security_flags = sec_flags
        if sec_flags.get("risk_level") in {"warning", "blocked"}:
            AuditLog.objects.create(
                actor=version.created_by,
                action="material.security.flagged",
                object_type="MaterialVersion",
                object_id=str(version.pk),
                details={
                    "material_id": version.material_id,
                    "version_number": version.version_number,
                    "filename": version.original_name,
                    **sec_flags,
                },
            )
        if sec_flags.get("risk_level") == "blocked":
            raise ValueError("SECURITY_BLOCKED: 文件包含受限的高风险内容，已被安全策略拦截。")

        donor = None
        if not force and version.stored_file_id and path.is_file():
            candidate_donor = (
                MaterialVersion.objects.filter(
                    stored_file_id=version.stored_file_id,
                    extension=ext,
                    status=MaterialVersion.Status.READY,
                    error_message="",
                )
                .exclude(pk=version.pk)
                .order_by("-pk")
                .first()
            )
            if candidate_donor is not None:
                if ext not in OFFICE_PREVIEW_EXTENSIONS or (
                    bool(candidate_donor.preview_file) and default_storage.exists(candidate_donor.preview_file.name)
                ):
                    donor = candidate_donor
            if donor is not None and bool(getattr(settings, "OCR_ENABLED", True)):
                donor_meta = donor.extraction_meta if isinstance(donor.extraction_meta, dict) else {}
                if not donor_meta.get("ocr_applied"):
                    if ext in OCR_IMAGE_EXTENSIONS:
                        donor = None
                    elif ext == ".pdf":
                        donor_pages = donor_meta.get("page_count")
                        if not donor_pages:
                            min_cpp = max(1, int(getattr(settings, "OCR_MIN_CHARS_PER_PAGE", 30)))
                            if effective_char_count(donor.extracted_text or "") < min_cpp * 1000:
                                try:
                                    donor_pages = len(PdfReader(str(path), strict=False).pages)
                                except Exception:
                                    donor_pages = 1
                            else:
                                donor_pages = 1
                        if should_run_ocr(".pdf", donor.extracted_text or "", max(1, int(donor_pages))):
                            donor = None
        if donor is not None:
            version.extracted_text = _sanitize_extracted_text(donor.extracted_text)
            version.content_type = donor.content_type or "application/octet-stream"
            version.extraction_meta = dict(donor.extraction_meta) if isinstance(donor.extraction_meta, dict) else {}
            version.suggested_metadata = (
                dict(donor.suggested_metadata) if isinstance(donor.suggested_metadata, dict) else {}
            )
            if ext in OFFICE_PREVIEW_EXTENSIONS and donor.preview_file:
                version.preview_file.name = donor.preview_file.name
            version.status = MaterialVersion.Status.READY
            version.error_message = ""
            version._skip_text_chunk_sync = True
            try:
                version.save(
                    update_fields=[
                        "sha256",
                        "extracted_text",
                        "content_type",
                        "extraction_meta",
                        "suggested_metadata",
                        "security_flags",
                        "status",
                        "error_message",
                        "preview_file",
                        "updated_at",
                    ]
                )
            finally:
                version._skip_text_chunk_sync = False
            new_preview_name = version.preview_file.name or ""
            _schedule_old_preview_cleanup(old_preview_name, new_preview_name)
            sync_version_text_chunks(version)
            UploadBatchItem.objects.filter(
                material_id=version.material_id,
                material__current_version_id=version.pk,
            ).update(status=version.status, error_message="")
            _compat("index_version", index_version, _ORIG_INDEX_VERSION, ("library.search", "library.services.search"))(
                version
            )
            elapsed_ms = int((time.monotonic() - started) * 1000)
            logger.info(
                "task.process_version.done version_id=%s material_id=%s ext=%s status=%s elapsed_ms=%s reused_donor=%s",
                version.pk,
                version.material_id,
                _sanitize_log(version.extension),
                _sanitize_log(version.status),
                elapsed_ms,
                donor.pk,
            )
            return version.status

        with path.open("rb") as source:
            signature = source.read(12)
        if ext == ".pdf" and signature.startswith(b"%PDF-"):
            version.content_type = "application/pdf"
            reader = None
            extracted_text = ""
            page_count = 0
            first_pages_text = ""
            pdf_reader_failed = False
            try:
                reader = PdfReader(str(path), strict=False)
                extracted_text, page_count, first_pages_text = _extract_pdf_pages_bounded(reader, pdf_path=path)
            except Exception as exc:
                pdf_reader_failed = True
                reader = None
                logger.warning(
                    "task.process_version.pdf_reader_failed version_id=%s err=%s",
                    version_id,
                    _sanitize_log(type(exc).__name__),
                )
                pt_res = _run_pdftotext_bounded(path)
                if pt_res is not None:
                    extracted_text, page_count, first_pages_text = pt_res

            if should_run_ocr(ext, extracted_text, max(1, page_count)):
                ocr_res = run_ocr(path, ext)
                if ocr_res.ocr_applied and ocr_res.combined_text.strip():
                    extracted_text = ocr_res.combined_text
                    if not first_pages_text.strip():
                        first_pages_text = ocr_res.combined_text[:16_000]
                meta_dict = ocr_res.to_extraction_meta()
                meta_dict["page_count"] = max(1, page_count) if page_count else ocr_res.page_count
                version.extraction_meta = meta_dict
            else:
                version.extraction_meta = {
                    "ocr_applied": False,
                    "ocr_backend": "none",
                    "ocr_status": "skipped_sufficient_text" if getattr(settings, "OCR_ENABLED", True) else "disabled",
                    "page_count": max(1, page_count) if page_count else 0,
                    "avg_chars_per_page": round(effective_char_count(extracted_text) / max(1, page_count), 2),
                }
            version.extracted_text = extracted_text
            if pdf_reader_failed and not extracted_text.strip():
                version.error_message = "PDF 原件已保存，可在线预览；正文解析失败，未加入全文检索。"
            try:
                version.suggested_metadata = extract_pdf_metadata(reader, text=first_pages_text)
            except Exception as exc:
                logger.warning(
                    "task.process_version.pdf_metadata_failed version_id=%s err=%s",
                    version_id,
                    _sanitize_log(type(exc).__name__),
                )
                version.suggested_metadata = {}
        elif ext == ".docx" and _compat("_is_docx", _is_docx, _ORIG_IS_DOCX)(path):
            version.extracted_text = _extract_docx_text(path)
            version.content_type = OFFICE_MIME_TYPES[".docx"]
            version.suggested_metadata = extract_ooxml_metadata(path)
            version.extraction_meta = {"ocr_applied": False, "extractor": "docx"}
            try:
                _compat("_create_docx_preview", _create_docx_preview, _ORIG_CREATE_DOCX_PREVIEW)(version, path)
            except Exception as exc:
                logger.warning(
                    "task.process_version.docx_preview_failed version_id=%s err=%s",
                    version_id,
                    _sanitize_log(type(exc).__name__),
                )
                version.error_message = "DOCX 原件已保存；在线转换预览暂不可用，可下载原件查看。"
            _enrich_office_text_from_preview_pdf(version)
        elif ext in {".pptx", ".xlsx", ".docm"} and _compat(
            "_is_office_archive", _is_office_archive, _ORIG_IS_OFFICE_ARCHIVE
        )(path, ext):
            version.content_type = OFFICE_MIME_TYPES[ext]
            version.suggested_metadata = extract_ooxml_metadata(path)
            version.extraction_meta = {"ocr_applied": False, "extractor": ext.lstrip(".")}
            try:
                if ext == ".pptx":
                    version.extracted_text = _extract_pptx_text(path)
                elif ext == ".xlsx":
                    version.extracted_text = _extract_xlsx_text(path)
                else:
                    version.extracted_text = _extract_word_xml_text(path)
            except Exception as exc:
                logger.warning(
                    "task.process_version.office_extract_failed version_id=%s ext=%s err=%s",
                    version_id,
                    _sanitize_log(ext),
                    _sanitize_log(type(exc).__name__),
                )
                version.extracted_text = ""
            try:
                _compat("_create_office_preview", _create_office_preview, _ORIG_CREATE_OFFICE_PREVIEW)(
                    version, path, ext
                )
            except Exception as exc:
                logger.warning(
                    "task.process_version.office_preview_failed version_id=%s ext=%s err=%s",
                    version_id,
                    _sanitize_log(ext),
                    _sanitize_log(type(exc).__name__),
                )
                version.error_message = f"{ext.lstrip('.').upper()} 原件已保存；在线转换预览暂不可用，可下载原件查看。"
            if ext in _PDF_PREVIEWED_OFFICE_EXTENSIONS:
                _enrich_office_text_from_preview_pdf(version)
        elif ext in LEGACY_OFFICE_PREVIEW_EXTENSIONS and _compat(
            "_is_office_archive", _is_office_archive, _ORIG_IS_OFFICE_ARCHIVE
        )(path, ext):
            version.content_type = OFFICE_MIME_TYPES[ext]
            version.extracted_text = ""
            version.extraction_meta = {"ocr_applied": False, "extractor": ext.lstrip(".")}
            try:
                _compat("_create_office_preview", _create_office_preview, _ORIG_CREATE_OFFICE_PREVIEW)(
                    version, path, ext
                )
            except Exception as exc:
                logger.warning(
                    "task.process_version.legacy_office_preview_failed version_id=%s ext=%s err=%s",
                    version_id,
                    _sanitize_log(ext),
                    _sanitize_log(type(exc).__name__),
                )
                version.error_message = f"{ext.lstrip('.').upper()} 原件已保存；在线转换预览暂不可用，可下载原件查看。"
            _enrich_office_text_from_preview_pdf(version)
        elif ext in ARCHIVE_PREVIEW_EXTENSIONS:
            version.extracted_text = _extract_zip_index_text(path)
            version.content_type = ARCHIVE_PREVIEW_MIME_TYPES[ext]
            version.extraction_meta = {"ocr_applied": False, "extractor": "zip"}
        elif ext in IMAGE_PREVIEW_FORMATS or ext in OCR_IMAGE_EXTENSIONS:
            if ext in IMAGE_PREVIEW_FORMATS:
                with path.open("rb") as img_stream:
                    version.content_type = validate_image_stream(img_stream, ext)
            else:
                with Image.open(path) as img:
                    img.verify()
                version.content_type = "image/tiff" if ext in {".tif", ".tiff"} else "image/bmp"
            if should_run_ocr(ext, "", 1):
                ocr_res = run_ocr(path, ext)
                if ocr_res.ocr_applied and ocr_res.combined_text.strip():
                    version.extracted_text = ocr_res.combined_text
                version.extraction_meta = ocr_res.to_extraction_meta()
            else:
                version.extraction_meta = {"ocr_applied": False, "ocr_backend": "none", "ocr_status": "disabled"}
        elif ext in TEXT_PREVIEW_EXTENSIONS:
            max_bytes = max(1, int(getattr(settings, "PREVIEW_TEXT_MAX_BYTES", 2 * 1024 * 1024)))
            with path.open("rb") as text_stream:
                raw_text = text_stream.read(max_bytes + 1)
            truncated = len(raw_text) > max_bytes
            if truncated:
                raw_text = raw_text[:max_bytes]
            version.extracted_text = decode_text_bytes(raw_text, truncated=truncated)[:1_000_000]
            version.content_type = TEXT_PREVIEW_MIME_TYPES[ext]
            version.extraction_meta = {"ocr_applied": False, "extractor": "text"}
        else:
            if ext in {".pdf"} | OFFICE_PREVIEW_EXTENSIONS | set(IMAGE_PREVIEW_FORMATS) | set(OCR_IMAGE_EXTENSIONS):
                raise ValueError("File signature does not match its extension")
        version.status = MaterialVersion.Status.READY
    except Exception as exc:
        logger.warning(
            "task.process_version.failed version_id=%s material_id=%s ext=%s err=%s",
            version_id,
            version.material_id,
            _sanitize_log(version.extension),
            _sanitize_log(type(exc).__name__),
        )
        version.status = MaterialVersion.Status.FAILED
        version.extracted_text = ""
        version.extraction_meta = {}
        version.suggested_metadata = {}
        if str(exc).startswith("SECURITY_BLOCKED:"):
            version.error_message = str(exc).split("SECURITY_BLOCKED:", 1)[1].strip()[:500]
        else:
            version.error_message = f"文件解析失败：{type(exc).__name__}"[:500]
    version.extracted_text = _sanitize_extracted_text(version.extracted_text)
    version.error_message = _sanitize_extracted_text(version.error_message, max_chars=500)
    version._skip_text_chunk_sync = True
    try:
        version.save(
            update_fields=[
                "sha256",
                "extracted_text",
                "content_type",
                "extraction_meta",
                "suggested_metadata",
                "security_flags",
                "status",
                "error_message",
                "preview_file",
                "updated_at",
            ]
        )
    finally:
        version._skip_text_chunk_sync = False
    if version.status == MaterialVersion.Status.READY:
        new_preview_name = version.preview_file.name or ""
        _schedule_old_preview_cleanup(old_preview_name, new_preview_name)
    sync_version_text_chunks(version)
    UploadBatchItem.objects.filter(
        material_id=version.material_id,
        material__current_version_id=version.pk,
    ).update(status=version.status, error_message=version.error_message)
    if version.status == MaterialVersion.Status.FAILED:
        _notify_processing_failed_safe(version, version.error_message)
    idx_fn = _compat("index_version", index_version, _ORIG_INDEX_VERSION, ("library.search", "library.services.search"))
    try:
        idx_fn(version)
    except Exception:
        if _is_in_rq_worker():
            raise
        logger.warning("task.process_version.index_failed version_id=%s", version.pk, exc_info=True)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    logger.info(
        "task.process_version.done version_id=%s material_id=%s ext=%s status=%s elapsed_ms=%s",
        version.pk,
        version.material_id,
        _sanitize_log(version.extension),
        _sanitize_log(version.status),
        elapsed_ms,
    )
    return version.status


def _create_office_preview(version, source_path, extension=None):
    ext = (extension or getattr(version, "extension", "") or Path(source_path).suffix or ".docx").lower()
    if ext not in OFFICE_PREVIEW_EXTENSIONS:
        ext = ".docx"
    with tempfile.TemporaryDirectory(prefix="teaminfo-office-") as temporary_directory:
        temp = Path(temporary_directory)
        safe_input = temp / f"source{ext}"
        shutil.copyfile(source_path, safe_input)
        profile = temp / "profile"
        _compat("subprocess", subprocess, _ORIG_SUBPROCESS).run(
            [
                "libreoffice",
                f"-env:UserInstallation={profile.as_uri()}",
                "--headless",
                "--nologo",
                "--nodefault",
                "--norestore",
                "--nolockcheck",
                "--convert-to",
                "pdf",
                "--outdir",
                str(temp),
                str(safe_input),
            ],
            check=True,
            capture_output=True,
            timeout=120,
            env={**os.environ, "HOME": str(temp)},
        )
        output = temp / "source.pdf"
        if not output.exists():
            raise RuntimeError("LibreOffice did not create a preview file")
        with output.open("rb") as pdf:
            version.preview_file.save(f"{version.pk}.pdf", File(pdf), save=False)


def _create_docx_preview(version, source_path):
    return _create_office_preview(version, source_path, ".docx")


_ORIG_PATH = Path
_ORIG_SUBPROCESS = subprocess
_ORIG_IS_DOCX = _is_docx
_ORIG_IS_OFFICE_ARCHIVE = _is_office_archive
_ORIG_INDEX_VERSION = index_version
_ORIG_INDEX_VERSIONS = index_versions
_ORIG_INDEX_MATERIALS = index_materials
_ORIG_DELETE_MATERIALS_FROM_INDEX = delete_materials_from_index
_ORIG_REBUILD_SEARCH_INDEX_ALL = rebuild_search_index_all
_ORIG_CREATE_OFFICE_PREVIEW = _create_office_preview
_ORIG_CREATE_DOCX_PREVIEW = _create_docx_preview
_ORIG_PROCESS_VERSION = process_version
