import difflib
import json
from pathlib import Path
import re
import shutil
import time as time_mod
import uuid

from django import forms
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from pypdf import PdfReader

from ..models import ArchiveGroup, AuditLog, Folder, Material, PublicationMetadata
from ..permissions import (
    accessible_groups,
    accessible_materials,
    can_edit_material,
    can_modify_material_content,
    is_folder_tree_locked,
    is_restricted_security_role,
    requires_public_upload_confirmation,
)
from ..views._helpers import _compat
from . import uploads as uploads_service
from .bibliography import (
    annotate_bib_duplicates,
    build_active_journal_lookup,
    build_publication_duplicate_maps,
    extract_publication_arxiv_id,
    match_active_journal,
    normalize_bib_keywords,
    normalize_doi,
    normalize_title,
    parse_bibliography_batch,
    save_publication,
)
from .content_security import apply_content_security_scan
from .material_ops import matches_version_token, replace_material_version, version_token_for_datetime
from .metadata_extract import extract_pdf_metadata, normalize_arxiv_id
from .validation import parse_ascii_int, strip_nul

_BIB_FIELD_RE = re.compile(
    r"\b(?P<key>author_role|corresponding_authors|corresponding|shortjournal|journalabbr|journal_abbreviation)\s*=\s*"
    r"(?:\{(?P<braced>(?:[^{}]|\{[^{}]*\})*)\}|\"(?P<quoted>[^\"]*)\"|(?P<bare>[^\s,}]+))",
    re.IGNORECASE,
)


def extract_extra_bib_tags(bibtex_raw: str) -> dict[str, str]:
    extracted = {
        "author_role": "",
        "corresponding_authors": "",
        "journal_abbreviation": "",
    }
    if not bibtex_raw:
        return extracted
    for match in _BIB_FIELD_RE.finditer(bibtex_raw):
        key = match.group("key").lower()
        val = (match.group("braced") or match.group("quoted") or match.group("bare") or "").strip()
        val = " ".join(val.split())
        if not val:
            continue
        if key == "author_role" and not extracted["author_role"]:
            if val in PublicationMetadata.AuthorRole.values:
                extracted["author_role"] = val
        elif key in {"corresponding_authors", "corresponding"} and not extracted["corresponding_authors"]:
            extracted["corresponding_authors"] = val[:500]
        elif key in {"shortjournal", "journalabbr", "journal_abbreviation"} and not extracted["journal_abbreviation"]:
            extracted["journal_abbreviation"] = val[:120]
    return extracted


def validate_bib_entry_overrides(
    raw_overrides,
    *,
    entry_count: int | None = None,
    max_entries: int = 200,
) -> tuple[dict[int, dict], tuple[str, dict] | None]:
    if raw_overrides is None:
        return {}, None

    allowed_roles = set(PublicationMetadata.AuthorRole.values)
    normalized: dict[int, dict] = {}

    if isinstance(raw_overrides, list):
        if len(raw_overrides) > max_entries:
            return {}, (
                f"entry_overrides exceeds maximum {max_entries} items.",
                {"field": "entry_overrides", "max_items": max_entries},
            )
        if entry_count is not None and len(raw_overrides) > entry_count:
            return {}, (
                "entry_overrides length exceeds parsed BibTeX entries count.",
                {"field": "entry_overrides", "entry_count": entry_count},
            )
        pairs = list(enumerate(raw_overrides))
    elif isinstance(raw_overrides, dict):
        if len(raw_overrides) > max_entries:
            return {}, (
                f"entry_overrides exceeds maximum {max_entries} items.",
                {"field": "entry_overrides", "max_items": max_entries},
            )
        pairs = []
        for raw_key, raw_val in raw_overrides.items():
            if isinstance(raw_key, bool):
                return {}, (
                    "entry_overrides keys must be non-negative integer indices.",
                    {"field": "entry_overrides"},
                )
            idx = parse_ascii_int(raw_key, min_value=0, max_value=max_entries - 1)
            if idx is None:
                return {}, (
                    f"Invalid entry_overrides index key: {raw_key!r}.",
                    {"field": "entry_overrides", "key": str(raw_key)},
                )
            if entry_count is not None and idx >= entry_count:
                return {}, (
                    f"entry_overrides index {idx} is out of range for {entry_count} entries.",
                    {"field": "entry_overrides", "index": idx, "entry_count": entry_count},
                )
            if idx in normalized:
                return {}, (
                    f"Duplicate entry_overrides index: {idx}.",
                    {"field": "entry_overrides", "index": idx},
                )
            pairs.append((idx, raw_val))
    else:
        return {}, (
            "entry_overrides must be a list or an object keyed by 0-based index.",
            {"field": "entry_overrides"},
        )

    allowed_override_keys = {"author_role", "corresponding_authors", "journal_abbreviation"}
    for idx, raw_item in pairs:
        if raw_item is None:
            continue
        if not isinstance(raw_item, dict):
            return {}, (
                f"entry_overrides[{idx}] must be an object.",
                {"field": f"entry_overrides[{idx}]", "index": idx},
            )
        unknown_keys = sorted(set(raw_item.keys()) - allowed_override_keys)
        if unknown_keys:
            return {}, (
                f"Unsupported fields in entry_overrides[{idx}]: {', '.join(unknown_keys)}.",
                {"field": f"entry_overrides[{idx}]", "index": idx, "unknown_keys": unknown_keys},
            )
        clean_item: dict[str, str] = {}
        if "author_role" in raw_item:
            raw_role = raw_item["author_role"]
            if raw_role in (None, ""):
                clean_item["author_role"] = ""
            elif not isinstance(raw_role, str) or raw_role.strip() not in allowed_roles:
                return {}, (
                    f"Invalid author_role in entry_overrides[{idx}].",
                    {
                        "field": f"entry_overrides[{idx}].author_role",
                        "index": idx,
                        "allowed_values": ["", *PublicationMetadata.AuthorRole.values],
                    },
                )
            else:
                clean_item["author_role"] = raw_role.strip()

        if "corresponding_authors" in raw_item:
            raw_corr = raw_item["corresponding_authors"]
            if raw_corr is None:
                clean_item["corresponding_authors"] = ""
            elif not isinstance(raw_corr, str):
                return {}, (
                    f"corresponding_authors in entry_overrides[{idx}] must be a string.",
                    {"field": f"entry_overrides[{idx}].corresponding_authors", "index": idx},
                )
            else:
                cleaned_corr = raw_corr.strip()
                if len(cleaned_corr) > 500:
                    return {}, (
                        f"corresponding_authors in entry_overrides[{idx}] exceeds 500 characters.",
                        {
                            "field": f"entry_overrides[{idx}].corresponding_authors",
                            "index": idx,
                            "max_length": 500,
                        },
                    )
                clean_item["corresponding_authors"] = cleaned_corr

        if "journal_abbreviation" in raw_item:
            raw_abbr = raw_item["journal_abbreviation"]
            if raw_abbr is None:
                clean_item["journal_abbreviation"] = ""
            elif not isinstance(raw_abbr, str):
                return {}, (
                    f"journal_abbreviation in entry_overrides[{idx}] must be a string.",
                    {"field": f"entry_overrides[{idx}].journal_abbreviation", "index": idx},
                )
            else:
                cleaned_abbr = raw_abbr.strip()
                if len(cleaned_abbr) > 120:
                    return {}, (
                        f"journal_abbreviation in entry_overrides[{idx}] exceeds 120 characters.",
                        {
                            "field": f"entry_overrides[{idx}].journal_abbreviation",
                            "index": idx,
                            "max_length": 120,
                        },
                    )
                clean_item["journal_abbreviation"] = cleaned_abbr

        normalized[idx] = clean_item

    return normalized, None


def prepare_bibtex_preview_entries(
    bibtex_text: str,
    *,
    user,
    token=None,
    max_entries: int = 200,
    default_author_role: str = "",
    default_corresponding_authors: str = "",
    default_journal_abbreviation: str = "",
    entry_overrides: dict[int, dict] | None = None,
    dup_maps_fn=None,
    annotate_dup_fn=None,
    empty_date_value=None,
    filename: str = "",
) -> dict:
    parsed_batch = parse_bibliography_batch(bibtex_text, max_entries=max_entries, filename=filename)
    entries = parsed_batch["entries"]
    journal_lookup = build_active_journal_lookup()
    overrides = entry_overrides or {}

    for entry in entries:
        idx = entry["index"]
        override = overrides.get(idx, {})
        extra_tags = extract_extra_bib_tags(entry.get("bibtex_raw", ""))
        abbr_hint = (
            override["journal_abbreviation"]
            if "journal_abbreviation" in override
            else (
                entry.get("journal_abbreviation") or extra_tags["journal_abbreviation"] or default_journal_abbreviation
            )
        )
        entry_issn = (entry.get("issn") or "").strip()
        journal = match_active_journal(
            entry.get("journal_name", ""),
            journal_lookup=journal_lookup,
            issn=entry_issn,
        )
        if journal is None and abbr_hint:
            journal = match_active_journal(abbr_hint, journal_lookup=journal_lookup, issn=entry_issn)
        if journal is not None:
            orig_journal_name = (entry.get("journal_name") or "").strip()
            entry["journal_obj"] = journal
            entry["journal_id"] = journal.pk
            if not orig_journal_name or orig_journal_name.casefold() == (journal.abbreviation or "").strip().casefold():
                entry["journal_name"] = journal.name
            else:
                entry["journal_name"] = orig_journal_name
            entry["journal_abbreviation"] = (journal.abbreviation or "").strip() or abbr_hint
            entry["journal_matched"] = True
        else:
            entry["journal_obj"] = None
            entry["journal_id"] = None
            entry["journal_abbreviation"] = abbr_hint
            entry["journal_matched"] = False

        if "author_role" in override:
            entry["author_role"] = override["author_role"]
        else:
            entry["author_role"] = entry.get("author_role") or extra_tags["author_role"] or default_author_role

        if "corresponding_authors" in override:
            entry["corresponding_authors"] = override["corresponding_authors"]
        else:
            entry["corresponding_authors"] = (
                entry.get("corresponding_authors")
                or extra_tags["corresponding_authors"]
                or default_corresponding_authors
            )[:500]

        entry["publication_date_obj"] = entry.get("publication_date")
        entry["publication_date"] = (
            entry["publication_date_obj"].isoformat() if entry["publication_date_obj"] else empty_date_value
        )

    dup_result = (dup_maps_fn or build_publication_duplicate_maps)(user, token=token)
    if isinstance(dup_result, tuple) and len(dup_result) == 3:
        doi_map, title_map, arxiv_map = dup_result
    else:
        doi_map, title_map = dup_result
        arxiv_map = {}
    annot_fn = annotate_dup_fn or annotate_bib_duplicates
    if annot_fn is annotate_bib_duplicates:
        annot_fn(entries, doi_map, title_map, arxiv_map=arxiv_map)
    else:
        annot_fn(entries, doi_map, title_map)
    return parsed_batch


def format_bib_preview_entries(entries: list[dict]) -> list[dict]:
    return [
        {
            "index": e["index"],
            "title": e["title"],
            "authors": e["authors"],
            "author_role": e.get("author_role", ""),
            "corresponding_authors": e.get("corresponding_authors", ""),
            "journal_name": e["journal_name"],
            "journal_abbreviation": e.get("journal_abbreviation", ""),
            "journal_id": e["journal_id"],
            "journal_matched": e["journal_matched"],
            "publication_year": e["publication_year"],
            "publication_month": e["publication_month"],
            "publication_date": e["publication_date"],
            "volume": e["volume"],
            "issue": e["issue"],
            "pages": e["pages"],
            "doi": e["doi"],
            "url": e["url"],
            "entry_type": e["entry_type"],
            "citation_key": e["citation_key"],
            "booktitle": e.get("booktitle", ""),
            "publisher": e.get("publisher", "") or e.get("school", "") or e.get("institution", ""),
            "institution": e.get("institution", ""),
            "school": e.get("school", ""),
            "abstract": e.get("abstract", ""),
            "keywords": e.get("keywords", ""),
            "warnings": e["warnings"],
            "has_duplicate": e["has_duplicate"],
            "duplicate_matches": e["duplicate_matches"],
        }
        for e in entries
    ]


def validate_bib_import_rows(
    entries: list[dict],
    *,
    selected_indices: set[int] | None = None,
    skip_duplicates: bool = True,
) -> tuple[list[dict], list[dict], tuple[int, str, dict] | None]:
    url_validator = forms.URLField(required=False, max_length=500, assume_scheme="https")
    rows_to_create = []
    skipped = []
    for entry in entries:
        if selected_indices is not None and entry["index"] not in selected_indices:
            skipped.append({"index": entry["index"], "reason": "not_selected", "title": entry["title"]})
            continue
        if skip_duplicates and entry["has_duplicate"]:
            skipped.append(
                {
                    "index": entry["index"],
                    "reason": "duplicate",
                    "title": entry["title"],
                    "duplicate_matches": entry["duplicate_matches"],
                }
            )
            continue
        title = (entry.get("title") or "").strip()
        if not title or len(title) > 255:
            return (
                [],
                [],
                (
                    entry["index"],
                    f"Entry {entry['index']} has missing or invalid title (1..255 chars).",
                    {"index": entry["index"], "field": "title"},
                ),
            )
        pub_year = entry.get("publication_year")
        if pub_year is not None and not (1500 <= pub_year <= 2200):
            return (
                [],
                [],
                (
                    entry["index"],
                    f"Entry {entry['index']} has publication_year outside 1500..2200.",
                    {"index": entry["index"], "field": "publication_year"},
                ),
            )
        cleaned_url = ""
        if entry.get("url"):
            try:
                cleaned_url = url_validator.clean(entry["url"])
            except forms.ValidationError:
                return (
                    [],
                    [],
                    (
                        entry["index"],
                        f"Entry {entry['index']} has invalid URL.",
                        {"index": entry["index"], "field": "url"},
                    ),
                )
        rows_to_create.append(
            {
                "index": entry["index"],
                "title": title,
                "authors": entry.get("authors", ""),
                "author_role": entry.get("author_role", ""),
                "corresponding_authors": (entry.get("corresponding_authors") or "")[:500],
                "journal": entry.get("journal_obj"),
                "journal_name": (entry.get("journal_name") or "")[:255],
                "journal_abbreviation": (entry.get("journal_abbreviation") or "")[:120],
                "publication_year": pub_year,
                "publication_month": entry.get("publication_month"),
                "publication_date": entry.get("publication_date_obj"),
                "volume": (entry.get("volume") or "")[:80],
                "issue": (entry.get("issue") or "")[:80],
                "pages": (entry.get("pages") or "")[:120],
                "doi": (entry.get("doi") or "")[:255],
                "url": cleaned_url,
                "entry_type": (entry.get("entry_type") or "").strip().lower()[:64],
                "citation_key": (entry.get("citation_key") or "")[:120],
                "booktitle": (entry.get("booktitle") or "")[:255],
                "publisher": (entry.get("publisher") or entry.get("school") or entry.get("institution") or "")[:255],
                "abstract": (entry.get("abstract") or "").strip(),
                "keywords": (entry.get("keywords") or "").strip(),
                "issn": (entry.get("issn") or "").strip()[:64],
                "bibtex_raw": entry.get("bibtex_raw", ""),
            }
        )
    return rows_to_create, skipped, None


def extract_pdf_match_signals(file_obj, *, filename: str = "") -> dict:
    clean_name = uploads_service.clean_upload_filename(filename or getattr(file_obj, "name", ""))
    raw_stem = Path(clean_name).stem.replace("_", " ").replace("-", " ")
    stem_clean = " ".join(raw_stem.split())
    meta: dict = {}
    pos = None
    try:
        if hasattr(file_obj, "tell"):
            pos = file_obj.tell()
        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        reader = PdfReader(file_obj, strict=False)
        meta = extract_pdf_metadata(reader)
    except Exception:
        meta = {}
    finally:
        try:
            if hasattr(file_obj, "seek"):
                file_obj.seek(0 if pos is None else pos)
        except Exception:
            pass

    pdf_title = (meta.get("title") or "").strip()
    raw_arxiv = meta.get("arxiv_id", "") or ""
    norm_arxiv = normalize_arxiv_id(raw_arxiv) or normalize_arxiv_id(Path(clean_name).stem)
    return {
        "original_name": clean_name,
        "doi": normalize_doi(meta.get("doi", "")),
        "raw_doi": meta.get("doi", ""),
        "arxiv_id": norm_arxiv,
        "raw_arxiv_id": raw_arxiv or norm_arxiv,
        "title": pdf_title or stem_clean,
        "norm_title": normalize_title(pdf_title),
        "filename_title": normalize_title(stem_clean),
        "publication_year": meta.get("publication_year"),
    }


def match_pdfs_to_bib_entries(
    entries: list[dict],
    pdf_signals: list[dict],
    *,
    title_threshold: float = 0.85,
) -> dict:
    entry_matches: dict[int, dict] = {}
    used_pdfs: set[int] = set()

    # Pass 1: exact normalized DOI match
    for entry in entries:
        entry_idx = entry["index"]
        entry_doi = normalize_doi(entry.get("doi", ""))
        if not entry_doi:
            continue
        for pdf_idx, pdf in enumerate(pdf_signals):
            if pdf_idx in used_pdfs:
                continue
            if pdf.get("doi") and pdf["doi"] == entry_doi:
                match_info = {
                    "pdf_index": pdf_idx,
                    "original_name": pdf["original_name"],
                    "method": "doi",
                    "score": 1.0,
                }
                entry_matches[entry_idx] = match_info
                used_pdfs.add(pdf_idx)
                break

    # A weaker signal may not override a disagreement on the stronger identifier.
    pdf_arxiv_ids = [normalize_arxiv_id(pdf.get("arxiv_id", "")) for pdf in pdf_signals]
    entry_arxiv_ids = {}
    for entry in entries:
        entry_idx = entry["index"]
        if entry_idx in entry_matches:
            continue
        entry_arxiv = extract_publication_arxiv_id(
            arxiv_id=entry.get("arxiv_id", ""),
            url=entry.get("url", ""),
            doi=entry.get("doi", ""),
            bibtex_raw=entry.get("bibtex_raw", ""),
            extra_metadata=entry.get("extra_metadata"),
        )
        entry_arxiv_ids[entry_idx] = entry_arxiv
        if not entry_arxiv:
            continue
        doi = normalize_doi(entry.get("doi", ""))
        for pdf_idx, pdf in enumerate(pdf_signals):
            if pdf_idx in used_pdfs or (doi and pdf.get("doi") and doi != pdf["doi"]):
                continue
            if pdf_arxiv_ids[pdf_idx] == entry_arxiv:
                entry_matches[entry_idx] = {
                    "pdf_index": pdf_idx,
                    "original_name": pdf["original_name"],
                    "method": "arxiv_id",
                    "score": 1.0,
                }
                used_pdfs.add(pdf_idx)
                break

    # A title is only a suggestion. Ties on either side require manual pairing.
    # Keep the best score per candidate. None marks a tie.
    by_entry = {}
    by_pdf = {}

    def consider(best, key, score, other, source):
        previous = best.get(key)
        if not previous or score > previous[0]:
            best[key] = (score, other, source)
        elif score == previous[0]:
            best[key] = (score, None, "")

    for entry in entries:
        entry_idx = entry["index"]
        if entry_idx in entry_matches:
            continue
        entry_norm = normalize_title(entry.get("title", ""))
        if not entry_norm:
            continue
        doi = normalize_doi(entry.get("doi", ""))
        arxiv = entry_arxiv_ids[entry_idx]
        for pdf_idx, pdf in enumerate(pdf_signals):
            if pdf_idx in used_pdfs or (doi and pdf.get("doi") and doi != pdf["doi"]):
                continue
            if arxiv and pdf_arxiv_ids[pdf_idx] and arxiv != pdf_arxiv_ids[pdf_idx]:
                continue
            score, source = 0.0, ""
            for key in ("norm_title", "filename_title"):
                if not (candidate := pdf.get(key)):
                    continue
                ratio = difflib.SequenceMatcher(None, entry_norm, candidate).ratio()
                if ratio > score:
                    score = ratio
                    source = "filename" if key == "filename_title" else "metadata"
            if score >= title_threshold:
                consider(by_entry, entry_idx, score, pdf_idx, source)
                consider(by_pdf, pdf_idx, score, entry_idx, source)

    for entry_idx, (score, pdf_idx, source) in by_entry.items():
        if pdf_idx is None or by_pdf[pdf_idx][1] != entry_idx:
            continue
        entry_matches[entry_idx] = {
            "pdf_index": pdf_idx,
            "original_name": pdf_signals[pdf_idx]["original_name"],
            "method": "title",
            "title_source": source,
            "score": round(score, 4),
        }
        used_pdfs.add(pdf_idx)

    unmatched_pdfs = [{"pdf_index": idx, **pdf} for idx, pdf in enumerate(pdf_signals) if idx not in used_pdfs]
    return {
        "entry_matches": entry_matches,
        "unmatched_pdfs": unmatched_pdfs,
        "matched_count": len(entry_matches),
    }


def create_imported_publications(
    rows_to_create: list[dict],
    *,
    user,
    locked_groups: list[ArchiveGroup],
    selected_category=None,
    selected_collections=(),
    target_folder=None,
    matched_pdf_files: dict[int, object] | None = None,
    save_publication_fn,
    orig_save_publication_fn,
    on_created=None,
    on_version_created=None,
) -> list[Material]:
    save_fn = _compat(
        "_save_publication",
        save_publication_fn,
        orig_save_publication_fn,
        "library.views",
        "library.views.uploads",
        "library.api.views_write",
    )
    journal_lookup = build_active_journal_lookup() if save_fn is orig_save_publication_fn else None
    pdf_map = matched_pdf_files or {}
    created_materials = []
    with uploads_service.rollback_blob_cleanup():
        for idx, row in enumerate(rows_to_create):
            row_key = row.get("index", idx)
            pdf_file = pdf_map.get(row_key)
            description = (row.get("description") or "").strip() or (row.get("abstract") or "").strip()
            tags = normalize_bib_keywords(row.get("keywords", ""), row.get("tags", ""))
            material = Material.objects.create(
                title=row["title"],
                description=description,
                tags=tags,
                record_type=Material.RecordType.PUBLICATION,
                category=selected_category,
                folder=target_folder,
                uploaded_by=user,
            )
            material.groups.set(locked_groups)
            if selected_collections:
                material.collections.set(selected_collections)
            if pdf_file is not None:
                version = uploads_service.create_version(
                    material=material,
                    uploaded_file=pdf_file,
                    user=user,
                    version_number=1,
                )
                material.current_version = version
                material.save(update_fields=["current_version", "updated_at"])
                if on_version_created is not None:
                    on_version_created(version, row, material)
            if journal_lookup is not None and row.get("journal") is None:
                save_publication(material, row, journal_lookup=journal_lookup)
            else:
                save_fn(material, row)
            if on_created is not None:
                on_created(row, material)
            created_materials.append(material)
    return created_materials


def check_bib_public_confirmation(user, selected_groups, *, token=None) -> bool:
    return requires_public_upload_confirmation(accessible_groups(user, token=token), selected_groups)


MATCH_PDF_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
MATCH_PDF_MAX_BATCH = 50


class PdfMatchBatchError(Exception):
    def __init__(self, message: str, *, code: str = "VALIDATION_ERROR", status: int = 400, details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.details = details or {}


def validate_match_pdf_staging_token(raw_token: str) -> str:
    cleaned = strip_nul(raw_token or "").strip()
    if not cleaned or not MATCH_PDF_TOKEN_RE.fullmatch(cleaned):
        raise PdfMatchBatchError(
            "Invalid or malformed staging_token.",
            code="VALIDATION_ERROR",
            status=400,
            details={"field": "staging_token"},
        )
    return cleaned


def _match_pdf_staging_dir(user_id: int, token: str) -> str:
    return f"_pending_uploads/{int(user_id)}/pub_match_{token}"


def _check_match_storage_headroom(total_bytes: int) -> None:
    max_batch_bytes = max(1, int(getattr(settings, "MAX_BATCH_UPLOAD_SIZE", 1024 * 1024 * 1024)))
    if total_bytes > max_batch_bytes:
        raise PdfMatchBatchError(
            f"本次批量 PDF 总大小超过 {uploads_service.format_size_limit(max_batch_bytes)} 上限。",
            code="PAYLOAD_TOO_LARGE",
            status=413,
            details={"max_batch_bytes": max_batch_bytes, "total_bytes": total_bytes},
        )
    max_user_staged = max(1, int(getattr(settings, "MAX_CHUNKED_STAGED_BYTES_PER_USER", 4 * 1024 * 1024 * 1024)))
    if total_bytes > max_user_staged:
        raise PdfMatchBatchError(
            "超出单用户暂存字节配额限制。",
            code="QUOTA_EXCEEDED",
            status=429,
            details={"limit_bytes": max_user_staged, "total_bytes": total_bytes},
        )
    min_free = max(0, int(getattr(settings, "MEDIA_MIN_FREE_BYTES", 100 * 1024 * 1024)))
    try:
        media_root = Path(settings.MEDIA_ROOT).resolve()
        media_root.mkdir(parents=True, exist_ok=True)
        disk_free = shutil.disk_usage(media_root).free
    except OSError:
        disk_free = None
    if disk_free is not None and (disk_free - total_bytes) < min_free:
        raise PdfMatchBatchError(
            "服务器可用磁盘空间不足，无法完成批量 PDF 挂载。",
            code="INSUFFICIENT_STORAGE",
            status=507,
            details={"free_bytes": int(disk_free), "required_headroom_bytes": int(total_bytes + min_free)},
        )


def validate_pdf_upload_batch(pdf_files: list) -> int:
    if not pdf_files:
        raise PdfMatchBatchError("请至少选择一个 PDF 文件。", code="VALIDATION_ERROR", status=400)
    if len(pdf_files) > MATCH_PDF_MAX_BATCH:
        raise PdfMatchBatchError(
            f"单次最多上传 {MATCH_PDF_MAX_BATCH} 份 PDF 文件。",
            code="VALIDATION_ERROR",
            status=400,
            details={"max_files": MATCH_PDF_MAX_BATCH, "count": len(pdf_files)},
        )
    max_single = max(1, int(getattr(settings, "MAX_UPLOAD_SIZE", 100 * 1024 * 1024)))
    total_bytes = 0
    for idx, uploaded in enumerate(pdf_files):
        clean_name = uploads_service.clean_upload_filename(getattr(uploaded, "name", f"file_{idx}.pdf"))
        size = int(getattr(uploaded, "size", 0) or 0)
        if size <= 0:
            raise PdfMatchBatchError(f"PDF 文件“{clean_name}”不能为空。", code="VALIDATION_ERROR", status=400)
        if size > max_single:
            raise PdfMatchBatchError(
                f"PDF 文件“{clean_name}”超过单文件上限 ({uploads_service.format_size_limit(max_single)})。",
                code="PAYLOAD_TOO_LARGE",
                status=413,
                details={"filename": clean_name, "max_upload_size": max_single},
            )
        if Path(clean_name).suffix.lower() != ".pdf":
            raise PdfMatchBatchError(
                f"文件“{clean_name}”不是 .pdf 格式。",
                code="VALIDATION_ERROR",
                status=400,
                details={"filename": clean_name},
            )
        pos = None
        try:
            if hasattr(uploaded, "tell"):
                pos = uploaded.tell()
            if hasattr(uploaded, "seek"):
                uploaded.seek(0)
            magic = uploaded.read(5) or b""
        except Exception as exc:
            raise PdfMatchBatchError(f"无法读取文件“{clean_name}”。", code="VALIDATION_ERROR", status=400) from exc
        finally:
            try:
                if hasattr(uploaded, "seek"):
                    uploaded.seek(0 if pos is None else pos)
            except Exception:
                pass
        if magic != b"%PDF-":
            raise PdfMatchBatchError(
                f"文件“{clean_name}”缺少有效的 %PDF- 文件头签名。",
                code="VALIDATION_ERROR",
                status=400,
                details={"filename": clean_name},
            )
        total_bytes += size
    _check_match_storage_headroom(total_bytes)
    return total_bytes


MATCH_MODE_UNATTACHED = "unattached"
MATCH_MODE_REPLACE_EXISTING = "replace_existing"
VALID_MATCH_MODES = frozenset({MATCH_MODE_UNATTACHED, MATCH_MODE_REPLACE_EXISTING})


def _filter_editable_match_candidates(user, qs, *, token=None) -> list[Material]:
    candidates: list[Material] = []
    for mat in qs:
        if mat.is_locked:
            continue
        if mat.folder_id and is_folder_tree_locked(mat.folder):
            continue
        if can_modify_material_content(user, mat, token=token):
            candidates.append(mat)
    return candidates


def get_has_file_zero_candidates(user, *, token=None) -> list[Material]:
    if is_restricted_security_role(user):
        return []
    qs = (
        accessible_materials(user, token=token)
        .filter(record_type=Material.RecordType.PUBLICATION, deleted_at__isnull=True, current_version__isnull=True)
        .select_related("folder", "folder__group", "folder__parent", "publication", "publication__journal")
        .prefetch_related("groups")
        .order_by("-updated_at", "-pk")
    )
    return _filter_editable_match_candidates(user, qs, token=token)


def get_replace_existing_candidates(user, *, token=None) -> list[Material]:
    if is_restricted_security_role(user):
        return []
    qs = (
        accessible_materials(user, token=token)
        .filter(record_type=Material.RecordType.PUBLICATION, deleted_at__isnull=True, current_version__isnull=False)
        .select_related(
            "folder",
            "folder__group",
            "folder__parent",
            "publication",
            "publication__journal",
            "current_version",
        )
        .defer("current_version__extracted_text")
        .prefetch_related("groups")
        .order_by("-updated_at", "-pk")
    )
    return _filter_editable_match_candidates(user, qs, token=token)


def publication_to_match_entry(mat: Material, index: int) -> dict:
    pub = getattr(mat, "publication", None)
    cur_ver = getattr(mat, "current_version", None) if mat.current_version_id else None
    return {
        "index": index,
        "material_id": mat.pk,
        "title": mat.title,
        "authors": pub.authors if pub else "",
        "publication_year": pub.publication_year if pub else None,
        "journal_name": pub.displayed_journal if pub else "",
        "doi": pub.doi if pub else "",
        "url": pub.url if pub else "",
        "bibtex_raw": pub.bibtex_raw if pub else "",
        "extra_metadata": mat.extra_metadata if isinstance(mat.extra_metadata, dict) else {},
        "arxiv_id": extract_publication_arxiv_id(
            url=pub.url if pub else "",
            doi=pub.doi if pub else "",
            bibtex_raw=pub.bibtex_raw if pub else "",
            extra_metadata=mat.extra_metadata,
        ),
        "expected_updated_at": version_token_for_datetime(mat.updated_at),
        "current_version_number": cur_ver.version_number if cur_ver else 0,
        "current_file_name": cur_ver.original_name if cur_ver else "",
    }


def stage_match_pdfs_and_preview(user, pdf_files: list, *, token=None, mode: str = MATCH_MODE_UNATTACHED) -> dict:
    if mode not in VALID_MATCH_MODES:
        raise PdfMatchBatchError("无效的 PDF 匹配模式。", code="VALIDATION_ERROR", status=400)
    validate_pdf_upload_batch(pdf_files)
    if is_restricted_security_role(user):
        raise PdfMatchBatchError(
            "当前安全角色无权挂载 PDF 文件。",
            code="PERMISSION_DENIED",
            status=403,
        )

    candidates = (
        get_replace_existing_candidates(user, token=token)
        if mode == MATCH_MODE_REPLACE_EXISTING
        else get_has_file_zero_candidates(user, token=token)
    )
    entries = [publication_to_match_entry(mat, idx) for idx, mat in enumerate(candidates)]
    staging_token = uuid.uuid4().hex
    staging_dir = _match_pdf_staging_dir(user.pk, staging_token)
    pdf_signals: list[dict] = []
    staged_items: list[dict] = []
    saved_paths: list[str] = []

    try:
        for pdf_idx, uploaded_pdf in enumerate(pdf_files):
            clean_name = uploads_service.clean_upload_filename(uploaded_pdf.name)
            try:
                uploads_service.scan_upload_content_security(
                    uploaded_pdf,
                    filename=clean_name,
                    extension=".pdf",
                    content_type="application/pdf",
                )
            except uploads_service.ContentSecurityBlockedError as sec_exc:
                uploads_service.record_security_flag_audit(
                    actor=user,
                    flags=sec_exc.flags,
                    filename=clean_name,
                )
                raise PdfMatchBatchError(
                    f"文件“{clean_name}”：{sec_exc.detail_message}",
                    code="CONTENT_SECURITY_BLOCKED",
                    status=400,
                    details={"filename": clean_name, "security_flags": sec_exc.flags},
                ) from sec_exc

            signals = extract_pdf_match_signals(uploaded_pdf, filename=clean_name)
            if hasattr(uploaded_pdf, "seek"):
                uploaded_pdf.seek(0)
            staged_path = default_storage.save(f"{staging_dir}/{pdf_idx}.pdf", uploaded_pdf)
            saved_paths.append(staged_path)
            if hasattr(uploaded_pdf, "seek"):
                uploaded_pdf.seek(0)
            pdf_signals.append(signals)
            staged_items.append(
                {
                    "pdf_index": pdf_idx,
                    "original_name": clean_name,
                    "file_size": int(uploaded_pdf.size),
                    "staged_path": staged_path,
                    "doi": signals.get("raw_doi", ""),
                    "arxiv_id": signals.get("raw_arxiv_id", ""),
                    "title": signals.get("title", ""),
                }
            )

        match_res = match_pdfs_to_bib_entries(entries, pdf_signals, title_threshold=0.85)
        pdf_to_match: dict[int, dict] = {}
        for entry_idx, info in match_res["entry_matches"].items():
            entry = entries[entry_idx]
            pdf_to_match[info["pdf_index"]] = {
                "material_id": entry["material_id"],
                "material_title": entry["title"],
                "method": info["method"],
                "title_source": info.get("title_source", ""),
                "score": info["score"],
            }

        for item in staged_items:
            m = pdf_to_match.get(item["pdf_index"])
            item["matched_material_id"] = m["material_id"] if m else None
            item["matched_material_title"] = m["material_title"] if m else ""
            item["match_method"] = m["method"] if m else ""
            item["title_source"] = m["title_source"] if m else ""
            item["match_score"] = m["score"] if m else None

        manifest = {
            "user_id": user.pk,
            "created_at": time_mod.time(),
            "mode": mode,
            "items": staged_items,
        }
        manifest_path = default_storage.save(
            f"{staging_dir}/manifest.json",
            ContentFile(json.dumps(manifest, ensure_ascii=False).encode("utf-8")),
        )
        saved_paths.append(manifest_path)
    except Exception:
        for sp in saved_paths:
            try:
                default_storage.delete(sp)
            except Exception:
                pass
        raise

    return {
        "staging_token": staging_token,
        "mode": mode,
        "staged_items": staged_items,
        "candidates": entries,
        "matched_count": len(pdf_to_match),
        "unmatched_count": len(staged_items) - len(pdf_to_match),
    }


def load_staged_match_pdfs(user, raw_token: str) -> dict:
    token = validate_match_pdf_staging_token(raw_token)
    staging_dir = _match_pdf_staging_dir(user.pk, token)
    manifest_path = f"{staging_dir}/manifest.json"
    if not default_storage.exists(manifest_path):
        raise PdfMatchBatchError(
            "待确认的 PDF 匹配会话不存在或已过期，请重新上传。",
            code="VALIDATION_ERROR",
            status=400,
            details={"field": "staging_token"},
        )
    try:
        with default_storage.open(manifest_path, "rb") as fh:
            manifest = json.loads(fh.read().decode("utf-8"))
    except Exception as exc:
        raise PdfMatchBatchError(
            "待确认的 PDF 匹配会话数据损坏或已过期，请重新上传。",
            code="VALIDATION_ERROR",
            status=400,
        ) from exc
    if not isinstance(manifest, dict) or manifest.get("user_id") != user.pk:
        raise PdfMatchBatchError(
            "待确认的 PDF 匹配会话无效或已过期，请重新上传。",
            code="VALIDATION_ERROR",
            status=400,
        )
    ttl = max(60, int(getattr(settings, "PENDING_UPLOAD_TTL_SECONDS", 1800)))
    created_at = float(manifest.get("created_at") or 0)
    if (time_mod.time() - created_at) > ttl:
        cleanup_staged_match_pdfs(user.pk, token)
        raise PdfMatchBatchError(
            "待确认的 PDF 匹配会话已过期，请重新上传。",
            code="VALIDATION_ERROR",
            status=400,
        )
    items = manifest.get("items")
    if not isinstance(items, list) or not items:
        raise PdfMatchBatchError(
            "待确认的 PDF 匹配会话为空，请重新上传。",
            code="VALIDATION_ERROR",
            status=400,
        )
    for item in items:
        spath = item.get("staged_path") or ""
        if not spath or not default_storage.exists(spath):
            raise PdfMatchBatchError(
                "部分暂存 PDF 文件已失效或被清理，请重新上传。",
                code="VALIDATION_ERROR",
                status=400,
            )
    return {"token": token, "manifest": manifest, "items": items}


def cleanup_staged_match_pdfs(user_id: int, token: str, items: list[dict] | None = None) -> None:
    staging_dir = _match_pdf_staging_dir(user_id, token)
    for item in items or ():
        spath = item.get("staged_path")
        if spath:
            try:
                default_storage.delete(spath)
            except Exception:
                pass
    try:
        default_storage.delete(f"{staging_dir}/manifest.json")
    except Exception:
        pass
    try:
        dir_path = Path(settings.MEDIA_ROOT).resolve() / staging_dir
        if dir_path.is_dir():
            shutil.rmtree(dir_path, ignore_errors=True)
    except Exception:
        pass


def attach_matched_pdfs(
    user,
    *,
    assignments: list[dict],
    staged_items_by_idx: dict[int, dict] | None = None,
    uploaded_files_by_idx: dict[int, object] | None = None,
    token=None,
    mode: str = MATCH_MODE_UNATTACHED,
    expected_tokens_by_mat_id: dict[int, str] | None = None,
    audit_cb=None,
    enqueue_processing_cb=None,
    enqueue_index_cb=None,
) -> dict:
    if mode not in VALID_MATCH_MODES:
        raise PdfMatchBatchError("无效的 PDF 匹配模式。", code="VALIDATION_ERROR", status=400)
    if is_restricted_security_role(user):
        raise PdfMatchBatchError(
            "当前安全角色无权挂载 PDF 文件。",
            code="PERMISSION_DENIED",
            status=403,
        )
    if not assignments:
        raise PdfMatchBatchError("请至少选择一条要挂载的 PDF 匹配记录。", code="VALIDATION_ERROR", status=400)
    if len(assignments) > MATCH_PDF_MAX_BATCH:
        raise PdfMatchBatchError(
            f"单次最多挂载 {MATCH_PDF_MAX_BATCH} 份 PDF。",
            code="VALIDATION_ERROR",
            status=400,
        )

    seen_material_ids: set[int] = set()
    seen_pdf_indices: set[int] = set()
    normalized_assignments: list[tuple[int, int]] = []
    for row in assignments:
        pdf_idx = parse_ascii_int(row.get("pdf_index"), min_value=0, max_value=MATCH_PDF_MAX_BATCH - 1)
        mat_id = parse_ascii_int(row.get("material_id"), min_value=1)
        if pdf_idx is None or mat_id is None:
            raise PdfMatchBatchError("无效的 pdf_index 或 material_id。", code="VALIDATION_ERROR", status=400)
        if pdf_idx in seen_pdf_indices:
            raise PdfMatchBatchError(
                f"同一份 PDF (#{pdf_idx + 1}) 不能重复挂载到多条记录。",
                code="VALIDATION_ERROR",
                status=400,
                details={"field": "matches", "pdf_index": pdf_idx},
            )
        if mat_id in seen_material_ids:
            raise PdfMatchBatchError(
                f"同一条成果记录 (material_id={mat_id}) 不能在同一批次被重复挂载多份 PDF。",
                code="VALIDATION_ERROR",
                status=400,
                details={"field": "matches", "material_id": mat_id},
            )
        seen_pdf_indices.add(pdf_idx)
        seen_material_ids.add(mat_id)
        normalized_assignments.append((pdf_idx, mat_id))

    staged_map = staged_items_by_idx or {}
    direct_map = uploaded_files_by_idx or {}
    max_single = max(1, int(getattr(settings, "MAX_UPLOAD_SIZE", 100 * 1024 * 1024)))
    total_bytes = 0
    for pdf_idx, _ in normalized_assignments:
        if pdf_idx in staged_map:
            total_bytes += int(staged_map[pdf_idx].get("file_size") or 0)
        elif pdf_idx in direct_map:
            total_bytes += int(getattr(direct_map[pdf_idx], "size", 0) or 0)
        else:
            raise PdfMatchBatchError(
                f"找不到待挂载的 PDF 文件 (pdf_index={pdf_idx})。",
                code="VALIDATION_ERROR",
                status=400,
                details={"pdf_index": pdf_idx},
            )
    _check_match_storage_headroom(total_bytes)

    attached: list[dict] = []
    conflicts: list[dict] = []
    errors: list[dict] = []

    for pdf_idx, mat_id in normalized_assignments:
        opened_handle = None
        try:
            if pdf_idx in staged_map:
                s_item = staged_map[pdf_idx]
                spath = s_item.get("staged_path") or ""
                if not spath or not default_storage.exists(spath):
                    raise PdfMatchBatchError(
                        f"暂存文件“{s_item.get('original_name', '')}”已失效或不存在，请重新上传。",
                        code="VALIDATION_ERROR",
                        status=400,
                    )
                opened_handle = default_storage.open(spath, "rb")
                uploaded_obj = uploads_service.StagedUploadedFile(
                    opened_handle,
                    name=s_item["original_name"],
                    size=int(s_item["file_size"]),
                    content_type="application/pdf",
                )
            else:
                uploaded_obj = direct_map[pdf_idx]

            clean_name = uploads_service.clean_upload_filename(getattr(uploaded_obj, "name", f"file_{pdf_idx}.pdf"))
            if int(getattr(uploaded_obj, "size", 0) or 0) > max_single:
                raise PdfMatchBatchError(
                    f"文件“{clean_name}”超过单文件大小上限。",
                    code="PAYLOAD_TOO_LARGE",
                    status=413,
                )
            if hasattr(uploaded_obj, "seek"):
                uploaded_obj.seek(0)
            sig = uploaded_obj.read(5) or b""
            if hasattr(uploaded_obj, "seek"):
                uploaded_obj.seek(0)
            if sig != b"%PDF-":
                raise PdfMatchBatchError(
                    f"文件“{clean_name}”缺少 %PDF- 签名。",
                    code="VALIDATION_ERROR",
                    status=400,
                )

            with uploads_service.rollback_blob_cleanup(), transaction.atomic():
                pre_mat = accessible_materials(user, token=token).filter(pk=mat_id).values("pk", "folder_id").first()
                if pre_mat is None:
                    raise PdfMatchBatchError(
                        f"目标成果 (material_id={mat_id}) 不存在或无访问权限。",
                        code="NOT_FOUND",
                        status=404,
                        details={"material_id": mat_id},
                    )
                if pre_mat["folder_id"]:
                    Folder.objects.select_for_update().filter(pk=pre_mat["folder_id"], deleted_at__isnull=True).first()
                locked = (
                    Material.objects.select_for_update(of=("self",))
                    .select_related("folder", "folder__group")
                    .prefetch_related("groups")
                    .filter(pk=mat_id, deleted_at__isnull=True)
                    .first()
                )
                if (
                    locked is None
                    or (locked.folder_id and locked.folder.deleted_at is not None)
                    or not accessible_materials(user, token=token).filter(pk=locked.pk).exists()
                ):
                    raise PdfMatchBatchError(
                        f"目标成果 (material_id={mat_id}) 不存在或无访问权限。",
                        code="NOT_FOUND",
                        status=404,
                        details={"material_id": mat_id},
                    )
                if locked.record_type != Material.RecordType.PUBLICATION:
                    raise PdfMatchBatchError(
                        f"目标资料 (material_id={mat_id}) 不是已发表成果记录。",
                        code="VALIDATION_ERROR",
                        status=400,
                        details={"material_id": mat_id},
                    )
                if is_restricted_security_role(user) or not can_edit_material(user, locked, token=token):
                    raise PdfMatchBatchError(
                        f"没有权限修改目标成果 (material_id={mat_id})。",
                        code="PERMISSION_DENIED",
                        status=403,
                        details={"material_id": mat_id},
                    )
                if (
                    locked.is_locked
                    or is_folder_tree_locked(locked.folder)
                    or not can_modify_material_content(user, locked, token=token)
                ):
                    raise PdfMatchBatchError(
                        f"目标成果或所在目录已锁定 (material_id={mat_id})。",
                        code="PERMISSION_DENIED",
                        status=403,
                        details={"material_id": mat_id},
                    )
                expected_tok = (expected_tokens_by_mat_id or {}).get(locked.pk, "")
                if expected_tok and not matches_version_token(expected_tok, locked.updated_at)[0]:
                    conflicts.append(
                        {
                            "pdf_index": pdf_idx,
                            "material_id": locked.pk,
                            "title": locked.title,
                            "filename": clean_name,
                            "error": "该成果在你操作期间已被他人更新，请重新核对。",
                        }
                    )
                    continue

                if mode == MATCH_MODE_REPLACE_EXISTING:
                    if locked.current_version_id is None:
                        conflicts.append(
                            {
                                "pdf_index": pdf_idx,
                                "material_id": locked.pk,
                                "title": locked.title,
                                "filename": clean_name,
                                "error": "该成果暂无已有附件版本（请使用仅无附件模式挂载）。",
                            }
                        )
                        continue
                    prev_vid = locked.current_version_id
                    version = replace_material_version(
                        locked,
                        uploaded_file=uploaded_obj,
                        user=user,
                        change_note="批量智能匹配替换 PDF",
                    )
                    sec_flags = apply_content_security_scan(version, actor=user)
                    if sec_flags.get("risk_level") == "blocked":
                        raise uploads_service.ContentSecurityBlockedError(sec_flags)
                    audit_action = "publication.replace_pdf"
                    audit_details = {
                        "material_id": locked.pk,
                        "previous_version_id": prev_vid,
                        "version_id": version.pk,
                        "version_number": version.version_number,
                        "file_name": version.original_name,
                        "file_size": version.file_size,
                    }
                else:
                    if locked.current_version_id is not None:
                        conflicts.append(
                            {
                                "pdf_index": pdf_idx,
                                "material_id": locked.pk,
                                "title": locked.title,
                                "filename": clean_name,
                                "error": "该成果已有附件版本，未覆盖现有附件。",
                            }
                        )
                        continue

                    version = uploads_service.create_version(
                        material=locked,
                        uploaded_file=uploaded_obj,
                        user=user,
                        version_number=1,
                    )
                    sec_flags = apply_content_security_scan(version, actor=user)
                    if sec_flags.get("risk_level") == "blocked":
                        raise uploads_service.ContentSecurityBlockedError(sec_flags)
                    locked.current_version = version
                    locked.save(update_fields=["current_version", "updated_at"])
                    audit_action = "publication.attach_pdf"
                    audit_details = {
                        "material_id": locked.pk,
                        "version_id": version.pk,
                        "version_number": version.version_number,
                        "file_name": version.original_name,
                        "file_size": version.file_size,
                    }

                if audit_cb is not None:
                    audit_cb(locked, audit_details)
                else:
                    AuditLog.objects.create(
                        actor=user,
                        action=audit_action,
                        object_type="Material",
                        object_id=str(locked.pk),
                        details=audit_details,
                    )
                if enqueue_processing_cb is not None:
                    transaction.on_commit(lambda vid=version.pk: enqueue_processing_cb(vid))
                if enqueue_index_cb is not None:
                    transaction.on_commit(lambda mid=locked.pk, vid=version.pk: enqueue_index_cb([mid], [vid]))
                attached.append(
                    {
                        "pdf_index": pdf_idx,
                        "material_id": locked.pk,
                        "title": locked.title,
                        "version_id": version.pk,
                        "version_number": version.version_number,
                        "filename": version.original_name,
                        "file_size": version.file_size,
                    }
                )
        except uploads_service.ContentSecurityBlockedError as sec_exc:
            errors.append(
                {
                    "pdf_index": pdf_idx,
                    "material_id": mat_id,
                    "error": sec_exc.detail_message,
                    "code": "CONTENT_SECURITY_BLOCKED",
                    "status": 400,
                }
            )
        except PdfMatchBatchError as exc:
            if len(normalized_assignments) == 1:
                raise
            errors.append(
                {
                    "pdf_index": pdf_idx,
                    "material_id": mat_id,
                    "error": exc.message,
                    "code": exc.code,
                    "status": exc.status,
                }
            )
        finally:
            if opened_handle is not None:
                try:
                    opened_handle.close()
                except Exception:
                    pass

    return {
        "attached": attached,
        "conflicts": conflicts,
        "errors": errors,
        "attached_count": len(attached),
        "conflict_count": len(conflicts),
        "error_count": len(errors),
    }


def replace_matched_pdfs(
    user,
    *,
    assignments: list[dict],
    staged_items_by_idx: dict[int, dict] | None = None,
    uploaded_files_by_idx: dict[int, object] | None = None,
    token=None,
    expected_tokens_by_mat_id: dict[int, str] | None = None,
    audit_cb=None,
    enqueue_processing_cb=None,
    enqueue_index_cb=None,
) -> dict:
    return attach_matched_pdfs(
        user,
        assignments=assignments,
        staged_items_by_idx=staged_items_by_idx,
        uploaded_files_by_idx=uploaded_files_by_idx,
        token=token,
        mode=MATCH_MODE_REPLACE_EXISTING,
        expected_tokens_by_mat_id=expected_tokens_by_mat_id,
        audit_cb=audit_cb,
        enqueue_processing_cb=enqueue_processing_cb,
        enqueue_index_cb=enqueue_index_cb,
    )
