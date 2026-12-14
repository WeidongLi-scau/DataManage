from pathlib import Path
import re
import sys

from django.shortcuts import redirect
from django.urls import NoReverseMatch, reverse
from django.utils.dateparse import parse_date

from ...models import Material, RecentMaterialAccess
from ...services.graph import (
    _truncate_graph_label,
    build_1hop_relation_graph_from_pairs,
    build_material_relation_graph,
)
from ...services.material_ops import can_retry_material_version
from ...services.search import find_similar_materials
from ...services.validation import parse_ascii_int as _parse_ascii_int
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
        .select_related("current_version", "category")
        .prefetch_related(None)
        .only(
            "id",
            "title",
            "record_type",
            "tags",
            "description",
            "category_id",
            "category__name",
            "folder_id",
            "updated_at",
            "created_at",
            "current_version__extension",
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


def _extract_suggested_field_values(suggested: dict) -> dict[str, str]:
    if not isinstance(suggested, dict) or not suggested:
        return {}

    def _clean(val, max_len=500) -> str:
        if val is None:
            return ""
        if isinstance(val, (list, tuple)):
            val = ", ".join(str(x).strip() for x in val if str(x).strip())
        return strip_nul(str(val)).strip()[:max_len]

    out: dict[str, str] = {}
    title = _clean(suggested.get("title"), 255)
    if title:
        out["title"] = title
    author = _clean(suggested.get("author") or suggested.get("authors"), 500)
    if author:
        out["author"] = author
    doi = _clean(suggested.get("doi"), 255)
    if doi:
        out["doi"] = doi
    arxiv_id = _clean(suggested.get("arxiv_id"), 120)
    if arxiv_id:
        out["arxiv_id"] = arxiv_id
    year_raw = suggested.get("year") if suggested.get("year") is not None else suggested.get("publication_year")
    if year_raw is not None and str(year_raw).strip():
        year_int = _parse_ascii_int(str(year_raw).strip(), min_value=1500, max_value=2200)
        if year_int is not None:
            out["year"] = str(year_int)
    doc_date = _clean(suggested.get("document_date") or suggested.get("creation_date"), 32)
    if doc_date and parse_date(doc_date[:10]) is not None:
        out["document_date"] = doc_date[:10]
    desc = _clean(suggested.get("description") or suggested.get("abstract"), 2000)
    if desc:
        out["description"] = desc
    keywords = _clean(suggested.get("keywords") or suggested.get("tags"), 500)
    if keywords:
        out["keywords"] = keywords
    journal_name = _clean(suggested.get("journal_name") or suggested.get("journal"), 255)
    if journal_name:
        out["journal_name"] = journal_name
    issn_raw = _clean(suggested.get("issn"), 32)
    if issn_raw:
        from ...services.journal_rankings import normalize_issn

        norm_issn = normalize_issn(issn_raw)
        if norm_issn:
            out["issn"] = norm_issn[:32]
    volume = _clean(suggested.get("volume"), 80)
    if volume:
        out["volume"] = volume
    issue = _clean(suggested.get("issue"), 80)
    if issue:
        out["issue"] = issue
    pages = _clean(suggested.get("pages"), 120)
    if pages:
        out["pages"] = pages
    month_raw = suggested.get("publication_month")
    if month_raw is not None and str(month_raw).strip():
        month_int = _parse_ascii_int(str(month_raw).strip(), min_value=1, max_value=12)
        if month_int is not None:
            out["publication_month"] = str(month_int)
    pub_date = _clean(suggested.get("publication_date"), 32)
    if pub_date and parse_date(pub_date[:10]) is not None:
        out["publication_date"] = pub_date[:10]
    url_val = _clean(suggested.get("url"), 500)
    if url_val and url_val.lower().startswith(("http://", "https://")):
        out["url"] = url_val
    return out


def _build_suggested_metadata_card(material, current_version) -> dict | None:
    if not current_version or not isinstance(getattr(current_version, "suggested_metadata", None), dict):
        return None
    values = _extract_suggested_field_values(current_version.suggested_metadata)
    if not values:
        return None

    pub = getattr(material, "publication", None)
    extra = material.extra_metadata if isinstance(material.extra_metadata, dict) else {}
    source_note = str(extra.get("source_note") or "")
    orig_name = (getattr(current_version, "original_name", "") or "").strip()
    orig_stem = Path(orig_name).stem if orig_name else ""
    title_is_filename = bool(
        orig_name and material.title.strip().casefold() in {orig_name.casefold(), orig_stem.casefold()}
    )
    is_pub_like = material.record_type == Material.RecordType.PUBLICATION or pub is not None
    current_issn = (pub.journal.issn if pub and getattr(pub, "journal_id", None) and pub.journal else "") or str(
        extra.get("issn") or ""
    )

    specs = [
        ("title", "标题", material.title or "", title_is_filename),
        (
            "author",
            "作者",
            (pub.authors if pub else "") or str(extra.get("student_name") or ""),
            not bool((pub.authors if pub else "") or extra.get("student_name")),
        ),
        (
            "doi",
            "DOI",
            (pub.doi if pub else "") or (values["doi"] if (values.get("doi") and values["doi"] in source_note) else ""),
            not bool((pub.doi if pub else "") or (values.get("doi") and values["doi"] in source_note)),
        ),
        (
            "arxiv_id",
            "arXiv ID",
            (str(extra.get("arxiv_id") or ""))
            or (values["arxiv_id"] if values.get("arxiv_id") and values["arxiv_id"] in source_note else ""),
            not bool(extra.get("arxiv_id") or (values.get("arxiv_id") and values["arxiv_id"] in source_note)),
        ),
        (
            "year",
            "年份",
            str(
                (pub.publication_year if pub and pub.publication_year else "")
                or extra.get("project_year")
                or extra.get("graduation_year")
                or (material.document_date.year if material.document_date else "")
            ),
            not bool(
                (pub and pub.publication_year)
                or extra.get("project_year")
                or extra.get("graduation_year")
                or material.document_date
            ),
        ),
        (
            "publication_month",
            "发表月份",
            str(pub.publication_month if pub and pub.publication_month else ""),
            not bool(pub and pub.publication_month),
        ),
        (
            "publication_date",
            "发表日期",
            pub.publication_date.isoformat() if pub and pub.publication_date else "",
            not bool(pub and pub.publication_date),
        ),
        (
            "journal_name",
            "期刊 / 会议",
            (pub.displayed_journal if pub else ""),
            not bool(pub and pub.displayed_journal),
        ),
        (
            "issn",
            "ISSN",
            current_issn,
            not bool((current_issn or "").strip()),
        ),
        (
            "volume",
            "卷 (Volume)",
            pub.volume if pub else "",
            not bool(pub and (pub.volume or "").strip()),
        ),
        (
            "issue",
            "期 (Issue)",
            pub.issue if pub else "",
            not bool(pub and (pub.issue or "").strip()),
        ),
        (
            "pages",
            "页码 (Pages)",
            pub.pages if pub else "",
            not bool(pub and (pub.pages or "").strip()),
        ),
        (
            "url",
            "链接 (URL)",
            pub.url if pub else "",
            not bool(pub and (pub.url or "").strip()),
        ),
        (
            "document_date",
            "资料日期",
            material.document_date.isoformat() if material.document_date else "",
            material.document_date is None and material.record_type != Material.RecordType.PUBLICATION,
        ),
        (
            "description",
            "摘要 / 说明",
            material.description or "",
            not bool((material.description or "").strip()),
        ),
        (
            "keywords",
            "关键词标签",
            material.tags or "",
            not bool((material.tags or "").strip()),
        ),
    ]

    pub_only_keys = {"publication_month", "publication_date", "journal_name", "issn", "volume", "issue", "pages", "url"}
    fields: list[dict] = []
    for key, label, current_val, is_blank in specs:
        sugg_val = values.get(key, "")
        if not sugg_val:
            continue
        if key in pub_only_keys and not is_pub_like:
            continue
        if current_val.strip().casefold() == sugg_val.strip().casefold():
            continue
        if key == "document_date" and material.record_type == Material.RecordType.PUBLICATION:
            continue
        fields.append(
            {
                "key": key,
                "label": label,
                "suggested_value": sugg_val,
                "current_value": current_val,
                "is_blank": is_blank,
                "checked_by_default": is_blank,
            }
        )

    if not fields:
        return None
    return {
        "fields": fields,
        "has_blank_targets": any(f["is_blank"] for f in fields),
    }


def _material_audit_snapshot(mat) -> dict:
    groups = list(mat.groups.order_by("pk").values_list("pk", "name"))
    cols = list(mat.collections.order_by("pk").values_list("pk", "name"))
    pub = getattr(mat, "publication", None)
    snapshot = {
        "title": mat.title,
        "description": mat.description,
        "category_id": mat.category_id,
        "tags": mat.tags,
        "record_type": mat.record_type,
        "document_date": mat.document_date.isoformat() if mat.document_date else None,
        "extra_metadata": dict(mat.extra_metadata or {}),
        "group_ids": [pk for pk, _ in groups],
        "group_names": [name for _, name in groups],
        "collection_ids": [pk for pk, _ in cols],
        "collection_names": [name for _, name in cols],
    }
    if mat.record_type == Material.RecordType.PUBLICATION and pub is not None:
        snapshot["publication"] = {
            "authors": pub.authors,
            "author_role": pub.author_role,
            "corresponding_authors": pub.corresponding_authors,
            "publication_date": pub.publication_date.isoformat() if pub.publication_date else None,
            "publication_year": pub.publication_year,
            "publication_month": pub.publication_month,
            "journal_id": pub.journal_id,
            "journal_name": pub.journal_name,
            "volume": pub.volume,
            "issue": pub.issue,
            "pages": pub.pages,
            "doi": pub.doi,
            "url": pub.url,
        }
    else:
        snapshot["publication"] = None
    return snapshot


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


def _append_unique_note(existing: str, line: str, *, max_len: int = 500) -> str:
    cleaned_line = strip_nul(line).strip()
    if not cleaned_line:
        return existing
    if cleaned_line.casefold() in (existing or "").casefold():
        return existing
    combined = f"{existing}\n{cleaned_line}".strip() if existing else cleaned_line
    return combined[:max_len]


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
]
