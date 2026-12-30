import hashlib
import time as time_mod

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import Case, Count, Exists, IntegerField, OuterRef, Q, TextField, Value, When, Window
from django.db.models.functions import Cast
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.template.defaultfilters import date as django_date
from django.template.defaultfilters import filesizeformat as django_filesizeformat
from django.template.defaultfilters import urlencode as django_urlencode
from django.urls import NoReverseMatch, reverse
from django.utils.http import urlencode
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from ..models import (
    ArchiveGroup,
    AuditLog,
    GroupMembership,
    Material,
    MaterialCategory,
    MaterialVersion,
    SavedFilter,
    SearchSynonym,
    StarredMaterial,
)
from ..permissions import (
    accessible_collections,
    accessible_materials,
    can_access_recycle_bin,
    is_restricted_security_role,
    is_unrestricted_staff,
    visible_group_id_set,
)
from ..services.audit import scrub_sensitive_audit_value
from ..services.bibliography import (
    AUTHOR_ROLE_FILTER_CHOICES,
    AUTHOR_ROLE_FILTER_LABELS,
    AUTHOR_ROLE_FILTER_VALUES,
)
from ..services.folders import folder_choices
from ..services.material_query import (
    CAS_PARTITION_FILTER_CHOICES,
    CAS_UNCLASSIFIED_SENTINEL,
    CCF_RANK_FILTER_CHOICES,
    CCF_UNCLASSIFIED_SENTINEL,
    MATERIAL_SORT_KEYS,
    VALID_LIFECYCLE_STATUS_FILTERS,
    VALID_MATERIAL_STATUS_FILTERS,
    PublicationFilterValidationError,
    accessible_tag_counts,
    apply_material_list_filters,
    apply_material_list_sort,
    apply_material_queryset_filters,
    apply_material_queryset_sort,
    build_meili_material_filters,
    compute_contextual_facets,
    map_sort_to_meili,
    normalize_cas_partition,
    normalize_ccf_rank,
    parse_optional_bool_param,
    parse_tag_filter_values,
    parse_year_bound,
    resolve_folder_filter_ids,
    validate_year_range,
)
from ..services.material_query import (
    SAFE_EXTENSION_RE as _SAFE_EXTENSION_RE,
)
from ..services.material_query import (
    PagedSearchPage as _PagedSearchPage,
)
from ..services.material_query import (
    PagedSearchPaginator as _PagedSearchPaginator,
)
from ..services.ocr import OCR_IMAGE_EXTENSIONS
from ..services.result_navigation import ResultList, clean_filters
from ..services.search import (
    DEFAULT_ACADEMIC_SYNONYMS,
    build_search_snippet,
    fetch_extracted_text_windows,
    highlight_text,
    invalidate_synonym_cache,
    needs_extracted_text_for_snippet,
    normalize_synonym_list,
    search_materials_page,
    seed_default_synonyms,
    sync_search_settings_safe,
)
from ..services.search.match_labels import label_page_matches, passage_match, synonym_terms
from ..services.search.passages import (
    _PDF_PREVIEWED_OFFICE_EXTENSIONS,
    fetch_extracted_text_windows_and_matched_pages,
    get_material_matched_pages_map,
    search_passages_page,
)
from ..services.validation import MAX_DB_INT32, parse_safe_date, strip_nul
from ..services.validation import parse_ascii_int as _parse_ascii_int
from ..templatetags.library_extras import can_preview_version, ext_badge_key, ext_badge_label, split_tags, thumbnail_url
from ..templatetags.library_extras import display_name as format_display_name
from ._helpers import (
    _call_group_queryset,
    _call_search_materials,
    _group_queryset,
    _is_search_materials_patched,
    staff_view,
)
from .workspace import _default_filter_name, sanitize_filter_query

_FACET_VERSION_KEY = "teaminfo:home_facet_catalog_version"
_PAGINATED_MATCH_EXTENSIONS = frozenset({".pdf"}) | OCR_IMAGE_EXTENSIONS | _PDF_PREVIEWED_OFFICE_EXTENSIONS


def get_facet_catalog_version() -> int:
    try:
        val = cache.get(_FACET_VERSION_KEY)
        if val is None:
            cache.add(_FACET_VERSION_KEY, 1, timeout=None)
            val = cache.get(_FACET_VERSION_KEY) or 1
        return int(val)
    except Exception:
        return 0


def bump_facet_catalog_version() -> None:
    if getattr(settings, "TESTING", False):
        return
    try:
        if not cache.add(_FACET_VERSION_KEY, 2, timeout=None):
            cache.incr(_FACET_VERSION_KEY)
    except Exception:
        try:
            cache.set(_FACET_VERSION_KEY, int(time_mod.monotonic_ns()), timeout=None)
        except Exception:
            pass


def _home_facets(request, allowed_group_ids):
    use_cache = not getattr(settings, "TESTING", False)
    cache_key = None
    if use_cache:
        db_name = str(settings.DATABASES["default"].get("NAME", ""))
        version = get_facet_catalog_version()
        group_sig = ",".join(str(gid) for gid in sorted(allowed_group_ids))
        digest = hashlib.sha256(f"{db_name}:{group_sig}".encode()).hexdigest()[:16]
        cache_key = f"teaminfo:home_facets_v2:v{version}:{digest}"
        try:
            cached = cache.get(cache_key)
            if cached is not None:
                return cached
        except Exception:
            pass

    base_materials = accessible_materials(request.user, allowed_group_ids=allowed_group_ids)
    facet_rows = list(
        base_materials.select_related(None)
        .defer(None)
        .values_list(
            "pk",
            "uploaded_by_id",
            "uploaded_by__username",
            "uploaded_by__first_name",
            "uploaded_by__last_name",
            "current_version__extension",
            "lifecycle_status",
            "tag_items__id",
            "tag_items__name",
            "tag_items__slug",
        )
    )
    uploader_map = {}
    ext_set = set()
    lifecycle_sets: dict[str, set[int]] = {}
    tag_meta: dict[int, tuple[str, str]] = {}
    tag_mat_sets: dict[int, set[int]] = {}
    for mid, uid, uname, fname, lname, ext, lc_status, tid, tname, tslug in facet_rows:
        if uid is not None and uid not in uploader_map:
            uploader_map[uid] = {
                "uploaded_by_id": uid,
                "uploaded_by__username": uname or "",
                "uploaded_by__first_name": fname or "",
                "uploaded_by__last_name": lname or "",
            }
        if ext:
            ext_set.add(ext)
        if lc_status:
            lifecycle_sets.setdefault(lc_status, set()).add(mid)
        if tid is not None and tname:
            tag_meta[tid] = (tname, tslug or "")
            tag_mat_sets.setdefault(tid, set()).add(mid)

    uploaders = sorted(uploader_map.values(), key=lambda row: row["uploaded_by__username"])
    extensions = sorted(ext_set)
    lifecycle_statuses = [
        {"value": value, "label": label, "count": len(lifecycle_sets.get(value, ()))}
        for value, label in Material.LifecycleStatus.choices
        if lifecycle_sets.get(value)
    ]
    tags = sorted(
        (
            {
                "id": tid,
                "name": tag_meta[tid][0],
                "slug": tag_meta[tid][1],
                "count": len(mids),
            }
            for tid, mids in tag_mat_sets.items()
        ),
        key=lambda row: (-row["count"], row["name"], row["id"]),
    )[:24]
    default_facets = {
        "record_type": "",
        "contextual_key": "",
        "contextual_label": "",
        "contextual_options": [],
        "lifecycle_statuses": lifecycle_statuses,
        "tags": tags,
    }
    result = (uploaders, extensions, default_facets)
    if use_cache and cache_key:
        try:
            cache.set(cache_key, result, timeout=30)
        except Exception:
            pass
    return result


def _home_contextual_facets(
    request,
    *,
    allowed_group_ids,
    group_pk: int | None,
    unauthorized_group: bool,
    valid_record_type: str,
    default_facets: dict,
) -> dict:
    if group_pk is None and not valid_record_type:
        return default_facets
    if unauthorized_group:
        return {
            "record_type": valid_record_type,
            "contextual_key": "",
            "contextual_label": "",
            "contextual_options": [],
            "lifecycle_statuses": [],
            "tags": [],
        }

    use_cache = not getattr(settings, "TESTING", False)
    cache_key = None
    if use_cache:
        db_name = str(settings.DATABASES["default"].get("NAME", ""))
        version = get_facet_catalog_version()
        group_sig = ",".join(str(gid) for gid in sorted(allowed_group_ids))
        digest = hashlib.sha256(
            f"{db_name}:{group_sig}:{group_pk or 'all'}:{valid_record_type or 'all'}".encode()
        ).hexdigest()[:16]
        cache_key = f"teaminfo:home_ctx_facets:v{version}:{digest}"
        try:
            cached = cache.get(cache_key)
            if cached is not None:
                return cached
        except Exception:
            pass

    facet_base_qs = accessible_materials(request.user, allowed_group_ids=allowed_group_ids)
    if group_pk is not None:
        facet_base_qs = facet_base_qs.filter(groups__pk=group_pk)
    facets = compute_contextual_facets(
        request.user,
        base_queryset=facet_base_qs,
        record_type=valid_record_type,
        allowed_group_ids=allowed_group_ids,
        tag_limit=24,
    )
    if use_cache and cache_key:
        try:
            cache.set(cache_key, facets, timeout=30)
        except Exception:
            pass
    return facets


def _hydrate_material_rows(page_rows, *, folder_map=None):
    if not page_rows:
        return []
    page_ids = [pk for pk, _ in page_rows]
    sr_fields = ["current_version", "uploaded_by", "category"]
    if folder_map is None:
        sr_fields.extend(["folder", "folder__group"])
    if any(rt == Material.RecordType.PUBLICATION for _, rt in page_rows):
        sr_fields.extend(["publication", "publication__journal"])
    hyd_qs = (
        Material.objects.filter(pk__in=page_ids)
        .select_related(*sr_fields)
        .defer("current_version__extracted_text")
        .prefetch_related("groups")
    )
    by_pk = {}
    for item in hyd_qs:
        if folder_map is not None and item.folder_id and item.folder_id in folder_map:
            Material.folder.field.set_cached_value(item, folder_map[item.folder_id])
        by_pk[item.pk] = item
    return [by_pk[pk] for pk in page_ids if pk in by_pk]


def _remove_filter_url(request, keys_to_remove):
    params = clean_filters(request.GET)
    for key in keys_to_remove:
        params.pop(key, None)
    encoded = params.urlencode()
    base = reverse("home")
    return f"{base}?{encoded}" if encoded else base


def _toggle_tag_url(request, tag_name: str, active_display_tags: list[str], *, base_url: str) -> str:
    params = clean_filters(request.GET)
    params.pop("tag", None)
    params.pop("tags", None)
    target_cf = tag_name.casefold()
    already_active = any(t.casefold() == target_cf for t in active_display_tags)
    if already_active:
        next_tags = [t for t in active_display_tags if t.casefold() != target_cf]
    else:
        next_tags = [*active_display_tags, tag_name]
    if next_tags:
        params["tags"] = ", ".join(next_tags)
    encoded = params.urlencode()
    return f"{base_url}?{encoded}" if encoded else base_url


def _build_view_url(request, target_view: str, *, base_url: str) -> str:
    params = clean_filters(request.GET)
    if target_view == "list":
        params.pop("view", None)
    else:
        params["view"] = target_view
    encoded = params.urlencode()
    return f"{base_url}?{encoded}" if encoded else base_url


@login_required
def home(request):
    groups_qs = _call_group_queryset(_group_queryset, request.user)
    user_restricted = is_restricted_security_role(request.user)
    annotate_managed = (
        request.user.is_authenticated
        and not is_unrestricted_staff(request.user)
        and not user_restricted
        and getattr(groups_qs, "model", None) is ArchiveGroup
        and hasattr(groups_qs, "annotate")
    )
    if annotate_managed:
        non_manager_override = GroupMembership.objects.filter(
            group_id=OuterRef("pk"),
            user=request.user,
        ).exclude(role=GroupMembership.Role.MANAGER)
        manager_membership = GroupMembership.objects.filter(
            group_id=OuterRef("pk"),
            user=request.user,
            role=GroupMembership.Role.MANAGER,
        )
        groups_qs = groups_qs.annotate(
            _is_managed=Case(
                When(
                    Exists(manager_membership)
                    | (
                        Exists(
                            ArchiveGroup.managers.through.objects.filter(
                                archivegroup_id=OuterRef("pk"),
                                user=request.user,
                            )
                        )
                        & ~Exists(non_manager_override)
                    ),
                    then=Value(True),
                ),
                default=Value(False),
            )
        )
    allowed_groups = list(groups_qs)
    if user_restricted:
        request._cached_can_manage_any_group = False
    elif annotate_managed:
        request._cached_can_manage_any_group = any(bool(getattr(g, "_is_managed", False)) for g in allowed_groups)
    request._cached_can_access_recycle_bin = can_access_recycle_bin(request.user)
    allowed_group_ids = [group.pk for group in allowed_groups]
    allowed_group_id_set = set(allowed_group_ids)
    group_obj_map = (
        {group.pk: group for group in allowed_groups}
        if all(isinstance(group, ArchiveGroup) for group in allowed_groups)
        else None
    )
    collections = list(accessible_collections(request.user, allowed_group_ids=allowed_group_ids))
    allowed_collection_id_set = {item.pk for item in collections}
    folder_options = folder_choices(request.user, allowed_group_ids=allowed_group_ids, group_map=group_obj_map)
    folder_map = {folder.pk: folder for folder in folder_options}
    folder_path_map = {folder.pk: f"{folder.group.name} / {folder.display_path}" for folder in folder_options}

    query = strip_nul(request.GET.get("q", "")).strip()[:200]
    extension = strip_nul(request.GET.get("type", "")).strip().lower().lstrip(".")
    category = strip_nul(request.GET.get("category", "")).strip()[:120]
    group_id = strip_nul(request.GET.get("group", "")).strip()
    folder_id = strip_nul(request.GET.get("folder", "")).strip()
    recursive_raw = strip_nul(request.GET.get("recursive", "")).strip()
    recursive_bool = parse_optional_bool_param(recursive_raw)
    recursive = True if recursive_bool is None else recursive_bool
    category_pk = _parse_ascii_int(category)
    group_pk = _parse_ascii_int(group_id)
    folder_pk = _parse_ascii_int(folder_id)
    selected_folder = None
    folder_error = ""
    folder_ids = set()
    if folder_id:
        if folder_pk is not None:
            candidate_folder = folder_map.get(folder_pk)
            if candidate_folder and (group_pk is None or candidate_folder.group_id == group_pk):
                selected_folder = candidate_folder
        if selected_folder:
            folder_ids = resolve_folder_filter_ids(selected_folder.pk, folder_options, recursive=recursive) or set()
        else:
            folder_error = "所选文件夹不属于当前项目或已不可访问，请重新选择。"

    uploader_id = strip_nul(request.GET.get("uploader", "")).strip()
    uploaded_after = parse_safe_date(strip_nul(request.GET.get("after", "")))
    uploaded_before = parse_safe_date(strip_nul(request.GET.get("before", "")))
    document_after = parse_safe_date(strip_nul(request.GET.get("document_after", "")))
    document_before = parse_safe_date(strip_nul(request.GET.get("document_before", "")))
    collection_id = strip_nul(request.GET.get("collection", "")).strip()
    record_type = strip_nul(request.GET.get("record_type", "")).strip()
    author_filter = strip_nul(request.GET.get("author", "")).strip()[:200]
    author_role_filter = strip_nul(request.GET.get("author_role", "")).strip()
    if author_role_filter not in AUTHOR_ROLE_FILTER_VALUES:
        author_role_filter = ""
    journal_filter = strip_nul(request.GET.get("journal", "")).strip()[:200]
    try:
        cas_partition, _ = normalize_cas_partition(request.GET.get("cas_partition", ""), allow_unclassified=True)
    except PublicationFilterValidationError:
        messages.warning(request, "无效的中科院分区筛选条件，已忽略。")
        cas_partition = ""
    try:
        ccf_rank = normalize_ccf_rank(request.GET.get("ccf_rank", ""), allow_unclassified=True)
    except PublicationFilterValidationError:
        messages.warning(request, "无效的 CCF 等级筛选条件，已忽略。")
        ccf_rank = ""
    year_filter = strip_nul(request.GET.get("year", "")).strip()
    try:
        year_from = parse_year_bound(request.GET.get("year_from"), field_name="year_from")
    except PublicationFilterValidationError:
        messages.warning(request, "起始年份须为 1900–2100 之间的 4 位整数，已忽略。")
        year_from = None
    try:
        year_to = parse_year_bound(request.GET.get("year_to"), field_name="year_to")
    except PublicationFilterValidationError:
        messages.warning(request, "结束年份须为 1900–2100 之间的 4 位整数，已忽略。")
        year_to = None
    if year_from is not None and year_to is not None:
        try:
            validate_year_range(year_from, year_to)
        except PublicationFilterValidationError:
            messages.warning(request, "起始年份不能大于结束年份，已忽略年份区间。")
            year_from, year_to = None, None
    year_from_filter = str(year_from) if year_from is not None else ""
    year_to_filter = str(year_to) if year_to is not None else ""
    uploader_pk = _parse_ascii_int(uploader_id, min_value=1, max_value=MAX_DB_INT32)
    collection_pk = _parse_ascii_int(collection_id)
    year_int = _parse_ascii_int(year_filter, min_value=1, max_value=9999)
    volume_filter = strip_nul(request.GET.get("volume", "")).strip()[:80]
    issue_filter = strip_nul(request.GET.get("issue", "")).strip()[:80]
    doi_filter = strip_nul(request.GET.get("doi", "")).strip()[:255]

    raw_tags_inputs = [*request.GET.getlist("tag"), *request.GET.getlist("tags")]
    tag_filters = parse_tag_filter_values(raw_tags_inputs)
    display_tags = []
    seen_display_tags = set()
    for raw_tag_str in raw_tags_inputs:
        for t in split_tags(strip_nul(str(raw_tag_str or ""))):
            k = t.casefold()
            if k and k not in seen_display_tags:
                seen_display_tags.add(k)
                display_tags.append(t)
    tags_filter = ", ".join(display_tags)

    starred_filter = parse_optional_bool_param(strip_nul(request.GET.get("starred", "")).strip())
    starred_param = "1" if starred_filter is True else ("0" if starred_filter is False else "")
    has_file = parse_optional_bool_param(strip_nul(request.GET.get("has_file", "")).strip())
    has_file_param = "1" if has_file is True else ("0" if has_file is False else "")
    status_filter = strip_nul(request.GET.get("status", "")).strip().lower()
    if status_filter not in VALID_MATERIAL_STATUS_FILTERS:
        status_filter = ""

    lifecycle_status = strip_nul(request.GET.get("lifecycle_status", "")).strip().lower()
    if lifecycle_status not in VALID_LIFECYCLE_STATUS_FILTERS:
        lifecycle_status = ""
    legal_status = strip_nul(request.GET.get("legal_status", "")).strip()[:100]
    project_stage = strip_nul(request.GET.get("project_stage", "")).strip()[:100]
    degree_level = strip_nul(request.GET.get("degree_level", "")).strip()[:100]
    semester = strip_nul(request.GET.get("semester", "")).strip()[:100]

    raw_sort = strip_nul(request.GET.get("sort", "")).strip()
    if raw_sort in MATERIAL_SORT_KEYS:
        sort = "-created_at" if (raw_sort == "relevance" and not query) else raw_sort
    else:
        sort = "relevance" if query else "-created_at"

    raw_view = strip_nul(request.GET.get("view", "")).strip().lower()
    if raw_view in ("card", "cards"):
        view_mode = "card"
    elif raw_view == "table":
        view_mode = "table"
    elif raw_view in ("passage", "passages"):
        view_mode = "passages"
    else:
        view_mode = "list"

    unauthorized_group = group_pk is not None and group_pk not in allowed_group_id_set
    unauthorized_collection = collection_pk is not None and collection_pk not in allowed_collection_id_set
    meili_filters = build_meili_material_filters(
        folder_ids=(folder_ids if folder_id and selected_folder else None),
        raw_ext=extension,
        category_pk=category_pk,
        group_pk=(group_pk if group_pk is not None and not unauthorized_group else None),
        uploader_pk=uploader_pk,
        uploaded_after=uploaded_after,
        uploaded_before=uploaded_before,
        collection_pk=(collection_pk if collection_pk is not None and not unauthorized_collection else None),
        record_type=(record_type if record_type in dict(Material.RecordType.choices) else ""),
        document_after=document_after,
        document_before=document_before,
        year_int=year_int,
        year_from=year_from,
        year_to=year_to,
        author_role_filter=author_role_filter,
        cas_partition=cas_partition,
        ccf_rank=ccf_rank,
        has_file=has_file,
        status_filter=status_filter,
        tag_filters=tag_filters,
        lifecycle_status=lifecycle_status,
        legal_status=legal_status,
        project_stage=project_stage,
        degree_level=degree_level,
        semester=semester,
    )
    meili_sort = map_sort_to_meili(sort, has_query=bool(query))

    has_db_only_filters = (
        any((author_filter, journal_filter, volume_filter, issue_filter, doi_filter))
        or (starred_filter is not None)
        or (bool(extension) and not _SAFE_EXTENSION_RE.fullmatch(extension))
    )
    requested_page = _parse_ascii_int(request.GET.get("page"), min_value=1) or 1
    page_obj = None
    meili_snippets = {}
    passage_hits = []
    search_meta = {"backend": "none", "circuit_open": False, "hybrid_reranked": False}
    valid_record_type = record_type if record_type in dict(Material.RecordType.choices) else ""
    home_url = reverse("home")

    navigation = ResultList(request)
    if view_mode == "passages":
        if (folder_id and not selected_folder) or unauthorized_group or unauthorized_collection:
            mat_qs = accessible_materials(request.user, allowed_group_ids=allowed_group_ids).none()
        else:
            mat_qs = accessible_materials(request.user, allowed_group_ids=allowed_group_ids)
            mat_qs = apply_material_queryset_filters(
                mat_qs,
                user=request.user,
                folder_ids=(folder_ids if folder_id else None),
                recursive=recursive,
                raw_ext=extension,
                category_pk=category_pk,
                group_pk=group_pk,
                uploader_pk=uploader_pk,
                uploaded_after=uploaded_after,
                uploaded_before=uploaded_before,
                collection_pk=collection_pk,
                record_type=valid_record_type,
                document_after=document_after,
                document_before=document_before,
                year_int=year_int,
                year_from=year_from,
                year_to=year_to,
                author_filter=author_filter,
                author_role_filter=author_role_filter,
                journal_filter=journal_filter,
                cas_partition=cas_partition,
                ccf_rank=ccf_rank,
                volume_filter=volume_filter,
                issue_filter=issue_filter,
                doi_filter=doi_filter,
                starred_filter=starred_filter,
                has_file=has_file,
                status_filter=status_filter,
                tag_filters=tag_filters,
                lifecycle_status=lifecycle_status,
                legal_status=legal_status,
                project_stage=project_stage,
                degree_level=degree_level,
                semester=semester,
            )
        if query:
            passage_res = search_passages_page(
                query,
                request.user,
                material_queryset=mat_qs,
                limit=20,
                offset=(requested_page - 1) * 20,
            )
            total_passage_hits = passage_res["total_items"]
            paginator = _PagedSearchPaginator(total_passage_hits, 20)
            effective_page = min(requested_page, paginator.num_pages)
            if effective_page != requested_page and total_passage_hits > 0:
                passage_res = search_passages_page(
                    query,
                    request.user,
                    material_queryset=mat_qs,
                    limit=20,
                    offset=(effective_page - 1) * 20,
                )
            raw_hits = list(passage_res["items"])
            hit_mat_ids = list(dict.fromkeys(h["material_id"] for h in raw_hits if h.get("material_id")))
            visible_groups_by_mat: dict[int, list[dict]] = {}
            if hit_mat_ids and allowed_group_id_set:
                through_rows = (
                    Material.groups.through.objects.filter(
                        material_id__in=hit_mat_ids,
                        archivegroup_id__in=allowed_group_id_set,
                        archivegroup__is_active=True,
                    )
                    .order_by("archivegroup__name", "archivegroup_id")
                    .values_list("material_id", "archivegroup_id", "archivegroup__name")
                )
                for mid, gid, gname in through_rows:
                    visible_groups_by_mat.setdefault(mid, []).append({"id": gid, "name": gname})

            hydrated_mats_by_id: dict[int, Material] = {}
            if hit_mat_ids:
                hydrated_mats_by_id = {
                    mat.pk: mat
                    for mat in Material.objects.filter(pk__in=hit_mat_ids)
                    .select_related("folder", "folder__group", "category", "current_version", "uploaded_by")
                    .defer("current_version__extracted_text")
                }

            doc_hit_counts: dict[int, int] = {}
            for hit in raw_hits:
                mid = hit.get("material_id")
                if mid is not None:
                    doc_hit_counts[mid] = doc_hit_counts.get(mid, 0) + 1

            q_qs = urlencode(
                {"q": query, "results": clean_filters(request.GET, (*navigation.filters, "page")).urlencode()}
            )
            synonyms = synonym_terms(query) if raw_hits else ()
            prev_mid = None
            for hit in raw_hits:
                mid = hit["material_id"]
                mat = hydrated_mats_by_id.get(mid)
                detail_url = reverse("material_detail", args=[mid])
                page_num = hit.get("page_number")
                # Native PDF fallback needs the page on the server too.
                anchor = f"&page={page_num}#page={page_num}" if page_num is not None else "#sec-preview"
                vis_groups = visible_groups_by_mat.get(mid, [])

                ext_key = ext_badge_key(mat)
                ext_label = ext_badge_label(mat)
                ext_raw = (mat.current_version.extension or "") if (mat and mat.current_version_id) else ""
                can_prev = bool(
                    mat
                    and mat.current_version_id
                    and mat.current_version.status != MaterialVersion.Status.FAILED
                    and can_preview_version(mat.current_version)
                )
                if can_prev:
                    preview_params = {"q": query}
                    if page_num is not None:
                        preview_params["page"] = page_num
                    preview_url = f"{reverse('preview_material', args=[mid])}?{urlencode(preview_params)}"
                else:
                    preview_url = ""

                folder_obj = folder_map.get(mat.folder_id) if (mat and mat.folder_id) else None
                folder_url = (
                    reverse("folder_browse", args=[folder_obj.group_id, folder_obj.pk])
                    if folder_obj is not None
                    else ""
                )
                folder_path_label = folder_path_map.get(folder_obj.pk, "") if folder_obj is not None else ""

                same_doc_prev = bool(prev_mid is not None and mid == prev_mid)
                doc_page_hit_count = doc_hit_counts.get(mid, 1)
                is_doc_group_start = (not same_doc_prev) and doc_page_hit_count > 1
                prev_mid = mid

                highlighted, synonym = passage_match(hit.get("snippet", ""), query, synonyms)
                passage_hits.append(
                    {
                        **hit,
                        "material_title": hit.get("title", ""),
                        "highlighted_title": highlight_text(hit.get("title", ""), query),
                        "highlighted_snippet": highlighted,
                        "matched_synonym": synonym,
                        "version_number": mat.current_version.version_number
                        if mat and mat.current_version_id
                        else None,
                        "detail_url": f"{detail_url}?{q_qs}&hit={len(passage_hits) + 1}",
                        "jump_url": f"{detail_url}?{q_qs}&hit={len(passage_hits) + 1}{anchor}",
                        "preview_url": preview_url,
                        "can_preview": can_prev,
                        "extension": ext_raw,
                        "ext_badge": ext_label,
                        "ext_badge_key": ext_key,
                        "ext_badge_label": ext_label,
                        "folder_url": folder_url,
                        "folder_path_label": folder_path_label,
                        "category_name": mat.category.name if (mat and mat.category_id) else "",
                        "uploader_display": (
                            format_display_name(mat.uploaded_by) if (mat and mat.uploaded_by_id) else ""
                        ),
                        "same_doc_prev": same_doc_prev,
                        "doc_page_hit_count": doc_page_hit_count,
                        "is_doc_group_start": is_doc_group_start,
                        "visible_groups": vis_groups,
                        "primary_groups": vis_groups[:2],
                        "extra_group_count": max(0, len(vis_groups) - 2),
                        "group_id": vis_groups[0]["id"] if vis_groups else None,
                        "group_name": vis_groups[0]["name"] if vis_groups else "",
                    }
                )
            page_obj = _PagedSearchPage(passage_hits, effective_page, paginator)
        else:
            paginator = _PagedSearchPaginator(0, 20)
            page_obj = _PagedSearchPage([], 1, paginator)
        starred_ids = set()
    else:
        is_patched = _is_search_materials_patched()
        if (folder_id and not selected_folder) or unauthorized_group or unauthorized_collection:
            results = accessible_materials(request.user, allowed_group_ids=allowed_group_ids).none()
        elif query and not has_db_only_filters and not is_patched:
            paged_res = search_materials_page(
                request.user,
                query,
                page=requested_page,
                page_size=20,
                meili_filters=meili_filters,
                meili_sort=meili_sort,
                allowed_group_ids=allowed_group_ids,
                folder_map=folder_map,
            )
            if paged_res is not None and paged_res["mode"] == "paged":
                page_obj = _PagedSearchPage(
                    paged_res["items"],
                    paged_res["page"],
                    _PagedSearchPaginator(paged_res["total_hits"], 20),
                )
                meili_snippets = paged_res["snippets"]
                search_meta = dict(
                    paged_res.get("search_meta")
                    or {"backend": "meilisearch", "circuit_open": False, "hybrid_reranked": False}
                )
                results = None
            elif paged_res is not None:
                results = paged_res["items"]
                search_meta = dict(
                    paged_res.get("search_meta")
                    or {"backend": "meilisearch", "circuit_open": False, "hybrid_reranked": False}
                )
            else:
                telemetry_out = {}
                results = _call_search_materials(
                    request.user,
                    query,
                    meili_filters=meili_filters,
                    meili_sort=meili_sort,
                    allowed_group_ids=allowed_group_ids,
                    telemetry_out=telemetry_out,
                )
                if telemetry_out:
                    search_meta = telemetry_out
        elif query:
            search_kwargs = {"meili_filters": meili_filters, "meili_sort": meili_sort}
            if not is_patched:
                telemetry_out = {}
                search_kwargs["allowed_group_ids"] = allowed_group_ids
                search_kwargs["telemetry_out"] = telemetry_out
            else:
                telemetry_out = None
            results = _call_search_materials(request.user, query, **search_kwargs)
            if telemetry_out:
                search_meta = telemetry_out
        else:
            search_kwargs = {}
            if not is_patched:
                search_kwargs["allowed_group_ids"] = allowed_group_ids
            results = _call_search_materials(request.user, query, **search_kwargs)

        if page_obj is None and isinstance(results, list):
            results = apply_material_list_filters(
                results,
                user=request.user,
                folder_ids=(folder_ids if folder_id else None),
                recursive=recursive,
                raw_ext=extension,
                category_pk=category_pk,
                group_pk=group_pk,
                uploader_pk=uploader_pk,
                uploaded_after=uploaded_after,
                uploaded_before=uploaded_before,
                collection_pk=collection_pk,
                record_type=valid_record_type,
                document_after=document_after,
                document_before=document_before,
                year_int=year_int,
                year_from=year_from,
                year_to=year_to,
                author_filter=author_filter,
                author_role_filter=author_role_filter,
                journal_filter=journal_filter,
                cas_partition=cas_partition,
                ccf_rank=ccf_rank,
                volume_filter=volume_filter,
                issue_filter=issue_filter,
                doi_filter=doi_filter,
                starred_filter=starred_filter,
                has_file=has_file,
                status_filter=status_filter,
                tag_filters=tag_filters,
                lifecycle_status=lifecycle_status,
                legal_status=legal_status,
                project_stage=project_stage,
                degree_level=degree_level,
                semester=semester,
            )
            if sort != "relevance":
                results = apply_material_list_sort(results, sort)
        elif page_obj is None:
            results = apply_material_queryset_filters(
                results,
                user=request.user,
                folder_ids=(folder_ids if folder_id else None),
                recursive=recursive,
                raw_ext=extension,
                category_pk=category_pk,
                group_pk=group_pk,
                uploader_pk=uploader_pk,
                uploaded_after=uploaded_after,
                uploaded_before=uploaded_before,
                collection_pk=collection_pk,
                record_type=valid_record_type,
                document_after=document_after,
                document_before=document_before,
                year_int=year_int,
                year_from=year_from,
                year_to=year_to,
                author_filter=author_filter,
                author_role_filter=author_role_filter,
                journal_filter=journal_filter,
                cas_partition=cas_partition,
                ccf_rank=ccf_rank,
                volume_filter=volume_filter,
                issue_filter=issue_filter,
                doi_filter=doi_filter,
                starred_filter=starred_filter,
                has_file=has_file,
                status_filter=status_filter,
                tag_filters=tag_filters,
                lifecycle_status=lifecycle_status,
                legal_status=legal_status,
                project_stage=project_stage,
                degree_level=degree_level,
                semester=semester,
            )
            if sort == "relevance" and query:
                results = results.annotate(
                    _rel_rank=Case(
                        When(title__iexact=query, then=Value(0)),
                        When(title__icontains=query, then=Value(1)),
                        When(tags__icontains=query, then=Value(2)),
                        When(description__icontains=query, then=Value(3)),
                        default=Value(4),
                        output_field=IntegerField(),
                    )
                ).order_by("_rel_rank", "-updated_at", "-pk")
            elif sort != "relevance":
                results = apply_material_queryset_sort(results, sort)

        if page_obj is None:
            if moved := navigation.relocate(results):
                return moved
            if isinstance(results, list):
                paginator = Paginator(results, 20)
                page_obj = paginator.get_page(request.GET.get("page"))
            else:
                raw_page = strip_nul(request.GET.get("page") or "").strip()
                if (
                    raw_page in ("", "1")
                    and query
                    and connection.vendor in {"sqlite", "postgresql"}
                    and not results.query.distinct
                    and not results.query.group_by
                ):
                    # Count eligible rows in the same scan as the ordered first page.
                    window_rows = list(
                        results.select_related(None)
                        .defer(None)
                        .annotate(_total=Window(expression=Count("pk")))
                        .values_list("pk", "record_type", "_total")[:20]
                    )
                    page_rows = [(pk, kind) for pk, kind, _ in window_rows]
                    paginator = _PagedSearchPaginator(window_rows[0][2] if window_rows else 0, 20)
                    page_num = 1
                elif raw_page in ("", "1"):
                    probe_rows = list(results.select_related(None).defer(None).values_list("pk", "record_type")[:21])
                    if len(probe_rows) <= 20:
                        page_rows = probe_rows
                        paginator = _PagedSearchPaginator(len(probe_rows), 20)
                    else:
                        page_rows = probe_rows[:20]
                        paginator = _PagedSearchPaginator(results.count(), 20)
                    page_num = 1
                else:
                    total_count = results.count()
                    paginator = _PagedSearchPaginator(total_count, 20)
                    parsed_page = _parse_ascii_int(raw_page, min_value=1)
                    if parsed_page is None:
                        try:
                            int_page = int(raw_page)
                            page_num = paginator.num_pages if int_page < 1 else 1
                        except (TypeError, ValueError):
                            page_num = 1
                    else:
                        page_num = min(parsed_page, paginator.num_pages)
                    offset = (page_num - 1) * 20
                    page_rows = list(
                        results.select_related(None).defer(None).values_list("pk", "record_type")[offset : offset + 20]
                    )
                hydrated = _hydrate_material_rows(page_rows, folder_map=folder_map)
                page_obj = _PagedSearchPage(hydrated, page_num, paginator)
        page_items = list(page_obj.object_list)
        navigation.attach(page_items, page=page_obj)
        if page_items and request.user.is_authenticated:
            starred_ids = set(
                StarredMaterial.objects.filter(
                    user=request.user,
                    material_id__in=[item.pk for item in page_items],
                ).values_list("material_id", flat=True)
            )
        else:
            starred_ids = set()
        for item in page_items:
            item.is_starred = item.pk in starred_ids
            item.is_previewable = bool(
                item.current_version_id
                and item.current_version.status != MaterialVersion.Status.FAILED
                and can_preview_version(item.current_version)
            )
        matched_version_ids = [
            item.current_version_id
            for item in page_items
            if item.current_version_id and (item.current_version.extension or "").lower() in _PAGINATED_MATCH_EXTENSIONS
        ]
        matched_pages_map = {}
        if query and page_items:
            fallback_items = []
            for item in page_items:
                meili_entry = meili_snippets.get(item.pk)
                if meili_entry and meili_entry[1] is not None:
                    item.highlighted_title = meili_entry[0] or highlight_text(item.title, query)
                    item.search_snippet = meili_entry[1]
                    item.search_snippet_source = meili_entry[2]
                else:
                    fallback_items.append((item, meili_entry[0] if meili_entry else None))
            version_ids = (
                [item.current_version_id for item, _ in fallback_items if needs_extracted_text_for_snippet(item, query)]
                if fallback_items
                else []
            )
            if version_ids and matched_version_ids:
                extracted_map, matched_pages_map = fetch_extracted_text_windows_and_matched_pages(
                    version_ids, matched_version_ids, query
                )
            else:
                extracted_map = fetch_extracted_text_windows(version_ids, query) if version_ids else {}
                matched_pages_map = (
                    get_material_matched_pages_map(matched_version_ids, query) if matched_version_ids else {}
                )
            for item, pre_title in fallback_items:
                item.highlighted_title = pre_title if pre_title is not None else highlight_text(item.title, query)
                snippet, source_label = build_search_snippet(
                    item,
                    query,
                    extracted_text=extracted_map.get(item.current_version_id, ""),
                )
                item.search_snippet = snippet
                item.search_snippet_source = source_label
            if search_meta.get("backend") != "meilisearch":
                label_page_matches(page_items, query)
        for item in page_items:
            item.ext_data = ext_badge_key(item)
            item.ext_badge = ext_badge_label(item)
            item.thumbnail_url = thumbnail_url(item)
            if item.thumbnail_url:
                item.thumb_kind = "image"
            elif item.ext_data == "pdf":
                item.thumb_kind = "pdf"
            elif item.ext_data in {"doc", "docx", "docm", "rtf"}:
                item.thumb_kind = "doc"
            elif item.ext_data in {"ppt", "pptx"}:
                item.thumb_kind = "slides"
            elif item.ext_data in {"xls", "xlsx", "csv"}:
                item.thumb_kind = "sheet"
            elif item.ext_data in {"py", "m", "js", "ts", "json", "yaml", "yml", "tex", "md", "txt"}:
                item.thumb_kind = "code"
            elif item.ext_data in {"zip", "rar", "7z", "tar", "gz"}:
                item.thumb_kind = "archive"
            elif item.ext_data == "bib":
                item.thumb_kind = "bib"
            else:
                item.thumb_kind = "file"
            matched_info = matched_pages_map.get(item.current_version_id) if item.current_version_id else None
            if matched_info:
                item.matched_page = matched_info["matched_page"]
                item.matched_page_count = matched_info["matched_page_count"]
                item.matched_pages = matched_info["matched_pages"]
                matched_params = urlencode({"q": query, "page": item.matched_page})
                item.matched_detail_url = f"{item.detail_url}&{matched_params}#page={item.matched_page}"
            else:
                item.matched_page = None
                item.matched_page_count = 0
                item.matched_pages = []
                item.matched_detail_url = ""
            item.preview_url = reverse("preview_material", args=[item.pk]) if item.is_previewable else ""
            item.download_url = reverse("download_material", args=[item.pk]) if item.current_version_id else ""
            item.star_url = reverse("material_star_toggle", args=[item.pk])
            item.processing_status_label = (
                (item.current_version.get_status_display() or "处理中") if item.current_version_id else ""
            )
            folder_obj = folder_map.get(item.folder_id) if item.folder_id else None
            if folder_obj is not None:
                item.location_path = folder_path_map.get(folder_obj.pk, "")
                item.location_url = reverse("folder_browse", args=[folder_obj.group_id, folder_obj.pk])
            else:
                item.location_path = ""
                item.location_url = ""
            item.uploader_display = format_display_name(item.uploaded_by)
            item.created_iso = django_date(item.created_at, "c")
            item.created_ymd = django_date(item.created_at, "Y-m-d")
            pub = getattr(item, "publication", None) if item.record_type == Material.RecordType.PUBLICATION else None
            if pub is not None and pub.publication_date:
                item.doc_date_display = f"发表 {django_date(pub.publication_date, 'Y-m-d')}"
            elif pub is not None and pub.publication_year:
                item.doc_date_display = f"发表 {pub.publication_year}"
            elif item.document_date:
                item.doc_date_display = f"日期 {django_date(item.document_date, 'Y-m-d')}"
            else:
                item.doc_date_display = ""
            item.file_size_display = (
                django_filesizeformat(item.current_version.file_size) if item.current_version_id else ""
            )
            if item.current_version_id:
                item.thumb_meta = f"v{item.current_version.version_number} · {item.file_size_display}"
                item.thumb_subtitle = item.current_version.original_name
            elif item.ext_data == "bib":
                item.thumb_meta = "书目索引记录"
                pub_parts = [
                    part
                    for part in (
                        pub.displayed_journal if pub is not None else "",
                        str(pub.publication_year) if pub is not None and pub.publication_year else "",
                    )
                    if part
                ]
                item.thumb_subtitle = " · ".join(pub_parts) if pub_parts else "BibTeX 学术成果记录"
            else:
                item.thumb_meta = ""
                item.thumb_subtitle = item.original_name or item.get_record_type_display()
            item.visible_group_list = sorted(
                (g for g in item.groups.all() if g.is_active and g.pk in allowed_group_id_set),
                key=lambda g: (g.name.casefold(), g.pk),
            )
            item.primary_group_list = item.visible_group_list[:1]
            item.pub_journal_display = pub.displayed_journal_with_abbr if pub is not None else ""
            item.pub_author_role_badges = pub.author_role_badges if pub is not None else []
            active_tag_key_set = set(tag_filters)
            all_tags = split_tags(item.tags)
            item.tag_list = all_tags[:2]
            item.tag_links = [
                {
                    "name": tag,
                    "url": _toggle_tag_url(request, tag, display_tags, base_url=home_url),
                    "is_active": tag.casefold() in active_tag_key_set,
                }
                for tag in item.tag_list
            ]
            item.overflow_tag_count = max(0, len(all_tags) - 2)
            item.overflow_tag_names = "、".join(all_tags[2:])
            item.has_tag_row = bool(item.tag_list or item.overflow_tag_count)
            source = getattr(item, "search_snippet_source", "")
            item.duplicate_excerpt = (
                source == "标题"
                or (source == "文件名" and item.original_name == item.title)
                or (
                    source == "标签"
                    and bool(all_tags)
                    and not item.overflow_tag_count
                    and any(query.casefold() in tag.casefold() for tag in all_tags)
                )
            )

    pagination_params = navigation.filters
    categories = list(MaterialCategory.objects.filter(is_active=True))
    uploaders, extensions, default_contextual_facets = _home_facets(request, allowed_group_ids)

    folder_groups = []
    current_group_id = object()
    current_bucket = None
    for folder in folder_options:
        if folder.group_id != current_group_id:
            current_group_id = folder.group_id
            current_bucket = {"grouper": folder.group, "list": []}
            folder_groups.append(current_bucket)
        current_bucket["list"].append(folder)

    extension_options = [
        {"value": ext[1:], "label": ext.upper(), "selected": extension == ext[1:]} for ext in extensions
    ]
    uploader_options = [
        {
            "id": item["uploaded_by_id"],
            "name": format_display_name(item),
            "selected": uploader_pk == item["uploaded_by_id"],
        }
        for item in uploaders
    ]

    group_name_map = {group.pk: group.name for group in allowed_groups}
    category_name_map = {item.pk: item.name for item in categories}
    collection_name_map = {item.pk: item.name for item in collections}
    uploader_name_map = {item["uploaded_by_id"]: format_display_name(item) for item in uploaders}
    record_type_labels = dict(Material.RecordType.choices)

    active_filter_chips = []
    if query:
        active_filter_chips.append(
            {"key": "q", "label": "关键词", "value": query, "remove_url": _remove_filter_url(request, ["q"])}
        )
    if extension:
        active_filter_chips.append(
            {
                "key": "type",
                "label": "类型",
                "value": extension.upper(),
                "remove_url": _remove_filter_url(request, ["type"]),
            }
        )
    if record_type in record_type_labels:
        active_filter_chips.append(
            {
                "key": "record_type",
                "label": "属性",
                "value": record_type_labels[record_type],
                "remove_url": _remove_filter_url(request, ["record_type"]),
            }
        )
    if group_pk is not None and group_pk in group_name_map:
        active_filter_chips.append(
            {
                "key": "group",
                "label": "项目组",
                "value": group_name_map[group_pk],
                "remove_url": _remove_filter_url(request, ["group", "folder"]),
            }
        )
    if selected_folder:
        active_filter_chips.append(
            {
                "key": "folder",
                "label": "目录",
                "value": selected_folder.display_path,
                "remove_url": _remove_filter_url(request, ["folder"]),
            }
        )
    if category_pk is not None and category_pk in category_name_map:
        active_filter_chips.append(
            {
                "key": "category",
                "label": "分类",
                "value": category_name_map[category_pk],
                "remove_url": _remove_filter_url(request, ["category"]),
            }
        )
    if collection_pk is not None and collection_pk in collection_name_map:
        active_filter_chips.append(
            {
                "key": "collection",
                "label": "专题合集",
                "value": collection_name_map[collection_pk],
                "remove_url": _remove_filter_url(request, ["collection"]),
            }
        )
    if uploader_pk is not None and uploader_pk in uploader_name_map:
        active_filter_chips.append(
            {
                "key": "uploader",
                "label": "上传者",
                "value": uploader_name_map[uploader_pk],
                "remove_url": _remove_filter_url(request, ["uploader"]),
            }
        )
    if uploaded_after or uploaded_before:
        span = f"{uploaded_after.isoformat() if uploaded_after else '…'} ~ {uploaded_before.isoformat() if uploaded_before else '…'}"
        active_filter_chips.append(
            {
                "key": "upload_date",
                "label": "上传日期",
                "value": span,
                "remove_url": _remove_filter_url(request, ["after", "before"]),
            }
        )
    if document_after or document_before:
        span = f"{document_after.isoformat() if document_after else '…'} ~ {document_before.isoformat() if document_before else '…'}"
        active_filter_chips.append(
            {
                "key": "doc_date",
                "label": "资料/发表日期",
                "value": span,
                "remove_url": _remove_filter_url(request, ["document_after", "document_before"]),
            }
        )
    for key, label, value in (
        ("author", "作者", author_filter),
        ("author_role", "署名", AUTHOR_ROLE_FILTER_LABELS.get(author_role_filter, "")),
        ("journal", "期刊", journal_filter),
        ("cas_partition", "中科院分区", "未分区" if cas_partition == CAS_UNCLASSIFIED_SENTINEL else cas_partition),
        (
            "ccf_rank",
            "CCF 等级",
            "未评级" if ccf_rank == CCF_UNCLASSIFIED_SENTINEL else (f"CCF {ccf_rank}" if ccf_rank else ""),
        ),
        ("year", "年份", year_filter),
        ("year_from", "起始年份", year_from_filter),
        ("year_to", "结束年份", year_to_filter),
        ("volume", "卷", volume_filter),
        ("issue", "期", issue_filter),
        ("doi", "DOI", doi_filter),
    ):
        if value:
            active_filter_chips.append(
                {"key": key, "label": label, "value": value, "remove_url": _remove_filter_url(request, [key])}
            )
    if tags_filter:
        active_filter_chips.append(
            {
                "key": "tags",
                "label": "标签",
                "value": tags_filter,
                "remove_url": _remove_filter_url(request, ["tag", "tags"]),
            }
        )
    if starred_param:
        active_filter_chips.append(
            {
                "key": "starred",
                "label": "星标",
                "value": "已星标" if starred_filter else "未星标",
                "remove_url": _remove_filter_url(request, ["starred"]),
            }
        )
    if selected_folder and not recursive:
        active_filter_chips.append(
            {
                "key": "recursive",
                "label": "目录范围",
                "value": "仅当前目录",
                "remove_url": _remove_filter_url(request, ["recursive"]),
            }
        )
    if has_file_param:
        active_filter_chips.append(
            {
                "key": "has_file",
                "label": "附件",
                "value": "含附件文件" if has_file else "无附件记录",
                "remove_url": _remove_filter_url(request, ["has_file"]),
            }
        )
    if status_filter:
        status_display_map = {**dict(MaterialVersion.Status.choices), "none": "无附件"}
        active_filter_chips.append(
            {
                "key": "status",
                "label": "解析状态",
                "value": status_display_map.get(status_filter, status_filter),
                "remove_url": _remove_filter_url(request, ["status"]),
            }
        )
    if lifecycle_status:
        lifecycle_display_map = dict(Material.LifecycleStatus.choices)
        active_filter_chips.append(
            {
                "key": "lifecycle_status",
                "label": "生命周期",
                "value": lifecycle_display_map.get(lifecycle_status, lifecycle_status),
                "remove_url": _remove_filter_url(request, ["lifecycle_status"]),
            }
        )
    for key, label, value in (
        ("legal_status", "法律状态", legal_status),
        ("project_stage", "项目阶段", project_stage),
        ("degree_level", "学位层次", degree_level),
        ("semester", "学期", semester),
    ):
        if value:
            active_filter_chips.append(
                {"key": key, "label": label, "value": value, "remove_url": _remove_filter_url(request, [key])}
            )

    contextual_facets = dict(
        _home_contextual_facets(
            request,
            allowed_group_ids=allowed_group_ids,
            group_pk=group_pk,
            unauthorized_group=unauthorized_group,
            valid_record_type=valid_record_type,
            default_facets=default_contextual_facets,
        )
    )
    active_tag_key_set = set(tag_filters)
    contextual_facets["tags"] = [
        {
            **tag_item,
            "toggle_url": _toggle_tag_url(request, tag_item["name"], display_tags, base_url=home_url),
            "is_active": tag_item["name"].casefold() in active_tag_key_set,
        }
        for tag_item in (contextual_facets.get("tags") or ())
    ]
    contextual_values = {
        "legal_status": legal_status,
        "project_stage": project_stage,
        "degree_level": degree_level,
        "semester": semester,
    }
    active_contextual_value = contextual_values.get(contextual_facets.get("contextual_key") or "", "")

    clean_filter_qs, clean_filter_params = sanitize_filter_query(request.GET.urlencode())
    user_saved_filters = list(
        SavedFilter.objects.filter(user=request.user, scope=SavedFilter.Scope.HOME).order_by("-updated_at", "-pk")
    )
    for sf in user_saved_filters:
        sf.edit_url = reverse("saved_filter_edit", args=[sf.pk])
        sf.delete_url = reverse("saved_filter_delete", args=[sf.pk])

    empty_relax_links = [
        {"label": chip["label"], "value": chip["value"], "url": chip["remove_url"]} for chip in active_filter_chips
    ]
    recycle_bin_url = reverse("recycle_bin") if request._cached_can_access_recycle_bin else ""

    context = {
        "page_obj": page_obj,
        "home_url": home_url,
        "next_encoded": django_urlencode(request.get_full_path()),
        "has_filters": any(
            request.GET.get(key)
            for key in (
                "q",
                "type",
                "category",
                "group",
                "folder",
                "recursive",
                "uploader",
                "after",
                "before",
                "document_after",
                "document_before",
                "collection",
                "record_type",
                "author",
                "author_role",
                "journal",
                "cas_partition",
                "ccf_rank",
                "year",
                "year_from",
                "year_to",
                "volume",
                "issue",
                "doi",
                "tag",
                "tags",
                "starred",
                "has_file",
                "status",
                "lifecycle_status",
                "legal_status",
                "project_stage",
                "degree_level",
                "semester",
            )
        ),
        "active_filter_chips": active_filter_chips,
        "query": query,
        "type_filter": extension,
        "category_filter": category,
        "category_pk": category_pk,
        "group_filter": group_id,
        "group_pk": group_pk,
        "folder_filter": folder_id,
        "folder_pk": folder_pk,
        "recursive_filter": "0" if not recursive else "1",
        "folder_error": folder_error,
        "selected_folder": selected_folder,
        "folder_options": folder_options,
        "folder_groups": folder_groups,
        "folder_path_map": folder_path_map,
        "allowed_group_ids": set(allowed_group_ids),
        "uploader_filter": uploader_id,
        "uploader_pk": uploader_pk,
        "uploaded_after": strip_nul(request.GET.get("after", "")),
        "uploaded_before": strip_nul(request.GET.get("before", "")),
        "document_after": strip_nul(request.GET.get("document_after", "")),
        "document_before": strip_nul(request.GET.get("document_before", "")),
        "collection_filter": collection_id,
        "collection_pk": collection_pk,
        "record_type_filter": record_type,
        "record_type_choices": Material.RecordType.choices,
        "sort": sort,
        "sort_filter": sort,
        "selected_sort": raw_sort if raw_sort in MATERIAL_SORT_KEYS else "",
        "view_mode": view_mode,
        "view_list_url": _build_view_url(request, "list", base_url=home_url),
        "view_card_url": _build_view_url(request, "card", base_url=home_url),
        "view_table_url": _build_view_url(request, "table", base_url=home_url),
        "view_passages_url": _build_view_url(request, "passages", base_url=home_url),
        "passage_hits": passage_hits,
        "search_meta": search_meta,
        "empty_relax_links": empty_relax_links,
        "recycle_bin_url": recycle_bin_url,
        "author_filter": author_filter,
        "author_role_filter": author_role_filter,
        "author_role_choices": AUTHOR_ROLE_FILTER_CHOICES,
        "journal_filter": journal_filter,
        "cas_partition_filter": cas_partition,
        "ccf_rank_filter": ccf_rank,
        "cas_partition_choices": CAS_PARTITION_FILTER_CHOICES,
        "ccf_rank_choices": CCF_RANK_FILTER_CHOICES,
        "year_filter": year_filter,
        "year_from_filter": year_from_filter,
        "year_to_filter": year_to_filter,
        "volume_filter": volume_filter,
        "issue_filter": issue_filter,
        "doi_filter": doi_filter,
        "tags_filter": tags_filter,
        "starred_filter": starred_param,
        "has_file_filter": has_file_param,
        "status_filter": status_filter,
        "lifecycle_status_filter": lifecycle_status,
        "lifecycle_choices": Material.LifecycleStatus.choices,
        "legal_status_filter": legal_status,
        "project_stage_filter": project_stage,
        "degree_level_filter": degree_level,
        "semester_filter": semester,
        "contextual_facets": contextual_facets,
        "contextual_values": contextual_values,
        "active_contextual_value": active_contextual_value,
        "pagination_query": pagination_params.urlencode(),
        "groups": allowed_groups,
        "collections": collections,
        "categories": categories,
        "extensions": extensions,
        "extension_options": extension_options,
        "uploaders": uploaders,
        "uploader_options": uploader_options,
        "saved_filters": user_saved_filters,
        "starred_ids": starred_ids,
        "current_filter_query": clean_filter_qs,
        "default_filter_name": _default_filter_name(clean_filter_params) if clean_filter_qs else "",
    }
    return render(request, "library/home.html", context)


@login_required
@never_cache
def tags_suggest(request):
    query = strip_nul(request.GET.get("q") or "").strip()[:80]
    group_pk = _parse_ascii_int(request.GET.get("group"), min_value=1, max_value=MAX_DB_INT32)
    limit = _parse_ascii_int(request.GET.get("limit"), min_value=1, max_value=50) or 20
    tags = accessible_tag_counts(request.user, query=query, limit=limit, group_pk=group_pk)
    response = JsonResponse({"ok": True, "tags": tags})
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@never_cache
def search_contextual_facets(request):
    record_type = strip_nul(request.GET.get("record_type") or "").strip()
    if record_type not in dict(Material.RecordType.choices):
        record_type = ""
    group_pk = _parse_ascii_int(request.GET.get("group"), min_value=1, max_value=MAX_DB_INT32)
    allowed_group_ids = visible_group_id_set(request.user)
    base_qs = accessible_materials(request.user, allowed_group_ids=allowed_group_ids)
    if group_pk is not None:
        if allowed_group_ids is not None and group_pk not in allowed_group_ids:
            base_qs = base_qs.none()
        else:
            base_qs = base_qs.filter(groups__pk=group_pk)
    facets = compute_contextual_facets(
        request.user,
        base_queryset=base_qs,
        record_type=record_type,
        allowed_group_ids=allowed_group_ids,
        tag_limit=24,
    )
    response = JsonResponse({"ok": True, **facets})
    response["Cache-Control"] = "private, no-store"
    return response


def _safe_reverse(name: str, fallback: str) -> str:
    try:
        return reverse(name)
    except NoReverseMatch:
        return fallback


@staff_view
@never_cache
@require_http_methods(["GET", "POST"])
def manage_synonyms(request):
    if is_restricted_security_role(request.user):
        raise Http404
    manage_synonyms_url = _safe_reverse("manage_synonyms", request.path or "/manage/synonyms/")
    management_home_url = _safe_reverse("management_home", "/manage/")

    edit_id = _parse_ascii_int(
        request.POST.get("synonym_id") if request.method == "POST" else request.GET.get("edit"),
        min_value=1,
        max_value=MAX_DB_INT32,
    )
    editing = SearchSynonym.objects.filter(pk=edit_id).first() if edit_id else None
    form_errors: list[str] = []
    form_values = {
        "term": editing.term if editing else "",
        "synonyms": ", ".join(editing.synonyms or []) if editing else "",
        "is_active": editing.is_active if editing else True,
    }

    if request.method == "POST":
        action = strip_nul(request.POST.get("action") or "save").strip().lower()
        if action == "seed":
            with transaction.atomic():
                created_count = seed_default_synonyms(actor=request.user)
                if created_count > 0:
                    AuditLog.objects.create(
                        actor=request.user,
                        action="synonym.create",
                        object_type="SearchSynonym",
                        object_id="seed",
                        details={"seeded_count": created_count},
                    )
                transaction.on_commit(sync_search_settings_safe)
            invalidate_synonym_cache()
            if created_count > 0:
                messages.success(request, f"已导入 {created_count} 条内置中英学术同义词并同步检索词典。")
            else:
                messages.info(request, "内置中英学术同义词均已存在，并已同步检索词典。")
            return redirect(manage_synonyms_url)

        if action == "delete":
            target_id = _parse_ascii_int(request.POST.get("synonym_id"), min_value=1, max_value=MAX_DB_INT32)
            target = SearchSynonym.objects.filter(pk=target_id).first() if target_id else None
            if target is None:
                raise Http404
            term_label = target.term
            with transaction.atomic():
                AuditLog.objects.create(
                    actor=request.user,
                    action="synonym.delete",
                    object_type="SearchSynonym",
                    object_id=str(target.pk),
                    details=scrub_sensitive_audit_value({"term": target.term, "synonyms": list(target.synonyms or [])}),
                )
                target.delete()
                transaction.on_commit(sync_search_settings_safe)
            invalidate_synonym_cache()
            messages.success(request, f"已删除检索同义词「{term_label}」。")
            return redirect(manage_synonyms_url)

        if action == "toggle":
            target_id = _parse_ascii_int(request.POST.get("synonym_id"), min_value=1, max_value=MAX_DB_INT32)
            target = SearchSynonym.objects.filter(pk=target_id).first() if target_id else None
            if target is None:
                raise Http404
            with transaction.atomic():
                target.is_active = not target.is_active
                target.updated_by = request.user
                target.save(update_fields=["is_active", "updated_by", "updated_at"])
                AuditLog.objects.create(
                    actor=request.user,
                    action="synonym.update",
                    object_type="SearchSynonym",
                    object_id=str(target.pk),
                    details={"term": target.term, "is_active": target.is_active},
                )
                transaction.on_commit(sync_search_settings_safe)
            invalidate_synonym_cache()
            messages.success(request, f"已{'启用' if target.is_active else '停用'}同义词词条「{target.term}」。")
            return redirect(manage_synonyms_url)

        if edit_id is not None and editing is None:
            raise Http404
        term = " ".join(strip_nul(request.POST.get("term") or "").split()).strip()[:120]
        synonyms_raw = strip_nul(request.POST.get("synonyms") or "")
        synonyms_list = normalize_synonym_list(synonyms_raw, exclude_term=term)
        is_active = request.POST.get("is_active") in {"1", "true", "on", "yes"}
        form_values = {
            "term": term,
            "synonyms": synonyms_raw.strip(),
            "is_active": is_active,
        }
        if not term:
            form_errors.append("请输入主词条（中文或英文关键词）。")
        if not synonyms_list:
            form_errors.append("请至少填写一个有效同义词（多个同义词可用逗号或换行分隔）。")
        if term:
            dup_qs = SearchSynonym.objects.filter(term__iexact=term)
            if editing is not None:
                dup_qs = dup_qs.exclude(pk=editing.pk)
            if dup_qs.exists():
                form_errors.append(f"主词条「{term}」已存在，请在下方列表中编辑。")

        if not form_errors:
            with transaction.atomic():
                if editing is not None:
                    before_map = {
                        "term": editing.term,
                        "synonyms": list(editing.synonyms or []),
                        "is_active": editing.is_active,
                    }
                    editing.term = term
                    editing.synonyms = synonyms_list
                    editing.is_active = is_active
                    editing.updated_by = request.user
                    editing.save()
                    AuditLog.objects.create(
                        actor=request.user,
                        action="synonym.update",
                        object_type="SearchSynonym",
                        object_id=str(editing.pk),
                        details=scrub_sensitive_audit_value(
                            {
                                "before": before_map,
                                "after": {"term": term, "synonyms": synonyms_list, "is_active": is_active},
                            }
                        ),
                    )
                else:
                    created_obj = SearchSynonym.objects.create(
                        term=term,
                        synonyms=synonyms_list,
                        is_active=is_active,
                        updated_by=request.user,
                    )
                    AuditLog.objects.create(
                        actor=request.user,
                        action="synonym.create",
                        object_type="SearchSynonym",
                        object_id=str(created_obj.pk),
                        details=scrub_sensitive_audit_value(
                            {"term": term, "synonyms": synonyms_list, "is_active": is_active}
                        ),
                    )
                transaction.on_commit(sync_search_settings_safe)
            invalidate_synonym_cache()
            messages.success(request, f"检索同义词「{term}」已保存并同步至搜索引擎。")
            return redirect(manage_synonyms_url)

    query = strip_nul(request.GET.get("q") or "").strip()[:120]
    synonyms_qs = SearchSynonym.objects.select_related("updated_by").order_by("term", "pk")
    if query:
        synonyms_qs = synonyms_qs.annotate(_syn_text=Cast("synonyms", TextField())).filter(
            Q(term__icontains=query) | Q(_syn_text__icontains=query)
        )
    paginator = Paginator(synonyms_qs, 50)
    page_obj = paginator.get_page(request.GET.get("page"))
    for row in page_obj.object_list:
        row.synonyms_display = ", ".join(str(item) for item in (row.synonyms or []))
    filter_query = urlencode({"q": query}) if query else ""

    return render(
        request,
        "library/manage_synonyms.html",
        {
            "manage_synonyms_url": manage_synonyms_url,
            "management_home_url": management_home_url,
            "synonyms_page": page_obj,
            "page_obj": page_obj,
            "total_count": paginator.count,
            "active_count": SearchSynonym.objects.filter(is_active=True).count(),
            "default_synonym_count": len(DEFAULT_ACADEMIC_SYNONYMS),
            "editing": editing,
            "form_values": form_values,
            "form_errors": form_errors,
            "query": query,
            "filter_query": filter_query,
        },
    )
