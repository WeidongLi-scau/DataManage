from dataclasses import dataclass
from html import escape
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


@dataclass(frozen=True)
class GuideTocItem:
    level: int
    anchor: str
    text: str


@dataclass(frozen=True)
class RenderedGuideChapter:
    chapter: GuideChapter
    title: str
    html: str
    toc: tuple[GuideTocItem, ...]


GUIDE_CHAPTERS: tuple[GuideChapter, ...] = (
    GuideChapter(
        slug="overview",
        filename="README.md",
        title="课题组资料库使用手册",
        short_title="使用手册总览",
        summary="按角色快速定位阅读路径，并了解项目组权限、目录树、版本历史与 PAT 令牌四个核心概念。",
        audience="全体成员",
    ),
    GuideChapter(
        slug="quick-start",
        filename="01-quick-start.md",
        title="一、新成员快速上手",
        short_title="一、新成员快速上手",
        summary="完成首次登录改密，熟悉工作区导航、主题切换、快捷键以及项目组 404 隐匿规则。",
        audience="全体成员",
    ),
    GuideChapter(
        slug="search-and-browse",
        filename="02-search-and-browse.md",
        title="二、资料检索、预览与个人工作台",
        short_title="二、检索与在线预览",
        summary="使用中文全文检索、多维组合筛选、已存筛选、多格式在线预览、星标与最近动态。",
        audience="全体成员",
    ),
    GuideChapter(
        slug="upload-and-folders",
        filename="03-upload-and-folders.md",
        title="三、资料上传、目录管理与版本控制",
        short_title="三、上传、目录与版本",
        summary="规范上传单文件与整文件夹、理解 SHA-256 去重、整理目录树、更新历史版本与回收站恢复。",
        audience="全体成员",
    ),
    GuideChapter(
        slug="publications-and-collab",
        filename="04-publications-and-collab.md",
        title="四、学术成果、引用导出与团队协作",
        short_title="四、成果、引用与协作",
        summary="维护课题组论文、批量导入 BibTeX、复制 GB/T 7714 / APA / BibTeX 引用，并使用批注与双向关联。",
        audience="全体成员",
    ),
    GuideChapter(
        slug="agent-skills",
        filename="05-agent-skills.md",
        title="五、AI Agent 与 Skill 接入教程",
        short_title="五、AI Agent 与 Skill",
        summary="创建最小权限 PAT、通过内网离线包或 npx skills 安装 teaminfo-library、完成 CLI 自检并安全开展科研协作。",
        audience="AI Agent 用户",
    ),
    GuideChapter(
        slug="admin-and-faq",
        filename="06-admin-and-faq.md",
        title="六、管理员维护与常见问题排查",
        short_title="六、管理员与问题排查",
        summary="使用 /manage/ 维护成员与项目组、强制吊销令牌、审阅审计日志、巡检系统状态与排查常见报错。",
        audience="管理员 / 全体成员",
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
}
_GUIDE_CLEAN_CONTENT_TAGS: set[str] = {"script", "style", "iframe", "object", "embed", "svg", "math"}
_GUIDE_ALLOWED_ATTRIBUTES: dict[str, set[str]] = {
    "h2": {"id"},
    "h3": {"id"},
    "h4": {"id"},
    "h5": {"id"},
    "h6": {"id"},
    "a": {"href", "title"},
    "pre": {"tabindex"},
    "th": {"scope", "align", "colspan", "rowspan"},
    "td": {"align", "colspan", "rowspan"},
    "ol": {"start"},
    "div": {"class", "tabindex", "role", "aria-label"},
}
_GUIDE_URL_SCHEMES: set[str] = {"http", "https", "mailto"}

_LINK_RE = re.compile(r'<a\s+href="([^"]+)"([^>]*)>(.*?)</a>', re.DOTALL)
_TABLE_RE = re.compile(r"<table>(.*?)</table>", re.DOTALL)
_THEAD_RE = re.compile(r"<thead>(.*?)</thead>", re.DOTALL)
_TH_OPEN_RE = re.compile(r"<th(\s[^>]*)?>")
_PRE_OPEN_RE = re.compile(r"<pre(\s[^>]*)?>")
_FIRST_H1_RE = re.compile(r"^\s*#\s+(.+?)\s*(?:\r?\n|$)")
_TRAILING_PAGER_RE = re.compile(r"\n+---\s*\n+(?:下一步建议阅读|返回目录)：[^\n]*\s*\Z")

_CACHE_LOCK = Lock()
_CHAPTER_CACHE: dict[tuple[str, int, int], RenderedGuideChapter] = {}


def guide_dir() -> Path:
    return Path(settings.BASE_DIR) / "docs" / "guide"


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


def _rewrite_links(html_text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        href, attrs, inner = match.group(1), match.group(2), match.group(3)
        if href.startswith(("#", "/", "http://", "https://", "mailto:")):
            return match.group(0)

        path_part, _, fragment = href.partition("#")
        normalized = path_part.removeprefix("./")

        if normalized in _FILENAME_TO_SLUG:
            target_slug = _FILENAME_TO_SLUG[normalized]
            target_url = (
                reverse("user_guide")
                if target_slug == "overview"
                else reverse("user_guide_chapter", args=[target_slug])
            )
            if fragment:
                target_url = f"{target_url}#{fragment}"
            return f'<a href="{escape(target_url, quote=True)}"{attrs}>{inner}</a>'

        if normalized == "../agent-skill-guide.md":
            target_url = reverse("agent_skill")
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


def _enhance_code_blocks(html_text: str) -> str:
    return _PRE_OPEN_RE.sub(
        lambda m: m.group(0) if (m.group(1) and "tabindex=" in m.group(1)) else f'<pre tabindex="0"{m.group(1) or ""}>',
        html_text,
    )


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
    result = RenderedGuideChapter(
        chapter=chapter,
        title=title,
        html=mark_safe(cleaned),
        toc=toc_items,
    )

    with _CACHE_LOCK:
        stale_keys = [k for k in _CHAPTER_CACHE if k[0] == resolved_key]
        for stale in stale_keys:
            _CHAPTER_CACHE.pop(stale, None)
        _CHAPTER_CACHE[cache_key] = result
    return result
