from datetime import date
import re
import unicodedata

import bibtexparser
from django.db.models import Q

from ..models import Journal, Material, PublicationMetadata, normalize_tag_name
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
    booktitle = fields.get("booktitle", "")
    publisher = fields.get("publisher", "")
    institution = fields.get("institution", "")
    school = fields.get("school", "")
    journal_name = fields.get("journal", fields.get("journaltitle", booktitle))
    abstract = fields.get("abstract", "")
    keywords = fields.get("keywords", fields.get("keyword", ""))
    entry_type = (getattr(entry, "entry_type", "article") or "article").strip().lower()
    citation_key = (getattr(entry, "key", "") or "").strip()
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
        "booktitle": booktitle,
        "publisher": publisher,
        "institution": institution,
        "school": school,
        "abstract": abstract,
        "keywords": keywords,
        "volume": fields.get("volume", ""),
        "issue": fields.get("number", fields.get("issue", "")),
        "pages": fields.get("pages", ""),
        "doi": fields.get("doi", ""),
        "url": fields.get("url", ""),
        "entry_type": entry_type,
        "citation_key": citation_key,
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


_AUTHOR_MARKER_RE = re.compile(r"[*∗†‡§✉]+")
_AUTHOR_CLEAN_PUNCT_RE = re.compile(r"[,，.;；:：()（）\[\]]+")
_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

AUTHOR_ROLE_FILTER_CHOICES: tuple[tuple[str, str], ...] = (
    ("first_or_corresponding", "一作或通讯"),
    ("first", "第一作者"),
    ("corresponding", "通讯作者"),
    ("first_corresponding", "第一兼通讯作者"),
    ("co_first", "共同第一作者"),
)

AUTHOR_ROLE_FILTER_VALUES: dict[str, tuple[str, ...]] = {
    "first": ("first", "first_corresponding"),
    "corresponding": ("corresponding", "first_corresponding"),
    "first_corresponding": ("first_corresponding",),
    "co_first": ("co_first",),
    "first_or_corresponding": ("first", "corresponding", "first_corresponding", "co_first"),
}

AUTHOR_ROLE_FILTER_LABELS: dict[str, str] = dict(AUTHOR_ROLE_FILTER_CHOICES)

_AUTHOR_ROLE_BADGE_MAP: dict[str, list[dict[str, str]]] = {
    "first": [{"label": "第一作者", "css_class": "role-first"}],
    "corresponding": [{"label": "通讯作者", "css_class": "role-corresponding"}],
    "first_corresponding": [
        {"label": "第一作者", "css_class": "role-first"},
        {"label": "通讯作者", "css_class": "role-corresponding"},
    ],
    "co_first": [{"label": "共同第一作者", "css_class": "role-co-first"}],
}

_AUTHOR_ROLE_SEARCH_TERMS: dict[str, str] = {
    "first": "第一作者 一作",
    "corresponding": "通讯作者 通信作者 通讯",
    "first_corresponding": "第一作者 一作 通讯作者 通信作者 通讯 第一兼通讯作者 第一/通讯作者",
    "co_first": "共同第一作者 共同一作 第一作者",
}


def author_role_badges(author_role: str) -> list[dict[str, str]]:
    return [dict(item) for item in _AUTHOR_ROLE_BADGE_MAP.get((author_role or "").strip(), ())]


def author_role_search_text(author_role: str) -> str:
    return _AUTHOR_ROLE_SEARCH_TERMS.get((author_role or "").strip(), "")


def match_author_roles_from_query(query: str) -> set[str]:
    cleaned = unicodedata.normalize("NFKC", str(query or "")).strip().casefold()
    if not cleaned:
        return set()
    matched = set()
    for role_code, terms_text in _AUTHOR_ROLE_SEARCH_TERMS.items():
        if cleaned in terms_text.casefold():
            matched.add(role_code)
    return matched


def parse_author_list(raw_authors: str) -> list[str]:
    text = unicodedata.normalize("NFKC", str(raw_authors or "")).strip()
    if not text:
        return []
    if re.search(r"\s+and\s+|[;；、\n]", text, flags=re.IGNORECASE):
        parts = re.split(r"\s+and\s+|[;；、\n]+", text, flags=re.IGNORECASE)
        return [part.strip() for part in parts if part.strip()]
    if "," in text or "，" in text:
        comma_parts = [part.strip() for part in re.split(r"[,，]+", text) if part.strip()]
        if len(comma_parts) == 2 and not any(_CJK_CHAR_RE.search(p) for p in comma_parts):
            # Single BibTeX "Last, First" entry (e.g. "Peng, Chaoda" or "Goodman, Erik D.")
            if len(comma_parts[0].split()) <= 2 and len(comma_parts[1].split()) <= 3:
                return [text]
        return comma_parts
    return [text]


def _normalize_name_piece(text: str) -> str:
    cleaned = unicodedata.normalize("NFKC", str(text or ""))
    cleaned = _AUTHOR_MARKER_RE.sub(" ", cleaned)
    cleaned = _AUTHOR_CLEAN_PUNCT_RE.sub(" ", cleaned)
    return " ".join(cleaned.split()).casefold()


def _hyphen_variants(text: str) -> list[str]:
    if "-" not in text:
        return [text]
    return list(
        dict.fromkeys(
            (
                text,
                " ".join(text.replace("-", " ").split()),
                " ".join(text.replace("-", "").split()),
            )
        )
    )


def _single_author_variants(author: str) -> list[str]:
    raw = unicodedata.normalize("NFKC", str(author or "")).strip()
    raw = _AUTHOR_MARKER_RE.sub("", raw).strip()
    if not raw:
        return []
    if _CJK_CHAR_RE.search(raw):
        compact = re.sub(r"\s+", "", _normalize_name_piece(raw))
        return list(dict.fromkeys(v for v in (_normalize_name_piece(raw), compact) if v))

    variants: list[str] = []

    def _add_pair(first_part: str, last_part: str) -> None:
        first_norm = _normalize_name_piece(first_part)
        last_norm = _normalize_name_piece(last_part)
        if not first_norm or not last_norm:
            return
        first_options = list(dict.fromkeys(_hyphen_variants(first_norm)))
        # Also include variant dropping single-character middle initials (e.g., "erik d" -> "erik")
        first_tokens = first_norm.split()
        if len(first_tokens) >= 2:
            no_initials = [tok for tok in first_tokens if len(tok) > 1]
            if no_initials and len(no_initials) < len(first_tokens):
                for item in _hyphen_variants(" ".join(no_initials)):
                    if item not in first_options:
                        first_options.append(item)
        last_options = list(dict.fromkeys(_hyphen_variants(last_norm)))
        for f_opt in first_options:
            for l_opt in last_options:
                variants.append(f"{l_opt} {f_opt}")
                variants.append(f"{f_opt} {l_opt}")

    if "," in raw:
        pieces = [p.strip() for p in raw.split(",", 1)]
        if pieces[0] and pieces[1]:
            _add_pair(pieces[1], pieces[0])
    else:
        norm_full = _normalize_name_piece(raw)
        if norm_full:
            for item in _hyphen_variants(norm_full):
                variants.append(item)
            tokens = norm_full.split()
            if len(tokens) >= 2:
                # Standard "First [Middle] Last"
                _add_pair(" ".join(tokens[:-1]), tokens[-1])
                # Also support "Last First" (without comma) when 3+ tokens exist
                if len(tokens) >= 3:
                    _add_pair(" ".join(tokens[1:]), tokens[0])

    norm_raw = _normalize_name_piece(raw)
    if norm_raw:
        for item in _hyphen_variants(norm_raw):
            variants.append(item)
    return list(dict.fromkeys(v for v in variants if v))


def build_authors_search_text(raw_authors: str) -> str:
    author_blocks = []
    for author in parse_author_list(raw_authors):
        variants = _single_author_variants(author)
        if variants:
            author_blocks.append(" / ".join(variants))
    return " | ".join(author_blocks)


def normalize_author_query_variants(author_query: str) -> list[str]:
    norm = _normalize_name_piece(author_query)
    if not norm:
        return []
    candidates = list(_hyphen_variants(norm))
    if _CJK_CHAR_RE.search(norm):
        compact = re.sub(r"\s+", "", norm)
        if compact:
            candidates.append(compact)
    return list(dict.fromkeys(c for c in candidates if c))


def build_author_filter_q(author_query: str, *, prefix: str = "publication__") -> Q:
    raw = (author_query or "").strip()
    if not raw:
        return Q()
    q_obj = Q(**{f"{prefix}authors__icontains": raw})
    for variant in normalize_author_query_variants(raw):
        q_obj |= Q(**{f"{prefix}authors_search__icontains": variant})
    return q_obj


def publication_matches_author(publication, author_query: str) -> bool:
    if publication is None:
        return False
    raw = (author_query or "").strip()
    if not raw:
        return True
    raw_authors = getattr(publication, "authors", "") or ""
    if raw.casefold() in raw_authors.casefold():
        return True
    search_text = getattr(publication, "authors_search", "") or build_authors_search_text(raw_authors)
    if not search_text:
        return False
    search_cf = search_text.casefold()
    return any(variant in search_cf for variant in normalize_author_query_variants(raw))


def matched_journals_for_query(journal_query: str) -> tuple[set[int], set[str]]:
    cleaned = (journal_query or "").strip()
    if not cleaned:
        return set(), set()
    rows = list(
        Journal.objects.filter(
            Q(is_active=True) & (Q(name__icontains=cleaned) | Q(abbreviation__icontains=cleaned))
        ).values_list("pk", "name")
    )
    return {pk for pk, _ in rows}, {name.casefold() for _, name in rows if name}


def build_journal_filter_q(journal_query: str, *, prefix: str = "publication__") -> Q:
    cleaned = (journal_query or "").strip()
    if not cleaned:
        return Q()
    q_obj = (
        Q(**{f"{prefix}journal_name__icontains": cleaned})
        | Q(**{f"{prefix}journal__name__icontains": cleaned})
        | Q(**{f"{prefix}journal__abbreviation__icontains": cleaned})
    )
    matched_ids, matched_names = matched_journals_for_query(cleaned)
    if matched_ids:
        q_obj |= Q(**{f"{prefix}journal_id__in": matched_ids})
    for jname in matched_names:
        q_obj |= Q(**{f"{prefix}journal_name__iexact": jname})
    return q_obj


def publication_matches_journal(publication, journal_query: str, *, matched_journals=None) -> bool:
    if publication is None:
        return False
    cleaned = (journal_query or "").strip()
    if not cleaned:
        return True
    needle = cleaned.casefold()
    if needle in (getattr(publication, "displayed_journal", "") or "").casefold():
        return True
    if needle in (getattr(publication, "journal_abbreviation", "") or "").casefold():
        return True
    journal = getattr(publication, "journal", None) if getattr(publication, "journal_id", None) else None
    if journal is not None:
        if needle in (journal.name or "").casefold() or needle in (journal.abbreviation or "").casefold():
            return True
    if matched_journals is None:
        matched_ids, matched_names = matched_journals_for_query(cleaned)
    else:
        matched_ids, matched_names = matched_journals
    if getattr(publication, "journal_id", None) in matched_ids:
        return True
    return (getattr(publication, "journal_name", "") or "").strip().casefold() in matched_names


def build_author_role_filter_q(role_filter: str, *, prefix: str = "publication__") -> Q:
    roles = AUTHOR_ROLE_FILTER_VALUES.get((role_filter or "").strip())
    if not roles:
        return Q()
    return Q(**{f"{prefix}author_role__in": roles})


def publication_matches_author_role(publication, role_filter: str) -> bool:
    roles = AUTHOR_ROLE_FILTER_VALUES.get((role_filter or "").strip())
    if not roles:
        return True
    if publication is None:
        return False
    return (getattr(publication, "author_role", "") or "") in roles


def build_active_journal_lookup(journals=None) -> tuple[dict[str, Journal], dict[str, Journal]]:
    if journals is None:
        journals = list(Journal.objects.filter(is_active=True))
    by_norm: dict[str, Journal] = {}
    by_abbr: dict[str, Journal] = {}
    for journal in journals:
        if not getattr(journal, "is_active", True):
            continue
        norm = " ".join((journal.name or "").split()).casefold()
        if norm and norm not in by_norm:
            by_norm[norm] = journal
        abbr = (journal.abbreviation or "").strip().casefold()
        if abbr and abbr not in by_abbr:
            by_abbr[abbr] = journal
    return by_norm, by_abbr


def match_active_journal(journal_name: str, *, journal_lookup=None):
    cleaned = (journal_name or "").strip()
    normalized = " ".join(cleaned.split()).casefold()
    if not normalized:
        return None
    if journal_lookup is not None:
        by_norm, by_abbr = journal_lookup
        return by_norm.get(normalized) or by_abbr.get(cleaned.casefold())
    return Journal.objects.filter(
        (Q(normalized_name=normalized) | Q(abbreviation__iexact=cleaned)) & Q(is_active=True)
    ).first()


def normalize_bib_keywords(raw_keywords: str, existing_tags: str = "", *, max_length: int = 500) -> str:
    """Merge existing Material tags and BibTeX keywords without case-insensitive duplicates."""
    tokens: list[str] = []
    seen: set[str] = set()
    for source, pattern in ((existing_tags, r"[,，]+"), (raw_keywords, r"[,，;；]+")):
        for raw_part in re.split(pattern, str(source or "")):
            cleaned = normalize_tag_name(raw_part)[:80]
            if not cleaned:
                continue
            key = cleaned.casefold()
            if key in seen:
                continue
            seen.add(key)
            tokens.append(cleaned)
    selected: list[str] = []
    current_len = 0
    for token in tokens:
        sep_len = 2 if selected else 0
        if current_len + sep_len + len(token) > max_length:
            break
        selected.append(token)
        current_len += sep_len + len(token)
    return ", ".join(selected)


def save_publication(material, values, *, journal_lookup=None):
    journal = values.get("journal")
    journal_name = (values.get("journal_name") or "").strip()
    if not journal and journal_name:
        journal = match_active_journal(journal_name, journal_lookup=journal_lookup)
    if journal and (not journal_name or journal_name.casefold() == (journal.abbreviation or "").strip().casefold()):
        journal_name = journal.name
    publication_date = values.get("publication_date")
    publication_year = values.get("publication_year") or (publication_date.year if publication_date else None)
    publication_month = values.get("publication_month") or (publication_date.month if publication_date else None)
    authors = values.get("authors", "")
    author_role = (values.get("author_role") or "").strip()
    if author_role not in set(PublicationMetadata.AuthorRole.values):
        author_role = ""
    corresponding_authors = (values.get("corresponding_authors") or "").strip()[:500]
    defaults = {
        "bibtex_raw": values.get("bibtex_raw", ""),
        "authors": authors,
        "authors_search": build_authors_search_text(authors),
        "author_role": author_role,
        "corresponding_authors": corresponding_authors,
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
    }
    if "entry_type" in values:
        defaults["entry_type"] = (values.get("entry_type") or "").strip().lower()[:64]
    if "citation_key" in values:
        defaults["citation_key"] = (values.get("citation_key") or "").strip()[:120]
    if "booktitle" in values:
        defaults["booktitle"] = (values.get("booktitle") or "").strip()[:255]
    if any(k in values for k in ("publisher", "school", "institution")):
        defaults["publisher"] = (
            values.get("publisher") or values.get("school") or values.get("institution") or ""
        ).strip()[:255]
    publication, _ = PublicationMetadata.objects.update_or_create(
        material=material,
        defaults=defaults,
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
