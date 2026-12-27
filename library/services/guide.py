from dataclasses import dataclass
from html import escape, unescape
import math
from pathlib import Path
import re
from threading import Lock

from django.conf import settings
from django.http import Http404
from django.urls import reverse
from django.utils.safestring import mark_safe
import markdown
import nh3


@dataclass(frozen=True)
class GuideChapter:
    slug: str
    filename: str
    title: str
    short_title: str
    summary: str
    audience: str
    step_label: str = ""
    action_url_name: str = ""
    action_label: str = ""
    staff_only_action: bool = False


@dataclass(frozen=True)
class GuideTocItem:
    level: int
    anchor: str
    text: str


@dataclass(frozen=True)
class GuideSearchSection:
    anchor: str
    title: str
    plain_text: str


@dataclass(frozen=True)
class GuideSearchHit:
    chapter: GuideChapter
    anchor: str
    section_title: str
    url: str
    snippet_html: str
    score: int


@dataclass(frozen=True)
class RenderedGuideChapter:
    chapter: GuideChapter
    title: str
    html: str
    toc: tuple[GuideTocItem, ...]
    reading_minutes: int
    sections: tuple[GuideSearchSection, ...]


GUIDE_CHAPTERS: tuple[GuideChapter, ...] = (
    GuideChapter(
        slug="overview",
        filename="README.md",
        title="课题组资料库使用手册",
        short_title="使用手册总览",
        summary="第一次使用可以从登录和收藏开始。也可以在这里搜操作步骤，用空格分开多个关键词。",
        audience="全体成员",
        step_label="总览",
        action_url_name="home",
        action_label="返回资料检索",
    ),
    GuideChapter(
        slug="quick-start",
        filename="01-quick-start.md",
        title="一、新成员快速上手",
        short_title="新成员快速上手",
        summary="登录后修改密码，收藏第一份资料，了解自己能在哪些项目中查看、上传或修改文件。",
        audience="全体成员",
        step_label="01",
        action_url_name="personal_settings",
        action_label="打开个人设置",
    ),
    GuideChapter(
        slug="search-and-browse",
        filename="02-search-and-browse.md",
        title="二、资料检索、在线预览与个人工作台",
        short_title="检索与在线预览",
        summary="用论文中的一句话找到原文页，保存常用筛选，回到工作台继续审阅。",
        audience="全体成员",
        step_label="02",
        action_url_name="home",
        action_label="前往资料检索",
    ),
    GuideChapter(
        slug="upload-and-folders",
        filename="03-upload-and-folders.md",
        title="三、资料上传、目录整理与版本控制",
        short_title="上传、目录与版本",
        summary="选择上传位置，跨目录整理文件，给已有资料更新版本，或从回收站找回误删文件。",
        audience="全体成员",
        step_label="03",
        action_url_name="upload",
        action_label="前往上传资料",
    ),
    GuideChapter(
        slug="publications-and-collab",
        filename="04-publications-and-collab.md",
        title="四、学术成果、引用导出与团队协作",
        short_title="成果、引用与协作",
        summary="导入 BibTeX、配对论文全文、导出引用，跟进组会任务并核对补交版本。",
        audience="全体成员",
        step_label="04",
        action_url_name="publications",
        action_label="前往已发表成果",
    ),
    GuideChapter(
        slug="agent-skills",
        filename="05-agent-skills.md",
        title="五、AI 助手与 Skill 接入指南",
        short_title="AI 助手与 Skill",
        summary="创建只读令牌，安装并自检。先试查一篇论文，再按需要开通上传或同步权限。",
        audience="AI 助手用户",
        step_label="05",
        action_url_name="agent_skill",
        action_label="打开 Agent 与 Skill",
    ),
    GuideChapter(
        slug="admin-and-faq",
        filename="06-admin-and-faq.md",
        title="六、负责人与管理员指南及常见问题",
        short_title="管理指南与排障",
        summary="按账号核对离组待办，移交资料，排查登录、上传和预览问题。",
        audience="负责人 / 管理员",
        step_label="06",
        action_url_name="management_home",
        action_label="打开系统管理",
        staff_only_action=True,
    ),
)

_CHAPTER_BY_SLUG: dict[str, GuideChapter] = {chapter.slug: chapter for chapter in GUIDE_CHAPTERS}
_FILENAME_TO_SLUG: dict[str, str] = {chapter.filename: chapter.slug for chapter in GUIDE_CHAPTERS}

_GUIDE_ALLOWED_TAGS: set[str] = {
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "p",
    "br",
    "hr",
    "blockquote",
    "pre",
    "code",
    "em",
    "strong",
    "del",
    "s",
    "ul",
    "ol",
    "li",
    "table",
    "thead",
    "tbody",
    "tr",
    "th",
    "td",
    "a",
    "kbd",
    "span",
    "div",
    "button",
}
_GUIDE_CLEAN_CONTENT_TAGS: set[str] = {"script", "style", "iframe", "object", "embed", "svg", "math"}
_GUIDE_ALLOWED_ATTRIBUTES: dict[str, set[str]] = {
    "h2": {"id", "tabindex"},
    "h3": {"id", "tabindex"},
    "h4": {"id"},
    "h5": {"id"},
    "h6": {"id"},
    "a": {"href", "title", "class", "aria-label"},
    "pre": {"tabindex"},
    "code": {"id", "class"},
    "th": {"scope", "align", "colspan", "rowspan"},
    "td": {"align", "colspan", "rowspan"},
    "ol": {"start"},
    "div": {"class", "tabindex", "role", "aria-label"},
    "span": {"class", "role", "data-js-only", "aria-hidden"},
    "button": {"type", "class", "command", "commandfor", "aria-label"},
}
_GUIDE_URL_SCHEMES: set[str] = {"http", "https", "mailto"}

_LINK_RE = re.compile(r'<a\s+href="([^"]+)"([^>]*)>(.*?)</a>', re.DOTALL)
_TABLE_RE = re.compile(r"<table>(.*?)</table>", re.DOTALL)
_THEAD_RE = re.compile(r"<thead>(.*?)</thead>", re.DOTALL)
_TH_OPEN_RE = re.compile(r"<th(\s[^>]*)?>")
_PRE_CODE_RE = re.compile(r'<pre><code(?:\s+class="([^"]*)")?>(.*?)</code></pre>', re.DOTALL)
_HEADING_RE = re.compile(r'<(h[23])\s+id="([^"]+)">(.*?)</\1>', re.DOTALL)
_CALLOUT_RE = re.compile(
    r"<blockquote>\s*<p><strong>(提示|注意|安全提示|安全红线|对话示例)</strong>(?:：|:)\s*(.*?)</p>(.*?)</blockquote>",
    re.DOTALL,
)
_FIRST_H1_RE = re.compile(r"^\s*#\s+(.+?)\s*(?:\r?\n|$)")
_TRAILING_PAGER_RE = re.compile(r"\n+---\s*\n+(?:下一步建议阅读|返回目录)：[^\n]*\s*\Z")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SECTION_SPLIT_RE = re.compile(r'<h[23]\s+id="([^"]+)"[^>]*>(.*?)</h[23]>', re.DOTALL)
_ANCHOR_SPAN_RE = re.compile(r'<a\s+class="guide-heading-anchor"[^>]*>.*?</a>', re.DOTALL)
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_WHITESPACE_RE = re.compile(r"\s+")

_CALLOUT_VARIANTS: dict[str, str] = {
    "提示": "info",
    "注意": "warn",
    "安全提示": "warn",
    "安全红线": "danger",
    "对话示例": "example",
}

_CODE_LANG_LABELS: dict[str, str] = {
    "bash": "Shell",
    "sh": "Shell",
    "shell": "Shell",
    "powershell": "PowerShell",
    "ps1": "PowerShell",
    "python": "Python",
    "json": "JSON",
    "yaml": "YAML",
    "text": "文本",
    "dotenv": "配置",
}

_CACHE_LOCK = Lock()
_CHAPTER_CACHE: dict[tuple[str, int, int], RenderedGuideChapter] = {}


def guide_dir() -> Path:
    return Path(settings.BASE_DIR) / "docs" / "guide"


def chapter_url(slug: str) -> str:
    if slug == "overview":
        return reverse("user_guide")
    return reverse("user_guide_chapter", args=[slug])


def get_chapter_or_404(slug: str | None) -> GuideChapter:
    key = (slug or "overview").strip()
    chapter = _CHAPTER_BY_SLUG.get(key)
    if chapter is None:
        raise Http404("使用教程章节不存在。")
    return chapter


def get_adjacent_chapters(slug: str) -> tuple[GuideChapter | None, GuideChapter | None]:
    for idx, chapter in enumerate(GUIDE_CHAPTERS):
        if chapter.slug == slug:
            prev_item = GUIDE_CHAPTERS[idx - 1] if idx > 0 else None
            next_item = GUIDE_CHAPTERS[idx + 1] if idx + 1 < len(GUIDE_CHAPTERS) else None
            return prev_item, next_item
    return None, None


def _strip_tags(html_text: str) -> str:
    without_anchor = _ANCHOR_SPAN_RE.sub("", html_text)
    plain = unescape(_HTML_TAG_RE.sub(" ", without_anchor))
    return _WHITESPACE_RE.sub(" ", plain).strip()


def _estimate_reading_minutes(plain_text: str) -> int:
    cjk_count = len(_CJK_CHAR_RE.findall(plain_text))
    latin_count = len(_LATIN_WORD_RE.findall(plain_text))
    total_units = cjk_count + int(latin_count * 1.4)
    return max(1, math.ceil(total_units / 360))


def _rewrite_links(html_text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        href, attrs, inner = match.group(1), match.group(2), match.group(3)
        if href.startswith(("#", "/", "http://", "https://", "mailto:")):
            return match.group(0)

        path_part, _, fragment = href.partition("#")
        normalized = path_part.removeprefix("./")

        if normalized in _FILENAME_TO_SLUG:
            target_slug = _FILENAME_TO_SLUG[normalized]
            target_url = chapter_url(target_slug)
            if fragment:
                target_url = f"{target_url}#{fragment}"
            return f'<a href="{escape(target_url, quote=True)}"{attrs}>{inner}</a>'

        if normalized.startswith("../") and normalized.endswith(".md"):
            repo_rel = f"docs/{normalized.removeprefix('../')}"
            return f"<span>{inner}（<code>{escape(repo_rel)}</code>）</span>"

        return match.group(0)

    return _LINK_RE.sub(_replace, html_text)


def _enhance_tables(html_text: str) -> str:
    def _add_col_scope(thead_match: re.Match[str]) -> str:
        inner = _TH_OPEN_RE.sub(
            lambda m: m.group(0) if (m.group(1) and "scope=" in m.group(1)) else f'<th scope="col"{m.group(1) or ""}>',
            thead_match.group(1),
        )
        return f"<thead>{inner}</thead>"

    def _wrap_table(table_match: re.Match[str]) -> str:
        body = _THEAD_RE.sub(_add_col_scope, table_match.group(1))
        return (
            '<div class="guide-table-wrap" tabindex="0" role="region" aria-label="表格内容">'
            f"<table>{body}</table>"
            "</div>"
        )

    return _TABLE_RE.sub(_wrap_table, html_text)


def _enhance_headings(html_text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        tag, anchor, inner = match.group(1), match.group(2), match.group(3)
        plain_title = _strip_tags(inner)
        aria = escape(f"定位到小节：{plain_title}", quote=True)
        return (
            f'<{tag} id="{anchor}" tabindex="-1">{inner}'
            f'<a class="guide-heading-anchor" href="#{anchor}" aria-label="{aria}">#</a>'
            f"</{tag}>"
        )

    return _HEADING_RE.sub(_replace, html_text)


def _enhance_callouts(html_text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        label, first_body, rest_body = match.group(1), match.group(2).strip(), match.group(3).strip()
        variant = _CALLOUT_VARIANTS.get(label, "info")
        return (
            f'<div class="guide-callout guide-callout--{variant}" role="note">'
            f'<div class="guide-callout-title">'
            f'<span class="guide-callout-icon" aria-hidden="true"></span>'
            f"<span>{escape(label)}</span>"
            f"</div>"
            f'<div class="guide-callout-body"><p>{first_body}</p>{rest_body}</div>'
            f"</div>"
        )

    return _CALLOUT_RE.sub(_replace, html_text)


def _enhance_code_blocks(html_text: str) -> str:
    counter = [0]

    def _replace(match: re.Match[str]) -> str:
        counter[0] += 1
        code_id = f"guide-code-{counter[0]}"
        raw_class = (match.group(1) or "").strip()
        code_inner = match.group(2)
        lang_key = ""
        for part in raw_class.split():
            if part.startswith("language-"):
                lang_key = part.removeprefix("language-").lower()
                break
        lang_label = _CODE_LANG_LABELS.get(lang_key, "命令 / 代码")
        code_class_attr = f' class="{escape(raw_class, quote=True)}"' if raw_class else ""
        aria = escape(f"复制{lang_label}片段 {counter[0]}", quote=True)
        return (
            '<div class="guide-code-block">'
            '<div class="guide-code-bar">'
            f'<span class="guide-code-lang">{escape(lang_label)}</span>'
            '<span class="guide-copy-wrap" data-js-only>'
            f'<button type="button" class="button sm secondary" command="--guide-copy" commandfor="{code_id}" aria-label="{aria}">'
            "复制</button>"
            '<span class="guide-copy-status" role="status"></span>'
            "</span>"
            "</div>"
            f'<pre tabindex="0"><code id="{code_id}"{code_class_attr}>{code_inner}</code></pre>'
            "</div>"
        )

    return _PRE_CODE_RE.sub(_replace, html_text)


def _extract_search_sections(title: str, cleaned_html: str) -> tuple[GuideSearchSection, ...]:
    matches = list(_SECTION_SPLIT_RE.finditer(cleaned_html))
    sections: list[GuideSearchSection] = []
    if not matches:
        intro_text = _strip_tags(cleaned_html)
        if intro_text:
            sections.append(GuideSearchSection(anchor="", title=title, plain_text=intro_text))
        return tuple(sections)

    intro_html = cleaned_html[: matches[0].start()]
    intro_text = _strip_tags(intro_html)
    if intro_text:
        sections.append(GuideSearchSection(anchor="", title=title, plain_text=intro_text))

    for idx, match in enumerate(matches):
        anchor = match.group(1)
        sec_title = _strip_tags(match.group(2))
        body_start = match.end()
        body_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned_html)
        sec_text = _strip_tags(cleaned_html[body_start:body_end])
        sections.append(GuideSearchSection(anchor=anchor, title=sec_title or title, plain_text=sec_text))
    return tuple(sections)


def _flatten_toc(tokens: list[dict]) -> list[GuideTocItem]:
    items: list[GuideTocItem] = []
    for token in tokens:
        level = int(token.get("level", 2))
        anchor = str(token.get("id", "")).strip()
        text = str(token.get("name", "")).strip()
        if level in (2, 3) and anchor and text:
            items.append(GuideTocItem(level=level, anchor=anchor, text=text))
        children = token.get("children") or []
        if children:
            items.extend(_flatten_toc(children))
    return items


def render_guide_chapter(chapter: GuideChapter) -> RenderedGuideChapter:
    path = guide_dir() / chapter.filename
    stat = path.stat()
    resolved_key = str(path.resolve())
    cache_key = (resolved_key, stat.st_mtime_ns, stat.st_size)

    with _CACHE_LOCK:
        cached = _CHAPTER_CACHE.get(cache_key)
        if cached is not None:
            return cached

    raw_text = path.read_text(encoding="utf-8")
    title = chapter.title
    h1_match = _FIRST_H1_RE.match(raw_text)
    if h1_match:
        title = h1_match.group(1).strip()
        body_md = raw_text[h1_match.end() :].lstrip("\r\n")
    else:
        body_md = raw_text
    body_md = _TRAILING_PAGER_RE.sub("", body_md)

    heading_counter = [0]

    def _sequential_slugify(value: str, separator: str) -> str:
        heading_counter[0] += 1
        return f"sec-{heading_counter[0]}"

    md = markdown.Markdown(
        extensions=["fenced_code", "tables", "toc", "sane_lists"],
        extension_configs={
            "toc": {
                "slugify": _sequential_slugify,
                "permalink": False,
                "toc_depth": "2-3",
            }
        },
        output_format="html",
    )
    rendered = md.convert(body_md)
    rendered = _rewrite_links(rendered)
    rendered = _enhance_headings(rendered)
    rendered = _enhance_callouts(rendered)
    rendered = _enhance_tables(rendered)
    rendered = _enhance_code_blocks(rendered)
    cleaned = nh3.clean(
        rendered,
        tags=_GUIDE_ALLOWED_TAGS,
        clean_content_tags=_GUIDE_CLEAN_CONTENT_TAGS,
        attributes=_GUIDE_ALLOWED_ATTRIBUTES,
        url_schemes=_GUIDE_URL_SCHEMES,
        link_rel="noopener noreferrer",
    )
    toc_items = tuple(_flatten_toc(getattr(md, "toc_tokens", [])))
    plain_all = _strip_tags(cleaned)
    reading_minutes = _estimate_reading_minutes(plain_all)
    sections = _extract_search_sections(title, cleaned)

    result = RenderedGuideChapter(
        chapter=chapter,
        title=title,
        html=mark_safe(cleaned),
        toc=toc_items,
        reading_minutes=reading_minutes,
        sections=sections,
    )

    with _CACHE_LOCK:
        stale_keys = [k for k in _CHAPTER_CACHE if k[0] == resolved_key]
        for stale in stale_keys:
            _CHAPTER_CACHE.pop(stale, None)
        _CHAPTER_CACHE[cache_key] = result
    return result


def _build_guide_snippet(text: str, terms: list[str], window: int = 120) -> str:
    if not text:
        return ""
    lowered = text.lower()
    first_pos = -1
    for term in terms:
        pos = lowered.find(term)
        if pos != -1 and (first_pos == -1 or pos < first_pos):
            first_pos = pos
    if first_pos == -1:
        snippet = text[:window].strip()
        suffix = "…" if len(text) > window else ""
        return escape(f"{snippet}{suffix}")

    start = max(0, first_pos - 36)
    end = min(len(text), start + window)
    raw_window = text[start:end].strip()
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    pattern = re.compile("|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True)), re.IGNORECASE)

    parts: list[str] = [escape(prefix)]
    cursor = 0
    for match in pattern.finditer(raw_window):
        if match.start() > cursor:
            parts.append(escape(raw_window[cursor : match.start()]))
        parts.append(f'<mark class="guide-hl">{escape(match.group(0))}</mark>')
        cursor = match.end()
    if cursor < len(raw_window):
        parts.append(escape(raw_window[cursor:]))
    parts.append(escape(suffix))
    return mark_safe("".join(parts))


GUIDE_SEARCH_LIMIT = 24


def search_guide(query: str, *, limit: int = GUIDE_SEARCH_LIMIT) -> list[GuideSearchHit]:
    terms = [t.lower() for t in _WHITESPACE_RE.split(query.strip()) if t]
    if not terms:
        return []

    hits: list[GuideSearchHit] = []
    for chapter in GUIDE_CHAPTERS:
        try:
            rendered = render_guide_chapter(chapter)
        except OSError:
            continue

        base_url = chapter_url(chapter.slug)
        sections = rendered.sections
        if not sections or sections[0].anchor:
            sections = (GuideSearchSection("", rendered.title, ""), *sections)
        for sec in sections:
            # 章节摘要只能命中章首，不能把无关的小节也列为搜索结果。
            body = sec.plain_text if sec.anchor else f"{chapter.summary} {sec.plain_text}"
            sec_title_lower = sec.title.lower()
            sec_body_lower = body.lower()
            combined = f"{sec_title_lower} {sec_body_lower}"
            if not all(term in combined for term in terms):
                continue

            score = 0
            for term in terms:
                if term in sec_title_lower:
                    score += 8
                if term in sec_body_lower:
                    score += 2
            if chapter.slug == "overview":
                score = max(1, score - 1)

            target_url = f"{base_url}#{sec.anchor}" if sec.anchor else base_url
            snippet_source = body.strip() or sec.title
            hits.append(
                GuideSearchHit(
                    chapter=chapter,
                    anchor=sec.anchor,
                    section_title=sec.title,
                    url=target_url,
                    snippet_html=_build_guide_snippet(snippet_source, terms),
                    score=score,
                )
            )

    hits.sort(key=lambda item: (-item.score, item.chapter.step_label, item.anchor))
    return hits[:limit]
