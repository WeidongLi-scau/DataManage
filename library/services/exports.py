"""Permission-filtered publication exports; generated entirely from current metadata."""

import csv
import io
import json
from pathlib import Path
import re
import tempfile
import uuid
from xml.etree.ElementTree import Element, SubElement, tostring
import zipfile

from django.http import HttpResponse
from django.utils import timezone

from ..models import Folder, Material
from ..permissions import _UNSET, accessible_materials, visible_group_id_set, visible_material_groups
from .bibliography import parse_author_list
from .folders import descendants, visible_folders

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
                if not version or not version.original_file or item.folder_id not in folders:
                    continue
                leaf_name = Path(version.original_name.replace("\\", "/")).name or f"material_{item.pk}"
                rel_dir = _relative(folders[item.folder_id])
                archive_name = f"{rel_dir}/{leaf_name}" if rel_dir else leaf_name
                if archive_name.casefold() in used:
                    archive_name = f"{rel_dir}/{item.pk}-{leaf_name}" if rel_dir else f"{item.pk}-{leaf_name}"
                while archive_name.casefold() in used:
                    suffix = f"{item.pk}-{uuid.uuid4().hex[:8]}-{leaf_name}"
                    archive_name = f"{rel_dir}/{suffix}" if rel_dir else suffix
                used.add(archive_name.casefold())
                archive_paths[item.pk] = archive_name
                with (
                    version.original_file.open("rb") as source,
                    archive.open(archive_name, "w", force_zip64=True) as destination,
                ):
                    while chunk := source.read(1024 * 1024):
                        destination.write(chunk)

            if include_manifest:
                manifest_payload = build_folder_manifest(
                    folder,
                    items,
                    folders,
                    archive_paths=archive_paths,
                    user=user,
                    allowed_group_ids=allowed_group_ids,
                )
                archive.writestr(
                    "MANIFEST.json",
                    json.dumps(manifest_payload, ensure_ascii=False, indent=2, sort_keys=True),
                )
            if include_bib:
                bib_text = build_folder_bibtex(items)
                archive.writestr("references.bib", bib_text.encode("utf-8"))
        output.seek(0)
        return output, items
    except Exception:
        output.close()
        raise
