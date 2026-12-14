from datetime import date
import re
import unicodedata

import bibtexparser
from django.db.models import Q

from ..models import Journal, Material, MaterialRelation, PublicationMetadata, normalize_tag_name
from ..permissions import accessible_materials
from .metadata_extract import extract_reference_identifiers, normalize_arxiv_id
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


_RIS_TAG_LINE_RE = re.compile(r"^([A-Z][A-Z0-9])\s{1,2}-(?:\s(.*)|\s*)$")
_RIS_TY_START_RE = re.compile(r"^\s*TY\s{1,2}-\s*[A-Z0-9]{2,}\b", re.MULTILINE)
_RIS_ANY_TAG_RE = re.compile(r"^\s*(?:TI|T1|AU|A1|PY|Y1|DA|JO|JF|T2|JA|DO|UR|AB|KW|SN|ER)\s{1,2}-", re.MULTILINE)
_RIS_ISSN_RE = re.compile(r"\b(\d{4}-?\d{3}[\dXx])\b")
_RIS_TO_ENTRY_TYPE: dict[str, str] = {
    "JOUR": "article",
    "JFULL": "article",
    "MGZN": "article",
    "NEWS": "article",
    "CONF": "inproceedings",
    "CPAPER": "inproceedings",
    "BOOK": "book",
    "EBOOK": "book",
    "EDBOOK": "book",
    "CHAP": "incollection",
    "ECHAP": "incollection",
    "THES": "phdthesis",
    "RPRT": "techreport",
    "PAT": "patent",
    "ELEC": "online",
    "WEB": "online",
    "UNPB": "unpublished",
    "GEN": "misc",
    "MISC": "misc",
}


def is_ris_text(text: str) -> bool:
    cleaned = str(text or "").lstrip("\ufeff").strip()
    if not cleaned:
        return False
    first_non_comment = ""
    for line in cleaned.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        first_non_comment = s
        break
    if not first_non_comment:
        return False
    if first_non_comment.startswith("@"):
        return False
    if _RIS_TAG_LINE_RE.match(first_non_comment) and first_non_comment.startswith("TY"):
        return True
    return bool(_RIS_TY_START_RE.search(cleaned) and _RIS_ANY_TAG_RE.search(cleaned))


def detect_bibliography_format(text: str, *, filename: str = "") -> str:
    if is_ris_text(text):
        return "ris"
    cleaned = str(text or "").lstrip("\ufeff").strip()
    if filename and str(filename).strip().lower().endswith(".ris") and not cleaned.startswith("@"):
        return "ris"
    return "bibtex"


def _parse_ris_single_date(raw_value: str) -> tuple[int | None, int | None, date | None]:
    text = str(raw_value or "").strip()
    if not text:
        return None, None, None
    normalized = text.replace("-", "/")
    parts = [p.strip() for p in normalized.split("/")]
    year = None
    month = None
    pub_date = None

    if parts and _is_ascii_digits(parts[0], max_len=4) and len(parts[0]) == 4:
        year = parse_ascii_int(parts[0], min_value=1, max_value=9999)
        if len(parts) > 1 and parts[1]:
            if _is_ascii_digits(parts[1], max_len=2):
                month = parse_ascii_int(parts[1], min_value=1, max_value=12)
            else:
                month = MONTHS.get(parts[1].casefold().rstrip("."))
        if year and month and len(parts) > 2 and _is_ascii_digits(parts[2], max_len=2):
            day_val = parse_ascii_int(parts[2], min_value=1, max_value=31)
            if day_val is not None:
                try:
                    pub_date = date(year, month, day_val)
                except (ValueError, OverflowError):
                    pub_date = None
    if year is None:
        m = re.search(r"\b([12]\d{3})\b", text)
        if m:
            year = parse_ascii_int(m.group(1), min_value=1, max_value=9999)
    return year, month, pub_date


def _parse_ris_date_fields(tags: dict[str, list[str]]) -> tuple[int | None, int | None, date | None]:
    da_parsed = [_parse_ris_single_date(v) for v in tags.get("DA", ())]
    py_parsed = [_parse_ris_single_date(v) for v in tags.get("PY", ())]
    y1_parsed = [_parse_ris_single_date(v) for v in tags.get("Y1", ())]

    pub_date = None
    for candidate_list in (da_parsed, py_parsed, y1_parsed):
        for _, _, d_obj in candidate_list:
            if d_obj is not None:
                pub_date = d_obj
                break
        if pub_date is not None:
            break

    year = pub_date.year if pub_date is not None else None
    if year is None:
        for candidate_list in (py_parsed, y1_parsed, da_parsed):
            for y_val, _, _ in candidate_list:
                if y_val is not None:
                    year = y_val
                    break
            if year is not None:
                break

    month = pub_date.month if pub_date is not None else None
    if month is None:
        for candidate_list in (da_parsed, py_parsed, y1_parsed):
            for _, m_val, _ in candidate_list:
                if m_val is not None:
                    month = m_val
                    break
            if month is not None:
                break

    return year, month, pub_date


def _first_ris_value(tags: dict[str, list[str]], *keys: str) -> str:
    for key in keys:
        for val in tags.get(key, ()):
            cleaned = re.sub(r"\s+", " ", str(val or "")).strip()
            if cleaned:
                return cleaned
    return ""


def _split_ris_raw_records(text: str) -> tuple[list[tuple[dict[str, list[str]], str]], int]:
    cleaned = str(text or "").lstrip("\ufeff")
    records: list[tuple[dict[str, list[str]], str]] = []
    current_tags: dict[str, list[str]] | None = None
    current_lines: list[str] = []
    last_tag: str | None = None
    failed_count = 0
    in_orphan_block = False

    def _flush_current() -> None:
        nonlocal current_tags, current_lines, last_tag
        if current_tags is not None and any(k != "TY" or v for k, v in current_tags.items()):
            records.append((current_tags, "\n".join(current_lines).strip()))
        current_tags = None
        current_lines = []
        last_tag = None

    for raw_line in cleaned.splitlines():
        line = raw_line.rstrip("\r")
        stripped = line.strip()
        match = _RIS_TAG_LINE_RE.match(line)
        if match:
            in_orphan_block = False
            tag = match.group(1)
            val = (match.group(2) or "").strip()
            if tag == "TY":
                if current_tags is not None:
                    _flush_current()
                current_tags = {"TY": [val] if val else []}
                current_lines = [line]
                last_tag = "TY"
                continue
            if tag == "ER":
                if current_tags is not None:
                    current_lines.append(line)
                    _flush_current()
                continue
            if current_tags is None:
                current_tags = {}
                current_lines = []
            current_tags.setdefault(tag, []).append(val)
            current_lines.append(line)
            last_tag = tag
            continue

        if not stripped:
            if current_tags is None:
                in_orphan_block = False
            continue

        if current_tags is not None and last_tag is not None and last_tag not in {"TY", "ER"}:
            current_tags[last_tag][-1] = f"{current_tags[last_tag][-1]} {stripped}".strip()
            current_lines.append(line)
        elif current_tags is None:
            if stripped.startswith("#"):
                continue
            if not in_orphan_block:
                failed_count += 1
                in_orphan_block = True

    if current_tags is not None:
        _flush_current()
    return records, failed_count


def _ris_record_to_dict(
    tags: dict[str, list[str]],
    *,
    raw_block: str = "",
    total_entries: int = 1,
    include_raw: bool = False,
) -> dict:
    raw_ty = _first_ris_value(tags, "TY").upper()
    entry_type = _RIS_TO_ENTRY_TYPE.get(raw_ty, "misc" if raw_ty else "article")
    title = _first_ris_value(tags, "TI", "T1", "CT")

    author_items = [re.sub(r"\s+", " ", a).strip() for a in tags.get("AU", ()) if str(a).strip()]
    if not author_items:
        author_items = [re.sub(r"\s+", " ", a).strip() for a in tags.get("A1", ()) if str(a).strip()]
    if not author_items:
        author_items = [re.sub(r"\s+", " ", a).strip() for a in tags.get("A2", ()) if str(a).strip()]
    if not author_items:
        author_items = [re.sub(r"\s+", " ", a).strip() for a in tags.get("ED", ()) if str(a).strip()]
    authors = " and ".join(author_items)

    jf_val = _first_ris_value(tags, "JF")
    jo_val = _first_ris_value(tags, "JO")
    t2_val = _first_ris_value(tags, "T2")
    ja_val = _first_ris_value(tags, "JA")
    j2_val = _first_ris_value(tags, "J2")
    bt_val = _first_ris_value(tags, "BT")

    if entry_type in {"inproceedings", "incollection"}:
        booktitle = t2_val or bt_val or jf_val or jo_val
        journal_name = jf_val or jo_val or booktitle or ja_val or j2_val
    else:
        journal_name = jf_val or jo_val or t2_val or ja_val or j2_val or bt_val
        booktitle = bt_val or (t2_val if t2_val and t2_val != journal_name else "")

    journal_abbreviation = ja_val or j2_val
    if not journal_abbreviation and jf_val and jo_val and jo_val.casefold() != jf_val.casefold():
        journal_abbreviation = jo_val

    year, month, publication_date = _parse_ris_date_fields(tags)
    volume = _first_ris_value(tags, "VL")
    issue = _first_ris_value(tags, "IS")
    sp_val = _first_ris_value(tags, "SP")
    ep_val = _first_ris_value(tags, "EP")
    if sp_val and ep_val:
        pages = sp_val if sp_val == ep_val else f"{sp_val}-{ep_val}"
    else:
        pages = sp_val or ep_val

    doi = _first_ris_value(tags, "DO")
    url = _first_ris_value(tags, "UR", "L2")
    abstract = _first_ris_value(tags, "AB", "N2")
    keywords = ", ".join(re.sub(r"\s+", " ", kw).strip() for kw in tags.get("KW", ()) if str(kw).strip())
    publisher = _first_ris_value(tags, "PB")
    citation_key = _first_ris_value(tags, "ID")

    raw_sn = _first_ris_value(tags, "SN")
    issn_match = _RIS_ISSN_RE.search(raw_sn) if raw_sn else None
    issn = issn_match.group(1) if issn_match else raw_sn

    warnings: list[str] = []
    if total_entries > 1:
        warnings.append(f"检测到 {total_entries} 条 RIS 文献，已默认解析第 1 条。")
    if not title:
        warnings.append("未解析到标题（TI/T1），请手动补充。")
    if not authors:
        warnings.append("未解析到作者（AU/A1），请手动补充。")
    if not journal_name:
        warnings.append("未解析到期刊或会议名称，请手动补充。")
    if year is None and publication_date is None:
        warnings.append("未解析到有效发表年份（PY/Y1/DA），请确认。")

    result = {
        "title": title,
        "authors": authors,
        "publication_date": publication_date,
        "publication_year": year,
        "publication_month": month,
        "publication_day": publication_date.day if publication_date else None,
        "journal_name": journal_name,
        "journal_abbreviation": journal_abbreviation,
        "booktitle": booktitle,
        "publisher": publisher,
        "institution": publisher if entry_type == "techreport" else "",
        "school": publisher if entry_type in {"phdthesis", "mastersthesis"} else "",
        "abstract": abstract,
        "keywords": keywords,
        "volume": volume,
        "issue": issue,
        "pages": pages,
        "doi": doi,
        "url": url,
        "issn": issn,
        "entry_type": entry_type,
        "citation_key": citation_key,
        "warnings": warnings,
    }
    if include_raw:
        result["bibtex_raw"] = raw_block.strip()
    return result


def parse_ris_text(text: str) -> dict:
    records, _ = _split_ris_raw_records(text)
    if not records or not any("TY" in rec for rec, _ in records):
        raise ValueError("RIS 中没有可识别的文献条目")
    first_tags, first_raw = records[0]
    return _ris_record_to_dict(first_tags, raw_block=first_raw, total_entries=len(records))


def parse_ris_entries(text: str, *, max_entries: int = 200) -> dict:
    records, failed_count = _split_ris_raw_records(text)
    if not records or not any("TY" in rec for rec, _ in records):
        raise ValueError("RIS 中没有可识别的文献条目")
    if max_entries is not None and len(records) > max_entries:
        raise ValueError(f"单次最多解析 {max_entries} 条 RIS 文献，请拆分后导入。")
    entries = []
    for idx, (rec_tags, raw_block) in enumerate(records):
        item = _ris_record_to_dict(rec_tags, raw_block=raw_block, total_entries=1, include_raw=True)
        item["index"] = idx
        entries.append(item)
    return {
        "entries": entries,
        "failed_count": failed_count,
    }


def parse_bibliography_entry(text: str, *, filename: str = "") -> dict:
    if detect_bibliography_format(text, filename=filename) == "ris":
        return parse_ris_text(text)
    return parse_bibtex(text)


def parse_bibliography_batch(text: str, *, max_entries: int = 200, filename: str = "") -> dict:
    if detect_bibliography_format(text, filename=filename) == "ris":
        return parse_ris_entries(text, max_entries=max_entries)
    return parse_bibtex_batch(text, max_entries=max_entries)


_AUTHOR_MARKER_RE = re.compile(r"[*∗†‡§✉]+")
_AUTHOR_CLEAN_PUNCT_RE = re.compile(r"[,，.;；:：()（）\[\]]+")
_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

AUTHOR_ROLE_FILTER_CHOICES: tuple[tuple[str, str], ...] = (
    ("first_or_corresponding", "一作或通讯"),
    ("first", "第一作者"),
    ("corresponding", "通讯作者"),
    ("first_corresponding", "第一兼通讯作者"),
    ("co_first", "共同第一作者"),
    ("unspecified", "其他/未标注"),
)

AUTHOR_ROLE_FILTER_VALUES: dict[str, tuple[str, ...]] = {
    "first": ("first", "first_corresponding"),
    "corresponding": ("corresponding", "first_corresponding"),
    "first_corresponding": ("first_corresponding",),
    "co_first": ("co_first",),
    "first_or_corresponding": ("first", "corresponding", "first_corresponding", "co_first"),
    "unspecified": ("",),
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


def _single_author_variants(author: str, *, include_initials: bool = True) -> list[str]:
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

        if include_initials:
            given_parts = [
                tok for tok in re.split(r"[\s\-]+", first_norm) if tok and tok[0].isascii() and tok[0].isalpha()
            ]
            if given_parts:
                first_init = given_parts[0][0]
                for l_opt in last_options:
                    variants.append(f"{first_init}. {l_opt}")
                    variants.append(f"{first_init} {l_opt}")
                    variants.append(f"{l_opt} {first_init}")
                    variants.append(f"{l_opt}, {first_init}.")
                if len(given_parts) >= 2:
                    initials = [part[0] for part in given_parts]
                    spaced_inits = " ".join(initials)
                    dotted_inits = ". ".join(initials) + "."
                    compact_inits = "".join(initials)
                    for l_opt in last_options:
                        variants.append(f"{dotted_inits} {l_opt}")
                        variants.append(f"{spaced_inits} {l_opt}")
                        variants.append(f"{l_opt} {spaced_inits}")
                        variants.append(f"{l_opt}, {dotted_inits}")
                        variants.append(f"{compact_inits} {l_opt}")
                        variants.append(f"{l_opt} {compact_inits}")
                        if "-" in first_norm:
                            hyphen_inits = "-".join(initials)
                            hyphen_dotted = ".-".join(initials) + "."
                            variants.append(f"{hyphen_dotted} {l_opt}")
                            variants.append(f"{hyphen_inits} {l_opt}")
                            variants.append(f"{l_opt} {hyphen_inits}")
                            variants.append(f"{l_opt}, {hyphen_dotted}")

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


_CORRESPONDING_MARKER_RE = re.compile(r"[*∗✉]|\(\s*correspond(?:ing)?\s*\)", re.IGNORECASE)
_CO_FIRST_MARKER_RE = re.compile(r"[†‡#]|\bco-?first\b|\bequal\b", re.IGNORECASE)


def _split_rule_names(raw_names) -> list[str]:
    if not raw_names:
        return []
    if isinstance(raw_names, str):
        return [p.strip() for p in re.split(r"[,，;；、\n]+|\s+and\s+", raw_names, flags=re.IGNORECASE) if p.strip()]
    out: list[str] = []
    for item in raw_names:
        text = str(item or "").strip()
        if text:
            out.append(text)
    return out


def _expand_rule_name_variants(names: list[str], *, aliases: dict | None = None) -> set[str]:
    if not names:
        return set()
    expanded: list[str] = list(names)
    if isinstance(aliases, dict) and aliases:
        alias_groups: list[set[str]] = []
        for key, vals in aliases.items():
            group_names = [str(key or "").strip()]
            if isinstance(vals, (list, tuple, set)):
                group_names.extend(str(v or "").strip() for v in vals)
            elif isinstance(vals, str):
                group_names.extend(_split_rule_names(vals))
            group_vars: set[str] = set()
            for gname in group_names:
                if gname:
                    group_vars.update(_single_author_variants(gname, include_initials=False))
            if group_vars:
                alias_groups.append(group_vars)
        seed_vars: set[str] = set()
        for nm in names:
            seed_vars.update(_single_author_variants(nm, include_initials=False))
        for gvars in alias_groups:
            if seed_vars & gvars:
                seed_vars.update(gvars)
        return seed_vars
    result: set[str] = set()
    for nm in expanded:
        result.update(_single_author_variants(nm, include_initials=False))
    return result


def infer_author_role(
    authors_str: str,
    *,
    first_author_names=None,
    corresponding_names=None,
    group=None,
) -> str:
    """Infer PublicationMetadata.AuthorRole from author list, explicit names, and ArchiveGroup rules."""
    authors = parse_author_list(authors_str)
    if not authors:
        return ""

    rules = getattr(group, "publication_author_rules", None) if group is not None else None
    if not isinstance(rules, dict):
        rules = {}

    rule_first = _split_rule_names(rules.get("first_authors"))
    rule_corr = _split_rule_names(rules.get("corresponding_authors"))
    aliases = rules.get("member_aliases") if isinstance(rules.get("member_aliases"), dict) else {}

    first_names = _split_rule_names(first_author_names) + rule_first
    corr_names = _split_rule_names(corresponding_names) + rule_corr

    first_variants = _expand_rule_name_variants(first_names, aliases=aliases)
    corr_variants = _expand_rule_name_variants(corr_names, aliases=aliases)

    if not first_variants and not corr_variants:
        return ""

    author_variants_list = [set(_single_author_variants(a, include_initials=False)) for a in authors]
    first_raw = authors[0]
    first_is_co_marked = bool(_CO_FIRST_MARKER_RE.search(first_raw))
    second_is_co_marked = len(authors) >= 2 and bool(_CO_FIRST_MARKER_RE.search(authors[1]))

    matched_first_kind = ""
    if first_variants:
        if author_variants_list[0] & first_variants:
            matched_first_kind = "co_first" if (first_is_co_marked and second_is_co_marked) else "first"
        elif (
            len(authors) >= 2
            and (author_variants_list[1] & first_variants)
            and (first_is_co_marked or second_is_co_marked)
        ):
            matched_first_kind = "co_first"
        else:
            for idx, a_vars in enumerate(author_variants_list[2:], start=2):
                if (a_vars & first_variants) and _CO_FIRST_MARKER_RE.search(authors[idx]):
                    matched_first_kind = "co_first"
                    break

    matched_corr = False
    if corr_variants:
        for a_vars in author_variants_list:
            if a_vars & corr_variants:
                matched_corr = True
                break
    elif matched_first_kind == "first" and _CORRESPONDING_MARKER_RE.search(first_raw):
        matched_corr = True

    if matched_first_kind == "first" and matched_corr:
        return PublicationMetadata.AuthorRole.FIRST_CORRESPONDING
    if matched_first_kind == "co_first":
        return PublicationMetadata.AuthorRole.CO_FIRST
    if matched_first_kind == "first":
        return PublicationMetadata.AuthorRole.FIRST
    if matched_corr:
        return PublicationMetadata.AuthorRole.CORRESPONDING
    return ""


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


def build_active_journal_lookup(journals=None) -> dict:
    from .journal_rankings import build_journal_match_index

    if journals is None:
        journals = list(Journal.objects.filter(is_active=True))
    else:
        journals = [j for j in journals if getattr(j, "is_active", True)]
    return build_journal_match_index(journals)


def match_active_journal(journal_name: str, *, journal_lookup=None, issn: str = ""):
    from .journal_rankings import match_journal_from_index

    cleaned = (journal_name or "").strip()
    if not cleaned and not (issn or "").strip():
        return None
    if journal_lookup is not None:
        if isinstance(journal_lookup, tuple) and len(journal_lookup) == 2:
            by_norm, by_abbr = journal_lookup
            normalized = " ".join(cleaned.split()).casefold()
            return by_norm.get(normalized) or by_abbr.get(cleaned.casefold())
        return match_journal_from_index(cleaned, journal_lookup, issn=issn)
    index = build_active_journal_lookup()
    return match_journal_from_index(cleaned, index, issn=issn)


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
    issn = (values.get("issn") or "").strip()
    if not journal and (journal_name or issn):
        journal = match_active_journal(journal_name, journal_lookup=journal_lookup, issn=issn)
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


_ARXIV_IN_TEXT_RE = re.compile(
    r"(?:https?://(?:export\.)?arxiv\.org/(?:abs|pdf)/|10\.48550/arXiv\.|arXiv\s*:\s*|eprint\s*=\s*[\{\"]?)"
    r"((?:\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Za-z]{2})?/\d{7})(?:v\d+)?)(?:\.pdf)?",
    re.IGNORECASE,
)


def extract_publication_arxiv_id(
    *,
    arxiv_id="",
    url="",
    doi="",
    bibtex_raw="",
    extra_metadata=None,
    suggested_metadata=None,
) -> str:
    for candidate in (
        arxiv_id,
        suggested_metadata.get("arxiv_id") if isinstance(suggested_metadata, dict) else "",
        url,
        doi,
    ):
        norm = normalize_arxiv_id(candidate)
        if norm:
            return norm
    if isinstance(extra_metadata, dict):
        note = str(extra_metadata.get("source_note") or "")
        if note:
            m = _ARXIV_IN_TEXT_RE.search(note)
            if m:
                norm = normalize_arxiv_id(m.group(1))
                if norm:
                    return norm
    if bibtex_raw:
        m = _ARXIV_IN_TEXT_RE.search(str(bibtex_raw))
        if m:
            norm = normalize_arxiv_id(m.group(1))
            if norm:
                return norm
    return ""


def build_publication_duplicate_maps(user, *, token=None, exclude_material_id=None):
    doi_map = {}
    title_map = {}
    arxiv_map = {}
    qs = accessible_materials(user, token=token).filter(record_type=Material.RecordType.PUBLICATION)
    if exclude_material_id is not None:
        qs = qs.exclude(pk=exclude_material_id)
    existing_pubs = qs.order_by("pk").values_list(
        "pk",
        "title",
        "publication__doi",
        "publication__url",
        "publication__bibtex_raw",
        "extra_metadata",
        "current_version__suggested_metadata",
    )
    for item_id, item_title, raw_doi, raw_url, raw_bib, extra_meta, sugg_meta in existing_pubs:
        norm_doi = normalize_doi(raw_doi)
        if norm_doi and norm_doi not in doi_map:
            doi_map[norm_doi] = (item_id, item_title)
        norm_title = normalize_title(item_title)
        if norm_title and norm_title not in title_map:
            title_map[norm_title] = (item_id, item_title)
        norm_arxiv = extract_publication_arxiv_id(
            url=raw_url or "",
            doi=raw_doi or "",
            bibtex_raw=raw_bib or "",
            extra_metadata=extra_meta,
            suggested_metadata=sugg_meta,
        )
        if norm_arxiv and norm_arxiv not in arxiv_map:
            arxiv_map[norm_arxiv] = (item_id, item_title)
    return doi_map, title_map, arxiv_map


def find_publication_duplicates(
    user,
    *,
    title="",
    doi="",
    arxiv_id="",
    url="",
    bibtex_raw="",
    extra_metadata=None,
    token=None,
    exclude_material_id=None,
) -> list[dict]:
    norm_doi = normalize_doi(doi)
    norm_title = normalize_title(title)
    norm_arxiv = extract_publication_arxiv_id(
        arxiv_id=arxiv_id,
        url=url,
        doi=doi,
        bibtex_raw=bibtex_raw,
        extra_metadata=extra_metadata,
    )
    if not (norm_doi or norm_title or norm_arxiv):
        return []
    doi_map, title_map, arxiv_map = build_publication_duplicate_maps(
        user,
        token=token,
        exclude_material_id=exclude_material_id,
    )
    found: dict[int, dict] = {}
    if norm_doi and norm_doi in doi_map:
        mat_id, mat_title = doi_map[norm_doi]
        found[mat_id] = {
            "material_id": mat_id,
            "title": mat_title,
            "reason": "DOI 与已有成果重复",
            "matched_on": "doi",
        }
    if norm_arxiv and norm_arxiv in arxiv_map:
        mat_id, mat_title = arxiv_map[norm_arxiv]
        if mat_id not in found:
            found[mat_id] = {
                "material_id": mat_id,
                "title": mat_title,
                "reason": "arXiv ID 与已有成果重复",
                "matched_on": "arxiv_id",
            }
    if norm_title and norm_title in title_map:
        mat_id, mat_title = title_map[norm_title]
        if mat_id not in found:
            found[mat_id] = {
                "material_id": mat_id,
                "title": mat_title,
                "reason": "标题与已有成果重复",
                "matched_on": "title",
            }
    return list(found.values())


def annotate_bib_duplicates(entries, doi_map, title_map, arxiv_map=None):
    seen_dois = {}
    seen_titles = {}
    seen_arxivs = {}
    arxiv_lookup = arxiv_map or {}
    for entry in entries:
        matches = []
        norm_doi = normalize_doi(entry.get("doi", ""))
        norm_title = normalize_title(entry.get("title", ""))
        norm_arxiv = extract_publication_arxiv_id(
            arxiv_id=entry.get("arxiv_id", ""),
            url=entry.get("url", ""),
            doi=entry.get("doi", ""),
            bibtex_raw=entry.get("bibtex_raw", ""),
        )
        if norm_doi and norm_doi in doi_map:
            mat_id, mat_title = doi_map[norm_doi]
            matches.append({"reason": "DOI 与已有成果重复", "material_id": mat_id, "title": mat_title})
        if norm_arxiv and norm_arxiv in arxiv_lookup:
            mat_id, mat_title = arxiv_lookup[norm_arxiv]
            matches.append({"reason": "arXiv ID 与已有成果重复", "material_id": mat_id, "title": mat_title})
        if norm_title and norm_title in title_map:
            mat_id, mat_title = title_map[norm_title]
            matches.append({"reason": "标题与已有成果重复", "material_id": mat_id, "title": mat_title})
        if norm_doi and norm_doi in seen_dois:
            matches.append(
                {"reason": f"与本批次第 {seen_dois[norm_doi] + 1} 条 DOI 重复", "material_id": None, "title": ""}
            )
        if norm_arxiv and norm_arxiv in seen_arxivs:
            matches.append(
                {
                    "reason": f"与本批次第 {seen_arxivs[norm_arxiv] + 1} 条 arXiv ID 重复",
                    "material_id": None,
                    "title": "",
                }
            )
        if norm_title and norm_title in seen_titles:
            matches.append(
                {"reason": f"与本批次第 {seen_titles[norm_title] + 1} 条标题重复", "material_id": None, "title": ""}
            )
        if norm_doi and norm_doi not in seen_dois:
            seen_dois[norm_doi] = entry["index"]
        if norm_arxiv and norm_arxiv not in seen_arxivs:
            seen_arxivs[norm_arxiv] = entry["index"]
        if norm_title and norm_title not in seen_titles:
            seen_titles[norm_title] = entry["index"]
        entry["duplicate_matches"] = matches
        entry["has_duplicate"] = bool(matches)
        entry["selected"] = bool(entry.get("title")) and not entry["has_duplicate"]
    return entries


def find_citation_candidates(material, user, *, token=None, limit: int = 10) -> list[dict]:
    if material is None or not getattr(material, "pk", None) or limit <= 0:
        return []
    current_version = getattr(material, "current_version", None)
    if current_version is None:
        return []

    pub = getattr(material, "publication", None)
    own_doi = normalize_doi(pub.doi if pub else "")
    own_arxiv = extract_publication_arxiv_id(
        url=pub.url if pub else "",
        doi=pub.doi if pub else "",
        bibtex_raw=pub.bibtex_raw if pub else "",
        extra_metadata=material.extra_metadata,
        suggested_metadata=getattr(current_version, "suggested_metadata", None),
    )

    ext_meta = current_version.extraction_meta if isinstance(current_version.extraction_meta, dict) else {}
    raw_refs = ext_meta.get("reference_identifiers")
    if isinstance(raw_refs, dict):
        ref_dois = [normalize_doi(d) for d in (raw_refs.get("dois") or []) if normalize_doi(d)]
        ref_arxiv_ids = [normalize_arxiv_id(a) for a in (raw_refs.get("arxiv_ids") or []) if normalize_arxiv_id(a)]
    else:
        # Legacy pre-Track-E donor/version: safely extract bounded identifiers from extracted_text if loaded/available
        text_sample = (getattr(current_version, "extracted_text", "") or "")[:200_000]
        if not text_sample.strip():
            return []
        extracted_refs = extract_reference_identifiers(
            text_sample,
            own_doi=own_doi,
            own_arxiv_id=own_arxiv,
            max_items=100,
        )
        ref_dois = extracted_refs["dois"]
        ref_arxiv_ids = extracted_refs["arxiv_ids"]

    ref_doi_set = {d for d in ref_dois if d and d != own_doi}
    ref_arxiv_set = {a for a in ref_arxiv_ids if a and a != own_arxiv}
    if not ref_doi_set and not ref_arxiv_set:
        return []

    excluded_ids = {material.pk}
    for from_id, to_id in MaterialRelation.objects.for_material(material).values_list(
        "from_material_id", "to_material_id"
    ):
        excluded_ids.add(from_id)
        excluded_ids.add(to_id)

    pre_q = Q()
    for d in list(ref_doi_set)[:50]:
        pre_q |= Q(publication__doi__icontains=d)
    for a in list(ref_arxiv_set)[:50]:
        pre_q |= (
            Q(publication__url__icontains=a)
            | Q(publication__doi__icontains=a)
            | Q(publication__bibtex_raw__icontains=a)
        )
    if not pre_q:
        return []

    candidates_qs = (
        accessible_materials(user, token=token)
        .exclude(pk__in=excluded_ids)
        .filter(record_type=Material.RecordType.PUBLICATION)
        .filter(pre_q)
        .select_related("publication", "current_version")
        .defer("current_version__extracted_text")
        .order_by("-pk")[: max(limit * 4, 40)]
    )

    results: list[dict] = []
    for cand in candidates_qs:
        cand_pub = getattr(cand, "publication", None)
        cand_doi = normalize_doi(cand_pub.doi if cand_pub else "")
        cand_arxiv = extract_publication_arxiv_id(
            url=cand_pub.url if cand_pub else "",
            doi=cand_pub.doi if cand_pub else "",
            bibtex_raw=cand_pub.bibtex_raw if cand_pub else "",
            extra_metadata=cand.extra_metadata,
            suggested_metadata=getattr(getattr(cand, "current_version", None), "suggested_metadata", None),
        )
        matched_on = ""
        matched_id = ""
        if cand_doi and cand_doi in ref_doi_set:
            matched_on = "doi"
            matched_id = cand_doi
        elif cand_arxiv and cand_arxiv in ref_arxiv_set:
            matched_on = "arxiv_id"
            matched_id = cand_arxiv
        else:
            continue
        results.append(
            {
                "material": cand,
                "material_id": cand.pk,
                "title": cand.title,
                "authors": cand_pub.authors if cand_pub else "",
                "publication_year": cand_pub.publication_year if cand_pub else None,
                "doi": cand_pub.doi if cand_pub else "",
                "arxiv_id": cand_arxiv,
                "matched_on": matched_on,
                "matched_identifier": matched_id,
                "match_label": f"DOI 命中 ({matched_id})" if matched_on == "doi" else f"arXiv 命中 ({matched_id})",
            }
        )
        if len(results) >= limit:
            break
    return results
