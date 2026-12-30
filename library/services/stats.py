from datetime import date, timedelta
import hashlib
import logging

from django.conf import settings
from django.core.cache import cache
from django.db.models import Count, Q
from django.urls import reverse
from django.utils import timezone

from ..models import Folder, FolderTemplate, Material, PublicationMetadata
from ..permissions import accessible_groups, accessible_materials, get_security_role
from .folders import _extract_required_template_tree, compute_deliverable_checklist, folder_material_counts
from .material_query import (
    AUTHOR_ROLE_UNSPECIFIED_SENTINEL,
    CAS_UNCLASSIFIED_SENTINEL,
    CCF_UNCLASSIFIED_SENTINEL,
    cas_partition_bucket,
)
from .validation import MAX_DB_INT32, parse_ascii_int, strip_nul

logger = logging.getLogger(__name__)

MIN_STATS_YEAR = 1900
MAX_STATS_YEAR = 2100

_CAS_CANONICAL_ORDER = ("1区", "2区", "3区", "4区")
_CAS_LABELS = {
    "1区": "中科院 1区",
    "2区": "中科院 2区",
    "3区": "中科院 3区",
    "4区": "中科院 4区",
    CAS_UNCLASSIFIED_SENTINEL: "未分区",
}

_CCF_CANONICAL_ORDER = ("A", "B", "C")
_CCF_LABELS = {
    "A": "CCF-A",
    "B": "CCF-B",
    "C": "CCF-C",
    CCF_UNCLASSIFIED_SENTINEL: "未评级",
}

_AUTHOR_ROLE_ORDER = tuple(choice.value for choice in PublicationMetadata.AuthorRole)
_AUTHOR_ROLE_LABELS = {
    **{choice.value: str(choice.label) for choice in PublicationMetadata.AuthorRole},
    AUTHOR_ROLE_UNSPECIFIED_SENTINEL: "其他/未标注",
}


class StatsGroupNotFoundError(Exception):
    """Raised when the requested ArchiveGroup does not exist or is not accessible."""


class StatsValidationError(ValueError):
    """Raised when research stats filter parameters fail validation."""

    def __init__(self, message: str, *, field: str = ""):
        super().__init__(message)
        self.message = message
        self.field = field


def parse_stats_filter_params(raw_params) -> tuple[int | None, int | None, int | None]:
    raw_group = strip_nul(raw_params.get("group", "") if raw_params else "").strip()
    raw_year_from = strip_nul(raw_params.get("year_from", "") if raw_params else "").strip()
    raw_year_to = strip_nul(raw_params.get("year_to", "") if raw_params else "").strip()

    group_id: int | None = None
    if raw_group:
        group_id = parse_ascii_int(raw_group, min_value=1, max_value=MAX_DB_INT32)
        if group_id is None:
            raise StatsValidationError("无效的项目组编号（group）。", field="group")

    year_from: int | None = None
    if raw_year_from:
        year_from = parse_ascii_int(raw_year_from, min_value=MIN_STATS_YEAR, max_value=MAX_STATS_YEAR)
        if year_from is None:
            raise StatsValidationError(
                f"起始年份（year_from）须为 {MIN_STATS_YEAR}–{MAX_STATS_YEAR} 的四位整数。",
                field="year_from",
            )

    year_to: int | None = None
    if raw_year_to:
        year_to = parse_ascii_int(raw_year_to, min_value=MIN_STATS_YEAR, max_value=MAX_STATS_YEAR)
        if year_to is None:
            raise StatsValidationError(
                f"结束年份（year_to）须为 {MIN_STATS_YEAR}–{MAX_STATS_YEAR} 的四位整数。",
                field="year_to",
            )

    if year_from is not None and year_to is not None and year_from > year_to:
        raise StatsValidationError("起始年份（year_from）不能大于结束年份（year_to）。", field="year_from")

    return group_id, year_from, year_to


def _normalize_ccf_rank(raw_val: str | None) -> str:
    cleaned = strip_nul(raw_val or "").strip().upper()
    if not cleaned:
        return CCF_UNCLASSIFIED_SENTINEL
    if cleaned.startswith("CCF"):
        cleaned = cleaned.removeprefix("CCF").lstrip("-_ ").strip()
    return cleaned or CCF_UNCLASSIFIED_SENTINEL


def _percent(part: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return round(part * 100.0 / total, 1)


def _compute_checklist_with_preloaded_templates(
    group,
    folders_list: list,
    templates_by_id: dict[int, FolderTemplate],
    subtree_counts: dict[int, int],
) -> dict | None:
    if not folders_list:
        return None
    parsed_templates: dict[int, tuple[FolderTemplate, list[dict]]] = {}
    for folder in folders_list:
        tpl_id = getattr(folder, "template_id", None)
        if not tpl_id or tpl_id in parsed_templates or tpl_id not in templates_by_id:
            continue
        tpl = templates_by_id[tpl_id]
        tree, has_req = _extract_required_template_tree(tpl.structure_json)
        if has_req and tree:
            parsed_templates[tpl_id] = (tpl, tree)
    if not parsed_templates:
        return None

    by_id = {f.pk: f for f in folders_list}
    by_parent_norm: dict[tuple[int | None, str], Folder] = {}
    for f in folders_list:
        norm = (f.normalized_name or f.name.strip().casefold()).casefold()
        by_parent_norm[(f.parent_id, norm)] = f

    items: list[dict] = []
    seen_keys: set[tuple] = set()
    for tpl_id, (tpl, tree) in sorted(parsed_templates.items(), key=lambda kv: (kv[1][0].name.casefold(), kv[0])):
        top_norm_names = {node["normalized_name"] for node in tree}
        app_parent_ids: list[int | None] = []
        seen_app_parents: set[int | None] = set()
        for f in folders_list:
            if f.template_id != tpl_id:
                continue
            parent_obj = by_id.get(f.parent_id) if f.parent_id is not None else None
            norm = (f.normalized_name or f.name.strip().casefold()).casefold()
            if (parent_obj is None or parent_obj.template_id != tpl_id) and norm in top_norm_names:
                if f.parent_id not in seen_app_parents:
                    seen_app_parents.add(f.parent_id)
                    app_parent_ids.append(f.parent_id)

        for app_parent_id in app_parent_ids:
            prefix_parts: list[str] = []
            curr_anc = by_id.get(app_parent_id) if app_parent_id is not None else None
            seen_anc: set[int] = set()
            while curr_anc is not None and curr_anc.pk not in seen_anc:
                seen_anc.add(curr_anc.pk)
                prefix_parts.append(curr_anc.name)
                curr_anc = by_id.get(curr_anc.parent_id) if curr_anc.parent_id is not None else None
            prefix_parts.reverse()

            def _collect(
                nodes: list[dict], curr_parent_id: int | None, rel_parts: list[str], *, _tpl=tpl, _prefix=prefix_parts
            ):
                for node in nodes:
                    matched = (
                        by_parent_norm.get((curr_parent_id, node["normalized_name"])) if curr_parent_id != -1 else None
                    )
                    next_parts = [*rel_parts, matched.name if matched else node["name"]]
                    if node["required"]:
                        mat_count = int(subtree_counts.get(matched.pk, 0)) if matched is not None else 0
                        dedup_key = (
                            ("folder", matched.pk) if matched is not None else ("missing", _tpl.pk, tuple(next_parts))
                        )
                        if dedup_key not in seen_keys:
                            seen_keys.add(dedup_key)
                            full_parts = [*_prefix, *next_parts]
                            items.append(
                                {
                                    "name": matched.name if matched else node["name"],
                                    "path": " / ".join(full_parts),
                                    "template_id": _tpl.pk,
                                    "template_name": _tpl.name,
                                    "folder_id": matched.pk if matched is not None else None,
                                    "folder_url": reverse("folder_browse", args=[group.pk, matched.pk])
                                    if matched is not None
                                    else "",
                                    "material_count": mat_count,
                                    "completed": bool(matched is not None and mat_count > 0),
                                    "missing": matched is None,
                                }
                            )
                    if node["children"]:
                        _collect(node["children"], matched.pk if matched is not None else -1, next_parts)

            _collect(tree, app_parent_id, [])

    total_required = len(items)
    if total_required == 0:
        return None
    completed_required = sum(1 for item in items if item["completed"])
    return {
        "total_required": total_required,
        "completed_required": completed_required,
        "percent": round(completed_required * 100 / total_required),
        "items": items,
    }


def _stats_cache_key(
    user,
    facet_version: int,
    group_id: int | None,
    year_from: int | None,
    year_to: int | None,
    today_iso: str,
) -> str:
    db_name = str(settings.DATABASES["default"].get("NAME", ""))
    db_sig = hashlib.sha256(db_name.encode("utf-8")).hexdigest()[:12]
    # Membership changes bump the facet version. Account role changes can occur independently.
    role = f"{int(user.is_staff)}:{int(user.is_superuser)}:{get_security_role(user)}"
    return (
        f"teaminfo:research_stats:v2:u{user.pk}:r{role}:fv{facet_version}"
        f":g{group_id if group_id is not None else 'all'}"
        f":yf{year_from if year_from is not None else 'all'}"
        f":yt{year_to if year_to is not None else 'all'}"
        f":d{today_iso}:{db_sig}"
    )


def build_research_stats(
    user,
    *,
    group_id: int | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    token=None,
) -> dict:
    if group_id is not None:
        parsed_group = parse_ascii_int(group_id, min_value=1, max_value=MAX_DB_INT32)
        if parsed_group is None:
            raise StatsValidationError("无效的项目组编号（group）。", field="group")
        group_id = parsed_group
    if year_from is not None:
        parsed_yf = parse_ascii_int(year_from, min_value=MIN_STATS_YEAR, max_value=MAX_STATS_YEAR)
        if parsed_yf is None:
            raise StatsValidationError(
                f"起始年份（year_from）须为 {MIN_STATS_YEAR}–{MAX_STATS_YEAR} 的四位整数。",
                field="year_from",
            )
        year_from = parsed_yf
    if year_to is not None:
        parsed_yt = parse_ascii_int(year_to, min_value=MIN_STATS_YEAR, max_value=MAX_STATS_YEAR)
        if parsed_yt is None:
            raise StatsValidationError(
                f"结束年份（year_to）须为 {MIN_STATS_YEAR}–{MAX_STATS_YEAR} 的四位整数。",
                field="year_to",
            )
        year_to = parsed_yt
    if year_from is not None and year_to is not None and year_from > year_to:
        raise StatsValidationError("起始年份（year_from）不能大于结束年份（year_to）。", field="year_from")

    today = timezone.localdate()
    cache_ttl = max(0, min(86400, int(getattr(settings, "RESEARCH_STATS_CACHE_TTL", 900))))
    use_cache = (
        token is None
        and cache_ttl > 0
        and not getattr(settings, "TESTING", False)
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
    )
    cache_key = None
    if use_cache:
        from ..views.search import get_facet_catalog_version

        facet_version = get_facet_catalog_version()
        cache_key = _stats_cache_key(
            user,
            facet_version,
            group_id,
            year_from,
            year_to,
            today.isoformat(),
        )
        try:
            cached = cache.get(cache_key)
            if cached is not None:
                return cached
        except Exception:
            logger.warning("Research stats cache read failed for user_id=%s", getattr(user, "pk", None), exc_info=True)

    # Query 1: accessible groups & group_id ACL check (404 concealment on unauthorized/missing group)
    allowed_groups = list(accessible_groups(user, token=token).order_by("name", "pk"))
    if group_id is not None:
        selected_group = next((grp for grp in allowed_groups if grp.pk == group_id), None)
        if selected_group is None:
            raise StatsGroupNotFoundError("Research group not found.")
        target_groups = [selected_group]
    else:
        target_groups = allowed_groups

    target_group_ids = [grp.pk for grp in target_groups]
    soon_days = max(1, min(30, int(getattr(settings, "REVIEW_DUE_SOON_DAYS", 3))))
    soon_cutoff = today + timedelta(days=soon_days)

    groups_payload = [{"id": grp.pk, "name": grp.name, "is_public": bool(grp.is_public)} for grp in allowed_groups]

    if not target_group_ids:
        result = _empty_stats_payload(
            groups_payload=groups_payload,
            group_id=group_id,
            year_from=year_from,
            year_to=year_to,
            soon_days=soon_days,
        )
        if use_cache and cache_key:
            try:
                cache.set(cache_key, result, timeout=cache_ttl)
            except Exception:
                logger.warning("Research stats cache write failed", exc_info=True)
        return result

    pub_qs = (
        accessible_materials(user, allowed_group_ids=target_group_ids, token=token)
        .select_related(None)
        .prefetch_related(None)
        .defer(None)
        .filter(record_type=Material.RecordType.PUBLICATION)
    )
    if year_from is not None:
        pub_qs = pub_qs.filter(
            Q(publication__publication_year__gte=year_from)
            | Q(publication__publication_year__isnull=True, publication__publication_date__gte=date(year_from, 1, 1))
        )
    if year_to is not None:
        pub_qs = pub_qs.filter(
            Q(publication__publication_year__lte=year_to)
            | Q(publication__publication_year__isnull=True, publication__publication_date__lte=date(year_to, 12, 31))
        )

    # Query 2: Annual publication counts + file attachment coverage
    year_rows = list(
        pub_qs.values("publication__publication_year")
        .annotate(
            c=Count("pk"),
            with_file=Count("pk", filter=Q(current_version__isnull=False)),
        )
        .order_by("publication__publication_year")
    )
    total_publications = 0
    publications_with_file = 0
    year_series: list[dict] = []
    undated_publications = 0
    for row in year_rows:
        cnt = int(row.get("c") or 0)
        wf = int(row.get("with_file") or 0)
        total_publications += cnt
        publications_with_file += wf
        yr = row.get("publication__publication_year")
        if yr is not None:
            year_series.append(
                {
                    "year": int(yr),
                    "label": str(yr),
                    "count": cnt,
                    "with_file": wf,
                    "without_file": max(0, cnt - wf),
                }
            )
        else:
            undated_publications += cnt
    publications_without_file = max(0, total_publications - publications_with_file)

    # Query 3: CAS partition / CCF rank / Author role distribution
    dist_rows = list(
        pub_qs.values(
            "publication__journal__cas_partition",
            "publication__journal__ccf_rank",
            "publication__author_role",
        ).annotate(c=Count("pk"))
    )
    cas_counts: dict[str, int] = {}
    ccf_counts: dict[str, int] = {}
    role_counts: dict[str, int] = {}
    for row in dist_rows:
        cnt = int(row.get("c") or 0)
        if cnt <= 0:
            continue
        cas_key = cas_partition_bucket(row.get("publication__journal__cas_partition")) or CAS_UNCLASSIFIED_SENTINEL
        cas_counts[cas_key] = cas_counts.get(cas_key, 0) + cnt
        ccf_key = _normalize_ccf_rank(row.get("publication__journal__ccf_rank"))
        ccf_counts[ccf_key] = ccf_counts.get(ccf_key, 0) + cnt
        raw_role = strip_nul(row.get("publication__author_role") or "").strip()
        role_key = raw_role if raw_role in _AUTHOR_ROLE_ORDER else AUTHOR_ROLE_UNSPECIFIED_SENTINEL
        role_counts[role_key] = role_counts.get(role_key, 0) + cnt

    cas_distribution: list[dict] = []
    cas_seen: set[str] = set()
    for key in _CAS_CANONICAL_ORDER:
        cas_seen.add(key)
        cnt = cas_counts.get(key, 0)
        cas_distribution.append(
            {
                "key": key,
                "label": _CAS_LABELS[key],
                "count": cnt,
                "percent": _percent(cnt, total_publications),
            }
        )
    for key in sorted(k for k in cas_counts if k not in cas_seen and k != "unclassified"):
        cnt = cas_counts[key]
        cas_distribution.append(
            {
                "key": key,
                "label": key,
                "count": cnt,
                "percent": _percent(cnt, total_publications),
            }
        )
    if cas_counts.get("unclassified", 0) > 0:
        cnt = cas_counts["unclassified"]
        cas_distribution.append(
            {
                "key": "unclassified",
                "label": _CAS_LABELS["unclassified"],
                "count": cnt,
                "percent": _percent(cnt, total_publications),
            }
        )

    ccf_distribution: list[dict] = []
    ccf_seen: set[str] = set()
    for key in _CCF_CANONICAL_ORDER:
        ccf_seen.add(key)
        cnt = ccf_counts.get(key, 0)
        ccf_distribution.append(
            {
                "key": key,
                "label": _CCF_LABELS[key],
                "count": cnt,
                "percent": _percent(cnt, total_publications),
            }
        )
    for key in sorted(k for k in ccf_counts if k not in ccf_seen and k != "unclassified"):
        cnt = ccf_counts[key]
        ccf_distribution.append(
            {
                "key": key,
                "label": f"CCF-{key}",
                "count": cnt,
                "percent": _percent(cnt, total_publications),
            }
        )
    if ccf_counts.get("unclassified", 0) > 0:
        cnt = ccf_counts["unclassified"]
        ccf_distribution.append(
            {
                "key": "unclassified",
                "label": _CCF_LABELS["unclassified"],
                "count": cnt,
                "percent": _percent(cnt, total_publications),
            }
        )

    author_role_summary: list[dict] = []
    for key in _AUTHOR_ROLE_ORDER:
        cnt = role_counts.get(key, 0)
        author_role_summary.append(
            {
                "key": key,
                "label": _AUTHOR_ROLE_LABELS[key],
                "count": cnt,
                "percent": _percent(cnt, total_publications),
            }
        )
    if role_counts.get("unspecified", 0) > 0:
        cnt = role_counts["unspecified"]
        author_role_summary.append(
            {
                "key": "unspecified",
                "label": _AUTHOR_ROLE_LABELS["unspecified"],
                "count": cnt,
                "percent": _percent(cnt, total_publications),
            }
        )

    # Query 4–6: FolderTemplate deliverable completeness (active workspace governance, zero N+1)
    all_folders = list(
        Folder.objects.filter(group_id__in=target_group_ids, deleted_at__isnull=True)
        .only("id", "group_id", "parent_id", "name", "normalized_name", "template_id")
        .order_by("name", "pk")
    )
    group_ids_with_templates = {
        folder.group_id for folder in all_folders if getattr(folder, "template_id", None) is not None
    }
    groups_with_templates = [grp for grp in target_groups if grp.pk in group_ids_with_templates]

    template_group_rows: list[dict] = []
    total_required_all = 0
    completed_required_all = 0

    if groups_with_templates:
        direct_counts, subtree_counts = folder_material_counts(
            user,
            all_folders,
            all_folders=all_folders,
            allowed_group_ids=target_group_ids,
            token=token,
        )
        if len(groups_with_templates) <= 3:
            for grp in groups_with_templates:
                checklist = compute_deliverable_checklist(
                    user,
                    grp,
                    all_folders=all_folders,
                    direct_counts=direct_counts,
                    subtree_counts=subtree_counts,
                    allowed_group_ids=target_group_ids,
                    token=token,
                )
                if checklist and checklist.get("total_required", 0) > 0:
                    _append_template_group_row(template_group_rows, grp, checklist)
                    total_required_all += int(checklist["total_required"])
                    completed_required_all += int(checklist["completed_required"])
        else:
            all_template_ids = {f.template_id for f in all_folders if getattr(f, "template_id", None) is not None}
            templates_by_id = {
                tpl.pk: tpl for tpl in FolderTemplate.objects.filter(pk__in=all_template_ids, is_active=True)
            }
            folders_by_group: dict[int, list[Folder]] = {}
            for folder in all_folders:
                folders_by_group.setdefault(folder.group_id, []).append(folder)
            for grp in groups_with_templates:
                checklist = _compute_checklist_with_preloaded_templates(
                    grp,
                    folders_by_group.get(grp.pk, []),
                    templates_by_id,
                    subtree_counts,
                )
                if checklist and checklist.get("total_required", 0) > 0:
                    _append_template_group_row(template_group_rows, grp, checklist)
                    total_required_all += int(checklist["total_required"])
                    completed_required_all += int(checklist["completed_required"])

    template_completion_rate = _percent(completed_required_all, total_required_all) if total_required_all > 0 else 0.0

    # Query 7: Review SLA aggregates (active workspace governance, unaffected by year_from/year_to)
    active_review_q = Q(
        lifecycle_status__in=[
            Material.LifecycleStatus.DRAFT,
            Material.LifecycleStatus.IN_REVIEW,
        ]
    )
    sla_raw = (
        accessible_materials(user, allowed_group_ids=target_group_ids, token=token)
        .select_related(None)
        .prefetch_related(None)
        .defer(None)
        .aggregate(
            total_materials=Count("pk"),
            draft_count=Count("pk", filter=Q(lifecycle_status=Material.LifecycleStatus.DRAFT)),
            in_review_count=Count("pk", filter=Q(lifecycle_status=Material.LifecycleStatus.IN_REVIEW)),
            approved_count=Count(
                "pk",
                filter=Q(
                    lifecycle_status__in=[
                        Material.LifecycleStatus.APPROVED,
                        Material.LifecycleStatus.FINAL,
                        Material.LifecycleStatus.ARCHIVED,
                    ]
                ),
            ),
            with_due_date_count=Count("pk", filter=active_review_q & Q(due_date__isnull=False)),
            overdue_count=Count("pk", filter=active_review_q & Q(due_date__isnull=False, due_date__lt=today)),
            due_soon_count=Count(
                "pk",
                filter=active_review_q & Q(due_date__isnull=False, due_date__gte=today, due_date__lte=soon_cutoff),
            ),
            on_track_count=Count(
                "pk",
                filter=active_review_q & Q(due_date__isnull=False, due_date__gt=soon_cutoff),
            ),
            unassigned_in_review_count=Count(
                "pk",
                filter=Q(lifecycle_status=Material.LifecycleStatus.IN_REVIEW, assigned_reviewer__isnull=True),
            ),
        )
    )
    with_due = int(sla_raw.get("with_due_date_count") or 0)
    overdue_cnt = int(sla_raw.get("overdue_count") or 0)
    due_soon_cnt = int(sla_raw.get("due_soon_count") or 0)
    on_track_cnt = int(sla_raw.get("on_track_count") or 0)
    draft_cnt = int(sla_raw.get("draft_count") or 0)
    in_review_cnt = int(sla_raw.get("in_review_count") or 0)
    approved_cnt = int(sla_raw.get("approved_count") or 0)
    on_time_rate = _percent(with_due - overdue_cnt, with_due) if with_due > 0 else 100.0

    result = {
        "filters": {
            "group_id": group_id,
            "year_from": year_from,
            "year_to": year_to,
        },
        "groups": groups_payload,
        "overview": {
            "accessible_group_count": len(allowed_groups),
            "target_group_count": len(target_groups),
            "total_publications": total_publications,
            "publications_with_file": publications_with_file,
            "publications_without_file": publications_without_file,
            "undated_publications": undated_publications,
            "unclassified_cas_count": cas_counts.get(CAS_UNCLASSIFIED_SENTINEL, 0),
            "unclassified_ccf_count": ccf_counts.get(CCF_UNCLASSIFIED_SENTINEL, 0),
            "unspecified_author_role_count": role_counts.get(AUTHOR_ROLE_UNSPECIFIED_SENTINEL, 0),
            "template_group_count": len(template_group_rows),
            "template_completed_required": completed_required_all,
            "template_total_required": total_required_all,
            "template_completion_rate": template_completion_rate,
            "review_with_due_date": with_due,
            "review_overdue": overdue_cnt,
            "review_due_soon": due_soon_cnt,
            "review_on_track": on_track_cnt,
            "review_sla_on_time_rate": on_time_rate,
        },
        "year_series": year_series,
        "cas_distribution": cas_distribution,
        "ccf_distribution": ccf_distribution,
        "author_role_summary": author_role_summary,
        "template_completeness": {
            "total_groups_with_templates": len(template_group_rows),
            "total_required": total_required_all,
            "completed_required": completed_required_all,
            "percent": template_completion_rate,
            "groups": template_group_rows,
        },
        "review_sla": {
            "due_soon_days": soon_days,
            "total_materials": int(sla_raw.get("total_materials") or 0),
            "draft_count": draft_cnt,
            "in_review_count": in_review_cnt,
            "approved_count": approved_cnt,
            "active_review_count": draft_cnt + in_review_cnt,
            "with_due_date_count": with_due,
            "overdue_count": overdue_cnt,
            "due_soon_count": due_soon_cnt,
            "on_track_count": on_track_cnt,
            "unassigned_in_review_count": int(sla_raw.get("unassigned_in_review_count") or 0),
            "on_time_rate": on_time_rate,
        },
    }

    if use_cache and cache_key:
        try:
            cache.set(cache_key, result, timeout=cache_ttl)
        except Exception:
            logger.warning("Research stats cache write failed", exc_info=True)
    return result


def _append_template_group_row(rows: list[dict], group, checklist: dict) -> None:
    items = checklist.get("items") or []
    missing_count = sum(1 for item in items if item.get("missing"))
    pending_count = sum(1 for item in items if not item.get("completed") and not item.get("missing"))
    template_names: list[str] = []
    seen_tpls: set[str] = set()
    for item in items:
        tname = str(item.get("template_name") or "").strip()
        if tname and tname not in seen_tpls:
            seen_tpls.add(tname)
            template_names.append(tname)
    rows.append(
        {
            "group_id": group.pk,
            "group_name": group.name,
            "template_names": template_names,
            "total_required": int(checklist["total_required"]),
            "completed_required": int(checklist["completed_required"]),
            "missing_count": missing_count,
            "pending_count": pending_count,
            "percent": int(checklist["percent"]),
        }
    )


def _empty_stats_payload(
    *,
    groups_payload: list[dict],
    group_id: int | None,
    year_from: int | None,
    year_to: int | None,
    soon_days: int,
) -> dict:
    return {
        "filters": {
            "group_id": group_id,
            "year_from": year_from,
            "year_to": year_to,
        },
        "groups": groups_payload,
        "overview": {
            "accessible_group_count": len(groups_payload),
            "target_group_count": 0,
            "total_publications": 0,
            "publications_with_file": 0,
            "publications_without_file": 0,
            "undated_publications": 0,
            "unclassified_cas_count": 0,
            "unclassified_ccf_count": 0,
            "unspecified_author_role_count": 0,
            "template_group_count": 0,
            "template_completed_required": 0,
            "template_total_required": 0,
            "template_completion_rate": 0.0,
            "review_with_due_date": 0,
            "review_overdue": 0,
            "review_due_soon": 0,
            "review_on_track": 0,
            "review_sla_on_time_rate": 100.0,
        },
        "year_series": [],
        "cas_distribution": [
            {"key": key, "label": _CAS_LABELS[key], "count": 0, "percent": 0.0} for key in _CAS_CANONICAL_ORDER
        ],
        "ccf_distribution": [
            {"key": key, "label": _CCF_LABELS[key], "count": 0, "percent": 0.0} for key in _CCF_CANONICAL_ORDER
        ],
        "author_role_summary": [
            {"key": key, "label": _AUTHOR_ROLE_LABELS[key], "count": 0, "percent": 0.0} for key in _AUTHOR_ROLE_ORDER
        ],
        "template_completeness": {
            "total_groups_with_templates": 0,
            "total_required": 0,
            "completed_required": 0,
            "percent": 0.0,
            "groups": [],
        },
        "review_sla": {
            "due_soon_days": soon_days,
            "total_materials": 0,
            "draft_count": 0,
            "in_review_count": 0,
            "approved_count": 0,
            "active_review_count": 0,
            "with_due_date_count": 0,
            "overdue_count": 0,
            "due_soon_count": 0,
            "on_track_count": 0,
            "unassigned_in_review_count": 0,
            "on_time_rate": 100.0,
        },
    }
