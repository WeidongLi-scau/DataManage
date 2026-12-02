from datetime import date
import re
import unicodedata

import bibtexparser
from django.db.models import Q

from ..models import Journal, Material, PublicationMetadata
from ..permissions import accessible_materials
from .validation import parse_ascii_int, parse_safe_date

_LATEX_ESCAPES = {
    r"\&": "&",
    r"\%": "%",
    r"\_": "_",
    r"\$": "$",
    r"\#": "#",
}
_LATEX_ESCAPE_RE = re.compile(r"\\([&%_$#])")
_LATEX_DIACRITICS = {
    '"': "\u0308",
    "'": "\u0301",
    "`": "\u0300",
    "^": "\u0302",
    "~": "\u0303",
    "c": "\u0327",
}
_LATEX_DIACRITIC_RE = re.compile(r"""\\(["'`^~])\{?([A-Za-z])\}?|\\c(?:\{([A-Za-z])\}|\s+([A-Za-z]))""")


def _clean_bibtex_value(raw_value):
    text = str(raw_value or "").strip()
    if not text:
        return ""

    def _replace_diacritic(match):
        if match.group(1):
            return unicodedata.normalize("NFC", match.group(2) + _LATEX_DIACRITICS[match.group(1)])
        letter = match.group(3) or match.group(4)
        return unicodedata.normalize("NFC", letter + _LATEX_DIACRITICS["c"])

    text = _LATEX_DIACRITIC_RE.sub(_replace_diacritic, text)
    text = _LATEX_ESCAPE_RE.sub(lambda m: _LATEX_ESCAPES.get(m.group(0), m.group(1)), text)
    # Remove redundant BibTeX casing braces without disturbing content
    text = text.replace("{", "").replace("}", "")
    return re.sub(r"\s+", " ", text).strip()


MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}


def _is_ascii_digits(value, *, max_len=None):
    if not value or not (value.isascii() and value.isdigit()):
        return False
    return max_len is None or len(value) <= max_len


def normalize_doi(doi):
    text = str(doi or "").strip()
    if not text:
        return ""
    text = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", "", text).casefold()


def normalize_title(title):
    text = unicodedata.normalize("NFKC", str(title or ""))
    text = re.sub(r"[^\w\s]", " ", text)
    return " ".join(text.split()).casefold()


def _entry_to_dict(entry, *, total_entries=1, include_raw=False):
    fields = {name.casefold(): _clean_bibtex_value(field.value) for name, field in entry.fields_dict.items()}
    year_text = fields.get("year", "")
    year = parse_ascii_int(year_text, min_value=1, max_value=9999) if year_text else None
    raw_date = fields.get("date", "").strip()
    normalized_date = raw_date.replace("/", "-")
    date_parts = normalized_date.split("-")
    if date_parts and not year and _is_ascii_digits(date_parts[0], max_len=4):
        year = parse_ascii_int(date_parts[0], min_value=1, max_value=9999)
    if len(date_parts) >= 3 and all(_is_ascii_digits(part, max_len=4) for part in date_parts[:3]):
        normalized_date = "-".join((date_parts[0], date_parts[1].zfill(2), date_parts[2].zfill(2)))
    publication_date = parse_safe_date(normalized_date[:10]) if raw_date else None
    month_text = fields.get("month", "")
    month = parse_ascii_int(month_text, min_value=1, max_value=12) if len(month_text) <= 4 else None
    if month is None:
        month = MONTHS.get(month_text.casefold().rstrip("."))
    day_text = fields.get("day", "")
    if raw_date:
        if len(date_parts) > 1 and _is_ascii_digits(date_parts[1], max_len=4):
            parsed_month = parse_ascii_int(date_parts[1], min_value=1, max_value=12)
            if parsed_month is not None:
                month = parsed_month
        elif len(date_parts) > 1:
            month = MONTHS.get(date_parts[1].casefold().rstrip("."), month)
        if len(date_parts) > 2 and _is_ascii_digits(date_parts[2], max_len=2):
            day_text = date_parts[2]
    if publication_date:
        year = publication_date.year
        month = publication_date.month
    if not publication_date and year and month and _is_ascii_digits(day_text, max_len=2):
        try:
            publication_date = date(year, month, int(day_text))
        except (ValueError, OverflowError):
            publication_date = None

    title = fields.get("title", "")
    authors = fields.get("author", fields.get("editor", ""))
    journal_name = fields.get("journal", fields.get("journaltitle", fields.get("booktitle", "")))
    warnings = []
    if total_entries > 1:
        warnings.append(f"检测到 {total_entries} 条 BibTeX 文献，已默认解析第 1 条。")
    if not title:
        warnings.append("未解析到标题（title），请手动补充。")
    if not authors:
        warnings.append("未解析到作者（author），请手动补充。")
    if not journal_name:
        warnings.append("未解析到期刊或会议名称，请手动补充。")
    if year is None and publication_date is None:
        warnings.append("未解析到有效发表年份（year/date），请确认。")

    result = {
        "title": title,
        "authors": authors,
        "publication_date": publication_date,
        "publication_year": year,
        "publication_month": month,
        "publication_day": publication_date.day if publication_date else None,
        "journal_name": journal_name,
        "volume": fields.get("volume", ""),
        "issue": fields.get("number", fields.get("issue", "")),
        "pages": fields.get("pages", ""),
        "doi": fields.get("doi", ""),
        "url": fields.get("url", ""),
        "entry_type": getattr(entry, "entry_type", "article") or "article",
        "citation_key": getattr(entry, "key", "") or "",
        "warnings": warnings,
    }
    if include_raw:
        result["bibtex_raw"] = (getattr(entry, "raw", "") or "").strip()
    return result


def parse_bibtex(text):
    library = bibtexparser.parse_string(text)
    if not library.entries:
        raise ValueError("BibTeX 中没有可识别的文献条目")
    return _entry_to_dict(library.entries[0], total_entries=len(library.entries))


def parse_bibtex_batch(text, *, max_entries=200):
    library = bibtexparser.parse_string(text)
    if not library.entries:
        raise ValueError("BibTeX 中没有可识别的文献条目")
    if len(library.entries) > max_entries:
        raise ValueError(f"单次最多解析 {max_entries} 条 BibTeX 文献，请拆分后导入。")
    entries = []
    for idx, entry in enumerate(library.entries):
        item = _entry_to_dict(entry, total_entries=1, include_raw=True)
        item["index"] = idx
        entries.append(item)
    return {
        "entries": entries,
        "failed_count": len(getattr(library, "failed_blocks", [])),
    }


def match_active_journal(journal_name: str):
    cleaned = (journal_name or "").strip()
    normalized = " ".join(cleaned.split()).casefold()
    if not normalized:
        return None
    return Journal.objects.filter(
        (Q(normalized_name=normalized) | Q(abbreviation__iexact=cleaned)) & Q(is_active=True)
    ).first()


def save_publication(material, values):
    journal = values.get("journal")
    journal_name = (values.get("journal_name") or "").strip()
    if not journal and journal_name:
        journal = match_active_journal(journal_name)
    if journal and not journal_name:
        journal_name = journal.name
    publication_date = values.get("publication_date")
    publication_year = values.get("publication_year") or (publication_date.year if publication_date else None)
    publication_month = values.get("publication_month") or (publication_date.month if publication_date else None)
    publication, _ = PublicationMetadata.objects.update_or_create(
        material=material,
        defaults={
            "bibtex_raw": values.get("bibtex_raw", ""),
            "authors": values.get("authors", ""),
            "publication_date": publication_date,
            "publication_year": publication_date.year if publication_date else publication_year,
            "publication_month": publication_date.month if publication_date else publication_month,
            "journal": journal,
            "journal_name": journal_name,
            "volume": values.get("volume", ""),
            "issue": values.get("issue", ""),
            "pages": values.get("pages", ""),
            "doi": values.get("doi", ""),
            "url": values.get("url", ""),
        },
    )
    return publication


def decode_bib_bytes(raw_bytes: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030", "latin-1"):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def build_publication_duplicate_maps(user, *, token=None):
    doi_map = {}
    title_map = {}
    existing_pubs = (
        accessible_materials(user, token=token)
        .filter(record_type=Material.RecordType.PUBLICATION)
        .order_by("pk")
        .values_list("pk", "title", "publication__doi")
    )
    for item_id, item_title, raw_doi in existing_pubs:
        norm_doi = normalize_doi(raw_doi)
        if norm_doi and norm_doi not in doi_map:
            doi_map[norm_doi] = (item_id, item_title)
        norm_title = normalize_title(item_title)
        if norm_title and norm_title not in title_map:
            title_map[norm_title] = (item_id, item_title)
    return doi_map, title_map


def annotate_bib_duplicates(entries, doi_map, title_map):
    seen_dois = {}
    seen_titles = {}
    for entry in entries:
        matches = []
        norm_doi = normalize_doi(entry.get("doi", ""))
        norm_title = normalize_title(entry.get("title", ""))
        if norm_doi and norm_doi in doi_map:
            mat_id, mat_title = doi_map[norm_doi]
            matches.append({"reason": "DOI 与已有成果重复", "material_id": mat_id, "title": mat_title})
        if norm_title and norm_title in title_map:
            mat_id, mat_title = title_map[norm_title]
            matches.append({"reason": "标题与已有成果重复", "material_id": mat_id, "title": mat_title})
        if norm_doi and norm_doi in seen_dois:
            matches.append(
                {"reason": f"与本批次第 {seen_dois[norm_doi] + 1} 条 DOI 重复", "material_id": None, "title": ""}
            )
        if norm_title and norm_title in seen_titles:
            matches.append(
                {"reason": f"与本批次第 {seen_titles[norm_title] + 1} 条标题重复", "material_id": None, "title": ""}
            )
        if norm_doi and norm_doi not in seen_dois:
            seen_dois[norm_doi] = entry["index"]
        if norm_title and norm_title not in seen_titles:
            seen_titles[norm_title] = entry["index"]
        entry["duplicate_matches"] = matches
        entry["has_duplicate"] = bool(matches)
        entry["selected"] = bool(entry.get("title")) and not entry["has_duplicate"]
    return entries
