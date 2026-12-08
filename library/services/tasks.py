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
from pypdf import PdfReader

from ..models import MaterialVersion, UploadBatchItem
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


def _extract_docx_text(
    path,
    *,
    max_xml_bytes=_DOCX_XML_MAX_BYTES,
    max_ratio=_DOCX_XML_MAX_RATIO,
    max_chars=1_000_000,
):
    """Validate .docx XML entries and stream-extract paragraph text with a 1M-char early stop."""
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
        with archive.open("word/document.xml", "r") as xml_stream:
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
    """Extract paragraph and table text directly from word/document.xml (supports real .docm packages)."""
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
        root, _ = _read_zip_xml_root(archive, "word/document.xml", budget)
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


def _extract_xlsx_text(path, *, max_xml_bytes=20 * 1024 * 1024, max_chars=1_000_000):
    lines = []
    total_chars = 0
    budget = max_xml_bytes
    shared_strings = []
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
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
        for _, name in sheets:
            if budget <= 0 or total_chars >= max_chars:
                break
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
            recovered += 1
    if recovered:
        logger.warning("Recovered stale processing tasks count=%s cutoff_minutes=%s", recovered, minutes)
    return recovered


_ORIG_RECOVER_STALE_PROCESSING_VERSIONS = recover_stale_processing_versions


def index_versions_task(version_ids):
    _compat("index_versions", index_versions, _ORIG_INDEX_VERSIONS, ("library.search", "library.services.search"))(
        version_ids
    )


def index_materials_task(material_ids):
    _compat("index_materials", index_materials, _ORIG_INDEX_MATERIALS, ("library.search", "library.services.search"))(
        material_ids
    )


def delete_materials_from_index_task(material_ids):
    _compat(
        "delete_materials_from_index",
        delete_materials_from_index,
        _ORIG_DELETE_MATERIALS_FROM_INDEX,
        ("library.search", "library.services.search"),
    )(material_ids)


def _extract_pdf_text_bounded(reader, *, max_chars=1_000_000) -> str:
    chunks = []
    total = 0
    for page in reader.pages:
        page_text = (page.extract_text() or "").replace("\x00", "")
        if not page_text:
            continue
        sep = 1 if chunks else 0
        remaining = max_chars - total - sep
        if remaining <= 0:
            break
        if len(page_text) > remaining:
            page_text = page_text[:remaining]
        chunks.append(page_text)
        total += sep + len(page_text)
        if total >= max_chars:
            break
    return "\n".join(chunks)[:max_chars]


def rebuild_search_index_task():
    return _compat(
        "rebuild_search_index_all",
        rebuild_search_index_all,
        _ORIG_REBUILD_SEARCH_INDEX_ALL,
        ("library.search", "library.services.search"),
    )()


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
        _compat("index_version", index_version, _ORIG_INDEX_VERSION, ("library.search", "library.services.search"))(
            version
        )
        return version.status
    version.extracted_text = ""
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
        if donor is not None:
            version.extracted_text = _sanitize_extracted_text(donor.extracted_text)
            version.content_type = donor.content_type or "application/octet-stream"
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
            try:
                reader = PdfReader(str(path), strict=False)
                version.extracted_text = _extract_pdf_text_bounded(reader)
            except Exception as exc:
                logger.warning(
                    "task.process_version.pdf_extract_failed version_id=%s err=%s",
                    version_id,
                    _sanitize_log(type(exc).__name__),
                )
                version.extracted_text = ""
                version.error_message = "PDF 原件已保存，可在线预览；正文解析失败，未加入全文检索。"
        elif ext == ".docx" and _compat("_is_docx", _is_docx, _ORIG_IS_DOCX)(path):
            version.extracted_text = _extract_docx_text(path)
            version.content_type = OFFICE_MIME_TYPES[".docx"]
            try:
                _compat("_create_docx_preview", _create_docx_preview, _ORIG_CREATE_DOCX_PREVIEW)(version, path)
            except Exception as exc:
                logger.warning(
                    "task.process_version.docx_preview_failed version_id=%s err=%s",
                    version_id,
                    _sanitize_log(type(exc).__name__),
                )
                version.error_message = "DOCX 原件已保存；在线转换预览暂不可用，可下载原件查看。"
        elif ext in {".pptx", ".xlsx", ".docm"} and _compat(
            "_is_office_archive", _is_office_archive, _ORIG_IS_OFFICE_ARCHIVE
        )(path, ext):
            version.content_type = OFFICE_MIME_TYPES[ext]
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
            if not version.extracted_text.strip() and version.preview_file:
                try:
                    reader = PdfReader(str(version.preview_file.path), strict=False)
                    version.extracted_text = _extract_pdf_text_bounded(reader)
                except Exception:
                    pass
        elif ext in LEGACY_OFFICE_PREVIEW_EXTENSIONS and _compat(
            "_is_office_archive", _is_office_archive, _ORIG_IS_OFFICE_ARCHIVE
        )(path, ext):
            version.content_type = OFFICE_MIME_TYPES[ext]
            version.extracted_text = ""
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
            if version.preview_file:
                try:
                    reader = PdfReader(str(version.preview_file.path), strict=False)
                    version.extracted_text = _extract_pdf_text_bounded(reader)
                except Exception:
                    pass
        elif ext in ARCHIVE_PREVIEW_EXTENSIONS:
            version.extracted_text = _extract_zip_index_text(path)
            version.content_type = ARCHIVE_PREVIEW_MIME_TYPES[ext]
        elif ext in IMAGE_PREVIEW_FORMATS:
            with path.open("rb") as img_stream:
                version.content_type = validate_image_stream(img_stream, ext)
        elif ext in TEXT_PREVIEW_EXTENSIONS:
            max_bytes = max(1, int(getattr(settings, "PREVIEW_TEXT_MAX_BYTES", 2 * 1024 * 1024)))
            with path.open("rb") as text_stream:
                raw_text = text_stream.read(max_bytes + 1)
            truncated = len(raw_text) > max_bytes
            if truncated:
                raw_text = raw_text[:max_bytes]
            version.extracted_text = decode_text_bytes(raw_text, truncated=truncated)[:1_000_000]
            version.content_type = TEXT_PREVIEW_MIME_TYPES[ext]
        else:
            if ext in {".pdf"} | OFFICE_PREVIEW_EXTENSIONS | set(IMAGE_PREVIEW_FORMATS):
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
    _compat("index_version", index_version, _ORIG_INDEX_VERSION, ("library.search", "library.services.search"))(version)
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
