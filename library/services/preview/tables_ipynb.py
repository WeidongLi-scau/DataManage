import base64
import csv
import datetime as _dt
import io
import json
import zipfile

from django.conf import settings
from django.utils.safestring import mark_safe
import nh3

from .archives import _check_zip_bomb_entry, _zip_limits
from .constants import (
    _ANSI_ESCAPE_RE,
    _SAFE_MD_ATTRIBUTES,
    _SAFE_MD_CLEAN_CONTENT_TAGS,
    _SAFE_MD_TAGS,
    _SAFE_MD_URL_SCHEMES,
    PREVIEW_CODE_MAX_LINES,
    PREVIEW_IPYNB_MAX_CELLS,
    PREVIEW_IPYNB_MAX_IMAGE_BYTES,
    PREVIEW_IPYNB_MAX_OUTPUTS,
    PREVIEW_TABLE_PAGE_SIZE,
    PREVIEW_XLSX_MAX_SHEETS,
    _pkg_attr,
)
from .markdown_code import highlight_code_lines, render_markdown_preview


def parse_bounded_csv(
    text: str,
    max_rows: int | None = None,
    max_cols: int | None = None,
    *,
    delimiter: str = ",",
) -> dict:
    cfg = _pkg_attr("settings", settings)
    row_limit = max(1, int(max_rows if max_rows is not None else getattr(cfg, "PREVIEW_CSV_MAX_ROWS", 500)))
    col_limit = max(1, int(max_cols if max_cols is not None else getattr(cfg, "PREVIEW_CSV_MAX_COLS", 100)))

    cleaned_text = (text or "").replace("\x00", "")
    parsed_rows = []
    rows_truncated = False
    cols_truncated = False

    try:
        reader = csv.reader(io.StringIO(cleaned_text, newline=""), delimiter=delimiter)
        for idx, row in enumerate(reader):
            if idx == 0:
                if len(row) > col_limit:
                    cols_truncated = True
                parsed_rows.append(row[:col_limit])
                continue
            if len(parsed_rows) > row_limit:
                rows_truncated = True
                break
            if len(row) > col_limit:
                cols_truncated = True
            parsed_rows.append(row[:col_limit])
    except csv.Error:
        parsed_rows = []
        rows_truncated = False
        cols_truncated = False
        for idx, line in enumerate(cleaned_text.splitlines()):
            cells = line.split(delimiter)
            if idx > 0 and len(parsed_rows) > row_limit:
                rows_truncated = True
                break
            if len(cells) > col_limit:
                cols_truncated = True
            parsed_rows.append(cells[:col_limit])

    if not parsed_rows:
        return {
            "headers": [],
            "rows": [],
            "rows_truncated": False,
            "cols_truncated": False,
            "col_count": 0,
            "max_rows": row_limit,
            "max_cols": col_limit,
        }

    headers = parsed_rows[0]
    data_rows = parsed_rows[1:]
    col_count = min(col_limit, max(len(r) for r in parsed_rows))
    if len(headers) < col_count:
        headers = headers + [""] * (col_count - len(headers))
    aligned_rows = [row + [""] * (col_count - len(row)) if len(row) < col_count else row for row in data_rows]

    return {
        "headers": headers,
        "rows": aligned_rows,
        "rows_truncated": rows_truncated,
        "cols_truncated": cols_truncated,
        "col_count": col_count,
        "max_rows": row_limit,
        "max_cols": col_limit,
    }


def paginate_table_rows(table_data: dict, *, page: int = 1, page_size: int = PREVIEW_TABLE_PAGE_SIZE) -> dict:
    """Slice bounded table rows into pages when row count exceeds page_size."""
    rows = table_data.get("rows") or []
    total_rows = len(rows)
    size = max(1, int(page_size))
    num_pages = max(1, (total_rows + size - 1) // size)
    cur_page = max(1, min(num_pages, int(page or 1)))
    start = (cur_page - 1) * size
    end = start + size
    return {
        **table_data,
        "rows": rows[start:end],
        "total_rows": total_rows,
        "page": cur_page,
        "num_pages": num_pages,
        "page_size": size,
        "has_prev": cur_page > 1,
        "has_next": cur_page < num_pages,
        "prev_page": cur_page - 1,
        "next_page": cur_page + 1,
        "page_range": list(range(1, num_pages + 1)),
    }


def _format_xlsx_cell(val) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"
    if isinstance(val, (_dt.datetime, _dt.date, _dt.time)):
        return val.isoformat()
    return str(val).replace("\x00", "")


def parse_bounded_xlsx(
    file_field,
    *,
    sheet_index: int = 0,
    page: int = 1,
    max_rows: int | None = None,
    max_cols: int | None = None,
    max_sheets: int | None = None,
) -> dict:
    """Parse an .xlsx workbook safely in read_only mode with strict sheet/row/col/zip-bomb bounds."""
    import openpyxl

    cfg = _pkg_attr("settings", settings)
    row_limit = max(1, int(max_rows if max_rows is not None else getattr(cfg, "PREVIEW_CSV_MAX_ROWS", 500)))
    col_limit = max(1, int(max_cols if max_cols is not None else getattr(cfg, "PREVIEW_CSV_MAX_COLS", 100)))
    sheet_limit = max(
        1,
        int(max_sheets if max_sheets is not None else getattr(cfg, "PREVIEW_XLSX_MAX_SHEETS", PREVIEW_XLSX_MAX_SHEETS)),
    )
    _, max_single_size, max_total_size, max_ratio = _zip_limits()

    with file_field.open("rb") as source:
        sig = source.read(4)
        if sig != b"PK\x03\x04":
            raise ValueError("Invalid XLSX signature")
        source.seek(0)
        with zipfile.ZipFile(source, "r") as zf:
            infos = zf.infolist()
            if len(infos) > 5000:
                raise ValueError("XLSX archive entry count exceeds limit")
            total_uncomp = sum(max(0, int(i.file_size or 0)) for i in infos)
            total_comp = sum(max(0, int(i.compress_size or 0)) for i in infos)
            if total_uncomp > max_total_size:
                raise ValueError("XLSX uncompressed size exceeds limit")
            for info in infos:
                _check_zip_bomb_entry(info, max_single_size=max_single_size, max_ratio=max_ratio)
            if total_uncomp > 64 * 1024 and total_comp > 0 and (total_uncomp / total_comp) > max_ratio:
                raise ValueError("XLSX compression ratio exceeds limit")

        source.seek(0)
        wb = openpyxl.load_workbook(source, read_only=True, data_only=True)
        try:
            all_names = list(wb.sheetnames)
            sheets_truncated = len(all_names) > sheet_limit
            selected_names = all_names[:sheet_limit]
            sheets: list[dict] = []
            for idx, name in enumerate(selected_names):
                ws = wb[name]
                raw_rows: list[list[str]] = []
                rows_truncated = False
                cols_truncated = False
                for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                    if r_idx == 0:
                        if len(row) > col_limit:
                            cols_truncated = True
                        raw_rows.append([_format_xlsx_cell(c) for c in row[:col_limit]])
                        continue
                    if len(raw_rows) > row_limit:
                        rows_truncated = True
                        break
                    if len(row) > col_limit:
                        cols_truncated = True
                    raw_rows.append([_format_xlsx_cell(c) for c in row[:col_limit]])

                if not raw_rows:
                    sheet_payload = {
                        "index": idx,
                        "title": name,
                        "headers": [],
                        "rows": [],
                        "total_rows": 0,
                        "col_count": 0,
                        "rows_truncated": False,
                        "cols_truncated": False,
                    }
                else:
                    col_count = min(col_limit, max(len(r) for r in raw_rows))
                    headers = raw_rows[0]
                    if len(headers) < col_count:
                        headers = headers + [""] * (col_count - len(headers))
                    data_rows = [r + [""] * (col_count - len(r)) if len(r) < col_count else r for r in raw_rows[1:]]
                    sheet_payload = {
                        "index": idx,
                        "title": name,
                        "headers": headers,
                        "rows": data_rows,
                        "total_rows": len(data_rows),
                        "col_count": col_count,
                        "rows_truncated": rows_truncated,
                        "cols_truncated": cols_truncated,
                    }
                sheets.append(sheet_payload)
        finally:
            wb.close()

    if not sheets:
        return {
            "sheets": [],
            "active_sheet": 0,
            "sheet_count": 0,
            "total_sheets": 0,
            "sheets_truncated": False,
            "max_rows": row_limit,
            "max_cols": col_limit,
            "max_sheets": sheet_limit,
        }

    active_idx = max(0, min(len(sheets) - 1, int(sheet_index or 0)))
    paginate_fn = _pkg_attr("paginate_table_rows", paginate_table_rows)
    paginated_sheets: list[dict] = []
    for s in sheets:
        if s["index"] == active_idx:
            paginated = paginate_fn(s, page=page, page_size=PREVIEW_TABLE_PAGE_SIZE)
        else:
            paginated = paginate_fn(s, page=1, page_size=PREVIEW_TABLE_PAGE_SIZE)
        paginated_sheets.append(paginated)

    return {
        "sheets": paginated_sheets,
        "active_sheet": active_idx,
        "sheet_count": len(paginated_sheets),
        "total_sheets": len(all_names),
        "sheets_truncated": sheets_truncated,
        "max_rows": row_limit,
        "max_cols": col_limit,
        "max_sheets": sheet_limit,
        "active_payload": paginated_sheets[active_idx],
    }


def _sanitize_ipynb_html(raw_html: str) -> str:
    nh3_mod = _pkg_attr("nh3", nh3)
    cleaned = nh3_mod.clean(
        raw_html or "",
        tags=_SAFE_MD_TAGS,
        clean_content_tags=_SAFE_MD_CLEAN_CONTENT_TAGS,
        attributes=_SAFE_MD_ATTRIBUTES,
        url_schemes=_SAFE_MD_URL_SCHEMES,
        link_rel="noopener noreferrer",
        strip_comments=True,
    )
    return mark_safe(cleaned)


def _validate_ipynb_image_b64(raw_b64, expected_sig: bytes, mime: str) -> str | None:
    if isinstance(raw_b64, list):
        raw_b64 = "".join(str(x) for x in raw_b64)
    if not isinstance(raw_b64, str) or not raw_b64.strip():
        return None
    compact = "".join(raw_b64.split())
    if len(compact) > (PREVIEW_IPYNB_MAX_IMAGE_BYTES * 4) // 3 + 16:
        return None
    try:
        decoded = base64.b64decode(compact, validate=True)
    except (ValueError, TypeError):
        return None
    if len(decoded) > PREVIEW_IPYNB_MAX_IMAGE_BYTES or not decoded.startswith(expected_sig):
        return None
    clean_b64 = base64.b64encode(decoded).decode("ascii")
    return f"data:{mime};base64,{clean_b64}"


def parse_bounded_ipynb(
    raw_text: str,
    *,
    diagram_frame_url: str = "",
    version_id: int | None = None,
) -> dict:
    """Parse a Jupyter Notebook (.ipynb) safely with sanitized Markdown, Pygments code, and bounded outputs."""
    data = json.loads(raw_text)
    if not isinstance(data, dict) or not isinstance(data.get("cells"), list):
        raise ValueError("Invalid Jupyter Notebook structure")

    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    kernelspec = meta.get("kernelspec") if isinstance(meta.get("kernelspec"), dict) else {}
    lang_info = meta.get("language_info") if isinstance(meta.get("language_info"), dict) else {}
    language = str(kernelspec.get("language") or lang_info.get("name") or "python").strip().lower() or "python"
    lang_ext = {
        "python": ".py",
        "r": ".r",
        "julia": ".jl",
        "javascript": ".js",
        "typescript": ".ts",
        "bash": ".sh",
        "sh": ".sh",
        "sql": ".sql",
        "c++": ".cpp",
        "c": ".c",
        "rust": ".rs",
        "go": ".go",
    }.get(language, f".{language}" if language.isalnum() else ".py")

    raw_cells = data["cells"]
    cells_truncated = len(raw_cells) > PREVIEW_IPYNB_MAX_CELLS
    cells: list[dict] = []
    mermaid_offset = 0
    render_md_fn = _pkg_attr("render_markdown_preview", render_markdown_preview)
    highlight_fn = _pkg_attr("highlight_code_lines", highlight_code_lines)

    for idx, cell in enumerate(raw_cells[:PREVIEW_IPYNB_MAX_CELLS]):
        if not isinstance(cell, dict):
            continue
        cell_type = str(cell.get("cell_type") or "raw").strip().lower()
        src_raw = cell.get("source")
        source_text = ("".join(str(x) for x in src_raw) if isinstance(src_raw, list) else str(src_raw or "")).replace(
            "\x00", ""
        )

        if cell_type == "markdown":
            md_res = render_md_fn(
                source_text,
                diagram_frame_url=diagram_frame_url,
                version_id=version_id,
                mermaid_offset=mermaid_offset,
            )
            mermaid_offset += md_res["mermaid_count"]
            cells.append(
                {
                    "index": idx + 1,
                    "cell_type": "markdown",
                    "html": md_res["html"],
                }
            )
        elif cell_type == "code":
            exec_count = cell.get("execution_count")
            normalized_code = source_text.replace("\r\n", "\n").replace("\r", "\n")
            code_lines = normalized_code.split("\n")
            highlighted = highlight_fn(normalized_code, extension=lang_ext)
            outputs_out: list[dict] = []
            raw_outputs = cell.get("outputs") if isinstance(cell.get("outputs"), list) else []
            for out in raw_outputs[:PREVIEW_IPYNB_MAX_OUTPUTS]:
                if not isinstance(out, dict):
                    continue
                out_type = str(out.get("output_type") or "")
                if out_type == "stream":
                    txt = out.get("text")
                    stream_text = ("".join(str(x) for x in txt) if isinstance(txt, list) else str(txt or "")).replace(
                        "\x00", ""
                    )
                    if stream_text:
                        outputs_out.append({"kind": "text", "text": stream_text[:50_000]})
                elif out_type == "error":
                    ename = str(out.get("ename") or "Error")
                    evalue = str(out.get("evalue") or "")
                    tb_list = out.get("traceback") if isinstance(out.get("traceback"), list) else []
                    tb_text = _ANSI_ESCAPE_RE.sub("", "\n".join(str(x) for x in tb_list))
                    err_body = f"{ename}: {evalue}".strip()
                    if tb_text:
                        err_body = f"{err_body}\n{tb_text}" if err_body else tb_text
                    outputs_out.append({"kind": "error", "text": err_body[:20_000]})
                elif out_type in {"execute_result", "display_data"}:
                    bundle = out.get("data") if isinstance(out.get("data"), dict) else {}
                    png_uri = _validate_ipynb_image_b64(bundle.get("image/png"), b"\x89PNG\r\n\x1a\n", "image/png")
                    if png_uri:
                        outputs_out.append({"kind": "image", "src": png_uri})
                        continue
                    jpg_uri = _validate_ipynb_image_b64(bundle.get("image/jpeg"), b"\xff\xd8\xff", "image/jpeg")
                    if jpg_uri:
                        outputs_out.append({"kind": "image", "src": jpg_uri})
                        continue
                    if "text/html" in bundle:
                        raw_out_html = bundle["text/html"]
                        html_str = (
                            "".join(str(x) for x in raw_out_html)
                            if isinstance(raw_out_html, list)
                            else str(raw_out_html or "")
                        )
                        outputs_out.append({"kind": "html", "html": _sanitize_ipynb_html(html_str[:100_000])})
                        continue
                    if "text/plain" in bundle:
                        raw_plain = bundle["text/plain"]
                        plain_str = (
                            "".join(str(x) for x in raw_plain) if isinstance(raw_plain, list) else str(raw_plain or "")
                        ).replace("\x00", "")
                        if plain_str:
                            outputs_out.append({"kind": "text", "text": plain_str[:50_000]})
            cells.append(
                {
                    "index": idx + 1,
                    "cell_type": "code",
                    "execution_count": exec_count,
                    "language": language,
                    "text": source_text,
                    "lines": code_lines if len(code_lines) <= PREVIEW_CODE_MAX_LINES else None,
                    "highlighted_lines": highlighted,
                    "outputs": outputs_out,
                }
            )
        else:
            cells.append(
                {
                    "index": idx + 1,
                    "cell_type": "raw",
                    "text": source_text[:50_000],
                }
            )

    return {
        "language": language,
        "cell_count": len(raw_cells),
        "cells": cells,
        "cells_truncated": cells_truncated,
        "max_cells": PREVIEW_IPYNB_MAX_CELLS,
    }


__all__ = [
    "_format_xlsx_cell",
    "_sanitize_ipynb_html",
    "_validate_ipynb_image_b64",
    "paginate_table_rows",
    "parse_bounded_csv",
    "parse_bounded_ipynb",
    "parse_bounded_xlsx",
]
