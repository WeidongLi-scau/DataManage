from collections.abc import Mapping
import json
import re

from django import template
from django.db.models import Q
from django.templatetags.static import static as static_url
from django.urls import reverse
from django.utils.html import format_html

from library.models import Material, MaterialVersion
from library.permissions import (
    _UNSET,
    managed_group_id_set,
    visible_collection_id_set,
    visible_group_id_set,
    visible_material_collections,
    visible_material_groups,
)
from library.permissions import visible_collection_groups as _visible_collection_groups
from library.services.exports import (
    bibliography,
    format_citation_apa,
    format_citation_csljson,
    format_citation_gbt7714,
    format_citation_ieee,
    format_citation_ris,
)
from library.services.preview import IMAGE_PREVIEW_FORMATS
from library.services.preview import can_preview_version as _can_preview_version

register = template.Library()

_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]")


def can_preview_version(version):
    return _can_preview_version(version)


@register.filter(name="can_preview")
def can_preview(version):
    return can_preview_version(version)


@register.filter(name="display_name")
def display_name(value):
    if value is None:
        return ""
    if isinstance(value, Mapping):
        first_name = (value.get("first_name") or value.get("uploaded_by__first_name") or "").strip()
        last_name = (value.get("last_name") or value.get("uploaded_by__last_name") or "").strip()
        username = (value.get("username") or value.get("uploaded_by__username") or "").strip()
    else:
        first_name = (getattr(value, "first_name", "") or "").strip()
        last_name = (getattr(value, "last_name", "") or "").strip()
        username = (getattr(value, "username", "") or "").strip()
    full_raw = f"{last_name}{first_name}"
    if full_raw:
        if _CJK_RE.search(full_raw):
            return full_raw
        return " ".join(part for part in (first_name, last_name) if part)
    return username


@register.filter(name="split_tags")
def split_tags(value):
    if not value:
        return []
    return [part.strip() for part in re.split(r"[,，]+", str(value)) if part.strip()]


@register.filter(name="ext_badge_key")
def ext_badge_key(material):
    if material is None:
        return "file"
    version = getattr(material, "current_version", None)
    if version is not None:
        raw = (getattr(version, "extension", "") or "").lstrip(".").strip().lower()
        return raw or "file"
    if getattr(material, "record_type", "") == Material.RecordType.PUBLICATION:
        return "bib"
    return "file"


@register.filter(name="ext_badge_label")
def ext_badge_label(material):
    return ext_badge_key(material).upper()


_EXT_ICON_MAP = {
    "pdf": "i-file-pdf",
    "doc": "i-file-doc",
    "docx": "i-file-doc",
    "docm": "i-file-doc",
    "rtf": "i-file-doc",
    "odt": "i-file-doc",
    "xls": "i-file-sheet",
    "xlsx": "i-file-sheet",
    "csv": "i-file-sheet",
    "ods": "i-file-sheet",
    "ppt": "i-file-slides",
    "pptx": "i-file-slides",
    "odp": "i-file-slides",
    "png": "i-file-image",
    "jpg": "i-file-image",
    "jpeg": "i-file-image",
    "gif": "i-file-image",
    "webp": "i-file-image",
    "svg": "i-file-image",
    "bmp": "i-file-image",
    "tif": "i-file-image",
    "tiff": "i-file-image",
    "img": "i-file-image",
    "py": "i-file-code",
    "js": "i-file-code",
    "ts": "i-file-code",
    "c": "i-file-code",
    "cpp": "i-file-code",
    "h": "i-file-code",
    "java": "i-file-code",
    "go": "i-file-code",
    "rs": "i-file-code",
    "sh": "i-file-code",
    "m": "i-file-code",
    "r": "i-file-code",
    "ipynb": "i-file-code",
    "json": "i-file-code",
    "yaml": "i-file-code",
    "yml": "i-file-code",
    "toml": "i-file-code",
    "xml": "i-file-code",
    "html": "i-file-code",
    "css": "i-file-code",
    "sql": "i-file-code",
    "md": "i-file-code",
    "txt": "i-file-doc",
    "tex": "i-file-code",
    "zip": "i-file-archive",
    "tar": "i-file-archive",
    "gz": "i-file-archive",
    "tgz": "i-file-archive",
    "bz2": "i-file-archive",
    "xz": "i-file-archive",
    "7z": "i-file-archive",
    "rar": "i-file-archive",
    "bib": "i-file-bib",
}


@register.filter(name="ext_icon_name")
def ext_icon_name(material):
    key = ext_badge_key(material) if not isinstance(material, str) else material.lstrip(".").strip().lower()
    return _EXT_ICON_MAP.get(key, "i-file-generic")


@register.simple_tag
def ui_icon(name, cls="icon"):
    sprite_href = f"{static_url('library/icons/sprite.svg')}#{name}"
    return format_html('<svg class="{}" aria-hidden="true"><use href="{}"></use></svg>', cls, sprite_href)


@register.filter(name="thumbnail_url")
def thumbnail_url(material):
    if material is None or not getattr(material, "pk", None):
        return ""
    version = getattr(material, "current_version", None)
    if version is None or not getattr(version, "original_file", None):
        return ""
    if getattr(version, "status", None) == MaterialVersion.Status.FAILED:
        return ""
    ext = (getattr(version, "extension", "") or "").lower()
    if ext not in IMAGE_PREVIEW_FORMATS:
        return ""
    return reverse("material_thumbnail", args=[material.pk])


@register.filter(name="prepare_password_field")
def prepare_password_field(bound_field):
    if bound_field is None:
        return bound_field
    attrs = bound_field.field.widget.attrs
    if bound_field.name == "old_password":
        attrs.setdefault("autocomplete", "current-password")
        attrs.setdefault("enterkeyhint", "next")
    elif bound_field.name == "new_password1":
        attrs.setdefault("autocomplete", "new-password")
        attrs.setdefault("enterkeyhint", "next")
    elif bound_field.name == "new_password2":
        attrs.setdefault("autocomplete", "new-password")
        attrs.setdefault("enterkeyhint", "done")
    return bound_field


@register.filter(name="citation_bibtex")
def citation_bibtex(material):
    return bibliography(material).strip()


@register.filter(name="citation_gbt7714")
def citation_gbt7714(material):
    return format_citation_gbt7714(material)


@register.filter(name="citation_apa")
def citation_apa(material):
    return format_citation_apa(material)


@register.filter(name="citation_ieee")
def citation_ieee(material):
    return format_citation_ieee(material).strip()


@register.filter(name="citation_ris")
def citation_ris(material):
    return format_citation_ris(material).strip()


@register.filter(name="citation_csljson")
def citation_csljson(material):
    return json.dumps(format_citation_csljson(material), ensure_ascii=False, indent=2)


@register.filter(name="version_token")
def version_token(dt):
    return str(int(dt.timestamp() * 1_000_000)) if dt else ""


@register.filter(name="format_authors")
def format_authors(value):
    if not value:
        return ""
    parts = [p.strip() for p in re.split(r"\s+and\s+", str(value).strip(), flags=re.IGNORECASE) if p.strip()]
    return " · ".join(parts) if parts else str(value)


@register.filter(name="format_pages")
def format_pages(value):
    if not value:
        return ""
    return re.sub(r"--+", "–", str(value).strip())


_PY_EXC_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(?:(?:[A-Za-z_][A-Za-z0-9_]*\.)*(?:[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception|Warning)|BadZipFile|TimeoutExpired|LargeZipFile)|zlib\.error)(?![A-Za-z0-9_])\s*(?:[:：]\s*|\(([^()]*)\)|（([^（）]*)）)?"
)


@register.filter(name="friendly_error")
def friendly_error(value):
    if not value:
        return ""
    text = str(value).strip()
    cleaned = _PY_EXC_RE.sub(lambda m: (m.group(1) or m.group(2) or "").strip(), text)
    cleaned = re.sub(r"[:：]\s*$", "", cleaned).strip()
    return cleaned or "文件解析或转换未通过，请重试或下载原件检查。"


@register.simple_tag
def recent_failed_versions(limit=10):
    return list(
        MaterialVersion.objects.filter(
            status=MaterialVersion.Status.FAILED,
            material__deleted_at__isnull=True,
        )
        .filter(Q(material__folder__isnull=True) | Q(material__folder__deleted_at__isnull=True))
        .select_related("material")
        .defer("extracted_text")
        .order_by("-created_at")[:limit]
    )


@register.simple_tag(takes_context=True)
def visible_groups(context, material):
    cache_key = "_visible_group_id_set"
    if cache_key not in context.render_context:
        ctx_allowed = context.get("allowed_group_ids")
        if isinstance(ctx_allowed, (set, frozenset)):
            context.render_context[cache_key] = ctx_allowed
        else:
            request = context.get("request")
            user = getattr(request, "user", None)
            context.render_context[cache_key] = visible_group_id_set(user)
    return visible_material_groups(None, material, allowed_group_ids=context.render_context[cache_key])


@register.simple_tag(takes_context=True)
def visible_collections(context, material):
    cache_key = "_visible_collection_id_set"
    if cache_key not in context.render_context:
        request = context.get("request")
        user = getattr(request, "user", None)
        group_ids = context.render_context.get("_visible_group_id_set", _UNSET)
        if group_ids is _UNSET:
            ctx_allowed = context.get("allowed_group_ids")
            if isinstance(ctx_allowed, (set, frozenset)):
                group_ids = ctx_allowed
        context.render_context[cache_key] = visible_collection_id_set(user, allowed_group_ids=group_ids)
    return visible_material_collections(None, material, allowed_collection_ids=context.render_context[cache_key])


@register.simple_tag(takes_context=True)
def visible_collection_groups(context, collection):
    cache_key = "_managed_group_id_set"
    if cache_key not in context.render_context:
        request = context.get("request")
        user = getattr(request, "user", None)
        context.render_context[cache_key] = managed_group_id_set(user)
    return _visible_collection_groups(None, collection, allowed_group_ids=context.render_context[cache_key])


_PAGE_HINT_PATTERNS = (
    re.compile(r"(?:^|[\s(,;:/])第\s*(\d{1,5})\s*页", re.IGNORECASE),
    re.compile(r"(?:^|[\s(,;:/])(?:page|pg)\s*[:.#-]?\s*(\d{1,5})\b", re.IGNORECASE),
    re.compile(r"(?:^|[\s(,;:/])p\.?\s*(\d{1,5})\b", re.IGNORECASE),
    re.compile(r"^#?page=(\d{1,5})$", re.IGNORECASE),
)
_LINE_HINT_PATTERNS = (
    re.compile(r"(?:^|[\s(,;:/])第\s*(\d{1,5})\s*行", re.IGNORECASE),
    re.compile(r"(?:^|[\s(,;:/])(?:line|ln)\s*[:.#-]?\s*(\d{1,5})\b", re.IGNORECASE),
    re.compile(r"(?:^|[\s(,;:/])L\s*[:.#-]?\s*(\d{1,5})\b"),
    re.compile(r"^#?line-(\d{1,5})$", re.IGNORECASE),
)


def parse_location_hint(value) -> dict | None:
    text = str(value or "").strip()
    if not text:
        return None
    for pat in _PAGE_HINT_PATTERNS:
        m = pat.search(text)
        if m:
            num = int(m.group(1))
            if num >= 1:
                return {"kind": "page", "num": num, "href": f"#page={num}"}
    for pat in _LINE_HINT_PATTERNS:
        m = pat.search(text)
        if m:
            num = int(m.group(1))
            if num >= 1:
                return {"kind": "line", "num": num, "href": f"#line-{num}"}
    return None


@register.filter(name="location_hint_target")
def location_hint_target(value):
    return parse_location_hint(value)
