import io
import json
import tempfile
import uuid
import zipfile

from django.db.models import QuerySet
from django.utils import timezone
from openpyxl import Workbook

from ..permissions import _UNSET, accessible_materials, visible_group_id_set
from . import exports as _exports
from .exports import (
    HEADERS,
    MAX_COMPILATION_BYTES,
    MAX_COMPILATION_ITEMS,
    EncryptedPdfWatermarkError,
    _format_skipped_readme,
    _safe_archive_leaf,
    _write_archive_material_file,
    _write_sheet_rows,
    build_folder_bibtex,
    build_materials_notes_markdown_batch,
    format_citation_apa,
    format_citation_csljson,
    format_citation_gbt7714,
    format_citation_ieee,
    format_citation_ris,
    publication_row,
)
from .validation import MAX_DB_INT32
from .validation import parse_ascii_int as _parse_ascii_int

_ORIG_HOOKS = {
    "accessible_materials": accessible_materials,
    "visible_group_id_set": visible_group_id_set,
    "HEADERS": HEADERS,
    "MAX_COMPILATION_BYTES": MAX_COMPILATION_BYTES,
    "MAX_COMPILATION_ITEMS": MAX_COMPILATION_ITEMS,
    "_format_skipped_readme": _format_skipped_readme,
    "_safe_archive_leaf": _safe_archive_leaf,
    "_write_archive_material_file": _write_archive_material_file,
    "_write_sheet_rows": _write_sheet_rows,
    "build_folder_bibtex": build_folder_bibtex,
    "build_materials_notes_markdown_batch": build_materials_notes_markdown_batch,
    "format_citation_apa": format_citation_apa,
    "format_citation_csljson": format_citation_csljson,
    "format_citation_gbt7714": format_citation_gbt7714,
    "format_citation_ieee": format_citation_ieee,
    "format_citation_ris": format_citation_ris,
    "publication_row": publication_row,
}


def _hook(name: str):
    local_val = globals()[name]
    if local_val is not _ORIG_HOOKS[name]:
        return local_val
    return getattr(_exports, name, local_val)


VALID_COMPILE_CITATION_FORMATS = ("bibtex", "gbt7714", "apa", "ieee", "ris", "csljson")


def parse_compile_ids(raw_values) -> list[int]:
    if not raw_values:
        return []
    if isinstance(raw_values, str):
        tokens = [x.strip() for x in raw_values.split(",") if x.strip()]
    else:
        tokens = []
        for item in raw_values:
            for part in str(item or "").split(","):
                part = part.strip()
                if part:
                    tokens.append(part)
    out: list[int] = []
    seen: set[int] = set()
    for tok in tokens:
        pid = _parse_ascii_int(tok, min_value=1, max_value=MAX_DB_INT32)
        if pid is not None and pid not in seen:
            seen.add(pid)
            out.append(pid)
        if len(out) > MAX_COMPILATION_ITEMS:
            break
    return out


def _summary_rows(items):
    if isinstance(items, QuerySet):
        yield from items.values_list(
            "publication__publication_year",
            "publication__journal__cas_partition",
            "publication__journal__ccf_rank",
            "current_version__original_file",
            "current_version__file_size",
        )[: MAX_COMPILATION_ITEMS + 1]
        return
    for item in items:
        pub = getattr(item, "publication", None)
        journal = getattr(pub, "journal", None) if getattr(pub, "journal_id", None) else None
        version = item.current_version if item.current_version_id else None
        yield (
            getattr(pub, "publication_year", None),
            getattr(journal, "cas_partition", ""),
            getattr(journal, "ccf_rank", ""),
            getattr(version, "original_file", None),
            getattr(version, "file_size", 0),
        )


def estimate_compilation_summary(items) -> dict:
    raw_items = list(_summary_rows(items))
    over_limit = len(raw_items) > MAX_COMPILATION_ITEMS
    bounded = raw_items[:MAX_COMPILATION_ITEMS]
    attachment_count = 0
    attachment_bytes = 0
    year_counts: dict[str, int] = {}
    cas_counts: dict[str, int] = {}
    ccf_counts: dict[str, int] = {}

    for year, partition, rank, original, size in bounded:
        yr_key = str(year) if year else "未标注年份"
        year_counts[yr_key] = year_counts.get(yr_key, 0) + 1
        cas_key = (partition or "").strip() or "未标注"
        cas_counts[cas_key] = cas_counts.get(cas_key, 0) + 1
        ccf_val = (rank or "").strip()
        ccf_key = f"CCF {ccf_val}" if ccf_val else "未标注"
        ccf_counts[ccf_key] = ccf_counts.get(ccf_key, 0) + 1
        if original:
            attachment_count += 1
            attachment_bytes += int(size or 0)

    estimated_bytes = attachment_bytes + len(bounded) * 4096
    return {
        "item_count": len(bounded),
        "over_limit": over_limit,
        "attachment_count": attachment_count,
        "attachment_bytes": attachment_bytes,
        "estimated_bytes": estimated_bytes,
        "year_counts": year_counts,
        "cas_counts": cas_counts,
        "ccf_counts": ccf_counts,
    }


def _render_custom_citations_file(compiled_items: list, citation_format: str) -> tuple[str, str]:
    fmt = (citation_format or "bibtex").strip().lower()
    if fmt == "gbt7714":
        lines = [f"[{idx}] {format_citation_gbt7714(item)}" for idx, item in enumerate(compiled_items, start=1)]
        return "citations_gbt7714.txt", "\n".join(lines) + ("\n" if lines else "")
    if fmt == "apa":
        lines = [format_citation_apa(item) for item in compiled_items]
        return "citations_apa.txt", "\n".join(lines) + ("\n" if lines else "")
    if fmt == "ieee":
        lines = [format_citation_ieee(item, index=idx) for idx, item in enumerate(compiled_items, start=1)]
        return "citations_ieee.txt", "\n".join(lines) + ("\n" if lines else "")
    if fmt == "ris":
        lines = [format_citation_ris(item).strip() for item in compiled_items]
        return "citations.ris", "\n\n".join(lines) + ("\n" if lines else "")
    if fmt == "csljson":
        payload = [format_citation_csljson(item) for item in compiled_items]
        return "citations.csl.json", json.dumps(payload, ensure_ascii=False, indent=2)
    return "", ""


def build_configured_compilation_bundle(
    items,
    *,
    user=None,
    title: str = "年度 / 基金科研成果汇编",
    filters: dict | None = None,
    token=None,
    include_pdfs: bool = True,
    include_notes: bool = False,
    include_stats_sheet: bool = True,
    citation_format: str = "bibtex",
) -> tuple[object, dict]:
    """Build configurable publication compilation ZIP bundle."""
    accessible_materials_fn = _hook("accessible_materials")
    visible_group_id_set_fn = _hook("visible_group_id_set")
    headers_list = _hook("HEADERS")
    max_items = _hook("MAX_COMPILATION_ITEMS")
    max_bytes = _hook("MAX_COMPILATION_BYTES")
    write_archive_file_fn = _hook("_write_archive_material_file")
    write_sheet_rows_fn = _hook("_write_sheet_rows")
    safe_archive_leaf_fn = _hook("_safe_archive_leaf")
    format_skipped_readme_fn = _hook("_format_skipped_readme")
    build_folder_bibtex_fn = _hook("build_folder_bibtex")
    batch_notes_fn = _hook("build_materials_notes_markdown_batch")
    publication_row_fn = _hook("publication_row")
    fmt_gbt_fn = _hook("format_citation_gbt7714")
    fmt_ieee_fn = _hook("format_citation_ieee")

    raw_items = list(items)
    if user is not None:
        raw_ids = [m.pk for m in raw_items if getattr(m, "pk", None)]
        if raw_ids:
            accessible_by_id = {
                m.pk: m
                for m in accessible_materials_fn(user, token=token)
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

    total_bytes = sum(m.current_version.file_size for m in compiled_items if include_pdfs and m.current_version_id)
    if len(compiled_items) > max_items or total_bytes > max_bytes:
        raise ValueError(
            f"成果汇编超出安全上限（单次最多 {max_items} 项、佐证附件总大小不超过 1 GB），请先缩小筛选范围。"
        )

    allowed_group_ids = visible_group_id_set_fn(user, token=token) if user is not None else _UNSET
    summary_headers = [
        *headers_list,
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
    bundle_title = (title or "").strip()[:120] or "年度 / 基金科研成果汇编"

    try:
        used_names: set[str] = {"summary.xlsx", "report.md", "references.bib", "notes.md", "readme_skipped.txt"}
        detail_rows: list[list] = []
        report_entries: list[str] = []
        skipped_files: list[dict] = []
        notes_sections: list[str] = []
        if include_notes and compiled_items:
            notes_by_id = batch_notes_fn(compiled_items, user, token=token)
            notes_sections = [notes_by_id[item.pk] for item in compiled_items if item.pk in notes_by_id]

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
                if include_pdfs and ver and ver.original_file:
                    leaf = safe_archive_leaf_fn(ver.original_name, f"evidence_{item.pk}")
                    candidate = f"attachments/{idx:03d}_{item.pk}_{leaf}"
                    if candidate.casefold() in used_names:
                        candidate = f"attachments/{idx:03d}_{item.pk}_{uuid.uuid4().hex[:6]}_{leaf}"
                    try:
                        write_archive_file_fn(archive, candidate, item, ver, user=user)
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
                elif not include_pdfs and ver and ver.original_file:
                    att_skip_note = "未包含（已配置跳过 PDF 附件）"

                base_row = publication_row_fn(item, user=user, allowed_group_ids=allowed_group_ids)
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
                            f"- **GB/T 7714**：{fmt_gbt_fn(item)}",
                            f"- **IEEE**：{fmt_ieee_fn(item, index=idx)}",
                            f"- **期刊指标 / 署名**：{metrics_str or '—'}",
                            f"- **佐证附件**：{att_display}",
                            "",
                        ]
                    )
                )

            wb = Workbook(write_only=True)
            ws_detail = wb.create_sheet(title="成果明细")
            write_sheet_rows_fn(ws_detail, [summary_headers, *detail_rows], styled=True, sanitize_formulas=True)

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

            if include_stats_sheet:
                ws_stats = wb.create_sheet(title="统计汇总")
                write_sheet_rows_fn(ws_stats, stat_rows, styled=True, sanitize_formulas=True)

            xlsx_buf = io.BytesIO()
            wb.save(xlsx_buf)
            archive.writestr("summary.xlsx", xlsx_buf.getvalue())

            filter_desc = ", ".join(f"{k}={v}" for k, v in (filters or {}).items() if v) or "全部可访问成果"
            report_lines = [
                f"# {bundle_title}",
                "",
                f"- 编制时间：{timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S')}",
                f"- 筛选条件：{filter_desc}",
                f"- 收录成果总数：{len(compiled_items)}",
                f"- 附带佐证原件：{attachment_count}",
                "",
            ]
            if include_stats_sheet:
                report_lines.extend(
                    [
                        "## 分类统计概览",
                        "",
                        "| 维度 | 类别 | 数量 |",
                        "|---|---|---|",
                    ]
                )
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
            archive.writestr("references.bib", build_folder_bibtex_fn(compiled_items).encode("utf-8"))

            custom_name, custom_content = _render_custom_citations_file(compiled_items, citation_format)
            if custom_name and custom_content:
                archive.writestr(custom_name, custom_content.encode("utf-8"))

            if include_notes:
                notes_header = f"# {bundle_title} · 科研笔记汇总（共 {len(compiled_items)} 篇）\n\n"
                notes_body = notes_header + ("\n\n---\n\n".join(notes_sections) if notes_sections else "暂无笔记内容。")
                archive.writestr("NOTES.md", notes_body.encode("utf-8"))

            if skipped_files:
                archive.writestr("README_SKIPPED.txt", format_skipped_readme_fn(skipped_files).encode("utf-8"))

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
