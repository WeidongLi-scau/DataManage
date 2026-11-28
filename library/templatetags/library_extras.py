from collections.abc import Mapping
import re

from django import template
from django.db.models import Q

from library.models import MaterialVersion
from library.services.exports import bibliography, format_citation_apa, format_citation_gbt7714

register = template.Library()

_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]")


def can_preview_version(version):
    if not version or not version.original_file:
        return False
    extension = (version.extension or "").lower()
    if extension in {".pdf", ".png"}:
        return True
    if extension == ".docx":
        return bool(version.preview_file)
    return False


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
    r"(?:[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception|Warning))\s*(?:[:：]\s*|\(([^()]*)\)|（([^（）]*)）)"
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
        .order_by("-created_at")[:limit]
    )
