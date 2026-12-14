from datetime import date
import ipaddress
import json
import logging
import re
import socket
from urllib.parse import quote, urlsplit
import xml.etree.ElementTree as ET
import zipfile

from django.conf import settings
import requests

from .notifications import _is_forbidden_ip, _PinnedIPAdapter

logger = logging.getLogger(__name__)
_ORIG_REQUESTS_GET = requests.get

_DOI_RE = re.compile(r"(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)?(10\.\d{4,9}/[^\s\"'<>\]\)]+)", re.IGNORECASE)
_ARXIV_NEW_RE = re.compile(r"\barXiv\s*:\s*(\d{4}\.\d{4,5}(?:v\d+)?)\b", re.IGNORECASE)
_ARXIV_OLD_RE = re.compile(r"\barXiv\s*:\s*([a-z\-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)\b", re.IGNORECASE)
_ARXIV_ANY_REF_RE = re.compile(
    r"(?:https?://(?:export\.)?arxiv\.org/(?:abs|pdf)/|10\.48550/arXiv\.|arXiv\s*:\s*)"
    r"((?:\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Za-z]{2})?/\d{7})(?:v\d+)?)(?:\.pdf)?\b",
    re.IGNORECASE,
)
_ARXIV_BARE_NEW_RE = re.compile(r"^(\d{4}\.\d{4,5})(?:v\d+)?$", re.IGNORECASE)
_ARXIV_BARE_OLD_RE = re.compile(r"^([a-z][a-z\-]*(?:\.[a-z]{2})?/\d{7})(?:v\d+)?$", re.IGNORECASE)
_PDF_DATE_RE = re.compile(r"^(?:D:)?(\d{4})(?:(\d{2})(?:(\d{2}))?)?")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_YEAR_CONTEXT_RE = re.compile(
    r"(?:©|\bcopyright\b|\bpublished\b|\baccepted\b|\breceived\b|\bpreprint\b|\bproceedings\b|\bconference\b)\D{0,24}((?:19|20)\d{2})\b",
    re.IGNORECASE,
)
_GENERIC_TITLE_RE = re.compile(
    r"^(?:untitled|document\d*|microsoft\s+(?:word|powerpoint|excel)\b.*|slide\s*\d+|presentation\d*|arxiv:\d+\.\d+.*)$",
    re.IGNORECASE,
)
_ARXIV_STAMP_RE = re.compile(
    r"^arXiv\s*:\s*(?:\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Za-z]{2})?/\d{7})(?:v\d+)?\s*(?:\[[^\]]+\])?(?:\s+\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})?.*$",
    re.IGNORECASE,
)
_SKIP_CANDIDATE_LINE_RE = re.compile(
    r"^(?:arxiv:|https?://|doi:|abstract\b|摘要\b|keywords?\b|关键词\b|index terms\b|page\s+\d+|©|\d+\s*$|preprint\b|under review\b|published\s+(?:as|in)\b|accepted\s+(?:at|in)\b|submitted\s+to\b|proceedings\s+of\b)",
    re.IGNORECASE,
)
_RUNNING_HEADER_OR_CITATION_RE = re.compile(
    r"(?:"
    r"^\s*(?:citation|to\s+cite\s+this\s+article|cite\s+this\s+article|how\s+to\s+cite)\s*[:：]"
    r"|\bvol(?:ume)?\.?\s*\d+\s*[,;.]?\s*no\.?\s*\d+\b"
    r"|\bpp\.?\s*\d+\s*[-–—]\s*\d+\b"
    r"|^\s*(?:available\s+online\s+at|contents\s+lists\s+available\s+at|journal\s+homepage\s*:|this\s+article\s+has\s+been\s+accepted|authorized\s+licensed\s+use|downloaded\s+on\s+|digital\s+object\s+identifier|manuscript\s+received|received\s+\d|accepted\s+\d|published\s+online|copyright\s*©?|issn\s*[:\s]|isbn\s*[:\s]|corresponding\s+author\s*[:：]|e-?mail\s*(?:address)?\s*[:：])"
    r"|^\s*第\s*\d+\s*卷(?:\s*第\s*\d+\s*期)?"
    r"|^\s*(?:ieee\s+transactions\s+on|acm\s+transactions\s+on|proceedings\s+of\s+the)\b.*(?:\b(?:19|20)\d{2}\b|\bvol\.?\s*\d+\b|\bpp\.?\s*\d+\b)"
    r"|^\s*[A-Z][A-Za-z&\s,.-]{3,60}\s+\d{1,4}\s*\((?:19|20)\d{2}\)\s*\d+\s*[-–—]\s*\d+\s*$"
    r"|^\s*page\s+\d+(?:\s+of\s+\d+)?\s*$"
    r"|^\s*\d+\s*/\s*\d+\s*$"
    r")",
    re.IGNORECASE,
)
_TITLE_URL_OR_DOI_RE = re.compile(r"(?:doi\.org/|https?://|10\.\d{4,9}/\S+)", re.IGNORECASE)
_TITLE_STOP_LINE_RE = re.compile(
    r"(?:doi\.org/|arxiv:|https?://|@|\babstract\b|\bkeywords?\b|\bindex\s+terms\b|\bpublished\s+in\b|\b1\.?\s+introduction\b|^\s*摘要\b|^\s*关键词\b)",
    re.IGNORECASE,
)
_AUTHOR_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_AUTHOR_NOISE_BLACKLIST = frozenset(
    {
        "lenovo",
        "camscanner",
        "admin",
        "administrator",
        "user",
        "pc",
        "windows",
        "win",
        "mac",
        "macos",
        "apple",
        "wps",
        "wpsoffice",
        "microsoft",
        "microsoftoffice",
        "msoffice",
        "office",
        "adobe",
        "adobeacrobat",
        "acrobat",
        "scanner",
        "scan",
        "hp",
        "dell",
        "asus",
        "acer",
        "huawei",
        "xiaomi",
        "thinkpad",
        "surface",
        "desktop",
        "laptop",
        "workstation",
        "guest",
        "default",
        "owner",
        "unknown",
        "anonymous",
        "none",
        "null",
        "na",
        "n/a",
        "latex",
        "tex",
        "pdftex",
        "xelatex",
        "lualatex",
        "writer",
        "libreoffice",
        "openoffice",
        "foxit",
        "sumatra",
        "chrome",
        "edge",
        "safari",
        "firefox",
        "printer",
        "ricoh",
        "canon",
        "epson",
        "brother",
        "xerox",
        "kyocera",
        "konica",
        "minolta",
        "fujitsu",
        "samsung",
        "root",
        "system",
        "creator",
        "author",
    }
)
_AUTHOR_HOSTNAME_RE = re.compile(
    r"^(?:desktop|laptop|win|user|pc|scan|admin|lenovo|hp|dell|asus|acer)[-_][a-z0-9_-]{3,}$", re.IGNORECASE
)
_ABSTRACT_HEAD_RE = re.compile(r"^(?:abstract|摘要)\s*(?:[:.\-—]|$)\s*(.*)$", re.IGNORECASE)
_ABSTRACT_END_RE = re.compile(
    r"^(?:keywords?|index\s+terms|关键词|1[\.\s]+introduction\b|i\.\s+introduction\b|1[\.\s]+引言\b|引言\b|ccs\s+concepts\b)",
    re.IGNORECASE,
)
_KEYWORDS_LINE_RE = re.compile(r"^(?:keywords?|index\s+terms|关键词)\s*[:.\-—]+\s*(.+)$", re.IGNORECASE)
_REF_SECTION_RE = re.compile(r"^(?:\d+\.?\s*)?(?:references|bibliography|参考文献)\s*$", re.IGNORECASE | re.MULTILINE)
_JATS_TAG_RE = re.compile(r"<[^>]+>")

_CORE_XML_MAX_BYTES = 1024 * 1024
_YAML_FRONTMATTER_MAX_CHARS = 8192
_YAML_FRONTMATTER_MAX_LINES = 100
_FORBIDDEN_ENRICHER_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
    }
)
_FORBIDDEN_ENRICHER_SUFFIXES = (".localhost", ".local", ".internal", ".localdomain")


class ExternalEnricherSSRFError(ValueError):
    """Raised when an external enricher URL fails SSRF safety checks."""


def _clean_text(value, *, max_len: int = 500) -> str:
    if value is None:
        return ""
    cleaned = str(value).replace("\x00", "")
    cleaned = cleaned.encode("utf-16", errors="surrogatepass").decode("utf-16", errors="ignore")
    cleaned = cleaned.encode("utf-8", errors="ignore").decode("utf-8")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_len]


def _is_placeholder_doi(doi: str) -> bool:
    low = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)", "", str(doi or "").strip(), flags=re.IGNORECASE)
    low = re.sub(r"\s+", "", low).rstrip(".,;:)]}>").casefold()
    if not low or not low.startswith("10.") or "/" not in low:
        return True
    if "0000-0" in low:
        return True
    prefix, _, suffix = low.partition("/")
    if prefix == "10.0000" or not suffix:
        return True
    if re.fullmatch(r"0+(?:[-._/]?0+)*", suffix):
        return True
    if suffix in {"xxxx", "0000", "doi", "placeholder", "template", "example", "test.doi", "xxxx.xxxx"}:
        return True
    if re.search(r"(?:^|[-._/])0{4,}(?:[-._/]0+)+$", suffix):
        return True
    return False


def normalize_doi_value(value) -> str:
    text = _clean_text(value, max_len=255)
    if not text:
        return ""
    text = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)", "", text, flags=re.IGNORECASE)
    text = text.rstrip(".,;:)]}>")
    norm = re.sub(r"\s+", "", text).casefold()
    if not norm or _is_placeholder_doi(norm):
        return ""
    return norm


def normalize_arxiv_id(value) -> str:
    text = _clean_text(value, max_len=160)
    if not text:
        return ""
    text = re.sub(r"^(?:https?://(?:export\.)?arxiv\.org/(?:abs|pdf)/)", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^(?:10\.48550/arXiv\.|arXiv\s*:\s*)", "", text, flags=re.IGNORECASE)
    text = text.strip().rstrip(".,;:)]}>")
    text = re.sub(r"\.pdf$", "", text, flags=re.IGNORECASE)
    text = re.split(r"[?#]", text, maxsplit=1)[0].strip()
    if not text:
        return ""
    m_new = _ARXIV_BARE_NEW_RE.match(text)
    if m_new:
        return m_new.group(1).lower()
    m_old = _ARXIV_BARE_OLD_RE.match(text)
    if m_old:
        return m_old.group(1).lower()
    return ""


def _clean_author_candidate(value, *, max_len: int = 500) -> str:
    if value is None:
        return ""
    raw_str = str(value)
    if "\ufffd" in raw_str:
        return ""
    cleaned = _clean_text(raw_str, max_len=max_len)
    if not cleaned or len(cleaned) <= 2 or "\ufffd" in cleaned:
        return ""
    if "@" in cleaned or _AUTHOR_EMAIL_RE.search(cleaned):
        return ""
    if re.match(r"^(?:https?://|www\.)", cleaned, re.IGNORECASE):
        return ""
    if re.fullmatch(r"[\d\s\-+().]+", cleaned):
        return ""
    if sum(1 for ch in cleaned if ch.isalpha() or ("\u4e00" <= ch <= "\u9fff")) < 2:
        return ""
    low = cleaned.casefold()
    compact = re.sub(r"[\s._-]+", "", low)
    stem = re.sub(r"[\s._-]*\d+$", "", low).strip()
    if low in _AUTHOR_NOISE_BLACKLIST or compact in _AUTHOR_NOISE_BLACKLIST or stem in _AUTHOR_NOISE_BLACKLIST:
        return ""
    if _AUTHOR_HOSTNAME_RE.match(low):
        return ""
    return cleaned


def _is_running_header_or_citation_line(line: str) -> bool:
    if not line:
        return False
    if _SKIP_CANDIDATE_LINE_RE.match(line) or _ARXIV_STAMP_RE.match(line):
        return True
    if _TITLE_URL_OR_DOI_RE.search(line):
        return True
    return bool(_RUNNING_HEADER_OR_CITATION_RE.search(line))


def _is_meaningful_title(title: str) -> bool:
    if not title or len(title) < 3:
        return False
    if _GENERIC_TITLE_RE.match(title):
        return False
    if _ARXIV_STAMP_RE.match(title):
        return False
    if _is_running_header_or_citation_line(title):
        return False
    if title.lower().endswith((".pdf", ".docx", ".pptx", ".xlsx", ".docm")):
        return False
    return True


def _parse_date_string(raw: str) -> tuple[str, int | None]:
    cleaned = _clean_text(raw, max_len=64)
    if not cleaned:
        return "", None
    iso_m = _ISO_DATE_RE.match(cleaned)
    if iso_m:
        y, m, d = int(iso_m.group(1)), int(iso_m.group(2)), int(iso_m.group(3))
        try:
            dt = date(y, m, d)
            if 1900 <= dt.year <= 2100:
                return dt.isoformat(), dt.year
        except ValueError:
            pass
    pdf_m = _PDF_DATE_RE.match(cleaned)
    if pdf_m:
        y = int(pdf_m.group(1))
        if not (1900 <= y <= 2100):
            return "", None
        m = int(pdf_m.group(2)) if pdf_m.group(2) else None
        d = int(pdf_m.group(3)) if pdf_m.group(3) else None
        if m and d:
            try:
                return date(y, m, d).isoformat(), y
            except ValueError:
                return "", y
        return "", y
    return "", None


def _extract_first_pages_text(reader, *, max_pages: int = 2, max_chars: int = 16_000) -> str:
    pages = getattr(reader, "pages", None) or []
    parts: list[str] = []
    total = 0
    for page in list(pages)[:max_pages]:
        try:
            text = (page.extract_text() or "").replace("\x00", "")
        except Exception:
            text = ""
        if not text:
            continue
        remaining = max_chars - total
        if remaining <= 0:
            break
        parts.append(text[:remaining])
        total += len(parts[-1])
    return "\n".join(parts)


def _strip_running_header_noise(raw_lines: list[str]) -> list[str]:
    cleaned_lines: list[str] = []
    for raw_line in raw_lines:
        line = _clean_text(raw_line, max_len=300)
        if not line:
            cleaned_lines.append("")
            continue
        if _ARXIV_STAMP_RE.match(line):
            continue
        if _RUNNING_HEADER_OR_CITATION_RE.search(line):
            continue
        cleaned_lines.append(line)
    return cleaned_lines


def _extract_multiline_title(lines: list[str]) -> str:
    title_parts: list[str] = []
    for line in lines[:30]:
        if not line:
            if title_parts:
                break
            continue
        if not title_parts:
            if len(line) < 6 or len(line) > 220:
                continue
            if _is_running_header_or_citation_line(line):
                continue
            if _DOI_RE.fullmatch(line):
                continue
            if sum(1 for ch in line if ch.isalpha() or ("\u4e00" <= ch <= "\u9fff")) < 6:
                continue
            title_parts.append(line)
            if len(line) > 120:
                break
        else:
            if len(title_parts) >= 3:
                break
            if _is_running_header_or_citation_line(line) or _TITLE_STOP_LINE_RE.search(line):
                break
            if len(line) > 160 or sum(1 for ch in line if ch.isalpha() or ("\u4e00" <= ch <= "\u9fff")) < 3:
                break
            # Stop if line looks like an author list (many commas or "and" between short capitalized names)
            if line.count(",") >= 2 and len(line) < 120:
                break
            candidate = " ".join([*title_parts, line])
            if len(candidate) > 255:
                break
            title_parts.append(line)
    joined = _clean_text(" ".join(title_parts), max_len=255)
    return joined if len(joined) >= 6 else ""


def _extract_abstract_and_keywords(lines: list[str]) -> tuple[str, str]:
    abstract_parts: list[str] = []
    keywords_val = ""
    in_abstract = False
    for line in lines[:120]:
        if not keywords_val:
            kw_m = _KEYWORDS_LINE_RE.match(line)
            if kw_m:
                keywords_val = _clean_text(kw_m.group(1), max_len=500)
                if in_abstract:
                    break
                continue
        if not in_abstract:
            abs_m = _ABSTRACT_HEAD_RE.match(line)
            if abs_m:
                in_abstract = True
                inline = _clean_text(abs_m.group(1), max_len=2000)
                if inline:
                    abstract_parts.append(inline)
                continue
        else:
            if not line:
                if abstract_parts:
                    break
                continue
            if _ABSTRACT_END_RE.match(line) or _SKIP_CANDIDATE_LINE_RE.match(line):
                break
            abstract_parts.append(line)
            if sum(len(p) for p in abstract_parts) >= 2000:
                break
    abstract = _clean_text(" ".join(abstract_parts), max_len=2000)
    return abstract, keywords_val


def extract_text_identifiers(text: str) -> dict:
    """Extract DOI, arXiv ID, candidate year, title, abstract, and keywords from leading document text."""
    result: dict = {}
    raw = str(text or "").replace("\x00", "")
    if not raw.strip():
        return result

    for doi_match in _DOI_RE.finditer(raw):
        doi = doi_match.group(1).rstrip(".,;:)]}>")
        if doi and len(doi) <= 255 and not _is_placeholder_doi(doi):
            result["doi"] = _clean_text(doi, max_len=255)
            break

    arxiv_match = _ARXIV_NEW_RE.search(raw) or _ARXIV_OLD_RE.search(raw) or _ARXIV_ANY_REF_RE.search(raw)
    if arxiv_match:
        norm_arxiv = normalize_arxiv_id(arxiv_match.group(1))
        if norm_arxiv:
            result["arxiv_id"] = norm_arxiv
            yymm_m = re.match(r"^(\d{2})(\d{2})\.", norm_arxiv)
            if yymm_m:
                yy = int(yymm_m.group(1))
                year_guess = 2000 + yy if yy <= 79 else 1900 + yy
                if 1991 <= year_guess <= 2100:
                    result["publication_year"] = year_guess

    if "publication_year" not in result:
        ctx_match = _YEAR_CONTEXT_RE.search(raw)
        if ctx_match:
            year_val = int(ctx_match.group(1))
            if 1900 <= year_val <= 2100:
                result["publication_year"] = year_val

    cleaned_lines = _strip_running_header_noise(raw.splitlines()[:140])
    candidate_title = _extract_multiline_title(cleaned_lines)
    if candidate_title:
        result["candidate_title"] = candidate_title

    abstract, keywords = _extract_abstract_and_keywords(cleaned_lines)
    if abstract:
        result["abstract"] = abstract
    if keywords:
        result["keywords"] = keywords

    return result


def extract_pdf_metadata(reader=None, *, text: str = "") -> dict:
    """Extract clean metadata suggestions from a PyPDF reader and/or leading page text."""
    meta: dict = {}
    docinfo = None
    if reader is not None:
        try:
            docinfo = getattr(reader, "metadata", None)
        except Exception:
            docinfo = None

    if docinfo is not None and hasattr(docinfo, "get"):
        raw_title = _clean_text(docinfo.get("/Title"), max_len=255)
        if _is_meaningful_title(raw_title):
            meta["title"] = raw_title
        raw_author = _clean_author_candidate(docinfo.get("/Author"), max_len=500)
        if raw_author:
            meta["authors"] = raw_author
        raw_subject = _clean_text(docinfo.get("/Subject"), max_len=1000)
        if raw_subject:
            meta["description"] = raw_subject
        raw_keywords = _clean_text(docinfo.get("/Keywords"), max_len=500)
        if raw_keywords:
            meta["keywords"] = raw_keywords
        doc_date, doc_year = _parse_date_string(docinfo.get("/CreationDate") or "")
        if doc_date:
            meta["document_date"] = doc_date
        if doc_year:
            meta["publication_year"] = doc_year

    lead_text = text or (_extract_first_pages_text(reader) if reader is not None else "")
    text_hints = extract_text_identifiers(lead_text)
    if "doi" in text_hints:
        meta["doi"] = text_hints["doi"]
    if "arxiv_id" in text_hints:
        meta["arxiv_id"] = text_hints["arxiv_id"]
    if "publication_year" in text_hints:
        # Prefer explicit paper/arXiv publication year over PDF CreationDate year
        meta["publication_year"] = text_hints["publication_year"]
    if "title" not in meta and "candidate_title" in text_hints:
        meta["title"] = text_hints["candidate_title"]
    if "description" not in meta and "abstract" in text_hints:
        meta["description"] = text_hints["abstract"]
    if "keywords" not in meta and "keywords" in text_hints:
        meta["keywords"] = text_hints["keywords"]
    if meta:
        meta["source"] = "pdf"
    return meta


def extract_reference_identifiers(
    full_text: str,
    *,
    own_doi: str = "",
    own_arxiv_id: str = "",
    max_items: int = 100,
) -> dict[str, list[str]]:
    """Extract normalized DOIs and arXiv IDs cited in a document's text/references."""
    raw = str(full_text or "").replace("\x00", "")
    if not raw.strip() or max_items <= 0:
        return {"dois": [], "arxiv_ids": []}

    cap = max(1, min(int(max_items), 100))
    scan_text = raw
    if len(raw) > 400_000:
        ref_matches = list(_REF_SECTION_RE.finditer(raw))
        if ref_matches:
            scan_text = raw[ref_matches[-1].start() :][:400_000]
        else:
            scan_text = raw[-400_000:]

    own_doi_norm = normalize_doi_value(own_doi)
    own_arxiv_norm = normalize_arxiv_id(own_arxiv_id)

    dois: list[str] = []
    seen_dois: set[str] = set()
    for m in _DOI_RE.finditer(scan_text):
        norm_d = normalize_doi_value(m.group(1))
        if not norm_d or norm_d == own_doi_norm or norm_d in seen_dois:
            continue
        seen_dois.add(norm_d)
        dois.append(norm_d)
        if len(dois) >= cap:
            break

    remaining_cap = max(0, cap - len(dois))
    arxiv_ids: list[str] = []
    seen_arxiv: set[str] = set()
    if remaining_cap > 0:
        for m in _ARXIV_ANY_REF_RE.finditer(scan_text):
            norm_a = normalize_arxiv_id(m.group(1))
            if not norm_a or norm_a == own_arxiv_norm or norm_a in seen_arxiv:
                continue
            seen_arxiv.add(norm_a)
            arxiv_ids.append(norm_a)
            if len(arxiv_ids) >= remaining_cap:
                break

    return {"dois": dois, "arxiv_ids": arxiv_ids}


def _strip_yaml_quotes(val: str) -> str:
    cleaned = val.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {'"', "'"}:
        return cleaned[1:-1].strip()
    return cleaned


def _parse_bounded_yaml_frontmatter(text: str) -> tuple[dict[str, object], str]:
    raw = str(text or "").lstrip("\ufeff")
    if not raw.startswith("---"):
        return {}, raw
    lines = raw[:_YAML_FRONTMATTER_MAX_CHARS].splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, raw
    end_idx = None
    for idx in range(1, min(len(lines), _YAML_FRONTMATTER_MAX_LINES + 1)):
        if lines[idx].strip() in {"---", "..."}:
            end_idx = idx
            break
    if end_idx is None:
        return {}, raw

    parsed: dict[str, object] = {}
    current_key: str | None = None
    current_list: list[str] | None = None
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current_key is not None and current_list is not None:
            item = _strip_yaml_quotes(stripped[2:])
            if item:
                current_list.append(item)
            continue
        if ":" not in line:
            continue
        key_part, val_part = line.split(":", 1)
        key = key_part.strip().lower()
        if not key or not re.fullmatch(r"[a-z0-9_.\-]+", key):
            continue
        val_clean = val_part.strip()
        current_key = key
        if val_clean == "":
            current_list = []
            parsed[key] = current_list
        elif val_clean.startswith("[") and val_clean.endswith("]"):
            inner = val_clean[1:-1]
            items = [_strip_yaml_quotes(p) for p in inner.split(",") if _strip_yaml_quotes(p)]
            parsed[key] = items
            current_list = None
        else:
            parsed[key] = _strip_yaml_quotes(val_clean)
            current_list = None
    body = "\n".join(lines[end_idx + 1 :])
    return parsed, body


def _apply_common_doc_metadata(target: dict, mapping: dict[str, object]) -> None:
    def _as_str(val, max_len: int = 500) -> str:
        if isinstance(val, list):
            return _clean_text(", ".join(str(x) for x in val if str(x).strip()), max_len=max_len)
        return _clean_text(val, max_len=max_len)

    if "title" in mapping and "title" not in target:
        t = _as_str(mapping["title"], max_len=255)
        if _is_meaningful_title(t):
            target["title"] = t

    author_raw = mapping.get("authors") or mapping.get("author")
    if author_raw and "authors" not in target:
        a = _as_str(author_raw, max_len=500)
        if a:
            target["authors"] = a

    desc_raw = mapping.get("description") or mapping.get("abstract") or mapping.get("summary")
    if desc_raw and "description" not in target:
        d = _as_str(desc_raw, max_len=2000)
        if d:
            target["description"] = d

    kw_raw = mapping.get("keywords") or mapping.get("tags")
    if kw_raw and "keywords" not in target:
        k = _as_str(kw_raw, max_len=500)
        if k:
            target["keywords"] = k

    doi_raw = mapping.get("doi")
    if doi_raw and "doi" not in target:
        nd = normalize_doi_value(doi_raw)
        if nd:
            target["doi"] = nd

    arxiv_raw = mapping.get("arxiv_id") or mapping.get("arxiv")
    if arxiv_raw and "arxiv_id" not in target:
        na = normalize_arxiv_id(arxiv_raw)
        if na:
            target["arxiv_id"] = na

    date_raw = mapping.get("document_date") or mapping.get("date") or mapping.get("created")
    if date_raw:
        doc_date, doc_year = _parse_date_string(str(date_raw))
        if doc_date and "document_date" not in target:
            target["document_date"] = doc_date
        if doc_year and "publication_year" not in target:
            target["publication_year"] = doc_year

    year_raw = mapping.get("publication_year") or mapping.get("year")
    if year_raw and "publication_year" not in target:
        try:
            y_val = int(str(year_raw).strip())
            if 1900 <= y_val <= 2100:
                target["publication_year"] = y_val
        except (TypeError, ValueError):
            pass


def extract_markdown_metadata(text: str) -> dict:
    """Deterministically extract bounded YAML frontmatter and heading/identifier hints from Markdown."""
    raw = str(text or "").replace("\x00", "")
    if not raw.strip():
        return {}
    meta: dict = {}
    frontmatter, body = _parse_bounded_yaml_frontmatter(raw[:32_000])
    if frontmatter:
        _apply_common_doc_metadata(meta, frontmatter)

    if "title" not in meta:
        in_fence = False
        for line in body.splitlines()[:80]:
            stripped = line.strip()
            if stripped.startswith("```") or stripped.startswith("~~~"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            if stripped.startswith("# "):
                heading = _clean_text(stripped[2:].rstrip("#").strip(), max_len=255)
                if _is_meaningful_title(heading):
                    meta["title"] = heading
                    break

    hints = extract_text_identifiers(body[:16_000])
    if "doi" not in meta and "doi" in hints:
        meta["doi"] = hints["doi"]
    if "arxiv_id" not in meta and "arxiv_id" in hints:
        meta["arxiv_id"] = hints["arxiv_id"]
    if "publication_year" not in meta and "publication_year" in hints:
        meta["publication_year"] = hints["publication_year"]
    if "description" not in meta and "abstract" in hints:
        meta["description"] = hints["abstract"]
    if "keywords" not in meta and "keywords" in hints:
        meta["keywords"] = hints["keywords"]

    if meta:
        meta["source"] = "markdown"
    return meta


def extract_ipynb_metadata(raw_json_or_dict, *, max_bytes: int = 2 * 1024 * 1024) -> dict:
    """Extract bounded metadata from a Jupyter Notebook (.ipynb) dict or JSON string/bytes."""
    data = None
    if isinstance(raw_json_or_dict, dict):
        data = raw_json_or_dict
    else:
        if isinstance(raw_json_or_dict, (bytes, bytearray)):
            if len(raw_json_or_dict) > max_bytes:
                return {}
            raw_text = bytes(raw_json_or_dict).decode("utf-8", errors="replace")
        else:
            raw_text = str(raw_json_or_dict or "")
            if len(raw_text.encode("utf-8", errors="ignore")) > max_bytes:
                return {}
        if not raw_text.strip():
            return {}
        try:
            data = json.loads(raw_text)
        except Exception:
            return {}

    if not isinstance(data, dict):
        return {}

    meta: dict = {}
    nb_meta = data.get("metadata")
    if isinstance(nb_meta, dict):
        _apply_common_doc_metadata(meta, nb_meta)
        authors_list = nb_meta.get("authors")
        if "authors" not in meta and isinstance(authors_list, list):
            names = []
            for item in authors_list:
                if isinstance(item, dict) and item.get("name"):
                    names.append(str(item["name"]).strip())
                elif isinstance(item, str) and item.strip():
                    names.append(item.strip())
            if names:
                meta["authors"] = _clean_text(", ".join(names), max_len=500)

    cells = data.get("cells")
    if isinstance(cells, list):
        for cell in cells[:10]:
            if not isinstance(cell, dict):
                continue
            if str(cell.get("cell_type") or "").strip().lower() != "markdown":
                continue
            src = cell.get("source")
            if isinstance(src, list):
                md_text = "".join(str(x) for x in src)
            else:
                md_text = str(src or "")
            if not md_text.strip():
                continue
            md_meta = extract_markdown_metadata(md_text[:16_000])
            for key in (
                "title",
                "authors",
                "description",
                "keywords",
                "doi",
                "arxiv_id",
                "document_date",
                "publication_year",
            ):
                if key not in meta and key in md_meta:
                    meta[key] = md_meta[key]
            break

    if meta:
        meta["source"] = "ipynb"
    return meta


def extract_ooxml_metadata(path) -> dict:
    """Safely extract OOXML docProps/core.xml properties into suggested_metadata."""
    meta: dict = {}
    try:
        with zipfile.ZipFile(path, "r") as archive:
            if "docProps/core.xml" not in archive.namelist():
                return {}
            info = archive.getinfo("docProps/core.xml")
            if getattr(info, "flag_bits", 0) & 0x01:
                return {}
            if int(info.file_size or 0) > _CORE_XML_MAX_BYTES:
                return {}
            with archive.open(info, "r") as fh:
                raw = fh.read(_CORE_XML_MAX_BYTES + 1)
            if len(raw) > _CORE_XML_MAX_BYTES:
                return {}
    except Exception:
        return {}

    lowered = raw.decode("utf-8", errors="ignore").lower()
    if "<!doctype" in lowered or "<!entity" in lowered:
        return {}

    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return {}

    def _find_local(local_name: str) -> str:
        for elem in root.iter():
            tag = elem.tag
            name = tag.split("}", 1)[1] if "}" in tag else tag
            if name == local_name and elem.text:
                return elem.text
        return ""

    title = _clean_text(_find_local("title"), max_len=255)
    if _is_meaningful_title(title):
        meta["title"] = title
    creator = _clean_author_candidate(_find_local("creator"), max_len=500)
    if creator:
        meta["authors"] = creator
    subject = _clean_text(_find_local("subject") or _find_local("description"), max_len=1000)
    if subject:
        meta["description"] = subject
    keywords = _clean_text(_find_local("keywords"), max_len=500)
    if keywords:
        meta["keywords"] = keywords
    created_raw = _find_local("created") or _find_local("modified")
    doc_date, doc_year = _parse_date_string(created_raw)
    if doc_date:
        meta["document_date"] = doc_date
    if doc_year:
        meta["publication_year"] = doc_year
    if meta:
        meta["source"] = "ooxml"
    return meta


def _resolve_and_pin_enricher_url(raw_url: str) -> tuple[str, int, object]:
    cleaned = _clean_text(raw_url, max_len=1000)
    if not cleaned:
        raise ExternalEnricherSSRFError("Empty enricher URL.")
    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme != "https":
        raise ExternalEnricherSSRFError("External enricher requires HTTPS.")
    if parsed.username is not None or parsed.password is not None:
        raise ExternalEnricherSSRFError("URL credentials are forbidden.")

    try:
        port = parsed.port or 443
    except ValueError as exc:
        raise ExternalEnricherSSRFError("Invalid URL port.") from exc
    if port <= 0 or port > 65535:
        raise ExternalEnricherSSRFError("Invalid URL port.")

    hostname = (parsed.hostname or "").strip().rstrip(".").lower()
    if not hostname or "." not in hostname:
        raise ExternalEnricherSSRFError("Invalid hostname.")
    if hostname in _FORBIDDEN_ENRICHER_HOSTNAMES or hostname.endswith(_FORBIDDEN_ENRICHER_SUFFIXES):
        raise ExternalEnricherSSRFError("Forbidden internal hostname.")

    raw_allowed = getattr(
        settings, "EXTERNAL_METADATA_ENRICHER_ALLOWED_HOSTS", ("api.crossref.org", "export.arxiv.org")
    )
    allowed_hosts = tuple(str(h).strip().rstrip(".").lower() for h in (raw_allowed or ()) if str(h).strip())
    if not allowed_hosts or hostname not in allowed_hosts:
        raise ExternalEnricherSSRFError("Hostname is not in EXTERNAL_METADATA_ENRICHER_ALLOWED_HOSTS.")

    try:
        ip_literal = ipaddress.ip_address(hostname.strip("[]"))
    except ValueError:
        ip_literal = None
    if ip_literal is not None:
        if _is_forbidden_ip(ip_literal):
            raise ExternalEnricherSSRFError("Forbidden IP address.")
        return str(ip_literal), port, parsed

    try:
        addr_infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ExternalEnricherSSRFError(f"DNS lookup failed for {hostname}") from exc

    resolved_ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for _, _, _, _, sockaddr in addr_infos:
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        resolved_ips.append(ip_obj)

    if not resolved_ips:
        raise ExternalEnricherSSRFError("DNS lookup returned no usable IP addresses.")
    for ip_obj in resolved_ips:
        if _is_forbidden_ip(ip_obj):
            raise ExternalEnricherSSRFError("DNS resolved to forbidden non-global IP address.")
    return str(resolved_ips[0]), port, parsed


def _fetch_external_bytes(url: str) -> bytes:
    pinned_ip, _port, parsed = _resolve_and_pin_enricher_url(url)
    timeout = max(1, min(30, int(getattr(settings, "EXTERNAL_METADATA_ENRICHER_TIMEOUT", 5))))
    max_bytes = max(4096, min(2 * 1024 * 1024, int(getattr(settings, "EXTERNAL_METADATA_ENRICHER_MAX_BYTES", 262144))))
    original_hostname = (parsed.hostname or "").strip().rstrip(".")
    headers = {
        "Host": parsed.netloc,
        "User-Agent": "TeamInfo-MetadataEnricher/1.0 (https://localhost; mailto:admin@localhost)",
        "Accept": "application/json, application/atom+xml, application/xml;q=0.9",
    }

    if requests.get is not _ORIG_REQUESTS_GET:
        resp = requests.get(url, headers=headers, timeout=timeout, allow_redirects=False, stream=True)
        try:
            status_code = getattr(resp, "status_code", 200)
            if isinstance(status_code, int) and 300 <= status_code < 400:
                raise ExternalEnricherSSRFError("Redirects are forbidden.")
            resp.raise_for_status()
            if hasattr(resp, "iter_content"):
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_content(chunk_size=16384):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError("External enricher response exceeded max byte limit.")
                    chunks.append(chunk)
                if chunks:
                    return b"".join(chunks)
            raw_content = getattr(resp, "content", b"") or b""
            if len(raw_content) > max_bytes:
                raise ValueError("External enricher response exceeded max byte limit.")
            return raw_content
        finally:
            if hasattr(resp, "close"):
                resp.close()

    with requests.Session() as session:
        session.trust_env = False
        adapter = _PinnedIPAdapter(pinned_ip=pinned_ip, original_hostname=original_hostname)
        session.mount("https://", adapter)
        with session.get(
            url,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
            stream=True,
        ) as resp:
            if isinstance(getattr(resp, "status_code", None), int) and 300 <= resp.status_code < 400:
                raise ExternalEnricherSSRFError("Redirects are forbidden.")
            resp.raise_for_status()
            chunks = []
            total = 0
            for chunk in resp.iter_content(chunk_size=16384):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("External enricher response exceeded max byte limit.")
                chunks.append(chunk)
            return b"".join(chunks)


def _normalize_external_url(raw_url) -> str:
    text = _clean_text(raw_url, max_len=500)
    if not text:
        return ""
    parts = urlsplit(text)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    return text


def _parse_crossref_json(raw_bytes: bytes, *, doi: str) -> dict:
    from .journal_rankings import normalize_issn

    payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    msg = payload.get("message") if isinstance(payload, dict) else None
    if not isinstance(msg, dict):
        return {}
    out: dict = {}
    titles = msg.get("title")
    if isinstance(titles, list) and titles:
        t = _clean_text(titles[0], max_len=255)
        if _is_meaningful_title(t):
            out["title"] = t
    authors_raw = msg.get("author")
    if isinstance(authors_raw, list):
        names: list[str] = []
        for item in authors_raw[:40]:
            if not isinstance(item, dict):
                continue
            given = _clean_text(item.get("given") or "", max_len=80)
            family = _clean_text(item.get("family") or "", max_len=80)
            full = f"{given} {family}".strip() if given or family else _clean_text(item.get("name") or "", max_len=120)
            if full:
                names.append(full)
        if names:
            out["authors"] = _clean_text(", ".join(names), max_len=1000)
    for date_key in ("published-print", "published-online", "issued", "created"):
        part = msg.get(date_key)
        if isinstance(part, dict) and isinstance(part.get("date-parts"), list) and part["date-parts"]:
            dp = part["date-parts"][0]
            if isinstance(dp, list) and dp:
                try:
                    year_val = int(dp[0])
                except (TypeError, ValueError):
                    year_val = None
                if year_val and 1900 <= year_val <= 2100:
                    out["publication_year"] = year_val
                    if len(dp) >= 2:
                        try:
                            month_val = int(dp[1])
                        except (TypeError, ValueError):
                            month_val = None
                        if month_val and 1 <= month_val <= 12:
                            out["publication_month"] = month_val
                            if len(dp) >= 3:
                                try:
                                    day_val = int(dp[2])
                                    out["publication_date"] = date(year_val, month_val, day_val).isoformat()
                                except (TypeError, ValueError):
                                    pass
                    break
    abstract_raw = msg.get("abstract")
    if isinstance(abstract_raw, str) and abstract_raw.strip():
        cleaned_abs = _clean_text(_JATS_TAG_RE.sub(" ", abstract_raw), max_len=2000)
        if cleaned_abs:
            out["description"] = cleaned_abs
            out["abstract"] = cleaned_abs
    containers = msg.get("container-title")
    if isinstance(containers, list) and containers:
        jname = _clean_text(containers[0], max_len=255)
        if jname:
            out["journal_name"] = jname
    issn_candidates = msg.get("ISSN")
    if isinstance(issn_candidates, list):
        for raw_issn in issn_candidates:
            norm_issn = normalize_issn(str(raw_issn or ""))
            if norm_issn:
                out["issn"] = norm_issn[:32]
                break
    volume = _clean_text(msg.get("volume"), max_len=80)
    if volume:
        out["volume"] = volume
    issue_raw = msg.get("issue")
    if not issue_raw and isinstance(msg.get("journal-issue"), dict):
        issue_raw = msg["journal-issue"].get("issue")
    issue = _clean_text(issue_raw, max_len=80)
    if issue:
        out["issue"] = issue
    pages = _clean_text(msg.get("page"), max_len=120)
    if pages:
        out["pages"] = pages
    resolved_doi = normalize_doi_value(msg.get("DOI") or doi)
    if resolved_doi:
        out["doi"] = resolved_doi
    ext_url = _normalize_external_url(msg.get("URL"))
    if not ext_url and resolved_doi:
        ext_url = f"https://doi.org/{resolved_doi}"[:500]
    if ext_url:
        out["url"] = ext_url
    if out:
        out["source"] = "crossref"
    return out


def _parse_arxiv_atom_xml(raw_bytes: bytes, *, arxiv_id: str) -> dict:
    decoded = raw_bytes.decode("utf-8", errors="replace")
    lowered = decoded.lower()
    if "<!doctype" in lowered or "<!entity" in lowered:
        raise ValueError("Forbidden XML DOCTYPE/ENTITY declaration in arXiv response.")
    try:
        from defusedxml import ElementTree as SafeET

        root = SafeET.fromstring(raw_bytes)
    except ImportError:
        root = ET.fromstring(raw_bytes)

    atom_ns = "{http://www.w3.org/2005/Atom}"
    arxiv_ns = "{http://arxiv.org/schemas/atom}"
    entry = root.find(f"{atom_ns}entry")
    if entry is None:
        entry = root.find("entry")
    if entry is None:
        return {}

    def _find_text(parent, local_name: str, ns: str = atom_ns) -> str:
        node = parent.find(f"{ns}{local_name}")
        if node is None:
            node = parent.find(local_name)
        return (node.text or "") if node is not None and node.text else ""

    out: dict = {}
    title = _clean_text(_find_text(entry, "title"), max_len=255)
    if _is_meaningful_title(title):
        out["title"] = title
    summary = _clean_text(_find_text(entry, "summary"), max_len=2000)
    if summary:
        out["description"] = summary
        out["abstract"] = summary
    authors: list[str] = []
    for author_el in [*entry.findall(f"{atom_ns}author"), *entry.findall("author")][:40]:
        name = _clean_text(_find_text(author_el, "name"), max_len=120)
        if name:
            authors.append(name)
    if authors:
        out["authors"] = _clean_text(", ".join(authors), max_len=1000)
    published = _find_text(entry, "published") or _find_text(entry, "updated")
    doc_date, doc_year = _parse_date_string(published)
    if doc_date:
        out["document_date"] = doc_date
        out["publication_date"] = doc_date
        try:
            month_val = int(doc_date[5:7])
        except (TypeError, ValueError):
            month_val = None
        if month_val and 1 <= month_val <= 12:
            out["publication_month"] = month_val
    if doc_year:
        out["publication_year"] = doc_year
    journal_ref = _clean_text(_find_text(entry, "journal_ref", ns=arxiv_ns), max_len=255)
    if journal_ref:
        out["journal_name"] = journal_ref
    doi_text = normalize_doi_value(_find_text(entry, "doi", ns=arxiv_ns))
    if doi_text:
        out["doi"] = doi_text
    raw_id = _find_text(entry, "id")
    norm_arxiv = normalize_arxiv_id(raw_id or arxiv_id)
    if norm_arxiv:
        out["arxiv_id"] = norm_arxiv
        out["url"] = f"https://arxiv.org/abs/{norm_arxiv}"[:500]
    else:
        ext_url = _normalize_external_url(raw_id)
        if ext_url:
            out["url"] = ext_url
    if out:
        out["source"] = "arxiv"
    return out


def enrich_metadata_from_external(*, doi: str = "", arxiv_id: str = "") -> dict:
    """Opt-in external Crossref/arXiv metadata enricher with strict SSRF, timeout, and size guards."""
    if not bool(getattr(settings, "ENABLE_EXTERNAL_METADATA_ENRICHER", False)):
        return {}

    norm_doi = normalize_doi_value(doi)
    norm_arxiv = normalize_arxiv_id(arxiv_id)
    if not norm_doi and not norm_arxiv:
        return {}

    if norm_doi:
        url = f"https://api.crossref.org/works/{quote(norm_doi, safe='/')}"
        try:
            raw = _fetch_external_bytes(url)
            enriched = _parse_crossref_json(raw, doi=norm_doi)
            if enriched:
                if norm_arxiv and "arxiv_id" not in enriched:
                    enriched["arxiv_id"] = norm_arxiv
                return enriched
        except Exception as exc:
            logger.warning("metadata_enricher.crossref_failed doi=%s err=%s", norm_doi[:120], type(exc).__name__)

    if norm_arxiv:
        url = f"https://export.arxiv.org/api/query?id_list={quote(norm_arxiv, safe='/')}"
        try:
            raw = _fetch_external_bytes(url)
            return _parse_arxiv_atom_xml(raw, arxiv_id=norm_arxiv)
        except Exception as exc:
            logger.warning("metadata_enricher.arxiv_failed arxiv_id=%s err=%s", norm_arxiv[:64], type(exc).__name__)

    return {}


def merge_suggested_metadata(base_meta: dict | None, enriched_meta: dict | None) -> dict:
    merged = dict(base_meta) if isinstance(base_meta, dict) else {}
    if not isinstance(enriched_meta, dict) or not enriched_meta:
        return merged
    normalized_enriched = dict(enriched_meta)
    if normalized_enriched.get("abstract") and not normalized_enriched.get("description"):
        normalized_enriched["description"] = normalized_enriched["abstract"]
    if normalized_enriched.get("description") and not normalized_enriched.get("abstract"):
        normalized_enriched["abstract"] = normalized_enriched["description"]
    for key in (
        "title",
        "authors",
        "description",
        "abstract",
        "keywords",
        "doi",
        "arxiv_id",
        "publication_year",
        "publication_month",
        "publication_date",
        "document_date",
        "journal_name",
        "issn",
        "volume",
        "issue",
        "pages",
        "url",
    ):
        val = normalized_enriched.get(key)
        if not val:
            continue
        if not merged.get(key):
            merged[key] = val
    if normalized_enriched.get("source"):
        merged["enriched_source"] = normalized_enriched["source"]
        if not merged.get("source"):
            merged["source"] = normalized_enriched["source"]
    return merged


def _match_journal_by_issn_or_name(*, issn: str, journal_name: str):
    from ..models import Journal
    from .bibliography import match_active_journal
    from .journal_rankings import _issn_lookup_key, normalize_issn

    norm_issn = normalize_issn(issn or "")
    issn_key = _issn_lookup_key(norm_issn)
    matched = None
    if issn_key:
        for j in Journal.objects.filter(is_active=True).exclude(issn="").only("id", "name", "issn", "is_active"):
            if _issn_lookup_key(j.issn) == issn_key:
                matched = j
                break
    if matched is None and (journal_name or "").strip():
        matched = match_active_journal(journal_name, issn=norm_issn)
    return matched, norm_issn


def enrich_material_from_external(
    material,
    *,
    actor,
    enriched: dict | None = None,
    record_audit: bool = True,
) -> dict:
    """Fill blank Material / PublicationMetadata fields from Crossref/arXiv data and auto-link Journal."""
    from django.db import transaction
    from django.utils import timezone
    from django.utils.dateparse import parse_date

    from ..models import AuditLog, Material, PublicationMetadata
    from .bibliography import extract_publication_arxiv_id
    from .journal_rankings import normalize_issn

    if material is None:
        return {"enriched": False, "updated_fields": [], "journal_linked": False, "journal_id": None, "source": ""}

    if enriched is None:
        pub_obj = getattr(material, "publication", None)
        cur_ver = getattr(material, "current_version", None)
        sugg_raw = getattr(cur_ver, "suggested_metadata", None) if cur_ver else None
        req_doi = normalize_doi_value(
            (pub_obj.doi if pub_obj else "") or (sugg_raw.get("doi", "") if isinstance(sugg_raw, dict) else "")
        )
        req_arxiv = extract_publication_arxiv_id(
            url=pub_obj.url if pub_obj else "",
            doi=pub_obj.doi if pub_obj else "",
            bibtex_raw=pub_obj.bibtex_raw if pub_obj else "",
            extra_metadata=getattr(material, "extra_metadata", None),
            suggested_metadata=sugg_raw,
        )
        enriched = enrich_metadata_from_external(doi=req_doi, arxiv_id=req_arxiv)

    if not isinstance(enriched, dict) or not enriched:
        return {"enriched": False, "updated_fields": [], "journal_linked": False, "journal_id": None, "source": ""}

    updated_fields: list[str] = []
    journal_linked = False
    linked_journal_id = None
    source_name = _clean_text(enriched.get("source") or "", max_len=64)

    with transaction.atomic():
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder", "publication", "current_version")
            .defer("current_version__extracted_text")
            .filter(pk=material.pk, deleted_at__isnull=True)
            .first()
        )
        if locked is None:
            return {"enriched": False, "updated_fields": [], "journal_linked": False, "journal_id": None, "source": ""}

        mat_fields: set[str] = set()
        if not (locked.title or "").strip():
            cand_title = _clean_text(enriched.get("title"), max_len=255)
            if _is_meaningful_title(cand_title):
                locked.title = cand_title
                mat_fields.add("title")
                updated_fields.append("title")

        cand_desc = _clean_text(enriched.get("abstract") or enriched.get("description") or "", max_len=2000)
        if cand_desc and not (locked.description or "").strip():
            locked.description = cand_desc
            mat_fields.add("description")
            updated_fields.append("description")

        extra = dict(locked.extra_metadata) if isinstance(locked.extra_metadata, dict) else {}
        extra_changed = False
        norm_issn = normalize_issn(str(enriched.get("issn") or ""))
        if norm_issn and not str(extra.get("issn") or "").strip():
            extra["issn"] = norm_issn[:32]
            extra_changed = True
            updated_fields.append("issn")
        norm_arxiv = normalize_arxiv_id(enriched.get("arxiv_id") or "")
        if norm_arxiv and not str(extra.get("arxiv_id") or "").strip():
            extra["arxiv_id"] = norm_arxiv[:64]
            extra_changed = True
            updated_fields.append("arxiv_id")
        if extra_changed:
            locked.extra_metadata = extra
            mat_fields.add("extra_metadata")

        pub = getattr(locked, "publication", None)
        if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
            is_new_pub = pub is None
            if pub is None:
                pub = PublicationMetadata(material=locked)
            pub_changed = False

            cand_authors = _clean_text(enriched.get("authors") or "", max_len=1000)
            if cand_authors and not (pub.authors or "").strip():
                pub.authors = cand_authors
                pub_changed = True
                updated_fields.append("authors")

            raw_year = enriched.get("publication_year")
            if raw_year is not None and not pub.publication_year:
                try:
                    year_int = int(raw_year)
                except (TypeError, ValueError):
                    year_int = None
                if year_int and 1500 <= year_int <= 2200:
                    pub.publication_year = year_int
                    pub_changed = True
                    updated_fields.append("publication_year")

            raw_month = enriched.get("publication_month")
            if raw_month is not None and not pub.publication_month:
                try:
                    month_int = int(raw_month)
                except (TypeError, ValueError):
                    month_int = None
                if month_int and 1 <= month_int <= 12:
                    pub.publication_month = month_int
                    pub_changed = True
                    updated_fields.append("publication_month")

            raw_pdate = _clean_text(enriched.get("publication_date") or "", max_len=32)
            if raw_pdate and pub.publication_date is None:
                parsed_pdate = parse_date(raw_pdate[:10])
                if parsed_pdate is not None:
                    pub.publication_date = parsed_pdate
                    pub_changed = True
                    updated_fields.append("publication_date")
                    if not pub.publication_year:
                        pub.publication_year = parsed_pdate.year
                        updated_fields.append("publication_year")
                    if not pub.publication_month:
                        pub.publication_month = parsed_pdate.month
                        updated_fields.append("publication_month")

            cand_journal = _clean_text(enriched.get("journal_name") or "", max_len=255)
            if cand_journal and not (pub.journal_name or "").strip():
                pub.journal_name = cand_journal
                pub_changed = True
                updated_fields.append("journal_name")

            cand_vol = _clean_text(enriched.get("volume") or "", max_len=80)
            if cand_vol and not (pub.volume or "").strip():
                pub.volume = cand_vol
                pub_changed = True
                updated_fields.append("volume")

            cand_issue = _clean_text(enriched.get("issue") or "", max_len=80)
            if cand_issue and not (pub.issue or "").strip():
                pub.issue = cand_issue
                pub_changed = True
                updated_fields.append("issue")

            cand_pages = _clean_text(enriched.get("pages") or "", max_len=120)
            if cand_pages and not (pub.pages or "").strip():
                pub.pages = cand_pages
                pub_changed = True
                updated_fields.append("pages")

            cand_doi = normalize_doi_value(enriched.get("doi") or "")
            if cand_doi and not (pub.doi or "").strip():
                pub.doi = cand_doi[:255]
                pub_changed = True
                updated_fields.append("doi")

            cand_url = _normalize_external_url(enriched.get("url"))
            if not cand_url and cand_doi:
                cand_url = f"https://doi.org/{cand_doi}"[:500]
            if not cand_url and norm_arxiv:
                cand_url = f"https://arxiv.org/abs/{norm_arxiv}"[:500]
            if cand_url and not (pub.url or "").strip():
                pub.url = cand_url[:500]
                pub_changed = True
                updated_fields.append("url")

            if pub.journal_id is None and (norm_issn or cand_journal or (pub.journal_name or "").strip()):
                lookup_jname = cand_journal or (pub.journal_name or "").strip()
                matched_journal, clean_issn = _match_journal_by_issn_or_name(
                    issn=norm_issn,
                    journal_name=lookup_jname,
                )
                if matched_journal is not None:
                    pub.journal = matched_journal
                    pub_changed = True
                    journal_linked = True
                    linked_journal_id = matched_journal.pk
                    updated_fields.append("journal")
                    if not (pub.journal_name or "").strip():
                        pub.journal_name = matched_journal.name[:255]
                        updated_fields.append("journal_name")
                    if clean_issn and not (matched_journal.issn or "").strip():
                        matched_journal.issn = clean_issn[:32]
                        matched_journal.save(update_fields=["issn"])

            if pub_changed and (not is_new_pub or updated_fields):
                pub.save()
                if "updated_at" not in mat_fields:
                    mat_fields.add("updated_at")

        if mat_fields:
            mat_fields.add("updated_at")
            locked.save(update_fields=sorted(mat_fields))

        dedup_fields = list(dict.fromkeys(updated_fields))
        if record_audit and actor is not None and dedup_fields:
            AuditLog.objects.create(
                actor=actor,
                action="material.metadata.enrich",
                object_type="Material",
                object_id=str(locked.pk),
                details={
                    "source": source_name or "external",
                    "updated_fields": dedup_fields,
                    "journal_linked": journal_linked,
                    "journal_id": linked_journal_id,
                    "timestamp": timezone.now().isoformat(),
                },
            )

        return {
            "enriched": bool(dedup_fields),
            "updated_fields": dedup_fields,
            "journal_linked": journal_linked,
            "journal_id": linked_journal_id,
            "source": source_name,
        }
