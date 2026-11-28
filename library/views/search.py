from datetime import datetime, time
import re

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Case, F, OrderBy, Q, When
from django.shortcuts import render
from django.utils import timezone

from ..models import Material, MaterialCategory
from ..permissions import accessible_collections, accessible_materials
from ..services.folders import folder_choices
from ..services.validation import MAX_DB_INT32, parse_safe_date
from ..services.validation import parse_ascii_int as _parse_ascii_int
from ._helpers import _call_group_queryset, _call_search_materials, _group_queryset

_SAFE_EXTENSION_RE = re.compile(r"[a-z0-9][a-z0-9._+-]{0,19}")


@login_required
def home(request):
    allowed_groups = list(_call_group_queryset(_group_queryset, request.user))
    allowed_group_ids = [group.pk for group in allowed_groups]
    folder_options = folder_choices(request.user)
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
    if folder_id and selected_folder:
        meili_filters.append(f"folder_id IN [{','.join(str(fid) for fid in sorted(folder_ids))}]")
    if extension and _SAFE_EXTENSION_RE.fullmatch(extension):
        meili_filters.append(f'extension = ".{extension}"')
    if category_pk is not None:
        meili_filters.append(f"category_id = {category_pk}")
    if group_pk is not None:
        meili_filters.append(f"group_ids = {group_pk}")
    if uploader_pk is not None:
        meili_filters.append(f"uploaded_by_id = {uploader_pk}")
    if uploaded_after:
        start_ts = int(timezone.make_aware(datetime.combine(uploaded_after, time.min)).timestamp())
        meili_filters.append(f"uploaded_at >= {start_ts}")
    if uploaded_before:
        end_ts = int(timezone.make_aware(datetime.combine(uploaded_before, time.max)).timestamp())
        meili_filters.append(f"uploaded_at <= {end_ts}")
    if collection_pk is not None:
        meili_filters.append(f"collection_ids = {collection_pk}")
    if record_type in dict(Material.RecordType.choices):
        meili_filters.append(f'record_type = "{record_type}"')
    if document_after:
        meili_filters.append(f'document_date >= "{document_after.isoformat()}"')
    if document_before:
        meili_filters.append(f'document_date <= "{document_before.isoformat()}"')
    if year_int is not None:
        meili_filters.append(f'record_type = "{Material.RecordType.PUBLICATION}" AND publication_year = {year_int}')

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

    if folder_id and not selected_folder:
        results = accessible_materials(request.user, allowed_group_ids=allowed_group_ids).none()
    elif query:
        results = _call_search_materials(request.user, query, meili_filters=meili_filters, meili_sort=meili_sort)
    else:
        results = _call_search_materials(request.user, query)
        if folder_id:
            results = results.filter(folder_id__in=folder_ids)

    def item_document_date(item):
        if item.record_type == Material.RecordType.PUBLICATION:
            if hasattr(item, "publication"):
                return item.publication.publication_date
            return None
        return item.document_date

    if isinstance(results, list):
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
                and author_filter.casefold() in item.publication.authors.casefold()
            ]
        if journal_filter:
            results = [
                item
                for item in results
                if item.record_type == Material.RecordType.PUBLICATION
                and hasattr(item, "publication")
                and journal_filter.casefold() in item.publication.displayed_journal.casefold()
            ]
        if year_int is not None:
            results = [
                item
                for item in results
                if item.record_type == Material.RecordType.PUBLICATION
                and hasattr(item, "publication")
                and (
                    item.publication.publication_year == year_int
                    or (item.publication.publication_date and item.publication.publication_date.year == year_int)
                )
            ]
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
            reverse = sort.startswith("-")
            sort_field = sort.lstrip("-")
            if sort_field == "document_date":
                dated = [item for item in results if item_document_date(item) is not None]
                undated = [item for item in results if item_document_date(item) is None]
                dated.sort(key=lambda item: item.created_at, reverse=True)
                dated.sort(key=item_document_date, reverse=reverse)
                undated.sort(key=lambda item: item.created_at, reverse=True)
                results = dated + undated
            else:
                results.sort(key=lambda item: getattr(item, sort_field), reverse=reverse)
    else:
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
                Q(record_type=Material.RecordType.MATERIAL, document_date__gte=document_after)
                | Q(record_type=Material.RecordType.PUBLICATION, publication__publication_date__gte=document_after)
            )
        if document_before:
            results = results.filter(
                Q(record_type=Material.RecordType.MATERIAL, document_date__lte=document_before)
                | Q(record_type=Material.RecordType.PUBLICATION, publication__publication_date__lte=document_before)
            )
        if author_filter:
            results = results.filter(
                record_type=Material.RecordType.PUBLICATION, publication__authors__icontains=author_filter
            )
        if journal_filter:
            results = results.filter(
                Q(record_type=Material.RecordType.PUBLICATION)
                & (
                    Q(publication__journal_name__icontains=journal_filter)
                    | Q(publication__journal__name__icontains=journal_filter)
                )
            )
        if year_int is not None:
            results = results.filter(
                Q(record_type=Material.RecordType.PUBLICATION)
                & (Q(publication__publication_year=year_int) | Q(publication__publication_date__year=year_int))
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
        results = (
            results.select_related("folder", "folder__group", "category", "publication", "publication__journal")
            .prefetch_related("collections")
            .distinct()
        )

    paginator = Paginator(results, 20)
    page_obj = paginator.get_page(request.GET.get("page"))
    pagination_params = request.GET.copy()
    pagination_params.pop("page", None)
    base_materials = accessible_materials(request.user, allowed_group_ids=allowed_group_ids)
    context = {
        "page_obj": page_obj,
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
                "journal",
                "year",
                "volume",
                "issue",
                "doi",
            )
        ),
        "query": query,
        "type_filter": extension,
        "category_filter": category,
        "group_filter": group_id,
        "folder_filter": folder_id,
        "folder_error": folder_error,
        "selected_folder": selected_folder,
        "folder_options": folder_options,
        "folder_path_map": folder_path_map,
        "allowed_group_ids": set(allowed_group_ids),
        "uploader_filter": uploader_id,
        "uploaded_after": request.GET.get("after", ""),
        "uploaded_before": request.GET.get("before", ""),
        "document_after": request.GET.get("document_after", ""),
        "document_before": request.GET.get("document_before", ""),
        "collection_filter": collection_id,
        "record_type_filter": record_type,
        "sort_filter": sort,
        "author_filter": author_filter,
        "journal_filter": journal_filter,
        "year_filter": year_filter,
        "volume_filter": volume_filter,
        "issue_filter": issue_filter,
        "doi_filter": doi_filter,
        "pagination_query": pagination_params.urlencode(),
        "groups": allowed_groups,
        "collections": accessible_collections(request.user),
        "categories": MaterialCategory.objects.filter(is_active=True),
        "extensions": base_materials.filter(current_version__isnull=False)
        .exclude(current_version__extension="")
        .order_by()
        .values_list("current_version__extension", flat=True)
        .distinct(),
        "uploaders": base_materials.order_by("uploaded_by__username")
        .values("uploaded_by_id", "uploaded_by__username", "uploaded_by__first_name", "uploaded_by__last_name")
        .distinct(),
    }
    return render(request, "library/home.html", context)
