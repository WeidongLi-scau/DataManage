import re
import sys

from django.shortcuts import redirect
from django.urls import NoReverseMatch, reverse

from ...models import Material, RecentMaterialAccess
from ...services.graph import (
    _truncate_graph_label,
    build_1hop_relation_graph_from_pairs,
    build_material_relation_graph,
)
from ...services.material_ops import can_retry_material_version
from ...services.material_ops.suggested_metadata import (
    append_unique_note as _append_unique_note,
)
from ...services.material_ops.suggested_metadata import (
    build_suggested_metadata_card as _build_suggested_metadata_card,
)
from ...services.material_ops.suggested_metadata import (
    extract_suggested_field_values as _extract_suggested_field_values,
)
from ...services.material_ops.suggested_metadata import (
    material_audit_snapshot as _material_audit_snapshot,
)
from ...services.material_ops.suggested_metadata import title_is_filename
from ...services.search import find_similar_materials
from ...services.validation import strip_nul
from ...templatetags.library_extras import split_tags
from .._helpers import _compat

_ORIG_BUILD_GRAPH = build_material_relation_graph
_ORIG_FIND_SIMILAR = find_similar_materials
_ORIG_RECENT_RECORD = RecentMaterialAccess.record.__func__
_UNSET = object()
_SIM_STOPWORDS = frozenset(
    {"the", "and", "for", "with", "from", "that", "this", "pdf", "doc", "file", "data", "v1", "v2"}
)
_build_1hop_relation_graph_from_pairs = build_1hop_relation_graph_from_pairs


def _pkg_attr(name: str, default=None):
    pkg = sys.modules.get("library.views.materials")
    if pkg is not None and hasattr(pkg, name):
        return getattr(pkg, name)
    return default


class _ConcurrencyConflict(Exception):
    def __init__(self, latest):
        super().__init__("concurrency_conflict")
        self.latest = latest


class _AdoptDuplicateConflict(Exception):
    def __init__(self, duplicates):
        super().__init__("adopt_duplicate_conflict")
        self.duplicates = duplicates


def _safe_reverse(viewname: str, *args, fallback: str = "") -> str:
    try:
        return reverse(viewname, args=args)
    except NoReverseMatch:
        return fallback


def _is_json_request(request) -> bool:
    return request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in (
        request.headers.get("Accept", "")
    )


def _fast_detail_similar_materials(material, accessible_qs, *, limit: int = 5) -> list[Material]:
    source_tag_names = {t.casefold() for t in split_tags(material.tags)}
    raw_tokens = re.findall(r"[A-Za-z0-9\u4e00-\u9fff]{2,}", f"{material.title} {material.tags}")
    terms: list[str] = []
    seen_terms: set[str] = set()
    for tok in raw_tokens:
        low = tok.casefold()
        if low in _SIM_STOPWORDS or low in seen_terms:
            continue
        seen_terms.add(low)
        terms.append(low)
        if len(terms) >= 8:
            break

    from django.db.models import Q

    signal_q = Q()
    has_signal = False
    if material.category_id:
        signal_q |= Q(category_id=material.category_id)
        has_signal = True
    if material.record_type:
        signal_q |= Q(record_type=material.record_type)
        has_signal = True
    for term in terms[:6]:
        signal_q |= Q(title__icontains=term) | Q(tags__icontains=term)
        has_signal = True
    if not has_signal:
        return []

    pool = list(
        accessible_qs.exclude(pk=material.pk)
        .filter(signal_q)
        .select_related(None)
        .select_related("current_version", "category", "uploaded_by", "folder", "folder__group")
        .prefetch_related(None)
        .only(
            "id",
            "title",
            "record_type",
            "lifecycle_status",
            "is_locked",
            "tags",
            "description",
            "category_id",
            "category__name",
            "uploaded_by_id",
            "uploaded_by__username",
            "uploaded_by__first_name",
            "uploaded_by__last_name",
            "folder_id",
            "folder__name",
            "folder__parent_id",
            "folder__group_id",
            "folder__deleted_at",
            "folder__group__name",
            "folder__group__is_active",
            "updated_at",
            "created_at",
            "current_version_id",
            "current_version__extension",
            "current_version__original_name",
            "current_version__file_size",
            "current_version__status",
            "current_version__preview_file",
            "current_version__original_file",
            "current_version__content_type",
        )
        .order_by("-updated_at", "-pk")[:40]
    )
    if not pool:
        return []

    scored: list[tuple[float, float, int, Material]] = []
    for cand in pool:
        score = 0.0
        if source_tag_names:
            cand_tags = {t.casefold() for t in split_tags(cand.tags)}
            score += len(source_tag_names & cand_tags) * 5.0
        if material.category_id and cand.category_id == material.category_id:
            score += 3.0
        if cand.record_type == material.record_type:
            score += 2.0
        if material.folder_id and cand.folder_id == material.folder_id:
            score += 1.5
        haystack = f"{cand.title} {cand.tags}".lower()
        for term in terms:
            if term in haystack:
                score += 2.0
        if score <= 0:
            continue
        ts = (cand.updated_at or cand.created_at).timestamp() if (cand.updated_at or cand.created_at) else 0.0
        scored.append((score, ts, cand.pk, cand))
    scored.sort(key=lambda row: (-row[0], -row[1], -row[2]))
    return [row[3] for row in scored[:limit]]


def _can_retry_version(user, material, version, *, now=None):
    return _pkg_attr("can_retry_material_version", can_retry_material_version)(user, material, version, now=now)


_ORIG_CAN_RETRY_VERSION = _can_retry_version


def _call_can_retry_version(user, material, version, *, now=None):
    local_fn = _pkg_attr("_can_retry_version", _can_retry_version)
    orig_fn = _pkg_attr("_ORIG_CAN_RETRY_VERSION", _ORIG_CAN_RETRY_VERSION)
    return _compat(
        "_can_retry_version",
        local_fn,
        orig_fn,
        "library.views",
        "library.views.materials",
    )(user, material, version, now=now)


def _build_security_warning(current_version) -> dict | None:
    flags = getattr(current_version, "security_flags", None)
    if not isinstance(flags, dict) or not flags:
        return None
    items: list[str] = []
    if flags.get("has_macro"):
        items.append("文档包含宏代码（VBA/OLE2）")
    if flags.get("pdf_js"):
        items.append("PDF 包含内嵌 JavaScript")
    if flags.get("pdf_launch"):
        items.append("PDF 包含外部程序启动动作（Launch）")
    if flags.get("clamav_status") == "infected":
        sig = str(flags.get("clamav_signature") or "").strip()
        items.append(f"病毒扫描告警（{sig}）" if sig else "病毒扫描告警")
    if not items and flags.get("risk_level") not in {"warning", "blocked"}:
        return None
    if not items:
        items.append("文件触发内容安全提醒，请谨慎在本地打开")
    return {
        "risk_level": str(flags.get("risk_level") or "warning"),
        "items": items,
        "summary": "；".join(items),
        "flags": flags,
    }


def _safe_retry_redirect(request, material_id: int):
    from django.utils.http import url_has_allowed_host_and_scheme

    next_url = strip_nul(request.POST.get("next") or request.GET.get("next") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect("material_detail", material_id=material_id)


def _cleanup_previews(preview_names):
    """Reclaim UUID-scoped preview PDFs that are no longer referenced by any version.

    Content-addressed StoredFile blobs (`objects/<sha[:2]>/<sha>`) are intentionally retained
    across online purges to eliminate concurrent upload-vs-purge TOCTOU data loss and ProtectedError
    races; unreferenced blobs can be reclaimed safely via an offline maintenance pass.
    """
    from ...models import MaterialVersion

    for preview_name in dict.fromkeys(name for name in preview_names if name):
        try:
            from django.core.files.storage import default_storage

            if not MaterialVersion.objects.filter(preview_file=preview_name).exists():
                default_storage.delete(preview_name)
        except Exception:
            pass


__all__ = [
    "_AdoptDuplicateConflict",
    "_ConcurrencyConflict",
    "_ORIG_BUILD_GRAPH",
    "_ORIG_CAN_RETRY_VERSION",
    "_ORIG_FIND_SIMILAR",
    "_ORIG_RECENT_RECORD",
    "_SIM_STOPWORDS",
    "_UNSET",
    "_append_unique_note",
    "_build_1hop_relation_graph_from_pairs",
    "_build_security_warning",
    "_build_suggested_metadata_card",
    "_call_can_retry_version",
    "_can_retry_version",
    "_cleanup_previews",
    "_extract_suggested_field_values",
    "_fast_detail_similar_materials",
    "_is_json_request",
    "_material_audit_snapshot",
    "_pkg_attr",
    "_safe_retry_redirect",
    "_safe_reverse",
    "_truncate_graph_label",
    "title_is_filename",
]
