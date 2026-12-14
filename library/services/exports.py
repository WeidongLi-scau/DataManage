"""Permission-filtered publication exports; generated entirely from current metadata."""

import contextlib
import csv
import io
import json
from pathlib import Path
import re
import tempfile
import unicodedata
import uuid
import zipfile
import zlib

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models.functions import Lower
from django.http import Http404, HttpResponse
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from ..models import (
    ArchiveGroup,
    AuditLog,
    CollectionItem,
    Folder,
    GroupMembership,
    Material,
    MaterialAnnotation,
    MaterialCategory,
    PublicationMetadata,
)
from ..permissions import (
    _UNSET,
    accessible_collections,
    accessible_materials,
    can_edit_material,
    is_restricted_security_role,
    is_unrestricted_staff,
    managed_group_id_set,
    visible_group_id_set,
    visible_material_groups,
)
from .bibliography import build_active_journal_lookup, decode_bib_bytes, match_active_journal, parse_author_list
from .folders import descendants, visible_folders
from .validation import MAX_DB_INT32, parse_ascii_int, parse_safe_date, strip_nul
from .watermark import EncryptedPdfWatermarkError, apply_pdf_watermark_to_file, is_watermark_required_for_material

PRECOMPRESSED_ZIP_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
        ".zip",
        ".docx",
        ".xlsx",
        ".pptx",
        ".7z",
        ".rar",
        ".gz",
        ".bz2",
        ".xz",
        ".tgz",
        ".mp4",
        ".mp3",
        ".webm",
        ".ogg",
    }
)


def _zip_compress_type(ext: str) -> int:
    return zipfile.ZIP_STORED if (ext or "").lower() in PRECOMPRESSED_ZIP_EXTENSIONS else zipfile.ZIP_DEFLATED


def _format_skipped_readme(skipped_files: list[dict]) -> str:
    lines = [
        "部分加密 PDF 文件未能加入压缩包（原因：高密/机密组要求动态嵌入水印，但加密 PDF 无法在未提供密码的情况下写入水印）。",
        "",
        "已跳过文件列表：",
    ]
    for entry in skipped_files:
        name = entry.get("original_name") or entry.get("archive_path") or f"material_{entry.get('material_id', '')}"
        title = entry.get("title") or name
        lines.append(f"- {title} ({name})")
    lines.append("")
    return "\n".join(lines)


HEADERS = [
    "标题",
    "作者",
    "署名角色",
    "通讯作者",
    "发表年份",
    "发表月份",
    "发表日期",
    "期刊/来源",
    "期刊缩写",
    "卷",
    "期",
    "页码",
    "DOI",
    "链接",
    "项目组",
]


def _publication_bib_fields(material):
    publication = getattr(material, "publication", None)
    if not publication:
        return [material.title] + [""] * 10
    return [
        material.title,
        publication.authors,
        publication.publication_year or "",
        publication.publication_month or "",
        publication.publication_date.isoformat() if publication.publication_date else "",
        publication.displayed_journal,
        publication.volume,
        publication.issue,
        publication.pages,
        publication.doi,
        publication.url,
    ]


def publication_row(material, *, user=None, allowed_group_ids=_UNSET):
    if user is None and allowed_group_ids is _UNSET:
        groups = sorted(material.groups.all(), key=lambda item: (item.name.casefold(), item.pk))
    else:
        groups = visible_material_groups(user, material, allowed_group_ids=allowed_group_ids)
    publication = getattr(material, "publication", None)
    title, authors, year, month, pub_date, journal, volume, issue, pages, doi, url = _publication_bib_fields(material)
    role_label = publication.author_role_label if publication else ""
    corresponding = publication.corresponding_authors if publication else ""
    journal_abbr = publication.journal_abbreviation if publication else ""
    return [
        title,
        authors,
        role_label,
        corresponding,
        year,
        month,
        pub_date,
        journal,
        journal_abbr,
        volume,
        issue,
        pages,
        doi,
        url,
        "、".join(group.name for group in groups),
    ]


_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_GBT7714_TYPE_CODES = {
    "article": "[J]",
    "inproceedings": "[C]",
    "conference": "[C]",
    "proceedings": "[C]",
    "book": "[M]",
    "inbook": "[M]",
    "incollection": "[M]",
    "phdthesis": "[D]",
    "mastersthesis": "[D]",
    "patent": "[P]",
    "techreport": "[R]",
    "online": "[EB/OL]",
    "misc": "[EB/OL]",
    "electronic": "[EB/OL]",
    "www": "[EB/OL]",
}
_APA_SURNAME_PARTICLES = frozenset(
    {"van", "von", "de", "del", "della", "der", "la", "le", "du", "di", "da", "dos", "das", "st", "st."}
)


def bibliography(material):
    pub = getattr(material, "publication", None)
    entry_type_raw = (getattr(pub, "entry_type", "") or "").strip().lower() if pub else ""
    entry_type = re.sub(r"[^a-z0-9_-]", "", entry_type_raw) or "article"
    raw_key = (getattr(pub, "citation_key", "") or "").strip() if pub else ""
    citation_key = re.sub(r"[\s{},]+", "_", raw_key).strip("_") or f"material{material.pk}"

    title = material.title
    authors = pub.authors if pub else ""
    year = (pub.publication_year or (pub.publication_date.year if pub and pub.publication_date else "")) if pub else ""
    month = (pub.publication_month or "") if pub else ""
    pub_date = pub.publication_date.isoformat() if pub and pub.publication_date else ""
    displayed_journal = (pub.displayed_journal or "").strip() if pub else ""
    booktitle_val = (getattr(pub, "booktitle", "") or "").strip() if pub else ""
    publisher_val = (getattr(pub, "publisher", "") or "").strip() if pub else ""

    values: dict[str, object] = {
        "title": title,
        "author": authors,
        "year": year,
        "month": month,
        "date": pub_date,
    }
    if entry_type in {"inproceedings", "incollection", "conference"}:
        values["booktitle"] = booktitle_val or displayed_journal
    else:
        values["journal"] = displayed_journal
        if booktitle_val and booktitle_val != displayed_journal:
            values["booktitle"] = booktitle_val
    if publisher_val:
        if entry_type in {"phdthesis", "mastersthesis"}:
            values["school"] = publisher_val
        elif entry_type == "techreport":
            values["institution"] = publisher_val
        else:
            values["publisher"] = publisher_val

    values["volume"] = pub.volume if pub else ""
    values["number"] = pub.issue if pub else ""
    values["pages"] = pub.pages if pub else ""
    values["doi"] = pub.doi if pub else ""
    values["url"] = pub.url if pub else ""

    def escape(value):
        return (
            re.sub(
                r"[\\{}]", lambda match: {"\\": r"\textbackslash{}", "{": r"\{", "}": r"\}"}[match.group()], str(value)
            )
            .replace("\r", " ")
            .replace("\n", " ")
        )

    fields = [f"  {key} = {{{escape(value)}}}" for key, value in values.items() if value != ""]
    return f"@{entry_type}{{{citation_key},\n" + ",\n".join(fields) + "\n}\n"


_split_authors = parse_author_list


def format_citation_gbt7714(material):
    """Format a GB/T 7714-2015 bibliographic reference string."""
    pub = getattr(material, "publication", None)
    raw_authors = pub.authors if pub else ""
    authors = _split_authors(raw_authors)
    has_cjk = bool(_CJK_CHAR_RE.search(raw_authors) or _CJK_CHAR_RE.search(material.title or ""))
    if len(authors) > 3:
        author_str = ", ".join(authors[:3]) + (", 等" if has_cjk else ", et al.")
    elif authors:
        author_str = ", ".join(authors)
    else:
        author_str = ""
    entry_type = (getattr(pub, "entry_type", "") or "").strip().lower() if pub else ""
    type_code = _GBT7714_TYPE_CODES.get(entry_type, "[J]")
    title = (material.title or "").strip().rstrip(".")
    displayed_journal = (pub.displayed_journal if pub else "").strip()
    booktitle = (getattr(pub, "booktitle", "") or "").strip() if pub else ""
    if entry_type in {"inproceedings", "conference", "incollection"}:
        venue = booktitle or displayed_journal
    else:
        venue = displayed_journal or booktitle
    publisher = (getattr(pub, "publisher", "") or "").strip() if pub else ""
    year = (
        str(pub.publication_year or (pub.publication_date.year if pub and pub.publication_date else "")) if pub else ""
    )
    volume = (pub.volume if pub else "").strip()
    issue = (pub.issue if pub else "").strip()
    pages = re.sub(r"--+", "–", (pub.pages if pub else "").strip())
    doi = (pub.doi if pub else "").strip()

    prefix = f"{author_str}. " if author_str else ""
    body = f"{prefix}{title}{type_code}."
    tail_parts = []
    if venue:
        tail_parts.append(venue)
    if publisher and publisher.casefold() not in venue.casefold():
        tail_parts.append(publisher)
    if year:
        tail_parts.append(year)
    vol_issue = ""
    if volume and issue:
        vol_issue = f"{volume}({issue})"
    elif volume:
        vol_issue = volume
    elif issue:
        vol_issue = f"({issue})"
    if vol_issue:
        tail_parts.append(vol_issue)
    tail = ", ".join(tail_parts)
    if pages:
        tail = f"{tail}: {pages}" if tail else pages
    if tail:
        body = f"{body} {tail}."
    if doi:
        body = f"{body} DOI: {doi}."
    return body


def _abbreviate_given_tokens(given_tokens: list[str]) -> str:
    initials: list[str] = []
    for tok in given_tokens:
        cleaned = tok.strip().strip(",")
        if not cleaned:
            continue
        if "-" in cleaned:
            sub_initials = []
            for part in cleaned.split("-"):
                part_clean = part.strip(".")
                if part_clean:
                    sub_initials.append(f"{part_clean[0].upper()}.")
            if sub_initials:
                initials.append("-".join(sub_initials))
        else:
            bare = cleaned.strip(".")
            if bare:
                initials.append(f"{bare[0].upper()}.")
    return " ".join(initials)


def _format_apa_author(raw_author: str) -> str:
    name = " ".join(str(raw_author or "").split()).strip()
    if not name:
        return ""
    if _CJK_CHAR_RE.search(name):
        return name.rstrip(".")
    if "," in name:
        last_part, given_part = [part.strip() for part in name.split(",", 1)]
        if not given_part:
            return last_part
        initials = _abbreviate_given_tokens(given_part.split())
        return f"{last_part}, {initials}" if initials else last_part
    tokens = name.split()
    if len(tokens) <= 1:
        return name
    split_idx = len(tokens) - 1
    while split_idx > 1 and tokens[split_idx - 1].lower() in _APA_SURNAME_PARTICLES:
        split_idx -= 1
    given_tokens = tokens[:split_idx]
    last_part = " ".join(tokens[split_idx:])
    initials = _abbreviate_given_tokens(given_tokens)
    return f"{last_part}, {initials}" if initials else last_part


def format_citation_apa(material):
    """Format an APA 7th bibliographic reference string."""
    pub = getattr(material, "publication", None)
    authors = [_format_apa_author(a) for a in _split_authors(pub.authors if pub else "") if a.strip()]
    if len(authors) > 20:
        author_str = ", ".join(authors[:19]) + ", ... " + authors[-1]
    elif len(authors) > 1:
        author_str = ", ".join(authors[:-1]) + ", & " + authors[-1]
    elif authors:
        author_str = authors[0]
    else:
        author_str = ""
    year = (
        str(pub.publication_year or (pub.publication_date.year if pub and pub.publication_date else "")) if pub else ""
    )
    year_str = f"({year})" if year else "(n.d.)"
    entry_type = (getattr(pub, "entry_type", "") or "").strip().lower() if pub else ""
    title = (material.title or "").strip().rstrip(".")
    displayed_journal = (pub.displayed_journal if pub else "").strip()
    booktitle = (getattr(pub, "booktitle", "") or "").strip() if pub else ""
    if entry_type in {"inproceedings", "conference", "incollection"}:
        venue = booktitle or displayed_journal
    else:
        venue = displayed_journal or booktitle
    publisher = (getattr(pub, "publisher", "") or "").strip() if pub else ""
    volume = (pub.volume if pub else "").strip()
    issue = (pub.issue if pub else "").strip()
    pages = re.sub(r"--+", "–", (pub.pages if pub else "").strip())
    doi = (pub.doi if pub else "").strip()
    url = (pub.url if pub else "").strip()

    parts = []
    if author_str:
        parts.append(f"{author_str} {year_str}.")
    else:
        parts.append(f"{title}. {year_str}.")
    if author_str:
        parts.append(f"{title}.")
    venue_bits = []
    if venue:
        venue_bits.append(venue)
    if volume and issue:
        venue_bits.append(f"{volume}({issue})")
    elif volume:
        venue_bits.append(volume)
    if pages:
        venue_bits.append(pages)
    if venue_bits:
        parts.append(", ".join(venue_bits) + ".")
    if publisher and publisher.casefold() not in venue.casefold():
        parts.append(f"{publisher}.")
    if doi:
        doi_link = doi if doi.startswith(("http://", "https://")) else f"https://doi.org/{doi}"
        parts.append(doi_link)
    elif url:
        parts.append(url)
    return " ".join(parts)


_RIS_TYPE_MAP = {
    "article": "JOUR",
    "inproceedings": "CONF",
    "conference": "CONF",
    "proceedings": "CONF",
    "book": "BOOK",
    "inbook": "CHAP",
    "incollection": "CHAP",
    "phdthesis": "THES",
    "mastersthesis": "THES",
    "patent": "PAT",
    "techreport": "RPRT",
    "online": "ELEC",
    "misc": "ELEC",
    "electronic": "ELEC",
    "www": "ELEC",
}

_CSL_TYPE_MAP = {
    "article": "article-journal",
    "inproceedings": "paper-conference",
    "conference": "paper-conference",
    "proceedings": "paper-conference",
    "book": "book",
    "inbook": "chapter",
    "incollection": "chapter",
    "phdthesis": "thesis",
    "mastersthesis": "thesis",
    "patent": "patent",
    "techreport": "report",
    "online": "webpage",
    "misc": "webpage",
    "electronic": "webpage",
    "www": "webpage",
}

_IEEE_MONTH_ABBR = {
    1: "Jan.",
    2: "Feb.",
    3: "Mar.",
    4: "Apr.",
    5: "May",
    6: "Jun.",
    7: "Jul.",
    8: "Aug.",
    9: "Sep.",
    10: "Oct.",
    11: "Nov.",
    12: "Dec.",
}


def _clean_single_line(value: object) -> str:
    return re.sub(r"[\r\n\x00-\x1f]+", " ", str(value or "")).strip()


def _format_ieee_author(raw_author: str) -> str:
    name = " ".join(str(raw_author or "").split()).strip()
    if not name:
        return ""
    if _CJK_CHAR_RE.search(name):
        return name.rstrip(".")
    if "," in name:
        last_part, given_part = [part.strip() for part in name.split(",", 1)]
        if not given_part:
            return last_part
        initials = _abbreviate_given_tokens(given_part.split())
        return f"{initials} {last_part}" if initials else last_part
    tokens = name.split()
    if len(tokens) <= 1:
        return name
    split_idx = len(tokens) - 1
    while split_idx > 1 and tokens[split_idx - 1].lower() in _APA_SURNAME_PARTICLES:
        split_idx -= 1
    given_tokens = tokens[:split_idx]
    last_part = " ".join(tokens[split_idx:])
    initials = _abbreviate_given_tokens(given_tokens)
    return f"{initials} {last_part}" if initials else last_part


def _to_csl_author(raw_author: str) -> dict[str, str]:
    name = " ".join(str(raw_author or "").split()).strip()
    if not name:
        return {}
    if _CJK_CHAR_RE.search(name):
        return {"literal": name}
    if "," in name:
        family, given = [part.strip() for part in name.split(",", 1)]
        if family and given:
            return {"family": family, "given": given}
        return {"literal": name}
    tokens = name.split()
    if len(tokens) <= 1:
        return {"literal": name}
    split_idx = len(tokens) - 1
    while split_idx > 1 and tokens[split_idx - 1].lower() in _APA_SURNAME_PARTICLES:
        split_idx -= 1
    return {"family": " ".join(tokens[split_idx:]), "given": " ".join(tokens[:split_idx])}


def format_citation_ris(material) -> str:
    """Format an RIS (.ris) bibliographic entry."""
    pub = getattr(material, "publication", None)
    entry_type = (getattr(pub, "entry_type", "") or "").strip().lower() if pub else ""
    ris_type = _RIS_TYPE_MAP.get(entry_type, "JOUR")
    lines = [f"TY  - {ris_type}"]

    title = _clean_single_line(material.title)
    if title:
        lines.append(f"TI  - {title}")

    raw_authors = pub.authors if pub else ""
    for author in _split_authors(raw_authors):
        cleaned_author = _clean_single_line(author)
        if cleaned_author:
            lines.append(f"AU  - {cleaned_author}")

    year = (pub.publication_year or (pub.publication_date.year if pub and pub.publication_date else "")) if pub else ""
    if year:
        lines.append(f"PY  - {year}")
    if pub and pub.publication_date:
        lines.append(f"DA  - {pub.publication_date.strftime('%Y/%m/%d')}")

    displayed_journal = _clean_single_line(pub.displayed_journal if pub else "")
    journal_abbr = _clean_single_line(pub.journal_abbreviation if pub else "")
    booktitle = _clean_single_line(getattr(pub, "booktitle", "") if pub else "")
    if ris_type == "JOUR":
        if displayed_journal:
            lines.append(f"JO  - {displayed_journal}")
        if journal_abbr:
            lines.append(f"JA  - {journal_abbr}")
        if booktitle and booktitle != displayed_journal:
            lines.append(f"T2  - {booktitle}")
    else:
        venue = booktitle or displayed_journal
        if venue:
            lines.append(f"T2  - {venue}")

    publisher = _clean_single_line(getattr(pub, "publisher", "") if pub else "")
    if publisher:
        lines.append(f"PB  - {publisher}")

    volume = _clean_single_line(pub.volume if pub else "")
    issue = _clean_single_line(pub.issue if pub else "")
    pages = _clean_single_line(pub.pages if pub else "")
    doi = _clean_single_line(pub.doi if pub else "")
    url = _clean_single_line(pub.url if pub else "")
    journal_obj = getattr(pub, "journal", None) if pub and getattr(pub, "journal_id", None) else None
    issn = _clean_single_line(getattr(journal_obj, "issn", "") if journal_obj else "")

    if volume:
        lines.append(f"VL  - {volume}")
    if issue:
        lines.append(f"IS  - {issue}")
    if pages:
        page_match = re.match(r"^\s*([A-Za-z0-9]+)\s*(?:-|–|—|--)\s*([A-Za-z0-9]+)\s*$", pages)
        if page_match:
            lines.append(f"SP  - {page_match.group(1)}")
            lines.append(f"EP  - {page_match.group(2)}")
        else:
            lines.append(f"SP  - {pages}")
    if issn:
        lines.append(f"SN  - {issn}")
    if doi:
        lines.append(f"DO  - {doi}")
    if url:
        lines.append(f"UR  - {url}")

    abstract = _clean_single_line(getattr(material, "description", ""))
    if abstract:
        lines.append(f"AB  - {abstract}")
    for tag in re.split(r"[,，]+", str(getattr(material, "tags", "") or "")):
        cleaned_tag = _clean_single_line(tag)
        if cleaned_tag:
            lines.append(f"KW  - {cleaned_tag}")
    lines.append("ER  - ")
    return "\n".join(lines) + "\n"


def format_citation_csljson(material) -> dict:
    """Return a CSL-JSON item dictionary for a publication material."""
    pub = getattr(material, "publication", None)
    entry_type = (getattr(pub, "entry_type", "") or "").strip().lower() if pub else ""
    raw_key = (getattr(pub, "citation_key", "") or "").strip() if pub else ""
    item_id = re.sub(r"[\s{},]+", "_", raw_key).strip("_") or f"material{material.pk}"
    csl_type = _CSL_TYPE_MAP.get(entry_type, "article-journal")

    csl_item: dict[str, object] = {
        "id": item_id,
        "type": csl_type,
        "title": (material.title or "").strip(),
    }

    authors = []
    for raw_author in _split_authors(pub.authors if pub else ""):
        parsed_author = _to_csl_author(raw_author)
        if parsed_author:
            authors.append(parsed_author)
    if authors:
        csl_item["author"] = authors

    if pub and pub.publication_date:
        csl_item["issued"] = {
            "date-parts": [[pub.publication_date.year, pub.publication_date.month, pub.publication_date.day]]
        }
    elif pub and pub.publication_year:
        parts = [pub.publication_year]
        if pub.publication_month:
            parts.append(pub.publication_month)
        csl_item["issued"] = {"date-parts": [parts]}

    displayed_journal = (pub.displayed_journal or "").strip() if pub else ""
    booktitle = (getattr(pub, "booktitle", "") or "").strip() if pub else ""
    venue = (
        (booktitle or displayed_journal)
        if entry_type in {"inproceedings", "conference", "incollection"}
        else (displayed_journal or booktitle)
    )
    if venue:
        csl_item["container-title"] = venue
    journal_abbr = (pub.journal_abbreviation or "").strip() if pub else ""
    if journal_abbr:
        csl_item["container-title-short"] = journal_abbr
    publisher = (getattr(pub, "publisher", "") or "").strip() if pub else ""
    if publisher:
        csl_item["publisher"] = publisher
    if pub:
        if (pub.volume or "").strip():
            csl_item["volume"] = pub.volume.strip()
        if (pub.issue or "").strip():
            csl_item["issue"] = pub.issue.strip()
        if (pub.pages or "").strip():
            csl_item["page"] = re.sub(r"--+", "-", pub.pages.strip())
        if (pub.doi or "").strip():
            csl_item["DOI"] = pub.doi.strip()
        if (pub.url or "").strip():
            csl_item["URL"] = pub.url.strip()
        journal_obj = getattr(pub, "journal", None) if getattr(pub, "journal_id", None) else None
        if journal_obj and (getattr(journal_obj, "issn", "") or "").strip():
            csl_item["ISSN"] = journal_obj.issn.strip()
    if (getattr(material, "description", "") or "").strip():
        csl_item["abstract"] = material.description.strip()
    return csl_item


def format_citation_ieee(material, *, index: int | None = None) -> str:
    """Format an IEEE bibliographic reference string."""
    pub = getattr(material, "publication", None)
    raw_authors = pub.authors if pub else ""
    authors = [_format_ieee_author(a) for a in _split_authors(raw_authors) if a.strip()]
    has_cjk = bool(_CJK_CHAR_RE.search(raw_authors) or _CJK_CHAR_RE.search(material.title or ""))
    if len(authors) > 6:
        author_str = f"{authors[0]} 等" if has_cjk else f"{authors[0]} et al."
    elif len(authors) > 2:
        author_str = ", ".join(authors[:-1]) + f", and {authors[-1]}"
    elif len(authors) == 2:
        author_str = f"{authors[0]} and {authors[1]}"
    elif authors:
        author_str = authors[0]
    else:
        author_str = ""

    entry_type = (getattr(pub, "entry_type", "") or "").strip().lower() if pub else ""
    title = (material.title or "").strip().rstrip(".")
    displayed_journal = (pub.displayed_journal if pub else "").strip()
    booktitle = (getattr(pub, "booktitle", "") or "").strip() if pub else ""
    if entry_type in {"inproceedings", "conference", "incollection"}:
        venue = booktitle or displayed_journal
    else:
        venue = displayed_journal or booktitle
    publisher = (getattr(pub, "publisher", "") or "").strip() if pub else ""
    volume = (pub.volume if pub else "").strip()
    issue = (pub.issue if pub else "").strip()
    pages = re.sub(r"--+", "–", (pub.pages if pub else "").strip())
    year = (
        str(pub.publication_year or (pub.publication_date.year if pub and pub.publication_date else "")) if pub else ""
    )
    month = (
        (pub.publication_month or (pub.publication_date.month if pub and pub.publication_date else None))
        if pub
        else None
    )
    doi = (pub.doi if pub else "").strip()

    tail_bits = []
    if venue:
        if entry_type in {"inproceedings", "conference", "incollection"}:
            tail_bits.append(f"in {venue}")
        else:
            tail_bits.append(venue)
    if publisher and publisher.casefold() not in venue.casefold():
        tail_bits.append(publisher)
    if volume:
        tail_bits.append(f"vol. {volume}")
    if issue:
        tail_bits.append(f"no. {issue}")
    if pages:
        tail_bits.append(f"pp. {pages}")
    if month and year and int(month) in _IEEE_MONTH_ABBR:
        tail_bits.append(f"{_IEEE_MONTH_ABBR[int(month)]} {year}")
    elif year:
        tail_bits.append(year)

    prefix = f"[{index}] " if index is not None else ""
    author_part = f"{author_str}, " if author_str else ""
    if tail_bits:
        body = f'{prefix}{author_part}"{title}," ' + ", ".join(tail_bits) + "."
    else:
        body = f'{prefix}{author_part}"{title}."'
    if doi:
        body += f" doi: {doi}."
    return body


def _sanitize_spreadsheet_text(value: object, *, sanitize_formulas: bool = True) -> str:
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", "" if value is None else str(value))
    if sanitize_formulas:
        sanitized = sanitize_csv_cell(cleaned)
        return "" if sanitized is None else str(sanitized)
    return cleaned


def _write_sheet_rows(ws, rows, *, styled: bool = True, sanitize_formulas: bool = True) -> None:
    if not rows:
        return
    num_cols = max(len(r) for r in rows)
    col_widths = [12] * num_cols
    for row in rows:
        for idx, val in enumerate(row):
            text = _sanitize_spreadsheet_text(val, sanitize_formulas=False)
            # Approximate display width (CJK counts as ~1.8)
            width_est = sum(2 if ord(ch) > 127 else 1 for ch in text[:60]) + 4
            if width_est > col_widths[idx]:
                col_widths[idx] = min(width_est, 48)
    for idx, width in enumerate(col_widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    if len(rows) > 1:
        ws.freeze_panes = "A2"

    header_font = Font(bold=True)
    header_fill = PatternFill(start_color="EEF2F6", end_color="EEF2F6", fill_type="solid")
    for row_idx, row in enumerate(rows):
        cells = []
        is_header = styled and row_idx == 0
        for value in row:
            text = _sanitize_spreadsheet_text(value, sanitize_formulas=(sanitize_formulas and not is_header))
            cell = WriteOnlyCell(ws, value=text)
            cell.data_type = "s"
            cell.number_format = "@"
            if is_header:
                cell.font = header_font
                cell.fill = header_fill
            cells.append(cell)
        ws.append(cells)


def spreadsheet(rows, *, sheet_name: str = "成果清单", styled: bool = True):
    # Write-only openpyxl emits inlineStr (<c t="inlineStr">) with zero <f> formula nodes.
    wb = Workbook(write_only=True)
    safe_title = re.sub(r"[\\/*?:\[\]]+", "_", str(sheet_name or "Sheet1"))[:31] or "Sheet1"
    ws = wb.create_sheet(title=safe_title)
    _write_sheet_rows(ws, rows, styled=styled, sanitize_formulas=True)
    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


def sanitize_csv_cell(value):
    if value is None:
        return ""
    text = str(value)
    if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return value


def export_response(items, format, *, user=None, allowed_group_ids=_UNSET):
    if allowed_group_ids is _UNSET and user is not None:
        allowed_group_ids = visible_group_id_set(user)
    if format == "bib":
        content = "\n".join(bibliography(item) for item in items)
        content_type = "application/x-bibtex; charset=utf-8"
        filename = "publications.bib"
    elif format == "ris":
        content = "\n".join(format_citation_ris(item) for item in items)
        content_type = "application/x-research-info-systems; charset=utf-8"
        filename = "publications.ris"
    elif format == "csljson":
        content = json.dumps([format_citation_csljson(item) for item in items], ensure_ascii=False, indent=2)
        content_type = "application/vnd.citationstyles.csl+json; charset=utf-8"
        filename = "publications.csl.json"
    elif format == "ieee":
        content = "\n".join(format_citation_ieee(item, index=i) for i, item in enumerate(items, start=1))
        content_type = "text/plain; charset=utf-8"
        filename = "publications-ieee.txt"
    elif format == "gbt7714":
        content = "\n".join(format_citation_gbt7714(item) for item in items)
        content_type = "text/plain; charset=utf-8"
        filename = "publications-gbt7714.txt"
    elif format == "apa":
        content = "\n".join(format_citation_apa(item) for item in items)
        content_type = "text/plain; charset=utf-8"
        filename = "publications-apa.txt"
    elif format == "xlsx":
        content = spreadsheet(
            [HEADERS] + [publication_row(item, user=user, allowed_group_ids=allowed_group_ids) for item in items]
        )
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename = "publications.xlsx"
    else:
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(HEADERS)
        for item in items:
            writer.writerow(
                [
                    sanitize_csv_cell(value)
                    for value in publication_row(item, user=user, allowed_group_ids=allowed_group_ids)
                ]
            )
        content = "\ufeff" + output.getvalue()
        content_type = "text/csv; charset=utf-8"
        filename = f"publications.{format}"
    response = HttpResponse(content, content_type=content_type)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def build_folder_bibtex(items) -> str:
    """Build deterministic BibTeX entries for publication materials in a folder export."""
    pub_items = sorted(
        (
            item
            for item in items
            if item.record_type == Material.RecordType.PUBLICATION or getattr(item, "publication", None) is not None
        ),
        key=lambda item: item.pk,
    )
    if not pub_items:
        return ""
    return "\n".join(bibliography(item) for item in pub_items)


def build_folder_manifest(
    folder,
    items,
    folders_by_id: dict[int, Folder],
    *,
    archive_paths: dict[int, str] | None = None,
    user=None,
    allowed_group_ids=_UNSET,
) -> dict:
    """Build deterministic archival MANIFEST.json payload scoped to visible groups."""
    if allowed_group_ids is _UNSET and user is not None:
        allowed_group_ids = visible_group_id_set(user)

    def _rel_folder_path(fid: int | None) -> str:
        if not fid or fid not in folders_by_id:
            return ""
        names: list[str] = []
        seen: set[int] = set()
        curr = folders_by_id.get(fid)
        while curr is not None and curr.pk not in seen:
            seen.add(curr.pk)
            names.append(curr.name)
            curr = folders_by_id.get(curr.parent_id)
        return "/".join(reversed(names))

    entries: list[dict] = []
    for item in items:
        ver = item.current_version if getattr(item, "current_version_id", None) else None
        if user is None and allowed_group_ids is _UNSET:
            groups = sorted(item.groups.all(), key=lambda g: (g.name.casefold(), g.pk))
        else:
            groups = visible_material_groups(user, item, allowed_group_ids=allowed_group_ids)
        rel_folder = _rel_folder_path(item.folder_id)
        arch_path = (archive_paths or {}).get(item.pk, "")
        doc_date = None
        if item.record_type == Material.RecordType.PUBLICATION:
            pub = getattr(item, "publication", None)
            if pub and pub.publication_date:
                doc_date = pub.publication_date.isoformat()
        elif item.document_date:
            doc_date = item.document_date.isoformat()

        entries.append(
            {
                "id": item.pk,
                "title": item.title,
                "archive_path": arch_path,
                "folder_path": rel_folder,
                "record_type": item.record_type,
                "lifecycle_status": getattr(item, "lifecycle_status", Material.LifecycleStatus.APPROVED),
                "tags": [part.strip() for part in re.split(r"[,，]+", str(item.tags or "")) if part.strip()],
                "document_date": doc_date,
                "version_number": ver.version_number if ver is not None else None,
                "version_label": ver.version_label if ver is not None else "",
                "original_name": ver.original_name if ver is not None else "",
                "file_size": int(ver.file_size) if ver is not None else None,
                "sha256": ver.sha256 if ver is not None else "",
                "extra_metadata": dict(item.extra_metadata or {}),
                "groups": [{"id": g.pk, "name": g.name} for g in groups],
            }
        )

    entries.sort(key=lambda row: (row["archive_path"].casefold(), row["id"]))
    return {
        "schema_version": "1.0",
        "generated_at": timezone.now().isoformat(),
        "root_folder": {"id": folder.pk, "name": folder.name},
        "material_count": len(entries),
        "materials": entries,
    }


def _resolve_local_file_path(file_field) -> Path | None:
    try:
        path = Path(file_field.path)
        if path.is_file():
            return path
    except (AttributeError, NotImplementedError, OSError, ValueError):
        pass
    return None


def _write_archive_material_file(
    archive: zipfile.ZipFile,
    archive_path: str,
    material: Material,
    version,
    *,
    user=None,
    request_id: str = "",
    compress_type: int | None = None,
):
    ext = (getattr(version, "extension", "") or "").lower()
    target_compress = compress_type if compress_type is not None else _zip_compress_type(ext)
    is_pdf = ext == ".pdf"
    if is_pdf and is_watermark_required_for_material(material):
        wm_user = (getattr(user, "username", "") or "export") if user is not None else "export"
        local_src = _resolve_local_file_path(version.original_file)
        temp_src: Path | None = None
        temp_out: Path | None = None
        try:
            if local_src is None:
                with (
                    version.original_file.open("rb") as source,
                    tempfile.NamedTemporaryFile(prefix=".zip_wm_src_", suffix=".pdf", delete=False) as src_fh,
                ):
                    temp_src = Path(src_fh.name)
                    while chunk := source.read(65536):
                        src_fh.write(chunk)
                src_path = temp_src
            else:
                src_path = local_src

            with tempfile.NamedTemporaryFile(prefix=".zip_wm_out_", suffix=".pdf", delete=False) as out_fh:
                temp_out = Path(out_fh.name)

            apply_pdf_watermark_to_file(
                src_path,
                temp_out,
                username=wm_user,
                request_id=request_id,
            )
            archive.write(temp_out, arcname=archive_path, compress_type=zipfile.ZIP_STORED)
        finally:
            for p in (temp_src, temp_out):
                if p is not None:
                    with contextlib.suppress(OSError):
                        p.unlink(missing_ok=True)
        return

    local_src = _resolve_local_file_path(version.original_file)
    if local_src is not None:
        archive.write(local_src, arcname=archive_path, compress_type=target_compress)
        return

    zinfo = zipfile.ZipInfo(archive_path)
    zinfo.compress_type = target_compress
    with (
        version.original_file.open("rb") as source,
        archive.open(zinfo, "w", force_zip64=True) as destination,
    ):
        while chunk := source.read(1024 * 1024):
            destination.write(chunk)


def build_folder_archive_zip(
    user,
    folder: Folder,
    *,
    selected_roots=None,
    include_manifest: bool = False,
    include_bib: bool = False,
    token=None,
) -> tuple[tempfile.SpooledTemporaryFile | object, list[Material]]:
    """Build an ACL-scoped folder ZIP archive with optional MANIFEST.json and references.bib."""
    roots = list(selected_roots) if selected_roots else [folder]
    folder_ids = set().union(*(descendants(root) for root in roots))
    items = list(
        accessible_materials(user, token=token)
        .filter(folder_id__in=folder_ids)
        .select_related("folder", "folder__group", "current_version", "category", "publication", "publication__journal")
        .prefetch_related("groups")
        .order_by("pk")
    )
    total_bytes = sum(item.current_version.file_size for item in items if item.current_version_id)
    if len(items) > 2000 or total_bytes > 1024**3:
        raise ValueError("目录打包超过 2000 份或 1 GB 限制。")

    folders = {item.pk: item for item in visible_folders(user, token=token).filter(pk__in=folder_ids)}

    def _relative(node: Folder) -> str:
        names: list[str] = []
        seen: set[int] = set()
        root_id = node.pk
        curr: Folder | None = node
        while curr is not None and curr.pk not in seen:
            seen.add(curr.pk)
            root_id = curr.pk
            names.append(curr.name)
            curr = folders.get(curr.parent_id)
        path = "/".join(reversed(names))
        if len(roots) > 1:
            path = f"目录{root_id}/{path}" if path else f"目录{root_id}"
        return path

    output = tempfile.TemporaryFile()
    archive_paths: dict[int, str] = {}
    included_items: list[Material] = []
    skipped_files: list[dict] = []
    allowed_group_ids = visible_group_id_set(user, token=token)
    try:
        with zipfile.ZipFile(output, "w", zipfile.ZIP_STORED, allowZip64=True) as archive:
            for node in folders.values():
                rel_dir = _relative(node)
                if rel_dir:
                    archive.writestr(rel_dir + "/", b"")
            used: set[str] = set()
            if include_manifest:
                used.add("manifest.json")
            if include_bib:
                used.add("references.bib")

            for item in items:
                version = item.current_version
                if item.folder_id not in folders:
                    continue
                if not version or not version.original_file:
                    included_items.append(item)
                    continue
                leaf_name = Path(version.original_name.replace("\\", "/")).name or f"material_{item.pk}"
                rel_dir = _relative(folders[item.folder_id])
                archive_name = f"{rel_dir}/{leaf_name}" if rel_dir else leaf_name
                if archive_name.casefold() in used:
                    archive_name = f"{rel_dir}/{item.pk}-{leaf_name}" if rel_dir else f"{item.pk}-{leaf_name}"
                while archive_name.casefold() in used:
                    suffix = f"{item.pk}-{uuid.uuid4().hex[:8]}-{leaf_name}"
                    archive_name = f"{rel_dir}/{suffix}" if rel_dir else suffix
                try:
                    _write_archive_material_file(archive, archive_name, item, version, user=user)
                except EncryptedPdfWatermarkError:
                    skipped_files.append(
                        {
                            "material_id": item.pk,
                            "title": item.title,
                            "original_name": version.original_name,
                            "archive_path": archive_name,
                            "reason": "encrypted_pdf_watermark_unsupported",
                        }
                    )
                    continue
                used.add(archive_name.casefold())
                archive_paths[item.pk] = archive_name
                included_items.append(item)

            if include_manifest:
                manifest_payload = build_folder_manifest(
                    folder,
                    included_items,
                    folders,
                    archive_paths=archive_paths,
                    user=user,
                    allowed_group_ids=allowed_group_ids,
                )
                if skipped_files:
                    manifest_payload["skipped_files"] = skipped_files
                archive.writestr(
                    "MANIFEST.json",
                    json.dumps(manifest_payload, ensure_ascii=False, indent=2, sort_keys=True),
                    compress_type=zipfile.ZIP_DEFLATED,
                )
            if include_bib:
                bib_text = build_folder_bibtex(included_items)
                archive.writestr("references.bib", bib_text.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
            if skipped_files:
                skip_name = "README_SKIPPED.txt" if "readme_skipped.txt" not in used else "_README_SKIPPED.txt"
                archive.writestr(
                    skip_name,
                    _format_skipped_readme(skipped_files).encode("utf-8"),
                    compress_type=zipfile.ZIP_DEFLATED,
                )
        output.seek(0)
        return output, included_items
    except Exception:
        output.close()
        raise


MAX_COLLECTION_EXPORT_ITEMS = 200
MAX_COLLECTION_EXPORT_BYTES = 1024**3


def _safe_archive_leaf(raw_name: str, fallback: str) -> str:
    cleaned = str(raw_name or "").replace("\\", "/")
    leaf = Path(cleaned).name
    leaf = re.sub(r"[\x00-\x1f/\\]+", "_", leaf).strip().lstrip(".")
    while ".." in leaf:
        leaf = leaf.replace("..", "_")
    if not leaf:
        leaf = fallback
    if len(leaf) > 140:
        stem = Path(leaf).stem[:100]
        suffix = Path(leaf).suffix[:30]
        leaf = f"{stem}{suffix}" or fallback
    return leaf


def build_collection_zip(collection, user, token=None, *, include_notes: bool = False) -> tuple[object, list[Material]]:
    """Build an ACL-filtered ZIP package for a MaterialCollection (INDEX.md + MANIFEST.json + references.bib + files/)."""
    if (
        collection is None
        or not getattr(collection, "pk", None)
        or not accessible_collections(user, token=token).filter(pk=collection.pk).exists()
    ):
        raise Http404("合集不存在或无权访问。")

    accessible_qs = accessible_materials(user, token=token)
    col_items = list(
        CollectionItem.objects.filter(collection=collection, material__in=accessible_qs)
        .select_related(
            "material",
            "material__folder",
            "material__folder__group",
            "material__current_version",
            "material__category",
            "material__publication",
            "material__publication__journal",
            "material__uploaded_by",
            "added_by",
        )
        .prefetch_related("material__groups")
        .order_by("position", "added_at", "pk")
    )
    ordered_entries: list[tuple[Material, int | None, str]] = [
        (ci.material, ci.position, ci.curator_note) for ci in col_items if ci.material_id
    ]
    existing_ids = {mat.pk for mat, _, _ in ordered_entries}
    legacy_items = list(
        collection.materials.filter(pk__in=accessible_qs.values("pk"))
        .exclude(pk__in=existing_ids)
        .select_related(
            "folder",
            "folder__group",
            "current_version",
            "category",
            "publication",
            "publication__journal",
            "uploaded_by",
        )
        .prefetch_related("groups")
        .order_by("title", "pk")
    )
    for mat in legacy_items:
        ordered_entries.append((mat, None, ""))

    materials = [mat for mat, _, _ in ordered_entries]
    total_bytes = sum(mat.current_version.file_size for mat in materials if mat.current_version_id)
    if len(materials) > MAX_COLLECTION_EXPORT_ITEMS or total_bytes > MAX_COLLECTION_EXPORT_BYTES:
        raise ValueError(f"合集档案包超出安全上限（最多 {MAX_COLLECTION_EXPORT_ITEMS} 份资料、总大小不超过 1 GB）。")

    allowed_group_ids = visible_group_id_set(user, token=token)
    is_personal = not collection.groups.exists()
    visible_col_groups = (
        []
        if is_personal
        else [
            {"id": g.pk, "name": g.name}
            for g in sorted(collection.groups.all(), key=lambda g: (g.name.casefold(), g.pk))
            if g.is_active and (allowed_group_ids is None or g.pk in allowed_group_ids)
        ]
    )

    output = tempfile.TemporaryFile()
    try:
        used_names: set[str] = {"index.md", "manifest.json", "references.bib", "readme_skipped.txt"}
        if include_notes:
            used_names.add("notes.md")
        manifest_entries: list[dict] = []
        exported_materials: list[Material] = []
        skipped_files: list[dict] = []
        index_lines: list[str] = [
            f"# {collection.name}",
            "",
        ]
        if (collection.description or "").strip():
            index_lines.extend([collection.description.strip(), ""])
        index_lines.extend(
            [
                f"- 导出时间：{timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S')}",
                f"- 清单类型：{'个人私密清单' if is_personal else '项目专题合集'}",
                f"- 可访问条目数：{len(ordered_entries)}",
                "",
                "## 条目清单",
                "",
                "| # | 排序 | 标题 | 类型 | 归档路径 | 策展备注 |",
                "|---|---|---|---|---|---|",
            ]
        )

        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
            for idx, (mat, position, curator_note) in enumerate(ordered_entries, start=1):
                ver = mat.current_version if mat.current_version_id else None
                archive_path = ""
                skipped_encrypted = False
                if ver and ver.original_file:
                    leaf = _safe_archive_leaf(ver.original_name, f"material_{mat.pk}")
                    candidate = f"files/{idx:03d}_{mat.pk}_{leaf}"
                    if candidate.casefold() in used_names:
                        candidate = f"files/{idx:03d}_{mat.pk}_{uuid.uuid4().hex[:6]}_{leaf}"
                    try:
                        _write_archive_material_file(archive, candidate, mat, ver, user=user)
                        used_names.add(candidate.casefold())
                        archive_path = candidate
                    except EncryptedPdfWatermarkError:
                        skipped_encrypted = True
                        skipped_files.append(
                            {
                                "material_id": mat.pk,
                                "title": mat.title,
                                "original_name": ver.original_name,
                                "reason": "encrypted_pdf_watermark_unsupported",
                            }
                        )
                    except OSError:
                        archive_path = ""

                if skipped_encrypted:
                    continue

                exported_materials.append(mat)
                groups = visible_material_groups(user, mat, allowed_group_ids=allowed_group_ids)
                doc_date = None
                if mat.record_type == Material.RecordType.PUBLICATION:
                    pub = getattr(mat, "publication", None)
                    if pub and pub.publication_date:
                        doc_date = pub.publication_date.isoformat()
                elif mat.document_date:
                    doc_date = mat.document_date.isoformat()

                manifest_entries.append(
                    {
                        "order": idx,
                        "position": position,
                        "curator_note": curator_note,
                        "material_id": mat.pk,
                        "title": mat.title,
                        "record_type": mat.record_type,
                        "lifecycle_status": mat.lifecycle_status,
                        "tags": [part.strip() for part in re.split(r"[,，]+", str(mat.tags or "")) if part.strip()],
                        "document_date": doc_date,
                        "archive_path": archive_path,
                        "version_number": ver.version_number if ver else None,
                        "original_name": ver.original_name if ver else "",
                        "file_size": int(ver.file_size) if ver else None,
                        "sha256": ver.sha256 if ver else "",
                        "groups": [{"id": g.pk, "name": g.name} for g in groups],
                    }
                )
                safe_title = mat.title.replace("|", "\\|").replace("\n", " ")
                safe_note = (curator_note or "").replace("|", "\\|").replace("\n", " ")
                pos_display = str(position) if position is not None else "—"
                path_display = f"`{archive_path}`" if archive_path else "（无附件）"
                index_lines.append(
                    f"| {idx} | {pos_display} | {safe_title} | {mat.get_record_type_display()} | {path_display} | {safe_note} |"
                )

            if skipped_files:
                index_lines.extend(["", "## 已跳过加密 PDF", ""])
                for sk in skipped_files:
                    index_lines.append(f"- {sk['title']}（`{sk['original_name']}`）：加密 PDF 无法嵌入动态水印，已跳过")

            manifest_payload = {
                "schema_version": "1.0",
                "generated_at": timezone.now().isoformat(),
                "collection": {
                    "id": collection.pk,
                    "name": collection.name,
                    "description": collection.description,
                    "is_personal": is_personal,
                    "groups": visible_col_groups,
                },
                "material_count": len(manifest_entries),
                "materials": manifest_entries,
            }
            if include_notes:
                manifest_payload["has_notes"] = True
            if skipped_files:
                manifest_payload["skipped_files"] = skipped_files
            archive.writestr("INDEX.md", ("\n".join(index_lines) + "\n").encode("utf-8"))
            archive.writestr(
                "MANIFEST.json",
                json.dumps(manifest_payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"),
            )
            archive.writestr("references.bib", build_folder_bibtex(exported_materials).encode("utf-8"))
            if include_notes:
                notes_md = build_collection_notes_markdown(collection, user, token=token)
                archive.writestr("NOTES.md", notes_md.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
            if skipped_files:
                archive.writestr("README_SKIPPED.txt", _format_skipped_readme(skipped_files).encode("utf-8"))
        output.seek(0)
        return output, exported_materials
    except Exception:
        output.close()
        raise


def _notes_author_display(user_obj) -> str:
    if user_obj is None:
        return "已注销用户"
    full_raw = f"{(user_obj.last_name or '').strip()}{(user_obj.first_name or '').strip()}"
    if full_raw:
        if _CJK_CHAR_RE.search(full_raw):
            return full_raw
        return " ".join(p for p in ((user_obj.first_name or "").strip(), (user_obj.last_name or "").strip()) if p)
    return user_obj.username


def _render_annotation_threads_md(annotations: list[MaterialAnnotation], *, heading_prefix: str = "##") -> list[str]:
    lines: list[str] = [f"{heading_prefix} 阅读批注与讨论", ""]
    if not annotations:
        lines.extend(["（暂无阅读批注）", ""])
        return lines

    roots: list[MaterialAnnotation] = []
    replies_by_parent: dict[int, list[MaterialAnnotation]] = {}
    root_ids: set[int] = set()
    for ann in annotations:
        if ann.parent_id is None:
            roots.append(ann)
            root_ids.add(ann.pk)
    for ann in annotations:
        if ann.parent_id is not None:
            replies_by_parent.setdefault(ann.parent_id, []).append(ann)

    # Include orphan replies if parent was deleted unexpectedly
    for parent_id, reply_list in replies_by_parent.items():
        if parent_id not in root_ids:
            roots.extend(reply_list)

    for idx, root in enumerate(roots, start=1):
        loc = (root.location_hint or "").strip() or "全篇"
        author = _notes_author_display(root.author)
        ts = timezone.localtime(root.created_at).strftime("%Y-%m-%d %H:%M") if root.created_at else ""
        if root.is_resolved:
            resolver = _notes_author_display(root.resolved_by) if root.resolved_by_id else ""
            status_label = f"已解决（{resolver}）" if resolver else "已解决"
        else:
            status_label = "未解决"
        lines.append(f"- **#{idx}** `v{root.version_number}` · 位置：`{loc}` · {author} · {ts} · 状态：{status_label}")
        for body_line in (root.body or "").strip().splitlines() or [""]:
            lines.append(f"  > {body_line}")
        for rep in replies_by_parent.get(root.pk, []):
            rep_author = _notes_author_display(rep.author)
            rep_ts = timezone.localtime(rep.created_at).strftime("%Y-%m-%d %H:%M") if rep.created_at else ""
            lines.append(f"  - 回复 · {rep_author} · {rep_ts}")
            for rep_line in (rep.body or "").strip().splitlines() or [""]:
                lines.append(f"    > {rep_line}")
        lines.append("")
    return lines


def _render_citations_md(material: Material, *, heading_prefix: str = "##") -> list[str]:
    csl_str = json.dumps(format_citation_csljson(material), ensure_ascii=False, indent=2)
    sub = f"{heading_prefix}#"
    return [
        f"{heading_prefix} 标准引文格式",
        "",
        f"{sub} GB/T 7714",
        format_citation_gbt7714(material),
        "",
        f"{sub} APA",
        format_citation_apa(material),
        "",
        f"{sub} IEEE",
        format_citation_ieee(material),
        "",
        f"{sub} BibTeX",
        "```bibtex",
        bibliography(material).strip(),
        "```",
        "",
        f"{sub} RIS",
        "```ris",
        format_citation_ris(material).strip(),
        "```",
        "",
        f"{sub} CSL-JSON",
        "```json",
        csl_str,
        "```",
        "",
    ]


def _render_material_notes_body(
    material: Material,
    *,
    user,
    allowed_group_ids,
    curator_notes: list[tuple[str, str]],
    annotations: list[MaterialAnnotation],
    heading_level: int = 1,
    item_heading: str | None = None,
    position: int | None = None,
) -> list[str]:
    h1 = "#" * heading_level
    h2 = "#" * (heading_level + 1)
    lines: list[str] = [f"{h1} {item_heading or material.title}", ""]

    groups = visible_material_groups(user, material, allowed_group_ids=allowed_group_ids)
    pub = getattr(material, "publication", None) if material.record_type == Material.RecordType.PUBLICATION else None
    lines.extend([f"{h2} 基本信息", ""])
    if position is not None:
        lines.append(f"- **清单排序**：#{position}")
    lines.append(f"- **资料类型**：{material.get_record_type_display()}")
    lines.append(f"- **生命周期状态**：{material.get_lifecycle_status_display()}")
    if material.category_id and material.category:
        lines.append(f"- **分类**：{material.category.name}")
    if (material.tags or "").strip():
        lines.append(f"- **标签**：{material.tags.strip()}")
    lines.append(f"- **可见项目组**：{'、'.join(g.name for g in groups) if groups else '—'}")
    if (
        material.folder_id
        and material.folder
        and material.folder.deleted_at is None
        and (allowed_group_ids is None or material.folder.group_id in allowed_group_ids)
    ):
        lines.append(f"- **所属目录**：{material.folder.group.name} / {material.folder.name}")
    if pub is not None:
        if (pub.authors or "").strip():
            lines.append(f"- **作者**：{pub.authors.strip()}")
        if pub.author_role_label:
            lines.append(f"- **署名角色**：{pub.author_role_label}")
        if (pub.corresponding_authors or "").strip():
            lines.append(f"- **通讯作者**：{pub.corresponding_authors.strip()}")
        if pub.publication_date:
            lines.append(f"- **发表日期**：{pub.publication_date.isoformat()}")
        elif pub.publication_year:
            lines.append(f"- **发表年份**：{pub.publication_year}")
        if pub.displayed_journal_with_abbr:
            lines.append(f"- **期刊 / 来源**：{pub.displayed_journal_with_abbr}")
        journal_obj = getattr(pub, "journal", None) if getattr(pub, "journal_id", None) else None
        if journal_obj is not None:
            metric_parts = []
            if (journal_obj.cas_partition or "").strip():
                metric_parts.append(f"中科院 {journal_obj.cas_partition.strip()}")
            if (journal_obj.ccf_rank or "").strip():
                metric_parts.append(f"CCF {journal_obj.ccf_rank.strip()}")
            if journal_obj.impact_factor is not None:
                metric_parts.append(f"IF {journal_obj.impact_factor}")
            if metric_parts:
                lines.append(f"- **期刊指标**：{' · '.join(metric_parts)}")
        if (pub.doi or "").strip():
            lines.append(f"- **DOI**：{pub.doi.strip()}")
        if (pub.url or "").strip():
            lines.append(f"- **链接**：{pub.url.strip()}")
    elif material.document_date:
        lines.append(f"- **资料日期**：{material.document_date.isoformat()}")
    lines.append("")

    if (material.description or "").strip():
        lines.extend([f"{h2} 摘要 / 资料说明", "", material.description.strip(), ""])

    if curator_notes:
        lines.extend([f"{h2} 阅读清单策展备注", ""])
        for col_name, note_text in curator_notes:
            lines.append(f"- **{col_name}**：{note_text}")
        lines.append("")

    lines.extend(_render_citations_md(material, heading_prefix=h2))
    lines.extend(_render_annotation_threads_md(annotations, heading_prefix=h2))
    return lines


def build_material_notes_markdown(material, user, *, token=None) -> str:
    """Build an ACL-filtered Markdown reading notes export for a single Material."""
    if (
        material is None
        or not getattr(material, "pk", None)
        or not accessible_materials(user, token=token).filter(pk=material.pk).exists()
    ):
        raise Http404("资料不存在或无权访问。")

    mat = (
        Material.objects.select_related(
            "folder",
            "folder__group",
            "category",
            "uploaded_by",
            "current_version",
            "publication",
            "publication__journal",
        )
        .defer("current_version__extracted_text")
        .prefetch_related("groups")
        .get(pk=material.pk)
    )
    allowed_group_ids = visible_group_id_set(user, token=token)
    accessible_cols = accessible_collections(user, token=token)
    curator_rows = list(
        CollectionItem.objects.filter(material=mat, collection__in=accessible_cols)
        .exclude(curator_note="")
        .select_related("collection")
        .order_by("collection__name", "pk")
    )
    curator_notes = [
        (ci.collection.name, ci.curator_note.strip()) for ci in curator_rows if (ci.curator_note or "").strip()
    ]
    annotations = list(mat.annotations.select_related("author", "resolved_by").order_by("created_at", "pk"))
    lines = _render_material_notes_body(
        mat,
        user=user,
        allowed_group_ids=allowed_group_ids,
        curator_notes=curator_notes,
        annotations=annotations,
        heading_level=1,
    )
    return "\n".join(lines).rstrip() + "\n"


def build_collection_notes_markdown(collection, user, *, token=None) -> str:
    """Build an ACL-filtered Markdown reading notes export for a MaterialCollection."""
    if (
        collection is None
        or not getattr(collection, "pk", None)
        or not accessible_collections(user, token=token).filter(pk=collection.pk).exists()
    ):
        raise Http404("合集不存在或无权访问。")

    accessible_qs = accessible_materials(user, token=token)
    col_items = list(
        CollectionItem.objects.filter(collection=collection, material__in=accessible_qs)
        .select_related(
            "material",
            "material__folder",
            "material__folder__group",
            "material__current_version",
            "material__category",
            "material__publication",
            "material__publication__journal",
            "material__uploaded_by",
        )
        .defer("material__current_version__extracted_text")
        .prefetch_related("material__groups")
        .order_by("position", "added_at", "pk")
    )
    ordered_entries: list[tuple[Material, int | None, str]] = [
        (ci.material, ci.position, ci.curator_note) for ci in col_items if ci.material_id
    ]
    existing_ids = {mat.pk for mat, _, _ in ordered_entries}
    legacy_items = list(
        collection.materials.filter(pk__in=accessible_qs.values("pk"))
        .exclude(pk__in=existing_ids)
        .select_related(
            "folder",
            "folder__group",
            "current_version",
            "category",
            "publication",
            "publication__journal",
            "uploaded_by",
        )
        .defer("current_version__extracted_text")
        .prefetch_related("groups")
        .order_by("title", "pk")
    )
    for mat in legacy_items:
        ordered_entries.append((mat, None, ""))

    allowed_group_ids = visible_group_id_set(user, token=token)
    is_personal = not collection.groups.exists()
    visible_col_groups = (
        []
        if is_personal
        else [
            g.name
            for g in sorted(collection.groups.all(), key=lambda g: (g.name.casefold(), g.pk))
            if g.is_active and (allowed_group_ids is None or g.pk in allowed_group_ids)
        ]
    )

    material_ids = [mat.pk for mat, _, _ in ordered_entries]
    annotations_by_mat: dict[int, list[MaterialAnnotation]] = {}
    if material_ids:
        for ann in (
            MaterialAnnotation.objects.filter(material_id__in=material_ids)
            .select_related("author", "resolved_by")
            .order_by("created_at", "pk")
        ):
            annotations_by_mat.setdefault(ann.material_id, []).append(ann)

    lines: list[str] = [f"# {collection.name}", ""]
    if (collection.description or "").strip():
        lines.extend([collection.description.strip(), ""])
    lines.extend(
        [
            f"- **导出时间**：{timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S')}",
            f"- **清单类型**：{'个人私密清单' if is_personal else '项目专题合集'}",
            f"- **可见项目组**：{'、'.join(visible_col_groups) if visible_col_groups else '—'}",
            f"- **可访问条目数**：{len(ordered_entries)}",
            "",
        ]
    )
    if not ordered_entries:
        lines.extend(["（当前清单中暂无可访问资料）", ""])
    else:
        for idx, (mat, position, curator_note) in enumerate(ordered_entries, start=1):
            notes_for_item = [(collection.name, curator_note.strip())] if (curator_note or "").strip() else []
            lines.extend(
                _render_material_notes_body(
                    mat,
                    user=user,
                    allowed_group_ids=allowed_group_ids,
                    curator_notes=notes_for_item,
                    annotations=annotations_by_mat.get(mat.pk, []),
                    heading_level=2,
                    item_heading=f"{idx}. {mat.title}",
                    position=position,
                )
            )
    return "\n".join(lines).rstrip() + "\n"


SEARCH_EXPORT_HEADERS = [
    "ID",
    "标题",
    "资料类型",
    "生命周期状态",
    "分类",
    "标签",
    "项目组",
    "所属目录",
    "资料/发表日期",
    "上传者",
    "文件名",
    "文件大小(B)",
    "作者",
    "期刊/来源",
    "DOI",
    "扩展属性",
    "更新时间",
]


def _format_extra_metadata_cell(material) -> str:
    extra = getattr(material, "extra_metadata", None)
    if not isinstance(extra, dict) or not extra:
        return ""
    parts = [f"{k}={v}" for k, v in sorted(extra.items()) if v not in (None, "")]
    return "; ".join(parts)


def search_result_row(material, *, user=None, allowed_group_ids=_UNSET, folder_path_map=None) -> list:
    if user is None and allowed_group_ids is _UNSET:
        groups = sorted(material.groups.all(), key=lambda item: (item.name.casefold(), item.pk))
    else:
        groups = visible_material_groups(user, material, allowed_group_ids=allowed_group_ids)

    folder_display = ""
    if material.folder_id:
        if folder_path_map is not None:
            folder_display = folder_path_map.get(material.folder_id, "")
        elif material.folder and material.folder.deleted_at is None:
            if allowed_group_ids is None or (
                isinstance(allowed_group_ids, (set, frozenset)) and material.folder.group_id in allowed_group_ids
            ):
                folder_display = f"{material.folder.group.name} / {material.folder.name}"

    pub = getattr(material, "publication", None) if material.record_type == Material.RecordType.PUBLICATION else None
    if pub and pub.publication_date:
        doc_date_val = pub.publication_date.isoformat()
    elif pub and pub.publication_year:
        doc_date_val = str(pub.publication_year)
    elif material.document_date:
        doc_date_val = material.document_date.isoformat()
    else:
        doc_date_val = ""

    uploader = getattr(material, "uploaded_by", None)
    if uploader is not None:
        full_raw = f"{(uploader.last_name or '').strip()}{(uploader.first_name or '').strip()}"
        if full_raw:
            uploader_display = (
                full_raw
                if _CJK_CHAR_RE.search(full_raw)
                else " ".join(p for p in ((uploader.first_name or "").strip(), (uploader.last_name or "").strip()) if p)
            )
        else:
            uploader_display = uploader.username
    else:
        uploader_display = ""

    ver = material.current_version if material.current_version_id else None
    updated_str = timezone.localtime(material.updated_at).strftime("%Y-%m-%d %H:%M:%S") if material.updated_at else ""
    return [
        material.pk,
        material.title,
        material.get_record_type_display(),
        material.get_lifecycle_status_display(),
        material.category.name if material.category_id and material.category else "",
        material.tags or "",
        "、".join(g.name for g in groups),
        folder_display,
        doc_date_val,
        uploader_display,
        ver.original_name if ver else "",
        ver.file_size if ver else "",
        pub.authors if pub else "",
        pub.displayed_journal if pub else "",
        pub.doi if pub else "",
        _format_extra_metadata_cell(material),
        updated_str,
    ]


def search_export_response(
    items,
    fmt: str,
    *,
    user=None,
    allowed_group_ids=_UNSET,
    folder_path_map=None,
) -> HttpResponse:
    if allowed_group_ids is _UNSET and user is not None:
        allowed_group_ids = visible_group_id_set(user)
    normalized_fmt = "xlsx" if (fmt or "").strip().lower() == "xlsx" else "csv"
    rows = [
        search_result_row(item, user=user, allowed_group_ids=allowed_group_ids, folder_path_map=folder_path_map)
        for item in items
    ]
    if normalized_fmt == "xlsx":
        content = spreadsheet([SEARCH_EXPORT_HEADERS, *rows], sheet_name="检索结果")
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename = "search-results.xlsx"
    else:
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(SEARCH_EXPORT_HEADERS)
        for row in rows:
            writer.writerow([sanitize_csv_cell(val) for val in row])
        content = "\ufeff" + output.getvalue()
        content_type = "text/csv; charset=utf-8"
        filename = "search-results.csv"
    response = HttpResponse(content, content_type=content_type)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


BULK_METADATA_TEMPLATE_HEADERS = [
    "material_id",
    "expected_updated_at",
    "title",
    "description",
    "category",
    "tags",
    "record_type",
    "document_date",
    "lifecycle_status",
    "assigned_reviewer",
    "due_date",
    "due_note",
    "authors",
    "author_role",
    "corresponding_authors",
    "publication_year",
    "publication_month",
    "publication_date",
    "journal_name",
    "volume",
    "issue",
    "pages",
    "doi",
    "url",
]

_BULK_COL_ALIASES: dict[str, str] = {
    "material_id": "material_id",
    "id": "material_id",
    "资料id": "material_id",
    "expected_updated_at": "expected_updated_at",
    "updated_at": "expected_updated_at",
    "版本令牌": "expected_updated_at",
    "更新时间": "expected_updated_at",
    "title": "title",
    "标题": "title",
    "description": "description",
    "资料说明": "description",
    "摘要": "description",
    "category": "category",
    "category_id": "category",
    "分类": "category",
    "tags": "tags",
    "标签": "tags",
    "record_type": "record_type",
    "资料类型": "record_type",
    "document_date": "document_date",
    "资料日期": "document_date",
    "lifecycle_status": "lifecycle_status",
    "生命周期": "lifecycle_status",
    "生命周期状态": "lifecycle_status",
    "assigned_reviewer": "assigned_reviewer",
    "reviewer": "assigned_reviewer",
    "审阅人": "assigned_reviewer",
    "指派审阅人": "assigned_reviewer",
    "due_date": "due_date",
    "审阅截止日期": "due_date",
    "截止日期": "due_date",
    "截止时间": "due_date",
    "due_note": "due_note",
    "审阅备注": "due_note",
    "审阅要求": "due_note",
    "截止备注": "due_note",
    "authors": "authors",
    "作者": "authors",
    "author_role": "author_role",
    "署名角色": "author_role",
    "corresponding_authors": "corresponding_authors",
    "通讯作者": "corresponding_authors",
    "publication_year": "publication_year",
    "发表年份": "publication_year",
    "publication_month": "publication_month",
    "发表月份": "publication_month",
    "publication_date": "publication_date",
    "发表日期": "publication_date",
    "journal_name": "journal_name",
    "journal": "journal_name",
    "期刊": "journal_name",
    "期刊/来源": "journal_name",
    "期刊名称": "journal_name",
    "volume": "volume",
    "卷": "volume",
    "issue": "issue",
    "期": "issue",
    "pages": "pages",
    "页码": "pages",
    "doi": "doi",
    "url": "url",
    "链接": "url",
}

MAX_BULK_METADATA_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_BULK_METADATA_ROWS = 500
_XLSX_DANGEROUS_XML_PATTERNS = (
    b"<!doctype",
    b"<!entity",
    b"<\x00!\x00d\x00o\x00c\x00t\x00y\x00p\x00e",
    b"<\x00!\x00e\x00n\x00t\x00i\x00t\x00y",
    b"\x00<\x00!\x00d\x00o\x00c\x00t\x00y\x00p\x00e",
    b"\x00<\x00!\x00e\x00n\x00t\x00i\x00t\x00y",
)


def _validate_xlsx_zip_safety(raw_bytes: bytes) -> None:
    max_uncompressed = max(1, int(getattr(settings, "UPLOAD_XLSX_MAX_UNCOMPRESSED_BYTES", 50 * 1024 * 1024)))
    max_ratio = max(1, int(getattr(settings, "UPLOAD_XLSX_MAX_ZIP_RATIO", 100)))
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            infos = zf.infolist()
            if len(infos) > 2000:
                raise ValueError("XLSX 压缩包条目数量过多，已拒绝。")
            total_declared = 0
            for info in infos:
                declared_size = max(0, int(info.file_size))
                if declared_size > max_uncompressed:
                    raise ValueError("XLSX 单个条目解压体积超出安全限制。")
                total_declared += declared_size
                if total_declared > max_uncompressed:
                    raise ValueError("XLSX 解压总体积超出安全限制。")
                if info.compress_type != zipfile.ZIP_STORED and declared_size > 64 * 1024:
                    if info.compress_size <= 0 or (declared_size / info.compress_size) > max_ratio:
                        raise ValueError("检测到异常 XLSX 压缩比，已拒绝。")

            actual_total = 0
            for info in infos:
                is_xml = info.filename.lower().endswith((".xml", ".rels"))
                entry_bytes = 0
                overlap = b""
                with zf.open(info, "r") as member_stream:
                    while True:
                        chunk = member_stream.read(65536)
                        if not chunk:
                            break
                        entry_bytes += len(chunk)
                        actual_total += len(chunk)
                        if entry_bytes > max_uncompressed or actual_total > max_uncompressed:
                            raise ValueError("XLSX 实际解压体积超出安全限制。")
                        if info.compress_type != zipfile.ZIP_STORED and entry_bytes > 64 * 1024:
                            if info.compress_size <= 0 or (entry_bytes / info.compress_size) > max_ratio:
                                raise ValueError("检测到异常 XLSX 压缩比，已拒绝。")
                        if is_xml:
                            window = (overlap + chunk).lower()
                            if any(pat in window for pat in _XLSX_DANGEROUS_XML_PATTERNS):
                                raise ValueError("XLSX 包含不安全的 XML DOCTYPE 或 ENTITY 声明，已拒绝。")
                            overlap = chunk[-64:]
    except ValueError:
        raise
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, EOFError, RuntimeError) as exc:
        raise ValueError("无法读取 XLSX 文件，请检查文件是否损坏。") from exc


def _canonicalize_bulk_header(raw_header: object) -> str:
    cleaned = unicodedata.normalize("NFKC", strip_nul(str(raw_header or ""))).strip()
    key = re.sub(r"\s+", "", cleaned).casefold()
    return _BULK_COL_ALIASES.get(key, _BULK_COL_ALIASES.get(cleaned.casefold(), ""))


def _cell_to_str(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return strip_nul(str(value)).strip()
    if hasattr(value, "isoformat") and callable(value.isoformat):
        return value.isoformat()[:10] if type(value).__name__ == "date" else value.isoformat()
    return strip_nul(str(value)).strip()


def parse_bulk_metadata_upload(
    uploaded_file, *, max_rows: int = MAX_BULK_METADATA_ROWS
) -> tuple[list[str], list[dict]]:
    """Parse an uploaded CSV or XLSX file for bulk metadata updates."""
    if uploaded_file is None:
        raise ValueError("请选择要上传的 CSV 或 XLSX 文件。")
    file_size = getattr(uploaded_file, "size", None)
    if file_size is not None and file_size > MAX_BULK_METADATA_UPLOAD_BYTES:
        raise ValueError("上传文件不能超过 10 MB。")
    name = (getattr(uploaded_file, "name", "") or "").lower()
    ext = Path(name).suffix.lower()
    if ext not in {".csv", ".xlsx"}:
        raise ValueError("仅支持 .csv 或 .xlsx 格式文件。")

    uploaded_file.seek(0)
    raw_bytes = uploaded_file.read(MAX_BULK_METADATA_UPLOAD_BYTES + 1)
    if len(raw_bytes) > MAX_BULK_METADATA_UPLOAD_BYTES:
        raise ValueError("上传文件不能超过 10 MB。")

    raw_rows: list[list[str]] = []
    if ext == ".csv":
        text = decode_bib_bytes(raw_bytes)
        reader = csv.reader(io.StringIO(text))
        for row in reader:
            raw_rows.append([_cell_to_str(c) for c in row])
    else:
        _validate_xlsx_zip_safety(raw_bytes)
        try:
            wb = load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
        except Exception as exc:
            raise ValueError("无法读取 XLSX 文件，请检查文件是否损坏。") from exc
        try:
            ws = wb.active
            for idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
                if idx > max_rows + 2:
                    raise ValueError(f"单次最多导入 {max_rows} 行数据，请分批处理。")
                raw_rows.append([_cell_to_str(c) for c in row])
        finally:
            wb.close()

    non_empty_rows = [r for r in raw_rows if any(cell != "" for cell in r)]
    if not non_empty_rows:
        raise ValueError("上传文件为空，未检测到表头和数据行。")

    header_row = non_empty_rows[0]
    canonical_cols = [_canonicalize_bulk_header(h) for h in header_row]
    if "material_id" not in canonical_cols:
        raise ValueError("表头必须包含 material_id（或 ID）列。")

    data_rows = non_empty_rows[1:]
    if len(data_rows) > max_rows:
        raise ValueError(f"单次最多导入 {max_rows} 行数据，请分批处理。")

    parsed_rows: list[dict] = []
    for row_offset, raw_row in enumerate(data_rows, start=2):
        entry: dict[str, object] = {"_row_num": row_offset}
        for col_idx, col_key in enumerate(canonical_cols):
            if not col_key:
                continue
            val = raw_row[col_idx] if col_idx < len(raw_row) else ""
            if col_key not in entry or (entry[col_key] == "" and val != ""):
                entry[col_key] = val
        parsed_rows.append(entry)

    used_headers = list(dict.fromkeys(c for c in canonical_cols if c))
    return used_headers, parsed_rows


def _parse_choice_value(raw_val: str, choices) -> str | None:
    cleaned = strip_nul(raw_val).strip()
    if not cleaned:
        return None
    val_map = {str(v).casefold(): str(v) for v, _ in choices}
    label_map = {str(lbl).casefold(): str(v) for v, lbl in choices}
    return val_map.get(cleaned.casefold()) or label_map.get(cleaned.casefold())


def preview_and_apply_bulk_metadata(
    user,
    rows: list[dict],
    *,
    dry_run: bool = True,
    token=None,
    enqueue_index_fn=None,
    scope_group_ids: set[int] | None = None,
    atomic_batch: bool = False,
) -> dict:
    """Validate, preview diffs, and optionally atomically apply bulk metadata CSV/XLSX updates."""
    from .audit import build_audit_diff
    from .material_ops import (
        matches_version_token,
        normalize_tags_value,
        version_token_for_datetime,
    )
    from .notifications import notify_lifecycle_changed, notify_review_assigned

    is_admin = bool(
        (user.is_staff or user.is_superuser)
        and not is_restricted_security_role(user)
        and not (token is not None and token.is_group_scoped)
    )
    managed_ids = None if is_admin else (managed_group_id_set(user, token=token) or set())

    active_categories = list(MaterialCategory.objects.filter(is_active=True))
    cat_by_id = {c.pk: c for c in active_categories}
    cat_by_name = {c.name.strip().casefold(): c for c in active_categories}
    journal_lookup = build_active_journal_lookup()

    reviewer_usernames = {
        strip_nul(str(row.get("assigned_reviewer") or "")).strip().lower()
        for row in rows
        if strip_nul(str(row.get("assigned_reviewer") or "")).strip()
        and strip_nul(str(row.get("assigned_reviewer") or "")).strip() != "__CLEAR__"
    }
    reviewer_by_lower: dict[str, object] = {}
    reviewer_member_groups: dict[int, set[int]] = {}
    if reviewer_usernames:
        user_model = get_user_model()
        found_reviewers = list(
            user_model.objects.annotate(_uname_lower=Lower("username"))
            .filter(_uname_lower__in=reviewer_usernames)
            .select_related("account_state")
        )
        reviewer_by_lower = {u.username.casefold(): u for u in found_reviewers}
        rev_ids = [u.pk for u in found_reviewers]
        if rev_ids:
            for uid in rev_ids:
                reviewer_member_groups[uid] = set()
            for uid, gid in GroupMembership.objects.filter(user_id__in=rev_ids).values_list("user_id", "group_id"):
                reviewer_member_groups[uid].add(gid)
            for uid, gid in ArchiveGroup.members.through.objects.filter(user_id__in=rev_ids).values_list(
                "user_id", "archivegroup_id"
            ):
                reviewer_member_groups[uid].add(gid)
            for uid, gid in ArchiveGroup.managers.through.objects.filter(user_id__in=rev_ids).values_list(
                "user_id", "archivegroup_id"
            ):
                reviewer_member_groups[uid].add(gid)

    parsed_ids: list[int] = []
    for row in rows:
        mid = parse_ascii_int(row.get("material_id"), min_value=1, max_value=MAX_DB_INT32)
        if mid is not None:
            parsed_ids.append(mid)

    accessible_qs = accessible_materials(user, token=token)
    if scope_group_ids is not None:
        if not scope_group_ids:
            accessible_qs = accessible_qs.none()
        else:
            accessible_qs = accessible_qs.filter(groups__id__in=scope_group_ids).distinct()
    accessible_map = {
        m.pk: m
        for m in accessible_qs.filter(pk__in=set(parsed_ids))
        .select_related(
            "folder",
            "folder__group",
            "category",
            "publication",
            "publication__journal",
            "uploaded_by",
            "assigned_reviewer",
        )
        .prefetch_related("groups")
    }

    pub_field_keys = (
        "authors",
        "author_role",
        "corresponding_authors",
        "publication_year",
        "publication_month",
        "publication_date",
        "journal_name",
        "volume",
        "issue",
        "pages",
        "doi",
        "url",
    )

    results: list[dict] = []
    valid_count = 0
    updated_count = 0
    error_count = 0
    conflict_count = 0
    acl_error_count = 0
    reindexed_mids: list[int] = []
    reindexed_vids: list[int] = []

    def _plan_row(row: dict, locked: Material) -> tuple[dict, dict, list[str], list[str], dict]:
        """Validate proposed changes against `locked`; return (mat_updates, pub_updates, errors, acl_errors, diffs)."""
        errs: list[str] = []
        acl_errs: list[str] = []
        mat_updates: dict[str, object] = {}
        pub_updates: dict[str, object] = {}
        before_snap: dict[str, object] = {}
        after_snap: dict[str, object] = {}

        def _val(key: str) -> str:
            return strip_nul(str(row.get(key) or "")).strip()

        raw_title = _val("title")
        if raw_title:
            if len(raw_title) > 255:
                errs.append("标题长度不能超过 255 字符。")
            elif raw_title != locked.title:
                mat_updates["title"] = raw_title
                before_snap["title"] = locked.title
                after_snap["title"] = raw_title

        raw_desc = _val("description")
        if raw_desc:
            new_desc = "" if raw_desc == "__CLEAR__" else raw_desc
            if new_desc != (locked.description or ""):
                mat_updates["description"] = new_desc
                before_snap["description"] = locked.description or ""
                after_snap["description"] = new_desc

        raw_cat = _val("category")
        if raw_cat:
            if raw_cat == "__CLEAR__":
                if locked.category_id is not None:
                    mat_updates["category"] = None
                    before_snap["category"] = locked.category.name if locked.category else ""
                    after_snap["category"] = ""
            else:
                cat_pk = parse_ascii_int(raw_cat, min_value=1, max_value=MAX_DB_INT32)
                cat_obj = cat_by_id.get(cat_pk) if cat_pk is not None else cat_by_name.get(raw_cat.casefold())
                if cat_obj is None:
                    errs.append(f"分类不存在或已停用：{raw_cat}")
                elif locked.category_id != cat_obj.pk:
                    mat_updates["category"] = cat_obj
                    before_snap["category"] = locked.category.name if locked.category else ""
                    after_snap["category"] = cat_obj.name

        raw_tags = _val("tags")
        if raw_tags:
            if raw_tags == "__CLEAR__":
                if locked.tags:
                    mat_updates["tags"] = ""
                    before_snap["tags"] = locked.tags
                    after_snap["tags"] = ""
            else:
                try:
                    norm_tags = normalize_tags_value(raw_tags)
                except ValidationError as exc:
                    errs.append("; ".join(exc.messages))
                else:
                    if norm_tags != (locked.tags or ""):
                        mat_updates["tags"] = norm_tags
                        before_snap["tags"] = locked.tags or ""
                        after_snap["tags"] = norm_tags

        raw_rt = _val("record_type")
        target_rt = locked.record_type
        if raw_rt:
            parsed_rt = _parse_choice_value(raw_rt, Material.RecordType.choices)
            if parsed_rt is None:
                errs.append(f"无效的资料类型：{raw_rt}")
            else:
                target_rt = parsed_rt
                if parsed_rt != locked.record_type:
                    mat_updates["record_type"] = parsed_rt
                    before_snap["record_type"] = locked.record_type
                    after_snap["record_type"] = parsed_rt

        raw_doc_date = _val("document_date")
        if raw_doc_date:
            if raw_doc_date == "__CLEAR__":
                if locked.document_date is not None:
                    mat_updates["document_date"] = None
                    before_snap["document_date"] = locked.document_date.isoformat()
                    after_snap["document_date"] = ""
            else:
                parsed_dd = parse_safe_date(raw_doc_date)
                if parsed_dd is None:
                    errs.append(f"资料日期格式无效（需 YYYY-MM-DD）：{raw_doc_date}")
                elif target_rt == Material.RecordType.PUBLICATION:
                    errs.append("已发表成果请使用 publication_date 而非 document_date。")
                elif locked.document_date != parsed_dd:
                    mat_updates["document_date"] = parsed_dd
                    before_snap["document_date"] = locked.document_date.isoformat() if locked.document_date else ""
                    after_snap["document_date"] = parsed_dd.isoformat()

        raw_lc = _val("lifecycle_status")
        if raw_lc:
            parsed_lc = _parse_choice_value(raw_lc, Material.LifecycleStatus.choices)
            if parsed_lc is None:
                errs.append(f"无效的生命周期状态：{raw_lc}")
            elif parsed_lc != locked.lifecycle_status:
                involves_archive = (
                    parsed_lc == Material.LifecycleStatus.ARCHIVED
                    or locked.lifecycle_status == Material.LifecycleStatus.ARCHIVED
                )
                if involves_archive and not is_admin:
                    active_gids = {g.pk for g in locked.groups.all() if g.is_active}
                    if not active_gids or not active_gids.issubset(managed_ids or set()):
                        acl_errs.append("仅项目负责人或管理员可归档或解除归档资料。")
                mat_updates["lifecycle_status"] = parsed_lc
                before_snap["lifecycle_status"] = locked.lifecycle_status
                after_snap["lifecycle_status"] = parsed_lc

        raw_rev = _val("assigned_reviewer")
        if raw_rev:
            if raw_rev == "__CLEAR__":
                if locked.assigned_reviewer_id is not None:
                    mat_updates["assigned_reviewer"] = None
                    before_snap["assigned_reviewer"] = (
                        locked.assigned_reviewer.username if locked.assigned_reviewer else ""
                    )
                    after_snap["assigned_reviewer"] = ""
            else:
                rev_user = reviewer_by_lower.get(raw_rev.casefold())
                if rev_user is None or not getattr(rev_user, "is_active", False):
                    errs.append(f"指派审阅人不存在或已停用：{raw_rev}")
                elif is_restricted_security_role(rev_user):
                    errs.append(f"系统运维员或安全审计员不能作为资料审阅人：{rev_user.username}")
                else:
                    if not is_unrestricted_staff(rev_user):
                        non_public_gids = {g.pk for g in locked.groups.all() if g.is_active and not g.is_public}
                        if (
                            locked.folder_id
                            and locked.folder is not None
                            and locked.folder.group.is_active
                            and not locked.folder.group.is_public
                        ):
                            non_public_gids.add(locked.folder.group_id)
                        if non_public_gids and not non_public_gids.issubset(
                            reviewer_member_groups.get(rev_user.pk, set())
                        ):
                            errs.append(f"指派审阅人 {rev_user.username} 不是该资料所属项目组的有效成员。")
                    if locked.assigned_reviewer_id != rev_user.pk:
                        mat_updates["assigned_reviewer"] = rev_user
                        before_snap["assigned_reviewer"] = (
                            locked.assigned_reviewer.username if locked.assigned_reviewer else ""
                        )
                        after_snap["assigned_reviewer"] = rev_user.username

        raw_due_date = _val("due_date")
        if raw_due_date:
            if raw_due_date == "__CLEAR__":
                if locked.due_date is not None:
                    mat_updates["due_date"] = None
                    before_snap["due_date"] = locked.due_date.isoformat()
                    after_snap["due_date"] = ""
            else:
                parsed_due = parse_safe_date(raw_due_date)
                if parsed_due is None:
                    errs.append(f"审阅截止日期格式无效（需 YYYY-MM-DD）：{raw_due_date}")
                elif locked.due_date != parsed_due:
                    mat_updates["due_date"] = parsed_due
                    before_snap["due_date"] = locked.due_date.isoformat() if locked.due_date else ""
                    after_snap["due_date"] = parsed_due.isoformat()

        raw_due_note = _val("due_note")
        if raw_due_note:
            if raw_due_note == "__CLEAR__":
                if locked.due_note:
                    mat_updates["due_note"] = ""
                    before_snap["due_note"] = locked.due_note
                    after_snap["due_note"] = ""
            else:
                if len(raw_due_note) > 255:
                    errs.append("审阅备注长度不能超过 255 字符。")
                elif raw_due_note != (locked.due_note or ""):
                    mat_updates["due_note"] = raw_due_note
                    before_snap["due_note"] = locked.due_note or ""
                    after_snap["due_note"] = raw_due_note

        has_pub_input = any(_val(k) for k in pub_field_keys)
        if has_pub_input:
            if target_rt != Material.RecordType.PUBLICATION:
                errs.append("仅“已发表成果”支持更新作者/期刊/DOI 等书目字段。")
            else:
                existing_pub = getattr(locked, "publication", None)
                if _val("authors"):
                    val = "" if _val("authors") == "__CLEAR__" else _val("authors")
                    cur = existing_pub.authors if existing_pub else ""
                    if val != cur:
                        pub_updates["authors"] = val
                        before_snap["authors"] = cur
                        after_snap["authors"] = val
                if _val("author_role"):
                    raw_role = _val("author_role")
                    if raw_role == "__CLEAR__":
                        cur = existing_pub.author_role if existing_pub else ""
                        if cur != "":
                            pub_updates["author_role"] = ""
                            before_snap["author_role"] = cur
                            after_snap["author_role"] = ""
                    else:
                        parsed_role = _parse_choice_value(raw_role, PublicationMetadata.AuthorRole.choices)
                        if parsed_role is None:
                            errs.append(f"无效的署名角色：{raw_role}")
                        else:
                            cur = existing_pub.author_role if existing_pub else ""
                            if parsed_role != cur:
                                pub_updates["author_role"] = parsed_role
                                before_snap["author_role"] = cur
                                after_snap["author_role"] = parsed_role
                if _val("corresponding_authors"):
                    val = "" if _val("corresponding_authors") == "__CLEAR__" else _val("corresponding_authors")[:500]
                    cur = existing_pub.corresponding_authors if existing_pub else ""
                    if val != cur:
                        pub_updates["corresponding_authors"] = val
                        before_snap["corresponding_authors"] = cur
                        after_snap["corresponding_authors"] = val
                if _val("publication_year"):
                    yr = parse_ascii_int(_val("publication_year"), min_value=1500, max_value=2200)
                    if yr is None:
                        errs.append(f"无效的发表年份（需 1500–2200）：{_val('publication_year')}")
                    else:
                        cur = existing_pub.publication_year if existing_pub else None
                        if yr != cur:
                            pub_updates["publication_year"] = yr
                            before_snap["publication_year"] = cur
                            after_snap["publication_year"] = yr
                if _val("publication_month"):
                    mo = parse_ascii_int(_val("publication_month"), min_value=1, max_value=12)
                    if mo is None:
                        errs.append(f"无效的发表月份（需 1–12）：{_val('publication_month')}")
                    else:
                        cur = existing_pub.publication_month if existing_pub else None
                        if mo != cur:
                            pub_updates["publication_month"] = mo
                            before_snap["publication_month"] = cur
                            after_snap["publication_month"] = mo
                if _val("publication_date"):
                    pdate = parse_safe_date(_val("publication_date"))
                    if pdate is None:
                        errs.append(f"发表日期格式无效（需 YYYY-MM-DD）：{_val('publication_date')}")
                    else:
                        cur = existing_pub.publication_date if existing_pub else None
                        if pdate != cur:
                            pub_updates["publication_date"] = pdate
                            pub_updates["publication_year"] = pdate.year
                            pub_updates["publication_month"] = pdate.month
                            before_snap["publication_date"] = cur.isoformat() if cur else ""
                            after_snap["publication_date"] = pdate.isoformat()
                if _val("journal_name"):
                    j_val = _val("journal_name")[:255]
                    cur_j = existing_pub.displayed_journal if existing_pub else ""
                    matched_j = match_active_journal(j_val, journal_lookup=journal_lookup)
                    resolved_jname = matched_j.name if matched_j else j_val
                    if resolved_jname != cur_j or (
                        matched_j and getattr(existing_pub, "journal_id", None) != matched_j.pk
                    ):
                        pub_updates["journal"] = matched_j
                        pub_updates["journal_name"] = resolved_jname
                        before_snap["journal_name"] = cur_j
                        after_snap["journal_name"] = resolved_jname
                for simple_key, max_len in (
                    ("volume", 80),
                    ("issue", 80),
                    ("pages", 120),
                    ("doi", 255),
                    ("url", 500),
                ):
                    raw_simple = _val(simple_key)
                    if raw_simple:
                        val = "" if raw_simple == "__CLEAR__" else raw_simple[:max_len]
                        cur = getattr(existing_pub, simple_key, "") if existing_pub else ""
                        if val != cur:
                            pub_updates[simple_key] = val
                            before_snap[simple_key] = cur
                            after_snap[simple_key] = val

        diff_map = build_audit_diff(before_snap, after_snap)
        return mat_updates, pub_updates, errs, acl_errs, diff_map

    rolled_back = False
    with contextlib.ExitStack() as batch_stack:
        if not dry_run and atomic_batch:
            batch_stack.enter_context(transaction.atomic())

        for idx, row in enumerate(rows, start=1):
            row_num = int(row.get("_row_num") or idx + 1)
            raw_mid = strip_nul(str(row.get("material_id") or "")).strip()
            mid = parse_ascii_int(raw_mid, min_value=1, max_value=MAX_DB_INT32)
            if mid is None:
                error_count += 1
                results.append(
                    {
                        "row_num": row_num,
                        "material_id": raw_mid,
                        "title": "",
                        "status": "error",
                        "status_label": "参数错误",
                        "errors": [f"无效的资料 ID：{raw_mid or '（空）'}"],
                        "changes": [],
                        "expected_updated_at": "",
                    }
                )
                continue

            mat = accessible_map.get(mid)
            if mat is None:
                acl_error_count += 1
                results.append(
                    {
                        "row_num": row_num,
                        "material_id": mid,
                        "title": "",
                        "status": "acl_error",
                        "status_label": "无权限或不存在",
                        "errors": ["资料不存在或当前账户无访问权限。"],
                        "changes": [],
                        "expected_updated_at": "",
                    }
                )
                continue

            if not can_edit_material(user, mat, managed_group_ids=managed_ids, token=token):
                acl_error_count += 1
                results.append(
                    {
                        "row_num": row_num,
                        "material_id": mid,
                        "title": mat.title,
                        "status": "acl_error",
                        "status_label": "无编辑权限",
                        "errors": ["当前账户无权编辑该资料（或资料/目录已锁定）。"],
                        "changes": [],
                        "expected_updated_at": "",
                    }
                )
                continue

            raw_expected = strip_nul(str(row.get("expected_updated_at") or "")).strip()
            current_token = version_token_for_datetime(mat.updated_at)
            if raw_expected:
                matched, _ = matches_version_token(raw_expected, mat.updated_at)
                if not matched:
                    conflict_count += 1
                    results.append(
                        {
                            "row_num": row_num,
                            "material_id": mid,
                            "title": mat.title,
                            "status": "conflict",
                            "status_label": "版本冲突 (409)",
                            "errors": ["该资料已被他人更新，请重新导出最新数据后再修改。"],
                            "changes": [],
                            "expected_updated_at": current_token,
                        }
                    )
                    continue

            mat_updates, pub_updates, errs, acl_errs, diff_map = _plan_row(row, mat)
            if acl_errs:
                acl_error_count += 1
                results.append(
                    {
                        "row_num": row_num,
                        "material_id": mid,
                        "title": mat.title,
                        "status": "acl_error",
                        "status_label": "权限受限",
                        "errors": acl_errs + errs,
                        "changes": [],
                        "expected_updated_at": current_token,
                    }
                )
                continue
            if errs:
                error_count += 1
                results.append(
                    {
                        "row_num": row_num,
                        "material_id": mid,
                        "title": mat.title,
                        "status": "error",
                        "status_label": "校验失败",
                        "errors": errs,
                        "changes": [],
                        "expected_updated_at": current_token,
                    }
                )
                continue

            changes = [
                {
                    "field": f,
                    "before": diff_map["before"].get(f),
                    "after": diff_map["after"].get(f),
                }
                for f in diff_map.get("changed_fields", [])
            ]

            if not changes:
                valid_count += 1
                results.append(
                    {
                        "row_num": row_num,
                        "material_id": mid,
                        "title": mat.title,
                        "status": "unchanged",
                        "status_label": "无变更",
                        "errors": [],
                        "changes": [],
                        "expected_updated_at": current_token,
                    }
                )
                continue

            if dry_run:
                valid_count += 1
                results.append(
                    {
                        "row_num": row_num,
                        "material_id": mid,
                        "title": mat.title,
                        "status": "ready",
                        "status_label": "待更新",
                        "errors": [],
                        "changes": changes,
                        "expected_updated_at": raw_expected or current_token,
                    }
                )
                continue

            # Confirm mode: apply each valid row inside transaction.atomic() with select_for_update + optimistic lock
            with contextlib.ExitStack() as row_stack:
                if not atomic_batch:
                    row_stack.enter_context(transaction.atomic())
                locked_qs = (
                    Material.objects.select_for_update(of=("self",))
                    .select_related(
                        "folder",
                        "folder__group",
                        "category",
                        "publication",
                        "publication__journal",
                        "uploaded_by",
                        "assigned_reviewer",
                    )
                    .prefetch_related("groups")
                    .filter(pk=mid, deleted_at__isnull=True)
                )
                locked = locked_qs.first()
                in_scope = True
                if scope_group_ids is not None and locked is not None:
                    in_scope = any(g.pk in scope_group_ids for g in locked.groups.all() if g.is_active)
                if (
                    locked is None
                    or not in_scope
                    or (locked.folder_id and locked.folder.deleted_at is not None)
                    or not accessible_materials(user, token=token).filter(pk=locked.pk).exists()
                ):
                    acl_error_count += 1
                    results.append(
                        {
                            "row_num": row_num,
                            "material_id": mid,
                            "title": "",
                            "status": "acl_error",
                            "status_label": "无权限或不存在",
                            "errors": ["资料不存在或当前账户无访问权限。"],
                            "changes": [],
                            "expected_updated_at": "",
                        }
                    )
                    continue

                if not can_edit_material(user, locked, managed_group_ids=managed_ids, token=token):
                    acl_error_count += 1
                    results.append(
                        {
                            "row_num": row_num,
                            "material_id": mid,
                            "title": locked.title,
                            "status": "acl_error",
                            "status_label": "无编辑权限",
                            "errors": ["当前账户无权编辑该资料（或资料/目录已锁定）。"],
                            "changes": [],
                            "expected_updated_at": "",
                        }
                    )
                    continue

                locked_token = version_token_for_datetime(locked.updated_at)
                if raw_expected:
                    matched, _ = matches_version_token(raw_expected, locked.updated_at)
                    if not matched:
                        conflict_count += 1
                        results.append(
                            {
                                "row_num": row_num,
                                "material_id": mid,
                                "title": locked.title,
                                "status": "conflict",
                                "status_label": "版本冲突 (409)",
                                "errors": ["检测到并发修改冲突：该资料在预检后已被他人更新。"],
                                "changes": [],
                                "expected_updated_at": locked_token,
                            }
                        )
                        continue

                mat_updates, pub_updates, errs, acl_errs, diff_map = _plan_row(row, locked)
                if acl_errs:
                    acl_error_count += 1
                    results.append(
                        {
                            "row_num": row_num,
                            "material_id": mid,
                            "title": locked.title,
                            "status": "acl_error",
                            "status_label": "权限受限",
                            "errors": acl_errs + errs,
                            "changes": [],
                            "expected_updated_at": locked_token,
                        }
                    )
                    continue
                if errs:
                    error_count += 1
                    results.append(
                        {
                            "row_num": row_num,
                            "material_id": mid,
                            "title": locked.title,
                            "status": "error",
                            "status_label": "校验失败",
                            "errors": errs,
                            "changes": [],
                            "expected_updated_at": locked_token,
                        }
                    )
                    continue

                if not diff_map.get("changed_fields"):
                    valid_count += 1
                    results.append(
                        {
                            "row_num": row_num,
                            "material_id": mid,
                            "title": locked.title,
                            "status": "unchanged",
                            "status_label": "无变更",
                            "errors": [],
                            "changes": [],
                            "expected_updated_at": locked_token,
                        }
                    )
                    continue

                old_lifecycle = locked.lifecycle_status
                old_reviewer_id = locked.assigned_reviewer_id
                update_fields = list(mat_updates.keys())
                for field_name, field_val in mat_updates.items():
                    setattr(locked, field_name, field_val)
                if locked.record_type == Material.RecordType.PUBLICATION and locked.document_date is not None:
                    locked.document_date = None
                    if "document_date" not in update_fields:
                        update_fields.append("document_date")
                update_fields.append("updated_at")
                locked.save(update_fields=update_fields)

                if pub_updates:
                    pub_obj, _ = PublicationMetadata.objects.get_or_create(material=locked)
                    pub_update_fields = list(pub_updates.keys())
                    for k, v in pub_updates.items():
                        setattr(pub_obj, k, v)
                    pub_obj.save(update_fields=pub_update_fields)

                AuditLog.objects.create(
                    actor=user,
                    action="material.bulk_metadata.update",
                    object_type="Material",
                    object_id=str(locked.pk),
                    details={
                        "title": locked.title[:120],
                        **diff_map,
                    },
                )
                if "lifecycle_status" in mat_updates and old_lifecycle != locked.lifecycle_status:
                    notify_lifecycle_changed(locked, old_lifecycle, locked.lifecycle_status, actor=user)
                if (
                    "assigned_reviewer" in mat_updates
                    and locked.assigned_reviewer is not None
                    and locked.assigned_reviewer_id != old_reviewer_id
                ):
                    AuditLog.objects.create(
                        actor=user,
                        action="material.reviewer.assign",
                        object_type="Material",
                        object_id=str(locked.pk),
                        details=build_audit_diff(
                            {"assigned_reviewer_id": old_reviewer_id},
                            {"assigned_reviewer_id": locked.assigned_reviewer_id},
                        ),
                    )
                    notify_review_assigned(locked, locked.assigned_reviewer, actor=user)
                reindexed_mids.append(locked.pk)
                if locked.current_version_id:
                    reindexed_vids.append(locked.current_version_id)

                updated_count += 1
                valid_count += 1
                results.append(
                    {
                        "row_num": row_num,
                        "material_id": mid,
                        "title": locked.title,
                        "status": "updated",
                        "status_label": "已更新",
                        "errors": [],
                        "changes": [
                            {
                                "field": f,
                                "before": diff_map["before"].get(f),
                                "after": diff_map["after"].get(f),
                            }
                            for f in diff_map.get("changed_fields", [])
                        ],
                        "expected_updated_at": version_token_for_datetime(locked.updated_at),
                    }
                )

        if not dry_run and atomic_batch and (error_count or conflict_count or acl_error_count):
            transaction.set_rollback(True)
            rolled_back = True
            updated_count = 0
            reindexed_mids.clear()
            reindexed_vids.clear()
            for item in results:
                if item["status"] == "updated":
                    item["status"] = "rolled_back"
                    item["status_label"] = "已回滚"

    if reindexed_mids and enqueue_index_fn is not None:
        enqueue_index_fn(reindexed_mids, version_ids=reindexed_vids)

    return {
        "dry_run": dry_run,
        "atomic_batch": bool(atomic_batch),
        "rolled_back": rolled_back,
        "total_rows": len(rows),
        "valid_count": valid_count,
        "updated_count": updated_count,
        "error_count": error_count,
        "conflict_count": conflict_count,
        "acl_error_count": acl_error_count,
        "has_conflicts": conflict_count > 0,
        "updated_material_ids": reindexed_mids,
        "rows": results,
    }


def bulk_metadata_template_response(materials, fmt: str = "xlsx") -> HttpResponse:
    from .material_ops import version_token_for_datetime

    rows = []
    for mat in materials:
        pub = getattr(mat, "publication", None) if mat.record_type == Material.RecordType.PUBLICATION else None
        rows.append(
            [
                mat.pk,
                version_token_for_datetime(mat.updated_at),
                mat.title,
                mat.description or "",
                mat.category.name if mat.category_id and mat.category else "",
                mat.tags or "",
                mat.record_type,
                mat.document_date.isoformat() if mat.document_date else "",
                mat.lifecycle_status,
                mat.assigned_reviewer.username if mat.assigned_reviewer_id and mat.assigned_reviewer else "",
                mat.due_date.isoformat() if mat.due_date else "",
                mat.due_note or "",
                pub.authors if pub else "",
                pub.author_role if pub else "",
                pub.corresponding_authors if pub else "",
                pub.publication_year if pub and pub.publication_year else "",
                pub.publication_month if pub and pub.publication_month else "",
                pub.publication_date.isoformat() if pub and pub.publication_date else "",
                pub.displayed_journal if pub else "",
                pub.volume if pub else "",
                pub.issue if pub else "",
                pub.pages if pub else "",
                pub.doi if pub else "",
                pub.url if pub else "",
            ]
        )
    normalized_fmt = "csv" if (fmt or "").strip().lower() == "csv" else "xlsx"
    if normalized_fmt == "xlsx":
        content = spreadsheet([BULK_METADATA_TEMPLATE_HEADERS, *rows], sheet_name="批量元数据模板")
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename = "bulk-metadata-template.xlsx"
    else:
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(BULK_METADATA_TEMPLATE_HEADERS)
        for row in rows:
            writer.writerow([sanitize_csv_cell(val) for val in row])
        content = "\ufeff" + output.getvalue()
        content_type = "text/csv; charset=utf-8"
        filename = "bulk-metadata-template.csv"
    response = HttpResponse(content, content_type=content_type)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


MAX_COMPILATION_ITEMS = 200
MAX_COMPILATION_BYTES = 1024**3


def build_compilation_bundle(
    items,
    *,
    user=None,
    title: str = "年度 / 基金科研成果汇编",
    filters: dict | None = None,
    token=None,
) -> tuple[object, dict]:
    """Compile ACL-filtered publications into a ZIP bundle (summary.xlsx + REPORT.md + references.bib + attachments/)."""
    raw_items = list(items)
    if user is not None:
        raw_ids = [m.pk for m in raw_items if getattr(m, "pk", None)]
        if raw_ids:
            accessible_by_id = {
                m.pk: m
                for m in accessible_materials(user, token=token)
                .filter(pk__in=raw_ids)
                .select_related(
                    "folder", "folder__group", "publication", "publication__journal", "category", "current_version"
                )
                .prefetch_related("groups")
            }
            compiled_items = [accessible_by_id[mid] for mid in raw_ids if mid in accessible_by_id]
        else:
            compiled_items = []
    else:
        compiled_items = raw_items

    total_bytes = sum(m.current_version.file_size for m in compiled_items if m.current_version_id)
    if len(compiled_items) > MAX_COMPILATION_ITEMS or total_bytes > MAX_COMPILATION_BYTES:
        raise ValueError(
            f"成果汇编超出安全上限（单次最多 {MAX_COMPILATION_ITEMS} 项、佐证附件总大小不超过 1 GB），请先缩小筛选范围。"
        )

    allowed_group_ids = visible_group_id_set(user, token=token) if user is not None else _UNSET
    summary_headers = [
        *HEADERS,
        "中科院分区",
        "CCF等级",
        "影响因子",
        "ISSN",
        "佐证附件",
    ]

    output = tempfile.TemporaryFile()
    attachment_count = 0
    year_counts: dict[str, int] = {}
    cas_counts: dict[str, int] = {}
    ccf_counts: dict[str, int] = {}
    role_counts: dict[str, int] = {}

    try:
        used_names: set[str] = {"summary.xlsx", "report.md", "references.bib", "readme_skipped.txt"}
        detail_rows: list[list] = []
        report_entries: list[str] = []
        skipped_files: list[dict] = []

        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
            for idx, item in enumerate(compiled_items, start=1):
                pub = getattr(item, "publication", None)
                journal_obj = getattr(pub, "journal", None) if pub and getattr(pub, "journal_id", None) else None
                cas_val = (getattr(journal_obj, "cas_partition", "") or "").strip() if journal_obj else ""
                ccf_val = (getattr(journal_obj, "ccf_rank", "") or "").strip() if journal_obj else ""
                if_val = (
                    str(journal_obj.impact_factor)
                    if (journal_obj and getattr(journal_obj, "impact_factor", None) is not None)
                    else ""
                )
                issn_val = (getattr(journal_obj, "issn", "") or "").strip() if journal_obj else ""

                yr_key = str(pub.publication_year) if (pub and pub.publication_year) else "未标注年份"
                year_counts[yr_key] = year_counts.get(yr_key, 0) + 1
                cas_key = cas_val or "未标注"
                cas_counts[cas_key] = cas_counts.get(cas_key, 0) + 1
                ccf_key = f"CCF {ccf_val}" if ccf_val else "未标注"
                ccf_counts[ccf_key] = ccf_counts.get(ccf_key, 0) + 1
                role_key = (pub.author_role_label if pub else "") or "未标注"
                role_counts[role_key] = role_counts.get(role_key, 0) + 1

                ver = item.current_version if item.current_version_id else None
                att_path = ""
                att_skip_note = ""
                if ver and ver.original_file:
                    leaf = _safe_archive_leaf(ver.original_name, f"evidence_{item.pk}")
                    candidate = f"attachments/{idx:03d}_{item.pk}_{leaf}"
                    if candidate.casefold() in used_names:
                        candidate = f"attachments/{idx:03d}_{item.pk}_{uuid.uuid4().hex[:6]}_{leaf}"
                    try:
                        _write_archive_material_file(archive, candidate, item, ver, user=user)
                        used_names.add(candidate.casefold())
                        att_path = candidate
                        attachment_count += 1
                    except EncryptedPdfWatermarkError:
                        att_path = ""
                        att_skip_note = "已跳过（加密 PDF 无法嵌入水印）"
                        skipped_files.append(
                            {
                                "material_id": item.pk,
                                "title": item.title,
                                "original_name": ver.original_name,
                                "reason": "encrypted_pdf_watermark_unsupported",
                            }
                        )
                    except OSError:
                        att_path = ""

                base_row = publication_row(item, user=user, allowed_group_ids=allowed_group_ids)
                detail_rows.append([*base_row, cas_val, ccf_val, if_val, issn_val, att_path or att_skip_note])

                metrics_parts = []
                if cas_val:
                    metrics_parts.append(f"中科院 {cas_val}")
                if ccf_val:
                    metrics_parts.append(f"CCF {ccf_val}")
                if if_val:
                    metrics_parts.append(f"IF {if_val}")
                if pub and pub.author_role_label:
                    metrics_parts.append(pub.author_role_label)
                metrics_str = " · ".join(metrics_parts)
                att_display = f"`{att_path}`" if att_path else (att_skip_note or "无附件")
                report_entries.append(
                    "\n".join(
                        [
                            f"### {idx}. {item.title}",
                            f"- **GB/T 7714**：{format_citation_gbt7714(item)}",
                            f"- **IEEE**：{format_citation_ieee(item, index=idx)}",
                            f"- **期刊指标 / 署名**：{metrics_str or '—'}",
                            f"- **佐证附件**：{att_display}",
                            "",
                        ]
                    )
                )

            # Build multi-sheet Excel workbook (成果明细 + 统计汇总)
            wb = Workbook(write_only=True)
            ws_detail = wb.create_sheet(title="成果明细")
            _write_sheet_rows(ws_detail, [summary_headers, *detail_rows], styled=True, sanitize_formulas=True)

            ws_stats = wb.create_sheet(title="统计汇总")
            stat_rows: list[list] = [
                ["统计维度", "分类项", "篇数"],
                ["总计", "全部成果", len(compiled_items)],
                ["总计", "含佐证附件", attachment_count],
            ]
            for yr_k, cnt in sorted(year_counts.items(), key=lambda kv: kv[0], reverse=True):
                stat_rows.append(["发表年份", yr_k, cnt])
            for cas_k, cnt in sorted(cas_counts.items()):
                stat_rows.append(["中科院分区", cas_k, cnt])
            for ccf_k, cnt in sorted(ccf_counts.items()):
                stat_rows.append(["CCF等级", ccf_k, cnt])
            for role_k, cnt in sorted(role_counts.items()):
                stat_rows.append(["署名角色", role_k, cnt])
            _write_sheet_rows(ws_stats, stat_rows, styled=True, sanitize_formulas=True)

            xlsx_buf = io.BytesIO()
            wb.save(xlsx_buf)
            archive.writestr("summary.xlsx", xlsx_buf.getvalue())

            # Build Markdown report
            filter_desc = ", ".join(f"{k}={v}" for k, v in (filters or {}).items() if v) or "全部可访问成果"
            report_lines = [
                f"# {title or '年度 / 基金科研成果汇编'}",
                "",
                f"- 编制时间：{timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S')}",
                f"- 筛选条件：{filter_desc}",
                f"- 收录成果总数：{len(compiled_items)}",
                f"- 附带佐证原件：{attachment_count}",
                "",
                "## 分类统计概览",
                "",
                "| 维度 | 类别 | 数量 |",
                "|---|---|---|",
            ]
            for dim, cat_label, cnt in stat_rows[1:]:
                report_lines.append(f"| {dim} | {cat_label} | {cnt} |")
            report_lines.extend(["", "## 成果目录与标准引文", "", *report_entries])
            if skipped_files:
                report_lines.extend(["", "## 已跳过加密 PDF 附件", ""])
                for sk in skipped_files:
                    report_lines.append(
                        f"- {sk['title']}（`{sk['original_name']}`）：加密 PDF 无法嵌入动态水印，已跳过"
                    )

            archive.writestr("REPORT.md", ("\n".join(report_lines)).encode("utf-8"))
            archive.writestr("references.bib", build_folder_bibtex(compiled_items).encode("utf-8"))
            if skipped_files:
                archive.writestr("README_SKIPPED.txt", _format_skipped_readme(skipped_files).encode("utf-8"))

        output.seek(0)
        stats = {
            "item_count": len(compiled_items),
            "attachment_count": attachment_count,
            "skipped_count": len(skipped_files),
            "skipped_files": skipped_files,
            "year_counts": year_counts,
            "cas_counts": cas_counts,
            "ccf_counts": ccf_counts,
            "role_counts": role_counts,
        }
        return output, stats
    except Exception:
        output.close()
        raise
