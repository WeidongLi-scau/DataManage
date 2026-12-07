"""Permission-filtered publication exports; generated entirely from current metadata."""

import csv
import io
import re
from xml.etree.ElementTree import Element, SubElement, tostring
import zipfile

from django.http import HttpResponse

from ..permissions import _UNSET, visible_group_id_set, visible_material_groups
from .bibliography import parse_author_list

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


def bibliography(material):
    bib_fields = _publication_bib_fields(material)
    values = dict(
        zip(
            ["title", "author", "year", "month", "date", "journal", "volume", "number", "pages", "doi", "url"],
            bib_fields,
            strict=True,
        )
    )

    def escape(value):
        return (
            re.sub(
                r"[\\{}]", lambda match: {"\\": r"\textbackslash{}", "{": r"\{", "}": r"\}"}[match.group()], str(value)
            )
            .replace("\r", " ")
            .replace("\n", " ")
        )

    fields = [f"  {key} = {{{escape(value)}}}" for key, value in values.items() if value != ""]
    return f"@article{{material{material.pk},\n" + ",\n".join(fields) + "\n}\n"


_split_authors = parse_author_list


def format_citation_gbt7714(material):
    """Format a GB/T 7714-2015 bibliographic reference string."""
    pub = getattr(material, "publication", None)
    authors = _split_authors(pub.authors if pub else "")
    if len(authors) > 3:
        author_str = ", ".join(authors[:3]) + ", 等"
    elif authors:
        author_str = ", ".join(authors)
    else:
        author_str = ""
    title = (material.title or "").strip().rstrip(".")
    journal = (pub.displayed_journal if pub else "").strip()
    year = (
        str(pub.publication_year or (pub.publication_date.year if pub and pub.publication_date else "")) if pub else ""
    )
    volume = (pub.volume if pub else "").strip()
    issue = (pub.issue if pub else "").strip()
    pages = re.sub(r"--+", "–", (pub.pages if pub else "").strip())
    doi = (pub.doi if pub else "").strip()

    prefix = f"{author_str}. " if author_str else ""
    body = f"{prefix}{title}[J]."
    tail_parts = []
    if journal:
        tail_parts.append(journal)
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


def format_citation_apa(material):
    """Format an APA 7th bibliographic reference string."""
    pub = getattr(material, "publication", None)
    authors = _split_authors(pub.authors if pub else "")
    if len(authors) > 1:
        author_str = ", ".join(authors[:-1]) + ", & " + authors[-1]
    elif authors:
        author_str = authors[0]
    else:
        author_str = ""
    year = (
        str(pub.publication_year or (pub.publication_date.year if pub and pub.publication_date else "")) if pub else ""
    )
    year_str = f"({year})" if year else "(n.d.)"
    title = (material.title or "").strip().rstrip(".")
    journal = (pub.displayed_journal if pub else "").strip()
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
    if journal:
        venue_bits.append(journal)
    if volume and issue:
        venue_bits.append(f"{volume}({issue})")
    elif volume:
        venue_bits.append(volume)
    if pages:
        venue_bits.append(pages)
    if venue_bits:
        parts.append(", ".join(venue_bits) + ".")
    if doi:
        doi_link = doi if doi.startswith(("http://", "https://")) else f"https://doi.org/{doi}"
        parts.append(doi_link)
    elif url:
        parts.append(url)
    return " ".join(parts)


def spreadsheet(rows):
    # Inline strings preserve DOI/page formatting and never become Excel formulas.
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    sheet = Element("worksheet", xmlns=ns)
    data = SubElement(sheet, "sheetData")
    for row in rows:
        output_row = SubElement(data, "row")
        for value in row:
            cell = SubElement(output_row, "c", t="inlineStr")
            text = SubElement(SubElement(cell, "is"), "t", {"{http://www.w3.org/XML/1998/namespace}space": "preserve"})
            text.text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(value))
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>',
        )
        archive.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        )
        archive.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{ns}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="成果清单" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        )
        archive.writestr("xl/worksheets/sheet1.xml", tostring(sheet, encoding="utf-8", xml_declaration=True))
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
