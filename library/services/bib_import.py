import difflib
from pathlib import Path
import re

from django import forms
from pypdf import PdfReader

from ..models import ArchiveGroup, Material, PublicationMetadata
from ..permissions import accessible_groups, requires_public_upload_confirmation
from ..views._helpers import _compat
from . import uploads as uploads_service
from .bibliography import (
    annotate_bib_duplicates,
    build_active_journal_lookup,
    build_publication_duplicate_maps,
    match_active_journal,
    normalize_bib_keywords,
    normalize_doi,
    normalize_title,
    parse_bibtex_batch,
    save_publication,
)
from .metadata_extract import extract_pdf_metadata
from .validation import parse_ascii_int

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
) -> dict:
    parsed_batch = parse_bibtex_batch(bibtex_text, max_entries=max_entries)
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
        journal = match_active_journal(entry.get("journal_name", ""), journal_lookup=journal_lookup)
        if journal is None and abbr_hint:
            journal = match_active_journal(abbr_hint, journal_lookup=journal_lookup)
        if journal is not None:
            entry["journal_obj"] = journal
            entry["journal_id"] = journal.pk
            entry["journal_name"] = journal.name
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

    doi_map, title_map = (dup_maps_fn or build_publication_duplicate_maps)(user, token=token)
    (annotate_dup_fn or annotate_bib_duplicates)(entries, doi_map, title_map)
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
    return {
        "original_name": clean_name,
        "doi": normalize_doi(meta.get("doi", "")),
        "raw_doi": meta.get("doi", ""),
        "title": pdf_title or stem_clean,
        "norm_title": normalize_title(pdf_title),
        "filename_title": normalize_title(stem_clean),
        "publication_year": meta.get("publication_year"),
    }


def match_pdfs_to_bib_entries(
    entries: list[dict],
    pdf_signals: list[dict],
    *,
    title_threshold: float = 0.88,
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

    # Pass 2: normalized title similarity >= title_threshold (greedy highest score first)
    candidates: list[tuple[float, int, int]] = []
    for entry in entries:
        entry_idx = entry["index"]
        if entry_idx in entry_matches:
            continue
        entry_norm = normalize_title(entry.get("title", ""))
        if not entry_norm:
            continue
        for pdf_idx, pdf in enumerate(pdf_signals):
            if pdf_idx in used_pdfs:
                continue
            best_score = 0.0
            for candidate_title in (pdf.get("norm_title", ""), pdf.get("filename_title", "")):
                if not candidate_title:
                    continue
                ratio = difflib.SequenceMatcher(None, entry_norm, candidate_title).ratio()
                if ratio > best_score:
                    best_score = ratio
            if best_score >= title_threshold:
                candidates.append((best_score, entry_idx, pdf_idx))

    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    for score, entry_idx, pdf_idx in candidates:
        if entry_idx in entry_matches or pdf_idx in used_pdfs:
            continue
        pdf = pdf_signals[pdf_idx]
        entry_matches[entry_idx] = {
            "pdf_index": pdf_idx,
            "original_name": pdf["original_name"],
            "method": "title",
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
