from datetime import date
import logging
import re
import xml.etree.ElementTree as ET
import zipfile

logger = logging.getLogger(__name__)

_DOI_RE = re.compile(r"(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)?(10\.\d{4,9}/[^\s\"'<>\]\)]+)", re.IGNORECASE)
_ARXIV_NEW_RE = re.compile(r"\barXiv\s*:\s*(\d{4}\.\d{4,5}(?:v\d+)?)\b", re.IGNORECASE)
_ARXIV_OLD_RE = re.compile(r"\barXiv\s*:\s*([a-z\-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)\b", re.IGNORECASE)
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
_SKIP_CANDIDATE_LINE_RE = re.compile(
    r"^(?:arxiv:|https?://|doi:|abstract\b|keywords?\b|index terms\b|page\s+\d+|©|\d+\s*$)",
    re.IGNORECASE,
)

_CORE_XML_MAX_BYTES = 1024 * 1024


def _clean_text(value, *, max_len: int = 500) -> str:
    if value is None:
        return ""
    cleaned = str(value).replace("\x00", "")
    cleaned = cleaned.encode("utf-16", errors="surrogatepass").decode("utf-16", errors="ignore")
    cleaned = cleaned.encode("utf-8", errors="ignore").decode("utf-8")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_len]


def _is_meaningful_title(title: str) -> bool:
    if not title or len(title) < 3:
        return False
    if _GENERIC_TITLE_RE.match(title):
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


def extract_text_identifiers(text: str) -> dict:
    """Extract DOI, arXiv ID, candidate year, and candidate title from leading document text."""
    result: dict = {}
    raw = str(text or "").replace("\x00", "")
    if not raw.strip():
        return result

    doi_match = _DOI_RE.search(raw)
    if doi_match:
        doi = doi_match.group(1).rstrip(".,;:)]}>")
        if doi and len(doi) <= 255:
            result["doi"] = _clean_text(doi, max_len=255)

    arxiv_match = _ARXIV_NEW_RE.search(raw) or _ARXIV_OLD_RE.search(raw)
    if arxiv_match:
        arxiv_id = arxiv_match.group(1).rstrip(".,;:)]}>")
        if arxiv_id:
            result["arxiv_id"] = _clean_text(arxiv_id, max_len=64)
            yymm_m = re.match(r"^(\d{2})(\d{2})\.", arxiv_id)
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

    for raw_line in raw.splitlines()[:25]:
        line = _clean_text(raw_line, max_len=255)
        if len(line) < 10 or len(line) > 220:
            continue
        if _SKIP_CANDIDATE_LINE_RE.match(line):
            continue
        if _DOI_RE.fullmatch(line):
            continue
        if sum(1 for ch in line if ch.isalpha() or ("\u4e00" <= ch <= "\u9fff")) < 6:
            continue
        result["candidate_title"] = line
        break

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
        raw_author = _clean_text(docinfo.get("/Author"), max_len=500)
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
    if meta:
        meta["source"] = "pdf"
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
    creator = _clean_text(_find_local("creator"), max_len=500)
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
