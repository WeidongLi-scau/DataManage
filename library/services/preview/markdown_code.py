import html as _html
import json
import re
import secrets
from urllib.parse import urlencode

from django.conf import settings
from django.utils.safestring import mark_safe
import markdown
import nh3
from pygments.lexers import get_lexer_by_name, get_lexer_for_filename
from pygments.token import STANDARD_TYPES
from pygments.util import ClassNotFound

from .constants import (
    _BACKTICK_RUN_RE,
    _DISPLAY_DOLLAR_RE,
    _FENCE_START_RE,
    _INLINE_DOLLAR_RE,
    _PLAIN_NO_HIGHLIGHT_EXTS,
    _PYGMENTS_MAX_BYTES,
    _SAFE_MD_ATTRIBUTES,
    _SAFE_MD_CLEAN_CONTENT_TAGS,
    _SAFE_MD_TAGS,
    _SAFE_MD_URL_SCHEMES,
    IPYNB_PREVIEW_EXTENSIONS,
    MARKDOWN_PREVIEW_EXTENSIONS,
    PREVIEW_CODE_MAX_LINES,
    PREVIEW_IPYNB_MAX_CELLS,
    _pkg_attr,
)


def decode_text_bytes(raw: bytes, *, truncated: bool = False) -> str:
    """Decode text bytes preferring UTF-8 (with optional BOM) and falling back to GB18030 for legacy CJK files."""
    if not raw:
        return ""
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding).replace("\x00", "")
        except UnicodeDecodeError as exc:
            if truncated and exc.start >= max(0, len(raw) - 3) and exc.end == len(raw):
                try:
                    return raw[: exc.start].decode(encoding).replace("\x00", "")
                except UnicodeDecodeError:
                    continue
    return raw.decode("utf-8", errors="replace").replace("\x00", "")


def read_bounded_text(file_field, max_bytes: int | None = None) -> tuple[str, bool, int]:
    cfg = _pkg_attr("settings", settings)
    limit = max(1, int(max_bytes if max_bytes is not None else getattr(cfg, "PREVIEW_TEXT_MAX_BYTES", 2 * 1024 * 1024)))
    total_size = None
    try:
        total_size = int(file_field.size)
    except (OSError, ValueError, TypeError, AttributeError):
        total_size = None

    with file_field.open("rb") as source:
        raw = source.read(limit + 1)

    truncated = len(raw) > limit
    if truncated:
        raw = raw[:limit]
    text = decode_text_bytes(raw, truncated=truncated)
    if total_size is None:
        total_size = len(raw)
    return text, truncated, total_size


def _mask_inline_code_spans(segment: str, *, token: str, code_placeholders: list[str]) -> str:
    """Mask CommonMark inline backtick code spans in strict O(N) time."""
    if "`" not in segment:
        return segment
    runs = [(m.start(), m.end(), m.end() - m.start()) for m in _BACKTICK_RUN_RE.finditer(segment)]
    if len(runs) < 2:
        return segment

    positions_by_len: dict[int, list[tuple[int, int]]] = {}
    for start, end, length in runs:
        positions_by_len.setdefault(length, []).append((start, end))
    cursors: dict[int, int] = {length: 0 for length in positions_by_len}

    out: list[str] = []
    pos = 0
    for start, _end, length in runs:
        if start < pos:
            continue
        group = positions_by_len[length]
        cur = cursors[length]
        while cur < len(group) and group[cur][0] <= start:
            cur += 1
        cursors[length] = cur
        if cur >= len(group):
            continue
        close_start, close_end = group[cur]
        cursors[length] = cur + 1
        out.append(segment[pos:start])
        idx = len(code_placeholders)
        code_placeholders.append(segment[start:close_end])
        out.append(f"@@TI_CODE_{token}_{idx}@@")
        pos = close_end

    if pos == 0:
        return segment
    out.append(segment[pos:])
    return "".join(out)


def _replace_delimited_math(
    text: str,
    open_delim: str,
    close_delim: str,
    *,
    allow_newlines: bool,
    add_math_fn,
) -> str:
    """Replace delimited math spans (\\[...\\] or \\(...\\)) in strict O(N) time."""
    if open_delim not in text:
        return text
    out: list[str] = []
    pos = 0
    open_len = len(open_delim)
    close_len = len(close_delim)
    text_len = len(text)

    while pos < text_len:
        start = text.find(open_delim, pos)
        if start < 0:
            out.append(text[pos:])
            break
        search_from = start + open_len
        end = text.find(close_delim, search_from)
        if end < 0:
            out.append(text[pos:])
            break
        inner = text[search_from:end]
        if not inner:
            out.append(text[pos:search_from])
            pos = search_from
            continue
        if not allow_newlines and "\n" in inner:
            last_nl = text.rfind("\n", search_from, end)
            out.append(text[pos : last_nl + 1])
            pos = last_nl + 1
            continue
        out.append(text[pos:start])
        out.append(add_math_fn(inner))
        pos = end + close_len

    return "".join(out) if out else text


def _extract_fenced_blocks_and_math(text: str, *, token: str) -> tuple[str, list[str], list[tuple[bool, str]]]:
    """Protect fenced code blocks (extracting mermaid blocks) and inline/display TeX math outside code in O(N)."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out_chunks: list[str] = []
    mermaid_blocks: list[str] = []
    code_placeholders: list[str] = []
    text_buf: list[str] = []

    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_is_mermaid = False
    fence_lines: list[str] = []

    def _flush_text_buf() -> None:
        if text_buf:
            out_chunks.append("\n".join(text_buf))
            text_buf.clear()

    for line in lines:
        if not in_fence:
            m = _FENCE_START_RE.match(line)
            if m:
                ticks, info = m.groups()
                info_lang = (info.strip().split() or [""])[0].lower()
                # Backtick info strings cannot contain backticks per CommonMark
                if ticks[0] == "`" and "`" in info:
                    text_buf.append(line)
                    continue
                in_fence = True
                fence_char = ticks[0]
                fence_len = len(ticks)
                fence_is_mermaid = info_lang == "mermaid"
                fence_lines = [] if fence_is_mermaid else [line]
                if fence_is_mermaid:
                    _flush_text_buf()
                continue
            text_buf.append(line)
        else:
            stripped = line.strip()
            is_closing = (
                len(stripped) >= fence_len and set(stripped) == {fence_char} and (len(line) - len(line.lstrip())) <= 3
            )
            if is_closing:
                if fence_is_mermaid:
                    idx = len(mermaid_blocks)
                    mermaid_blocks.append("\n".join(fence_lines).strip())
                    out_chunks.append(f"\n\n@@TI_MERMAID_{token}_{idx}@@\n\n")
                else:
                    fence_lines.append(line)
                    idx = len(code_placeholders)
                    code_placeholders.append("\n".join(fence_lines))
                    text_buf.append(f"@@TI_CODE_{token}_{idx}@@")
                in_fence = False
                fence_is_mermaid = False
                fence_lines = []
            else:
                fence_lines.append(line)

    if in_fence:
        if fence_is_mermaid:
            idx = len(mermaid_blocks)
            mermaid_blocks.append("\n".join(fence_lines).strip())
            out_chunks.append(f"\n\n@@TI_MERMAID_{token}_{idx}@@\n\n")
        else:
            # Unclosed CommonMark fenced code block extends to EOF and must still mask math inside it.
            idx = len(code_placeholders)
            code_placeholders.append("\n".join(fence_lines))
            text_buf.append(f"@@TI_CODE_{token}_{idx}@@")
    _flush_text_buf()

    math_items: list[tuple[bool, str]] = []
    combined = "\n".join(out_chunks)
    masked = _mask_inline_code_spans(combined, token=token, code_placeholders=code_placeholders)

    def _add_math(is_display: bool, tex: str) -> str:
        cleaned_tex = tex.strip()
        if not cleaned_tex:
            return ""
        idx = len(math_items)
        math_items.append((is_display, cleaned_tex))
        return f"@@TI_MATH_{token}_{idx}@@"

    masked = _DISPLAY_DOLLAR_RE.sub(lambda m: _add_math(True, m.group(1)), masked)
    masked = _replace_delimited_math(
        masked,
        r"\[",
        r"\]",
        allow_newlines=True,
        add_math_fn=lambda tex: _add_math(True, tex),
    )
    masked = _INLINE_DOLLAR_RE.sub(lambda m: _add_math(False, m.group(1)), masked)
    masked = _replace_delimited_math(
        masked,
        r"\(",
        r"\)",
        allow_newlines=False,
        add_math_fn=lambda tex: _add_math(False, tex),
    )

    if code_placeholders:
        code_placeholder_re = re.compile(rf"@@TI_CODE_{re.escape(token)}_(\d+)@@")
        masked = code_placeholder_re.sub(
            lambda m: code_placeholders[int(m.group(1))] if int(m.group(1)) < len(code_placeholders) else m.group(0),
            masked,
        )

    return masked, mermaid_blocks, math_items


def extract_markdown_mermaid_blocks(text: str) -> list[str]:
    """Return ordered list of Mermaid diagram sources from fenced ```mermaid blocks in Markdown."""
    token = secrets.token_hex(8)
    _, mermaid_blocks, _ = _extract_fenced_blocks_and_math(text or "", token=token)
    return mermaid_blocks


def extract_version_mermaid_blocks(version) -> list[str]:
    """Extract ordered Mermaid diagram sources from a Markdown or Jupyter Notebook version."""
    if not version or not getattr(version, "original_file", None):
        return []
    ext = (getattr(version, "extension", "") or "").lower()
    raw_text, _, _ = _pkg_attr("read_bounded_text", read_bounded_text)(version.original_file)
    if ext in MARKDOWN_PREVIEW_EXTENSIONS:
        return _pkg_attr("extract_markdown_mermaid_blocks", extract_markdown_mermaid_blocks)(raw_text)
    if ext in IPYNB_PREVIEW_EXTENSIONS:
        try:
            nb = json.loads(raw_text)
        except (json.JSONDecodeError, ValueError):
            return []
        cells = nb.get("cells") if isinstance(nb, dict) else None
        if not isinstance(cells, list):
            return []
        blocks: list[str] = []
        extract_fn = _pkg_attr("extract_markdown_mermaid_blocks", extract_markdown_mermaid_blocks)
        for cell in cells[:PREVIEW_IPYNB_MAX_CELLS]:
            if not isinstance(cell, dict) or cell.get("cell_type") != "markdown":
                continue
            src = cell.get("source")
            cell_text = "".join(str(x) for x in src) if isinstance(src, list) else str(src or "")
            blocks.extend(extract_fn(cell_text))
        return blocks
    return []


def render_markdown_preview(
    text: str,
    *,
    diagram_frame_url: str = "",
    version_id: int | None = None,
    mermaid_offset: int = 0,
) -> dict:
    """Render Markdown safely via nh3 while preserving KaTeX math and sandboxed Mermaid iframes."""
    token = secrets.token_hex(10)
    prepared, mermaid_blocks, math_items = _extract_fenced_blocks_and_math(text or "", token=token)
    md_mod = _pkg_attr("markdown", markdown)
    nh3_mod = _pkg_attr("nh3", nh3)
    raw_html = md_mod.markdown(prepared, extensions=["fenced_code", "tables", "sane_lists"])
    cleaned = nh3_mod.clean(
        raw_html,
        tags=_SAFE_MD_TAGS,
        clean_content_tags=_SAFE_MD_CLEAN_CONTENT_TAGS,
        attributes=_SAFE_MD_ATTRIBUTES,
        url_schemes=_SAFE_MD_URL_SCHEMES,
        link_rel="noopener noreferrer",
        strip_comments=True,
    )

    if math_items:
        math_re = re.compile(rf"(<p>)?@@TI_MATH_{re.escape(token)}_(\d+)@@(</p>)?")

        def _restore_math(match: re.Match) -> str:
            idx = int(match.group(2))
            if idx >= len(math_items):
                return match.group(0)
            is_display, raw_tex = math_items[idx]
            esc_tex = _html.escape(raw_tex, quote=True)
            if is_display:
                node = f'<div class="math-display" data-katex="display" data-tex="{esc_tex}"><code>$${esc_tex}$$</code></div>'
                if match.group(1) and match.group(3):
                    return node
                return f"{match.group(1) or ''}{node}{match.group(3) or ''}"
            node = f'<code class="math-inline" data-katex="inline" data-tex="{esc_tex}">${esc_tex}$</code>'
            return f"{match.group(1) or ''}{node}{match.group(3) or ''}"

        cleaned = math_re.sub(_restore_math, cleaned)

    if mermaid_blocks:
        mermaid_re = re.compile(rf"(<p>)?@@TI_MERMAID_{re.escape(token)}_(\d+)@@(</p>)?")

        def _restore_mermaid(match: re.Match) -> str:
            local_idx = int(match.group(2))
            if local_idx >= len(mermaid_blocks):
                return match.group(0)
            m_src = mermaid_blocks[local_idx]
            global_idx = mermaid_offset + local_idx
            esc_src = _html.escape(m_src, quote=True)
            if diagram_frame_url:
                params = {"idx": global_idx}
                if version_id:
                    params["version_id"] = version_id
                frame_src = _html.escape(f"{diagram_frame_url}?{urlencode(params)}", quote=True)
                diagram_html = (
                    '<figure class="mermaid-diagram-figure" data-mermaid-figure>'
                    f'<iframe class="mermaid-diagram-frame" sandbox="allow-scripts" src="{frame_src}" '
                    f'title="Mermaid 图表 #{global_idx + 1}" loading="lazy"></iframe>'
                    f'<noscript><pre class="mermaid-fallback-code"><code>{esc_src}</code></pre></noscript>'
                    f'<details class="mermaid-source-details"><summary>查看 Mermaid 源码</summary><pre><code>{esc_src}</code></pre></details>'
                    "</figure>"
                )
            else:
                diagram_html = (
                    f'<pre class="mermaid-fallback-code"><code class="language-mermaid">{esc_src}</code></pre>'
                )
            if match.group(1) and match.group(3):
                return diagram_html
            return f"{match.group(1) or ''}{diagram_html}{match.group(3) or ''}"

        cleaned = mermaid_re.sub(_restore_mermaid, cleaned)

    return {
        "html": mark_safe(cleaned),
        "has_math": bool(math_items),
        "mermaid_count": len(mermaid_blocks),
    }


def render_safe_markdown(text: str) -> str:
    return _pkg_attr("render_markdown_preview", render_markdown_preview)(text)["html"]


def highlight_code_lines(text: str, *, extension: str = "", filename: str = "") -> list[str] | None:
    """Return per-line Pygments HTML spans using CSS classes (zero inline styles), or None to fall back."""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = normalized.split("\n")
    if (
        len(raw_lines) > PREVIEW_CODE_MAX_LINES
        or len(normalized.encode("utf-8", errors="ignore")) > _PYGMENTS_MAX_BYTES
    ):
        return None
    ext = (extension or "").lower()
    if ext in _PLAIN_NO_HIGHLIGHT_EXTS:
        return None

    lexer = None
    probe_name = filename or (f"source{ext}" if ext else "")
    if probe_name:
        try:
            lexer = get_lexer_for_filename(probe_name, stripnl=False, ensurenl=False)
        except ClassNotFound:
            lexer = None
    if lexer is None and ext:
        alias = ext.lstrip(".")
        try:
            lexer = get_lexer_by_name(alias, stripnl=False, ensurenl=False)
        except ClassNotFound:
            lexer = None
    if lexer is None:
        return None

    lines_parts: list[list[tuple[str, str]]] = [[]]
    for ttype, value in lexer.get_tokens(normalized):
        t = ttype
        while t not in STANDARD_TYPES and t.parent is not None:
            t = t.parent
        cls = STANDARD_TYPES.get(t, "")
        segments = value.split("\n")
        for seg_idx, seg in enumerate(segments):
            if seg_idx > 0:
                lines_parts.append([])
            if seg:
                current = lines_parts[-1]
                if current and current[-1][0] == cls:
                    current[-1] = (cls, current[-1][1] + seg)
                else:
                    current.append((cls, seg))

    rendered: list[str] = []
    for parts in lines_parts:
        buf = []
        for cls, chunk in parts:
            esc = _html.escape(chunk, quote=False)
            if cls:
                buf.append(f'<span class="{cls}">{esc}</span>')
            else:
                buf.append(esc)
        rendered.append(mark_safe("".join(buf)))

    # Ensure exact 1:1 line count parity with raw_lines
    if len(rendered) > len(raw_lines):
        rendered = rendered[: len(raw_lines)]
    elif len(rendered) < len(raw_lines):
        rendered.extend(mark_safe(_html.escape(line, quote=False)) for line in raw_lines[len(rendered) :])
    return rendered


__all__ = [
    "_extract_fenced_blocks_and_math",
    "_mask_inline_code_spans",
    "_replace_delimited_math",
    "decode_text_bytes",
    "extract_markdown_mermaid_blocks",
    "extract_version_mermaid_blocks",
    "highlight_code_lines",
    "read_bounded_text",
    "render_markdown_preview",
    "render_safe_markdown",
]
