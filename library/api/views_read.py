from datetime import datetime, time
import re

from django.conf import settings
from django.core.paginator import Paginator
from django.db.models import Case, Count, F, OrderBy, Q, When, prefetch_related_objects
from django.http import HttpResponse
from django.utils import timezone

from ..models import (
    Material,
    MaterialRelation,
    RecentMaterialAccess,
    SavedFilter,
    StarredMaterial,
)
from ..permissions import (
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_manage_material,
)
from ..services.audit import audit_agent_api
from ..services.bibliography import (
    AUTHOR_ROLE_FILTER_VALUES,
    build_author_filter_q,
    build_author_role_filter_q,
    build_journal_filter_q,
    match_author_roles_from_query,
    matched_journals_for_query,
    publication_matches_author,
    publication_matches_author_role,
    publication_matches_journal,
)
from ..services.exports import bibliography, format_citation_apa, format_citation_gbt7714
from ..services.folders import can_create, folder_choices
from ..services.metadata_schemas import material_matches_year
from ..services.preview import _extract_version_text
from ..services.search import build_search_snippet, search_materials
from ..services.validation import MAX_DB_INT32, parse_ascii_int, parse_safe_date
from ..templatetags.library_extras import split_tags
from ..views.files import _build_file_response
from .auth import agent_method_dispatch, api_error, api_json_response
from .serializers import (
    MATERIAL_SUMMARY_FIELDS,
    PUBLICATION_SUMMARY_FIELDS,
    STARRED_SUMMARY_FIELDS,
    FieldsValidationError,
    iso_dt,
    parse_fields_param,
    serialize_citations,
    serialize_folder,
    serialize_group_summary,
    serialize_material_detail,
    serialize_material_summary,
    serialize_saved_filter,
    serialize_user_summary,
)

_SAFE_EXTENSION_RE = re.compile(r"[a-z0-9][a-z0-9._+-]{0,19}")
_MATERIAL_ALLOWED_SORTS = frozenset(
    {"-created_at", "created_at", "-updated_at", "updated_at", "-document_date", "document_date", "title", "-title"}
)
_PUBLICATION_EXPORT_FORMATS = frozenset({"json", "bibtex", "gbt7714", "apa"})
_RECENT_TABS = frozenset({"all", "personal", "team"})


def _parse_optional_int(request, param_name: str, *, min_value: int = 1, max_value: int = MAX_DB_INT32):
    if param_name not in request.GET:
        return None, None
    raw = request.GET.get(param_name, "")
    if not raw.strip():
        return None, None
    parsed = parse_ascii_int(raw, min_value=min_value, max_value=max_value)
    if parsed is None:
        return None, api_error(
            "VALIDATION_ERROR",
            f"Invalid integer parameter: {param_name}.",
            details={"field": param_name, "min": min_value, "max": max_value},
        )
    return parsed, None


def _parse_optional_bool(raw_val: str | None, *, field_name: str, default=None):
    if raw_val is None or not raw_val.strip():
        return default, None
    lowered = raw_val.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True, None
    if lowered in {"0", "false", "no", "off"}:
        return False, None
    return None, api_error(
        "VALIDATION_ERROR",
        f"Invalid boolean parameter: {field_name}.",
        details={"field": field_name},
    )


def _parse_optional_date(request, param_name: str):
    if param_name not in request.GET:
        return None, None
    raw = request.GET.get(param_name, "")
    if not raw.strip():
        return None, None
    parsed = parse_safe_date(raw)
    if parsed is None:
        return None, api_error(
            "VALIDATION_ERROR",
            f"Invalid date parameter: {param_name} (expected YYYY-MM-DD).",
            details={"field": param_name},
        )
    return parsed, None


def _parse_pagination(request, *, default_page_size: int = 20, max_page_size: int = 100):
    page, err = _parse_optional_int(request, "page", min_value=1, max_value=MAX_DB_INT32)
    if err is not None:
        return None, err
    page_size, err = _parse_optional_int(request, "page_size", min_value=1, max_value=max_page_size)
    if err is not None:
        return None, err
    return (page if page is not None else 1, page_size if page_size is not None else default_page_size), None


def _paginate_sequence(items, page: int, page_size: int):
    paginator = Paginator(items, page_size)
    if paginator.count == 0 or page > paginator.num_pages:
        page_items = []
        has_next = False
        has_previous = paginator.count > 0 and page > 1
    else:
        page_obj = paginator.page(page)
        page_items = list(page_obj.object_list)
        has_next = page_obj.has_next()
        has_previous = page_obj.has_previous()
    pagination = {
        "page": page,
        "page_size": page_size,
        "total_items": paginator.count,
        "total_pages": paginator.num_pages,
        "has_next": has_next,
        "has_previous": has_previous,
    }
    return page_items, pagination


def _parse_fields_or_error(request, *, allowed_fields=MATERIAL_SUMMARY_FIELDS):
    try:
        return parse_fields_param(request.GET.get("fields"), allowed_fields=allowed_fields), None
    except FieldsValidationError as exc:
        return None, api_error(
            "VALIDATION_ERROR",
            str(exc),
            details={"field": "fields", "invalid_fields": exc.invalid_fields, "allowed_fields": exc.allowed_fields},
        )


def _user_access_context(user, *, token=None):
    is_unrestricted = bool((user.is_staff or user.is_superuser) and not (token is not None and token.is_group_scoped))
    if is_unrestricted:
        return True, None, None, None
    allowed_group_ids = list(accessible_groups(user, token=token).values_list("pk", flat=True))
    allowed_group_id_set = set(allowed_group_ids)
    allowed_collection_id_set = set(
        accessible_collections(user, allowed_group_ids=allowed_group_ids, token=token).values_list("pk", flat=True)
    )
    return False, allowed_group_ids, allowed_group_id_set, allowed_collection_id_set


def _item_document_date(item):
    if item.record_type == Material.RecordType.PUBLICATION:
        if hasattr(item, "publication"):
            return item.publication.publication_date
        return None
    return item.document_date


def _parse_tag_filters(request) -> list[str]:
    raw_values = request.GET.getlist("tag") + request.GET.getlist("tags")
    parsed = []
    seen = set()
    for raw in raw_values:
        for tag in split_tags(raw):
            key = tag.casefold()
            if key not in seen:
                seen.add(key)
                parsed.append(key)
    return parsed


def _apply_list_sort(results: list, sort_key: str) -> list:
    if not sort_key:
        return results
    reverse = sort_key.startswith("-")
    field = sort_key.lstrip("-")
    if field == "document_date":
        dated = [item for item in results if _item_document_date(item) is not None]
        undated = [item for item in results if _item_document_date(item) is None]
        dated.sort(key=lambda item: item.created_at, reverse=True)
        dated.sort(key=_item_document_date, reverse=reverse)
        undated.sort(key=lambda item: item.created_at, reverse=True)
        return dated + undated
    if field == "title":
        return sorted(results, key=lambda item: (item.title.casefold(), item.pk), reverse=reverse)
    return sorted(results, key=lambda item: (getattr(item, field), item.pk), reverse=reverse)


def _materials_list_view(request):
    user = request.agent_user
    token = request.agent_token
    is_admin, allowed_group_ids, allowed_group_id_set, allowed_collection_id_set = _user_access_context(
        user, token=token
    )

    pagination_params, err = _parse_pagination(request)
    if err is not None:
        return err
    page, page_size = pagination_params

    fields, err = _parse_fields_or_error(request, allowed_fields=MATERIAL_SUMMARY_FIELDS)
    if err is not None:
        return err

    query = request.GET.get("q", "").strip()[:200]
    raw_type_param = request.GET.get("type", "").strip().lower()
    raw_ext = raw_type_param.lstrip(".")
    if raw_type_param and (not raw_ext or not _SAFE_EXTENSION_RE.fullmatch(raw_ext)):
        return api_error("VALIDATION_ERROR", "Invalid file extension filter.", status=400, details={"field": "type"})

    raw_record_type = request.GET.get("record_type", "").strip()
    if raw_record_type and raw_record_type not in dict(Material.RecordType.choices):
        return api_error("VALIDATION_ERROR", "Invalid record_type filter.", details={"field": "record_type"})

    raw_sort = request.GET.get("sort", "").strip()
    if raw_sort and raw_sort not in _MATERIAL_ALLOWED_SORTS:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid sort parameter.",
            details={"field": "sort", "allowed_sorts": sorted(_MATERIAL_ALLOWED_SORTS)},
        )
    effective_sort = raw_sort or ("" if query else "-created_at")

    recursive, err = _parse_optional_bool(request.GET.get("recursive"), field_name="recursive", default=True)
    if err is not None:
        return err
    starred_filter, err = _parse_optional_bool(request.GET.get("starred"), field_name="starred", default=None)
    if err is not None:
        return err

    group_pk, err = _parse_optional_int(request, "group")
    if err is not None:
        return err
    folder_pk, err = _parse_optional_int(request, "folder")
    if err is not None:
        return err
    category_pk, err = _parse_optional_int(request, "category")
    if err is not None:
        return err
    collection_pk, err = _parse_optional_int(request, "collection")
    if err is not None:
        return err
    uploader_pk, err = _parse_optional_int(request, "uploader")
    if err is not None:
        return err
    year_int, err = _parse_optional_int(request, "year", min_value=1, max_value=9999)
    if err is not None:
        return err

    uploaded_after, err = _parse_optional_date(request, "after")
    if err is not None:
        return err
    uploaded_before, err = _parse_optional_date(request, "before")
    if err is not None:
        return err
    document_after, err = _parse_optional_date(request, "document_after")
    if err is not None:
        return err
    document_before, err = _parse_optional_date(request, "document_before")
    if err is not None:
        return err

    author_filter = request.GET.get("author", "").strip()[:200]
    author_role_filter = request.GET.get("author_role", "").strip()
    if author_role_filter and author_role_filter not in AUTHOR_ROLE_FILTER_VALUES:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid author_role filter.",
            details={"field": "author_role", "allowed_values": sorted(AUTHOR_ROLE_FILTER_VALUES)},
        )
    journal_filter = request.GET.get("journal", "").strip()[:200]
    volume_filter = request.GET.get("volume", "").strip()[:80]
    issue_filter = request.GET.get("issue", "").strip()[:80]
    doi_filter = request.GET.get("doi", "").strip()[:255]
    tag_filters = _parse_tag_filters(request)

    if group_pk is not None:
        group_ok = (
            accessible_groups(user, token=token).filter(pk=group_pk).exists()
            if is_admin
            else (group_pk in allowed_group_id_set)
        )
        if not group_ok:
            return api_error("NOT_FOUND", "Project group not found.", status=404)

    folder_options = folder_choices(user, allowed_group_ids=allowed_group_ids, token=token)
    folder_map = {f.pk: f for f in folder_options}
    folder_path_map = {f.pk: f"{f.group.name} / {f.display_path}" for f in folder_options}

    folder_ids = set()
    if folder_pk is not None:
        selected_folder = folder_map.get(folder_pk)
        if selected_folder is None or (group_pk is not None and selected_folder.group_id != group_pk):
            return api_error("NOT_FOUND", "Folder not found.", status=404)
        if recursive:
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
            folder_ids = {selected_folder.pk}

    if collection_pk is not None:
        collection_ok = (
            accessible_collections(user, token=token).filter(pk=collection_pk).exists()
            if is_admin
            else (collection_pk in allowed_collection_id_set)
        )
        if not collection_ok:
            return api_error("NOT_FOUND", "Collection not found.", status=404)

    meili_filters = []
    if folder_pk is not None:
        meili_filters.append(f"folder_id IN [{','.join(str(fid) for fid in sorted(folder_ids))}]")
    if raw_ext:
        meili_filters.append(f'extension = ".{raw_ext}"')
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
    if raw_record_type:
        meili_filters.append(f'record_type = "{raw_record_type}"')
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
    if effective_sort == "-created_at":
        meili_sort = ["uploaded_at:desc"]
    elif effective_sort == "created_at":
        meili_sort = ["uploaded_at:asc"]
    elif effective_sort == "-document_date":
        meili_sort = ["document_date:desc", "uploaded_at:desc"]
    elif effective_sort == "document_date":
        meili_sort = ["document_date:asc", "uploaded_at:desc"]
    elif effective_sort == "title":
        meili_sort = ["title:asc"]
    elif effective_sort == "-title":
        meili_sort = ["title:desc"]

    if query:
        results = search_materials(user, query, meili_filters=meili_filters, meili_sort=meili_sort, token=token)
    else:
        results = search_materials(user, "", token=token)

    if isinstance(results, list):
        if folder_pk is not None:
            results = [item for item in results if item.folder_id in folder_ids]
        if raw_ext:
            results = [item for item in results if item.extension.lstrip(".").lower() == raw_ext]
        if category_pk is not None:
            results = [item for item in results if item.category_id == category_pk]
        if group_pk is not None and results:
            matching_group_mat_ids = set(
                Material.groups.through.objects.filter(
                    archivegroup_id=group_pk, material_id__in=[item.pk for item in results]
                ).values_list("material_id", flat=True)
            )
            results = [item for item in results if item.pk in matching_group_mat_ids]
        if uploader_pk is not None:
            results = [item for item in results if item.uploaded_by_id == uploader_pk]
        if uploaded_after:
            results = [item for item in results if timezone.localdate(item.created_at) >= uploaded_after]
        if uploaded_before:
            results = [item for item in results if timezone.localdate(item.created_at) <= uploaded_before]
        if collection_pk is not None:
            results = [item for item in results if any(c.pk == collection_pk for c in item.collections.all())]
        if raw_record_type:
            results = [item for item in results if item.record_type == raw_record_type]
        if document_after:
            results = [
                item for item in results if _item_document_date(item) and _item_document_date(item) >= document_after
            ]
        if document_before:
            results = [
                item for item in results if _item_document_date(item) and _item_document_date(item) <= document_before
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
        if tag_filters:
            results = [
                item
                for item in results
                if all(tf in {t.casefold() for t in split_tags(item.tags)} for tf in tag_filters)
            ]
        if starred_filter is not None and results:
            starred_set = set(
                StarredMaterial.objects.filter(user=user, material_id__in=[item.pk for item in results]).values_list(
                    "material_id", flat=True
                )
            )
            if starred_filter:
                results = [item for item in results if item.pk in starred_set]
            else:
                results = [item for item in results if item.pk not in starred_set]
        if effective_sort:
            results = _apply_list_sort(results, effective_sort)
    else:
        if folder_pk is not None:
            results = results.filter(folder_id__in=folder_ids)
        if raw_ext:
            results = results.filter(current_version__extension__iexact=f".{raw_ext}")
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
        if raw_record_type:
            results = results.filter(record_type=raw_record_type)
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
        if starred_filter is True:
            results = results.filter(starred_by__user=user)
        elif starred_filter is False:
            results = results.exclude(starred_by__user=user)
        for tf in tag_filters:
            results = results.filter(tags__icontains=tf)
        if group_pk is not None or collection_pk is not None:
            results = results.distinct()
        db_sort = effective_sort or "-created_at"
        if db_sort.lstrip("-") == "document_date":
            effective_expr = Case(
                When(record_type=Material.RecordType.PUBLICATION, then=F("publication__publication_date")),
                default=F("document_date"),
            )
            results = results.annotate(effective_date=effective_expr).order_by(
                OrderBy(F("effective_date"), descending=db_sort.startswith("-"), nulls_last=True),
                "-created_at",
                "-pk",
            )
        else:
            results = results.order_by(db_sort, "-pk")
        results = results.select_related(
            "folder",
            "folder__group",
            "category",
            "uploaded_by",
            "current_version",
            "current_version__created_by",
            "publication",
            "publication__journal",
        ).prefetch_related("groups", "collections")
        if tag_filters:
            results = [
                item
                for item in results
                if all(tf in {t.casefold() for t in split_tags(item.tags)} for tf in tag_filters)
            ]

    page_items, pagination = _paginate_sequence(results, page, page_size)
    if isinstance(results, list) and page_items:
        prefetch_related_objects(page_items, "groups", "current_version__created_by")

    starred_ids = (
        set(
            StarredMaterial.objects.filter(user=user, material_id__in=[item.pk for item in page_items]).values_list(
                "material_id", flat=True
            )
        )
        if page_items
        else set()
    )

    extracted_map = {}
    if query and page_items:
        version_ids = [item.current_version_id for item in page_items if item.current_version_id]
        if version_ids:
            from ..models import MaterialVersion

            extracted_map = dict(MaterialVersion.objects.filter(pk__in=version_ids).values_list("pk", "extracted_text"))

    serialized_items = []
    for item in page_items:
        snippet = None
        snippet_source = None
        if query:
            snippet, snippet_source = build_search_snippet(
                item,
                query,
                extracted_text=extracted_map.get(item.current_version_id, ""),
            )
        serialized_items.append(
            serialize_material_summary(
                item,
                allowed_group_id_set=allowed_group_id_set,
                allowed_collection_id_set=allowed_collection_id_set,
                starred_ids=starred_ids,
                folder_path_map=folder_path_map,
                snippet=snippet,
                snippet_source=snippet_source,
                fields=fields,
            )
        )

    return api_json_response({"items": serialized_items, "pagination": pagination})


def _material_detail_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    _, _, allowed_group_id_set, allowed_collection_id_set = _user_access_context(user, token=token)

    material = (
        accessible_materials(user, token=token)
        .select_related(
            "folder",
            "folder__group",
            "folder__parent",
            "category",
            "uploaded_by",
            "current_version",
            "current_version__created_by",
            "publication",
            "publication__journal",
        )
        .prefetch_related("groups", "collections")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    ann_version, err = _parse_optional_int(request, "ann_version", min_value=1, max_value=100000)
    if err is not None:
        return err

    RecentMaterialAccess.record(user, material)
    can_manage = can_manage_material(user, material, token=token)
    versions = list(material.versions.select_related("created_by").order_by("-version_number", "-pk"))
    is_starred = StarredMaterial.objects.filter(user=user, material=material).exists()
    star_count = StarredMaterial.objects.filter(material=material).count()

    annotations_qs = material.annotations.select_related("author", "edited_by", "version").order_by("created_at", "pk")
    if ann_version is not None:
        annotations_qs = annotations_qs.filter(version_number=ann_version)
    annotations = list(annotations_qs)

    relation_pairs = MaterialRelation.relation_pairs_for(material, accessible_materials(user, token=token))

    return api_json_response(
        serialize_material_detail(
            material,
            user=user,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            versions=versions,
            is_starred=is_starred,
            star_count=star_count,
            can_manage=can_manage,
            annotations=annotations,
            relation_pairs=relation_pairs,
        )
    )


def _material_text_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = (
        accessible_materials(user, include_extracted_text=True, token=token)
        .select_related("current_version")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    version_pk, err = _parse_optional_int(request, "version_id", min_value=1, max_value=MAX_DB_INT32)
    if err is not None:
        return err

    if version_pk is not None:
        version = material.versions.filter(pk=version_pk).first()
    else:
        version = material.current_version
    if version is None:
        return api_error("NOT_FOUND", "Material version not found.", status=404)

    max_slice = max(1, int(getattr(settings, "AGENT_API_MAX_TEXT_SLICE", 50000)))
    offset, err = _parse_optional_int(request, "offset", min_value=0, max_value=MAX_DB_INT32)
    if err is not None:
        return err
    if offset is None:
        offset = 0

    limit, err = _parse_optional_int(request, "limit", min_value=1, max_value=max_slice)
    if err is not None:
        return err
    if limit is None:
        limit = max_slice

    full_text, truncated_at_extraction = _extract_version_text(version, (version.extension or "").lower())
    total_length = len(full_text)
    sliced = full_text[offset : offset + limit]
    has_more = (offset + len(sliced)) < total_length

    return api_json_response(
        {
            "material_id": material.pk,
            "version_id": version.pk,
            "version_number": version.version_number,
            "text": sliced,
            "offset": offset,
            "limit": limit,
            "total_length": total_length,
            "has_more": has_more,
            "truncated_at_extraction": truncated_at_extraction,
        }
    )


def _material_download_view(request, material_id: int, version_id: int | None = None):
    user = request.agent_user
    token = request.agent_token
    material = accessible_materials(user, token=token).select_related("current_version").filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    if version_id is not None:
        version = material.versions.filter(pk=version_id).first()
    else:
        version = material.current_version
    if not version or not version.original_file:
        return api_error("NOT_FOUND", "Material file not found.", status=404)

    try:
        response = _build_file_response(
            request,
            version.original_file,
            version=version,
            filename=version.original_name,
            content_type="application/octet-stream",
            as_attachment=True,
            is_preview=False,
        )
    except OSError:
        return api_error("NOT_FOUND", "Material file is unavailable.", status=404)

    if response.status_code != 416:
        RecentMaterialAccess.record(user, material)
        audit_agent_api(
            request,
            "material.download",
            material,
            details={"version": version.version_number, "version_id": version.pk},
        )
    return response


def _project_tree_view(request, group_id: int):
    user = request.agent_user
    token = request.agent_token
    group = accessible_groups(user, token=token).filter(pk=group_id).first()
    if group is None:
        return api_error("NOT_FOUND", "Project group not found.", status=404)

    root_folder_pk, err = _parse_optional_int(request, "folder_id", min_value=1, max_value=MAX_DB_INT32)
    if err is not None:
        return err

    all_folders = folder_choices(user, group, group_verified=True, token=token)
    by_id = {folder.pk: folder for folder in all_folders}
    if root_folder_pk is not None and root_folder_pk not in by_id:
        return api_error("NOT_FOUND", "Folder not found.", status=404)

    counts_by_folder = dict(
        accessible_materials(user, token=token)
        .filter(folder__group=group, folder__deleted_at__isnull=True)
        .values("folder_id")
        .annotate(c=Count("pk"))
        .values_list("folder_id", "c")
    )

    children_by_parent = {}
    for folder in all_folders:
        parent_key = folder.parent_id if folder.parent_id in by_id else None
        children_by_parent.setdefault(parent_key, []).append(folder)
    for bucket in children_by_parent.values():
        bucket.sort(key=lambda item: (item.name.casefold(), item.pk))

    def _build_node(folder, seen: set[int]):
        seen.add(folder.pk)
        child_nodes = [
            _build_node(child, seen) for child in children_by_parent.get(folder.pk, []) if child.pk not in seen
        ]
        return serialize_folder(
            folder,
            display_path=folder.display_path,
            material_count=counts_by_folder.get(folder.pk, 0),
            children=child_nodes,
        )

    if root_folder_pk is not None:
        tree = [_build_node(by_id[root_folder_pk], set())]
    else:
        seen_roots = set()
        tree = [_build_node(root, seen_roots) for root in children_by_parent.get(None, [])]

    return api_json_response(
        {
            "group": serialize_group_summary(group),
            "can_create_folder": can_create(user, group, token=token),
            "root_folder_id": root_folder_pk,
            "total_folders": len(all_folders),
            "tree": tree,
        }
    )


def _workspace_starred_view(request):
    user = request.agent_user
    token = request.agent_token
    _, allowed_group_ids, allowed_group_id_set, allowed_collection_id_set = _user_access_context(user, token=token)

    pagination_params, err = _parse_pagination(request)
    if err is not None:
        return err
    page, page_size = pagination_params

    fields, err = _parse_fields_or_error(request, allowed_fields=STARRED_SUMMARY_FIELDS)
    if err is not None:
        return err

    query = request.GET.get("q", "").strip()[:120]
    qs = (
        accessible_materials(user, token=token)
        .filter(starred_by__user=user)
        .select_related(
            "folder",
            "folder__group",
            "category",
            "uploaded_by",
            "current_version",
            "current_version__created_by",
            "publication",
            "publication__journal",
        )
        .prefetch_related("groups", "collections")
        .annotate(starred_at=F("starred_by__created_at"))
        .order_by("-starred_at", "-pk")
    )
    if query:
        matched_roles = match_author_roles_from_query(query)
        qs = qs.filter(
            Q(title__icontains=query)
            | Q(current_version__original_name__icontains=query)
            | Q(tags__icontains=query)
            | build_author_filter_q(query)
            | build_journal_filter_q(query)
            | (Q(publication__author_role__in=matched_roles) if matched_roles else Q(pk__in=[]))
        )

    folder_options = folder_choices(user, allowed_group_ids=allowed_group_ids, token=token)
    folder_path_map = {f.pk: f"{f.group.name} / {f.display_path}" for f in folder_options}

    page_items, pagination = _paginate_sequence(qs, page, page_size)
    starred_ids = {item.pk for item in page_items}
    items = [
        serialize_material_summary(
            item,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            starred_ids=starred_ids,
            folder_path_map=folder_path_map,
            fields=fields,
            extra_fields={"starred_at": iso_dt(getattr(item, "starred_at", None))},
        )
        for item in page_items
    ]
    return api_json_response({"items": items, "pagination": pagination})


def _workspace_recent_view(request):
    user = request.agent_user
    token = request.agent_token
    _, allowed_group_ids, allowed_group_id_set, allowed_collection_id_set = _user_access_context(user, token=token)

    tab = request.GET.get("tab", "all").strip().lower()
    if tab not in _RECENT_TABS:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid tab parameter (expected all, personal, or team).",
            details={"field": "tab", "allowed_tabs": sorted(_RECENT_TABS)},
        )

    pagination_params, err = _parse_pagination(request)
    if err is not None:
        return err
    page, page_size = pagination_params

    limit, err = _parse_optional_int(request, "limit", min_value=1, max_value=50)
    if err is not None:
        return err
    if limit is None:
        limit = 20

    fields, err = _parse_fields_or_error(request, allowed_fields=MATERIAL_SUMMARY_FIELDS)
    if err is not None:
        return err

    accessible_qs = accessible_materials(user, token=token)
    personal_qs = (
        RecentMaterialAccess.objects.filter(user=user, material__in=accessible_qs)
        .select_related(
            "material",
            "material__current_version",
            "material__current_version__created_by",
            "material__uploaded_by",
            "material__folder",
            "material__folder__group",
            "material__category",
            "material__publication",
            "material__publication__journal",
        )
        .prefetch_related("material__groups", "material__collections")
        .order_by("-accessed_at", "-pk")
    )
    team_accesses_qs = (
        RecentMaterialAccess.objects.filter(material__in=accessible_qs)
        .select_related(
            "user",
            "material",
            "material__current_version",
            "material__current_version__created_by",
            "material__uploaded_by",
            "material__folder",
            "material__folder__group",
            "material__category",
            "material__publication",
            "material__publication__journal",
        )
        .prefetch_related("material__groups", "material__collections")
        .order_by("-accessed_at", "-pk")
    )
    team_updates_qs = (
        accessible_qs.select_related(
            "folder",
            "folder__group",
            "category",
            "uploaded_by",
            "current_version",
            "current_version__created_by",
            "publication",
            "publication__journal",
        )
        .prefetch_related("groups", "collections")
        .order_by("-updated_at", "-pk")
    )

    pagination = None
    if tab == "personal":
        personal_rows, pagination = _paginate_sequence(personal_qs, page, page_size)
        team_access_rows = []
        team_update_rows = []
    elif tab == "team":
        personal_rows = []
        team_access_rows, pagination = _paginate_sequence(team_accesses_qs, page, page_size)
        team_update_rows = list(team_updates_qs[:limit])
    else:
        personal_rows = list(personal_qs[:limit])
        team_access_rows = list(team_accesses_qs[:limit])
        team_update_rows = list(team_updates_qs[:limit])

    all_mat_ids = (
        {row.material_id for row in personal_rows}
        | {row.material_id for row in team_access_rows}
        | {item.pk for item in team_update_rows}
    )
    starred_ids = (
        set(
            StarredMaterial.objects.filter(user=user, material_id__in=all_mat_ids).values_list("material_id", flat=True)
        )
        if all_mat_ids
        else set()
    )

    folder_options = folder_choices(user, allowed_group_ids=allowed_group_ids, token=token)
    folder_path_map = {f.pk: f"{f.group.name} / {f.display_path}" for f in folder_options}

    def _serialize_material(mat):
        return serialize_material_summary(
            mat,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            starred_ids=starred_ids,
            folder_path_map=folder_path_map,
            fields=fields,
        )

    return api_json_response(
        {
            "tab": tab,
            "personal_items": [
                {"accessed_at": iso_dt(row.accessed_at), "material": _serialize_material(row.material)}
                for row in personal_rows
            ],
            "team_accesses": [
                {
                    "accessed_at": iso_dt(row.accessed_at),
                    "user": serialize_user_summary(row.user),
                    "material": _serialize_material(row.material),
                }
                for row in team_access_rows
            ],
            "team_updates": [_serialize_material(item) for item in team_update_rows],
            "pagination": pagination,
        }
    )


def _saved_filters_list_view(request):
    filters = list(SavedFilter.objects.filter(user=request.agent_user).order_by("-updated_at", "-pk"))
    return api_json_response(
        {
            "items": [serialize_saved_filter(sf) for sf in filters],
            "count": len(filters),
        }
    )


def _format_citations_response(request, items, fmt: str, *, requested_ids: list[int] | None = None):
    if fmt == "bibtex":
        content = "\n".join(bibliography(item) for item in items)
        content_type = "application/x-bibtex; charset=utf-8"
    elif fmt == "gbt7714":
        content = "\n".join(format_citation_gbt7714(item) for item in items)
        content_type = "text/plain; charset=utf-8"
    else:
        content = "\n".join(format_citation_apa(item) for item in items)
        content_type = "text/plain; charset=utf-8"

    audit_agent_api(
        request,
        "publication.export",
        details={
            "format": fmt,
            "material_ids": requested_ids if requested_ids is not None else [item.pk for item in items],
            "count": len(items),
        },
    )
    return HttpResponse(content, content_type=content_type)


def _parse_publication_ids(request) -> tuple[list[int] | None, HttpResponse | None]:
    raw_list = request.GET.getlist("ids")
    tokens = []
    for raw in raw_list:
        parts = [p.strip() for p in raw.split(",")]
        if any(not p for p in parts):
            return None, api_error(
                "VALIDATION_ERROR",
                "Invalid ids parameter: empty ID token.",
                details={"field": "ids"},
            )
        tokens.extend(parts)
    if not tokens:
        return None, api_error("VALIDATION_ERROR", "ids parameter must not be empty.", details={"field": "ids"})
    if len(tokens) > 200:
        return None, api_error(
            "VALIDATION_ERROR",
            "Too many publication IDs requested (max 200).",
            details={"field": "ids", "max_count": 200},
        )
    unique_ids = []
    seen = set()
    for token in tokens:
        parsed = parse_ascii_int(token, min_value=1, max_value=MAX_DB_INT32)
        if parsed is None:
            return None, api_error(
                "VALIDATION_ERROR",
                f"Invalid publication ID: {token!r}.",
                details={"field": "ids"},
            )
        if parsed not in seen:
            seen.add(parsed)
            unique_ids.append(parsed)
    return unique_ids, None


def _publications_list_view(request):
    user = request.agent_user
    token = request.agent_token
    is_admin, allowed_group_ids, allowed_group_id_set, allowed_collection_id_set = _user_access_context(
        user, token=token
    )

    fmt = (request.GET.get("format") or "json").strip().lower()
    if fmt not in _PUBLICATION_EXPORT_FORMATS:
        return api_error(
            "VALIDATION_ERROR",
            f"Unsupported format: {fmt!r}.",
            details={"field": "format", "allowed_formats": sorted(_PUBLICATION_EXPORT_FORMATS)},
        )

    fields, err = _parse_fields_or_error(request, allowed_fields=PUBLICATION_SUMMARY_FIELDS)
    if err is not None:
        return err

    base_qs = (
        accessible_materials(user, token=token)
        .filter(record_type=Material.RecordType.PUBLICATION)
        .select_related(
            "publication",
            "publication__journal",
            "category",
            "folder",
            "folder__group",
            "uploaded_by",
            "current_version",
            "current_version__created_by",
        )
        .prefetch_related("groups", "collections")
    )

    folder_options = folder_choices(user, allowed_group_ids=allowed_group_ids, token=token)
    folder_path_map = {f.pk: f"{f.group.name} / {f.display_path}" for f in folder_options}

    if "ids" in request.GET:
        unique_ids, err = _parse_publication_ids(request)
        if err is not None:
            return err

        found = {m.pk: m for m in base_qs.filter(pk__in=unique_ids)}
        if len(found) != len(unique_ids):
            return api_error("NOT_FOUND", "One or more publications were not found.", status=404)
        items = [found[pk] for pk in unique_ids]

        if fmt != "json":
            return _format_citations_response(request, items, fmt, requested_ids=unique_ids)

        starred_ids = set(
            StarredMaterial.objects.filter(user=user, material_id__in=unique_ids).values_list("material_id", flat=True)
        )
        serialized = [
            serialize_material_summary(
                item,
                allowed_group_id_set=allowed_group_id_set,
                allowed_collection_id_set=allowed_collection_id_set,
                starred_ids=starred_ids,
                folder_path_map=folder_path_map,
                fields=fields,
                extra_fields={"citations": serialize_citations(item)},
            )
            for item in items
        ]
        return api_json_response({"format": "json", "count": len(serialized), "items": serialized})

    pagination_params, err = _parse_pagination(request)
    if err is not None:
        return err
    page, page_size = pagination_params

    group_pk, err = _parse_optional_int(request, "group")
    if err is not None:
        return err
    year_int, err = _parse_optional_int(request, "year", min_value=1, max_value=9999)
    if err is not None:
        return err

    if group_pk is not None:
        group_ok = (
            accessible_groups(user, token=token).filter(pk=group_pk).exists()
            if is_admin
            else (group_pk in allowed_group_id_set)
        )
        if not group_ok:
            return api_error("NOT_FOUND", "Project group not found.", status=404)

    author_filter = request.GET.get("author", "").strip()[:200]
    author_role_filter = request.GET.get("author_role", "").strip()
    if author_role_filter and author_role_filter not in AUTHOR_ROLE_FILTER_VALUES:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid author_role filter.",
            details={"field": "author_role", "allowed_values": sorted(AUTHOR_ROLE_FILTER_VALUES)},
        )
    journal_filter = request.GET.get("journal", "").strip()[:200]
    query = request.GET.get("q", "").strip()[:200]

    if query:
        meili_filters = [f'record_type = "{Material.RecordType.PUBLICATION}"']
        if group_pk is not None:
            meili_filters.append(f"group_ids = {group_pk}")
        if year_int is not None:
            meili_filters.append(f"publication_year = {year_int}")
        if author_role_filter:
            role_values = ", ".join(f'"{r}"' for r in AUTHOR_ROLE_FILTER_VALUES[author_role_filter])
            meili_filters.append(f"author_role IN [{role_values}]")
        results = search_materials(user, query, meili_filters=meili_filters, token=token)
    else:
        results = base_qs.order_by("-publication__publication_year", "-created_at", "-pk")

    if isinstance(results, list):
        results = [item for item in results if item.record_type == Material.RecordType.PUBLICATION]
        if group_pk is not None and results:
            matching_group_mat_ids = set(
                Material.groups.through.objects.filter(
                    archivegroup_id=group_pk, material_id__in=[item.pk for item in results]
                ).values_list("material_id", flat=True)
            )
            results = [item for item in results if item.pk in matching_group_mat_ids]
        if year_int is not None:
            results = [
                item
                for item in results
                if hasattr(item, "publication")
                and (
                    item.publication.publication_year == year_int
                    or (item.publication.publication_date and item.publication.publication_date.year == year_int)
                )
            ]
        if author_filter:
            results = [
                item
                for item in results
                if hasattr(item, "publication") and publication_matches_author(item.publication, author_filter)
            ]
        if author_role_filter:
            results = [
                item
                for item in results
                if hasattr(item, "publication")
                and publication_matches_author_role(item.publication, author_role_filter)
            ]
        if journal_filter:
            matched_journals = matched_journals_for_query(journal_filter)
            results = [
                item
                for item in results
                if hasattr(item, "publication")
                and publication_matches_journal(item.publication, journal_filter, matched_journals=matched_journals)
            ]
    else:
        results = results.filter(record_type=Material.RecordType.PUBLICATION)
        if group_pk is not None:
            results = results.filter(groups__id=group_pk).distinct()
        if year_int is not None:
            results = results.filter(
                Q(publication__publication_year=year_int) | Q(publication__publication_date__year=year_int)
            )
        if author_filter:
            results = results.filter(build_author_filter_q(author_filter))
        if author_role_filter:
            results = results.filter(build_author_role_filter_q(author_role_filter))
        if journal_filter:
            results = results.filter(build_journal_filter_q(journal_filter))
        if query:
            results = results.order_by("-publication__publication_year", "-created_at", "-pk")
        results = results.select_related(
            "publication",
            "publication__journal",
            "category",
            "folder",
            "folder__group",
            "uploaded_by",
            "current_version",
            "current_version__created_by",
        ).prefetch_related("groups", "collections")

    if fmt != "json":
        matched_items = list(results[:500]) if not isinstance(results, list) else results[:500]
        if isinstance(results, list) and matched_items:
            prefetch_related_objects(matched_items, "groups")
        return _format_citations_response(request, matched_items, fmt)

    page_items, pagination = _paginate_sequence(results, page, page_size)
    if isinstance(results, list) and page_items:
        prefetch_related_objects(page_items, "groups", "current_version__created_by")

    starred_ids = (
        set(
            StarredMaterial.objects.filter(user=user, material_id__in=[item.pk for item in page_items]).values_list(
                "material_id", flat=True
            )
        )
        if page_items
        else set()
    )

    serialized = [
        serialize_material_summary(
            item,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            starred_ids=starred_ids,
            folder_path_map=folder_path_map,
            fields=fields,
            extra_fields={"citations": serialize_citations(item)},
        )
        for item in page_items
    ]
    return api_json_response({"format": "json", "items": serialized, "pagination": pagination})


materials_list = agent_method_dispatch({"GET": ("read", _materials_list_view)})
material_detail = agent_method_dispatch({"GET": ("read", _material_detail_view)})
material_text = agent_method_dispatch({"GET": ("read", _material_text_view)})
material_download = agent_method_dispatch({"GET": ("read", _material_download_view)})
project_tree = agent_method_dispatch({"GET": ("read", _project_tree_view)})
workspace_starred = agent_method_dispatch({"GET": ("read", _workspace_starred_view)})
workspace_recent = agent_method_dispatch({"GET": ("read", _workspace_recent_view)})
saved_filters_list = agent_method_dispatch({"GET": ("read", _saved_filters_list_view)})
publications_list = agent_method_dispatch({"GET": ("read", _publications_list_view)})
