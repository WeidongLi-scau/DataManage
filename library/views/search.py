from datetime import datetime, time
import hashlib
import re
import time as time_mod

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db.models import Case, Exists, F, OrderBy, OuterRef, Q, When
from django.shortcuts import render
from django.template.defaultfilters import date as django_date
from django.template.defaultfilters import filesizeformat as django_filesizeformat
from django.template.defaultfilters import urlencode as django_urlencode
from django.urls import reverse
from django.utils import timezone

from ..models import ArchiveGroup, Material, MaterialCategory, MaterialVersion, SavedFilter, StarredMaterial
from ..permissions import accessible_collections, accessible_materials
from ..services.bibliography import (
    AUTHOR_ROLE_FILTER_CHOICES,
    AUTHOR_ROLE_FILTER_LABELS,
    AUTHOR_ROLE_FILTER_VALUES,
    build_author_filter_q,
    build_author_role_filter_q,
    build_journal_filter_q,
    matched_journals_for_query,
    publication_matches_author,
    publication_matches_author_role,
    publication_matches_journal,
)
from ..services.folders import folder_choices
from ..services.metadata_schemas import material_matches_year
from ..services.search import (
    build_search_snippet,
    fetch_extracted_text_windows,
    highlight_text,
    needs_extracted_text_for_snippet,
    search_materials_page,
)
from ..services.validation import MAX_DB_INT32, parse_safe_date
from ..services.validation import parse_ascii_int as _parse_ascii_int
from ..templatetags.library_extras import can_preview_version, ext_badge_key, ext_badge_label, split_tags, thumbnail_url
from ..templatetags.library_extras import display_name as format_display_name
from ._helpers import _call_group_queryset, _call_search_materials, _group_queryset, _is_search_materials_patched
from .workspace import _default_filter_name, sanitize_filter_query

_SAFE_EXTENSION_RE = re.compile(r"[a-z0-9][a-z0-9._+-]{0,19}")
_FACET_VERSION_KEY = "teaminfo:home_facet_catalog_version"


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
        cache_key = f"teaminfo:home_facets:v{version}:{digest}"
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
            "uploaded_by_id",
            "uploaded_by__username",
            "uploaded_by__first_name",
            "uploaded_by__last_name",
            "current_version__extension",
        )
        .distinct()
    )
    uploader_map = {}
    ext_set = set()
    for uid, uname, fname, lname, ext in facet_rows:
        if uid is not None and uid not in uploader_map:
            uploader_map[uid] = {
                "uploaded_by_id": uid,
                "uploaded_by__username": uname or "",
                "uploaded_by__first_name": fname or "",
                "uploaded_by__last_name": lname or "",
            }
        if ext:
            ext_set.add(ext)
    uploaders = sorted(uploader_map.values(), key=lambda row: row["uploaded_by__username"])
    extensions = sorted(ext_set)
    result = (uploaders, extensions)
    if use_cache and cache_key:
        try:
            cache.set(cache_key, result, timeout=30)
        except Exception:
            pass
    return result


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


class _PagedSearchPaginator:
    def __init__(self, count: int, per_page: int = 20):
        self.count = max(0, int(count))
        self.per_page = max(1, int(per_page))
        self.num_pages = max(1, (self.count + self.per_page - 1) // self.per_page)


class _PagedSearchPage:
    def __init__(self, object_list, number: int, paginator: _PagedSearchPaginator):
        self.object_list = list(object_list)
        self.number = number
        self.paginator = paginator

    def __iter__(self):
        return iter(self.object_list)

    def __len__(self):
        return len(self.object_list)

    def __getitem__(self, index):
        return self.object_list[index]

    def has_previous(self):
        return self.number > 1

    def has_next(self):
        return self.number < self.paginator.num_pages

    def previous_page_number(self):
        return max(1, self.number - 1)

    def next_page_number(self):
        return min(self.paginator.num_pages, self.number + 1)

    def has_other_pages(self):
        return self.paginator.num_pages > 1


def _remove_filter_url(request, keys_to_remove):
    params = request.GET.copy()
    params.pop("page", None)
    for key in keys_to_remove:
        params.pop(key, None)
    encoded = params.urlencode()
    base = reverse("home")
    return f"{base}?{encoded}" if encoded else base


@login_required
def home(request):
    groups_qs = _call_group_queryset(_group_queryset, request.user)
    annotated_mgr = False
    if (
        not (request.user.is_staff or request.user.is_superuser)
        and hasattr(groups_qs, "model")
        and groups_qs.model is ArchiveGroup
    ):
        groups_qs = groups_qs.annotate(
            _is_group_manager=Exists(
                ArchiveGroup.managers.through.objects.filter(
                    archivegroup_id=OuterRef("pk"),
                    user_id=request.user.pk,
                )
            )
        )
        annotated_mgr = True
    allowed_groups = list(groups_qs)
    if request.user.is_staff or request.user.is_superuser:
        request._cached_can_access_recycle_bin = True
    elif annotated_mgr:
        request._cached_can_access_recycle_bin = any(
            getattr(group, "_is_group_manager", False) for group in allowed_groups
        )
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

    query = request.GET.get("q", "").strip()[:200]
    extension = request.GET.get("type", "").strip().lower().lstrip(".")
    category = request.GET.get("category", "").strip()[:120]
    group_id = request.GET.get("group", "").strip()
    folder_id = request.GET.get("folder", "").strip()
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
            children_map = {}
            for folder in folder_options:
                children_map.setdefault(folder.parent_id, []).append(folder.pk)
            pending = [selected_folder.pk]
            while pending:
                pk = pending.pop()
                if pk in folder_ids:
                    continue
                folder_ids.add(pk)
                pending.extend(children_map.get(pk, []))
        else:
            folder_error = "所选文件夹不属于当前项目或已不可访问，请重新选择。"

    uploader_id = request.GET.get("uploader", "").strip()
    uploaded_after = parse_safe_date(request.GET.get("after", ""))
    uploaded_before = parse_safe_date(request.GET.get("before", ""))
    document_after = parse_safe_date(request.GET.get("document_after", ""))
    document_before = parse_safe_date(request.GET.get("document_before", ""))
    collection_id = request.GET.get("collection", "").strip()
    record_type = request.GET.get("record_type", "").strip()
    author_filter = request.GET.get("author", "").strip()[:200]
    author_role_filter = request.GET.get("author_role", "").strip()
    if author_role_filter not in AUTHOR_ROLE_FILTER_VALUES:
        author_role_filter = ""
    journal_filter = request.GET.get("journal", "").strip()[:200]
    year_filter = request.GET.get("year", "").strip()
    uploader_pk = _parse_ascii_int(uploader_id, min_value=1, max_value=MAX_DB_INT32)
    collection_pk = _parse_ascii_int(collection_id)
    year_int = _parse_ascii_int(year_filter, min_value=1, max_value=9999)
    volume_filter = request.GET.get("volume", "").strip()[:80]
    issue_filter = request.GET.get("issue", "").strip()[:80]
    doi_filter = request.GET.get("doi", "").strip()[:255]
    sort = request.GET.get("sort", "-created_at")
    filters = ("-created_at", "created_at", "-document_date", "document_date")

    meili_filters = []
    unauthorized_group = group_pk is not None and group_pk not in allowed_group_id_set
    unauthorized_collection = collection_pk is not None and collection_pk not in allowed_collection_id_set
    if folder_id and selected_folder:
        meili_filters.append(f"folder_id IN [{','.join(str(fid) for fid in sorted(folder_ids))}]")
    if extension and _SAFE_EXTENSION_RE.fullmatch(extension):
        meili_filters.append(f'extension = ".{extension}"')
    if category_pk is not None:
        meili_filters.append(f"category_id = {category_pk}")
    if group_pk is not None and not unauthorized_group:
        meili_filters.append(f"group_ids = {group_pk}")
    if uploader_pk is not None:
        meili_filters.append(f"uploaded_by_id = {uploader_pk}")
    if uploaded_after:
        start_ts = int(timezone.make_aware(datetime.combine(uploaded_after, time.min)).timestamp())
        meili_filters.append(f"uploaded_at >= {start_ts}")
    if uploaded_before:
        end_ts = int(timezone.make_aware(datetime.combine(uploaded_before, time.max)).timestamp())
        meili_filters.append(f"uploaded_at <= {end_ts}")
    if collection_pk is not None and not unauthorized_collection:
        meili_filters.append(f"collection_ids = {collection_pk}")
    if record_type in dict(Material.RecordType.choices):
        meili_filters.append(f'record_type = "{record_type}"')
    if document_after:
        meili_filters.append(f'document_date >= "{document_after.isoformat()}"')
    if document_before:
        meili_filters.append(f'document_date <= "{document_before.isoformat()}"')
    if year_int is not None:
        meili_filters.append(f"effective_years = {year_int}")
    if author_role_filter:
        role_values = ", ".join(f'"{r}"' for r in AUTHOR_ROLE_FILTER_VALUES[author_role_filter])
        meili_filters.append(f'record_type = "{Material.RecordType.PUBLICATION}"')
        meili_filters.append(f"author_role IN [{role_values}]")

    meili_sort = None
    if sort in filters:
        if sort == "-created_at":
            meili_sort = ["uploaded_at:desc"]
        elif sort == "created_at":
            meili_sort = ["uploaded_at:asc"]
        elif sort == "-document_date":
            meili_sort = ["document_date:desc", "uploaded_at:desc"]
        elif sort == "document_date":
            meili_sort = ["document_date:asc", "uploaded_at:desc"]

    has_db_only_filters = any((author_filter, journal_filter, volume_filter, issue_filter, doi_filter)) or (
        bool(extension) and not _SAFE_EXTENSION_RE.fullmatch(extension)
    )
    requested_page = _parse_ascii_int(request.GET.get("page"), min_value=1) or 1
    page_obj = None
    meili_snippets = {}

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
            results = None
        elif paged_res is not None:
            results = paged_res["items"]
        else:
            results = _call_search_materials(
                request.user,
                query,
                meili_filters=meili_filters,
                meili_sort=meili_sort,
                allowed_group_ids=allowed_group_ids,
            )
    elif query:
        search_kwargs = {"meili_filters": meili_filters, "meili_sort": meili_sort}
        if not is_patched:
            search_kwargs["allowed_group_ids"] = allowed_group_ids
        results = _call_search_materials(request.user, query, **search_kwargs)
    else:
        search_kwargs = {}
        if not is_patched:
            search_kwargs["allowed_group_ids"] = allowed_group_ids
        results = _call_search_materials(request.user, query, **search_kwargs)

    def item_document_date(item):
        if item.record_type == Material.RecordType.PUBLICATION:
            if hasattr(item, "publication"):
                return item.publication.publication_date
            return None
        return item.document_date

    if page_obj is None and isinstance(results, list):
        if folder_id:
            results = [item for item in results if item.folder_id in folder_ids]
        if extension:
            results = [item for item in results if item.extension.lstrip(".").lower() == extension]
        if category_pk is not None:
            results = [item for item in results if item.category_id == category_pk]
        if group_pk is not None:
            results = [item for item in results if any(g.pk == group_pk for g in item.groups.all())]
        if uploader_pk is not None:
            results = [item for item in results if item.uploaded_by_id == uploader_pk]
        if uploaded_after:
            results = [item for item in results if timezone.localdate(item.created_at) >= uploaded_after]
        if uploaded_before:
            results = [item for item in results if timezone.localdate(item.created_at) <= uploaded_before]
        if collection_pk is not None:
            results = [item for item in results if any(c.pk == collection_pk for c in item.collections.all())]
        if record_type in dict(Material.RecordType.choices):
            results = [item for item in results if item.record_type == record_type]
        if document_after:
            results = [
                item for item in results if item_document_date(item) and item_document_date(item) >= document_after
            ]
        if document_before:
            results = [
                item for item in results if item_document_date(item) and item_document_date(item) <= document_before
            ]
        if author_filter:
            results = [
                item
                for item in results
                if item.record_type == Material.RecordType.PUBLICATION
                and hasattr(item, "publication")
                and publication_matches_author(item.publication, author_filter)
            ]
        if author_role_filter:
            results = [
                item
                for item in results
                if item.record_type == Material.RecordType.PUBLICATION
                and hasattr(item, "publication")
                and publication_matches_author_role(item.publication, author_role_filter)
            ]
        if journal_filter:
            matched_journals = matched_journals_for_query(journal_filter)
            results = [
                item
                for item in results
                if item.record_type == Material.RecordType.PUBLICATION
                and hasattr(item, "publication")
                and publication_matches_journal(item.publication, journal_filter, matched_journals=matched_journals)
            ]
        if year_int is not None:
            results = [item for item in results if material_matches_year(item, year_int)]
        if volume_filter:
            results = [
                item
                for item in results
                if item.record_type == Material.RecordType.PUBLICATION
                and hasattr(item, "publication")
                and volume_filter.casefold() in item.publication.volume.casefold()
            ]
        if issue_filter:
            results = [
                item
                for item in results
                if item.record_type == Material.RecordType.PUBLICATION
                and hasattr(item, "publication")
                and issue_filter.casefold() in item.publication.issue.casefold()
            ]
        if doi_filter:
            results = [
                item
                for item in results
                if item.record_type == Material.RecordType.PUBLICATION
                and hasattr(item, "publication")
                and doi_filter.casefold() in item.publication.doi.casefold()
            ]
        if sort in filters:
            sort_descending = sort.startswith("-")
            sort_field = sort.lstrip("-")
            if sort_field == "document_date":
                dated = [item for item in results if item_document_date(item) is not None]
                undated = [item for item in results if item_document_date(item) is None]
                dated.sort(key=lambda item: item.created_at, reverse=True)
                dated.sort(key=item_document_date, reverse=sort_descending)
                undated.sort(key=lambda item: item.created_at, reverse=True)
                results = dated + undated
            else:
                results.sort(key=lambda item: getattr(item, sort_field), reverse=sort_descending)
    elif page_obj is None:
        if folder_id:
            results = results.filter(folder_id__in=folder_ids)
        if extension:
            results = results.filter(current_version__extension__iexact=f".{extension}")
        if category_pk is not None:
            results = results.filter(category_id=category_pk)
        if group_pk is not None:
            results = results.filter(groups__id=group_pk)
        if uploader_pk is not None:
            results = results.filter(uploaded_by_id=uploader_pk)
        if uploaded_after:
            results = results.filter(created_at__date__gte=uploaded_after)
        if uploaded_before:
            results = results.filter(created_at__date__lte=uploaded_before)
        if collection_pk is not None:
            results = results.filter(collections__id=collection_pk)
        if record_type in dict(Material.RecordType.choices):
            results = results.filter(record_type=record_type)
        if document_after:
            results = results.filter(
                (~Q(record_type=Material.RecordType.PUBLICATION) & Q(document_date__gte=document_after))
                | Q(record_type=Material.RecordType.PUBLICATION, publication__publication_date__gte=document_after)
            )
        if document_before:
            results = results.filter(
                (~Q(record_type=Material.RecordType.PUBLICATION) & Q(document_date__lte=document_before))
                | Q(record_type=Material.RecordType.PUBLICATION, publication__publication_date__lte=document_before)
            )
        if author_filter:
            results = results.filter(
                Q(record_type=Material.RecordType.PUBLICATION) & build_author_filter_q(author_filter)
            )
        if author_role_filter:
            results = results.filter(
                Q(record_type=Material.RecordType.PUBLICATION) & build_author_role_filter_q(author_role_filter)
            )
        if journal_filter:
            results = results.filter(
                Q(record_type=Material.RecordType.PUBLICATION) & build_journal_filter_q(journal_filter)
            )
        if year_int is not None:
            results = results.filter(
                (
                    Q(record_type=Material.RecordType.PUBLICATION)
                    & (Q(publication__publication_year=year_int) | Q(publication__publication_date__year=year_int))
                )
                | (~Q(record_type=Material.RecordType.PUBLICATION) & Q(document_date__year=year_int))
                | (Q(record_type=Material.RecordType.PROJECT) & Q(extra_metadata__project_year=str(year_int)))
                | (Q(record_type=Material.RecordType.THESIS) & Q(extra_metadata__graduation_year=str(year_int)))
            )
        if volume_filter:
            results = results.filter(
                record_type=Material.RecordType.PUBLICATION, publication__volume__icontains=volume_filter
            )
        if issue_filter:
            results = results.filter(
                record_type=Material.RecordType.PUBLICATION, publication__issue__icontains=issue_filter
            )
        if doi_filter:
            results = results.filter(
                record_type=Material.RecordType.PUBLICATION, publication__doi__icontains=doi_filter
            )
        if sort in filters:
            if sort.lstrip("-") == "document_date":
                effective_expr = Case(
                    When(record_type=Material.RecordType.PUBLICATION, then=F("publication__publication_date")),
                    default=F("document_date"),
                )
                results = results.annotate(effective_date=effective_expr).order_by(
                    OrderBy(F("effective_date"), descending=sort.startswith("-"), nulls_last=True),
                    "-created_at",
                )
            else:
                results = results.order_by(sort)

    if page_obj is None:
        if isinstance(results, list):
            paginator = Paginator(results, 20)
            page_obj = paginator.get_page(request.GET.get("page"))
        else:
            raw_page = (request.GET.get("page") or "").strip()
            if raw_page in ("", "1"):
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
    if query and page_items:
        fallback_items = []
        for item in page_items:
            meili_entry = meili_snippets.get(item.pk)
            if meili_entry and meili_entry[1] is not None:
                item.highlighted_title = meili_entry[0]
                item.search_snippet = meili_entry[1]
                item.search_snippet_source = meili_entry[2]
            else:
                fallback_items.append((item, meili_entry[0] if meili_entry else None))
        if fallback_items:
            version_ids = [
                item.current_version_id for item, _ in fallback_items if needs_extracted_text_for_snippet(item, query)
            ]
            extracted_map = fetch_extracted_text_windows(version_ids, query) if version_ids else {}
            for item, pre_title in fallback_items:
                item.highlighted_title = pre_title if pre_title is not None else highlight_text(item.title, query)
                snippet, source_label = build_search_snippet(
                    item,
                    query,
                    extracted_text=extracted_map.get(item.current_version_id, ""),
                )
                item.search_snippet = snippet
                item.search_snippet_source = source_label

    home_url = reverse("home")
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
        item.detail_url = reverse("material_detail", args=[item.pk])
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
        extra_group_count = max(0, len(item.visible_group_list) - 1)
        item.pub_journal_display = pub.displayed_journal_with_abbr if pub is not None else ""
        item.pub_author_role_badges = pub.author_role_badges if pub is not None else []
        all_tags = split_tags(item.tags)
        item.tag_list = all_tags[:3]
        item.overflow_tag_count = extra_group_count + max(0, len(all_tags) - 3)
        item.has_tag_row = bool(
            item.primary_group_list or item.tag_list or item.pub_journal_display or item.overflow_tag_count
        )

    pagination_params = request.GET.copy()
    pagination_params.pop("page", None)
    categories = list(MaterialCategory.objects.filter(is_active=True))
    uploaders, extensions = _home_facets(request, allowed_group_ids)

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
        ("year", "年份", year_filter),
        ("volume", "卷", volume_filter),
        ("issue", "期", issue_filter),
        ("doi", "DOI", doi_filter),
    ):
        if value:
            active_filter_chips.append(
                {"key": key, "label": label, "value": value, "remove_url": _remove_filter_url(request, [key])}
            )

    clean_filter_qs, clean_filter_params = sanitize_filter_query(request.GET.urlencode())
    user_saved_filters = list(SavedFilter.objects.filter(user=request.user).order_by("-updated_at", "-pk"))
    for sf in user_saved_filters:
        sf.edit_url = reverse("saved_filter_edit", args=[sf.pk])
        sf.delete_url = reverse("saved_filter_delete", args=[sf.pk])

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
                "year",
                "volume",
                "issue",
                "doi",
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
        "folder_error": folder_error,
        "selected_folder": selected_folder,
        "folder_options": folder_options,
        "folder_groups": folder_groups,
        "folder_path_map": folder_path_map,
        "allowed_group_ids": set(allowed_group_ids),
        "uploader_filter": uploader_id,
        "uploader_pk": uploader_pk,
        "uploaded_after": request.GET.get("after", ""),
        "uploaded_before": request.GET.get("before", ""),
        "document_after": request.GET.get("document_after", ""),
        "document_before": request.GET.get("document_before", ""),
        "collection_filter": collection_id,
        "collection_pk": collection_pk,
        "record_type_filter": record_type,
        "record_type_choices": Material.RecordType.choices,
        "sort_filter": sort,
        "author_filter": author_filter,
        "author_role_filter": author_role_filter,
        "author_role_choices": AUTHOR_ROLE_FILTER_CHOICES,
        "journal_filter": journal_filter,
        "year_filter": year_filter,
        "volume_filter": volume_filter,
        "issue_filter": issue_filter,
        "doi_filter": doi_filter,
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
