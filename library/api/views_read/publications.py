from datetime import date

from django.db.models import Q, prefetch_related_objects
from django.http import FileResponse, HttpResponse

from ...models import Material, StarredMaterial
from ...permissions import accessible_collections, accessible_groups, accessible_materials
from ...services.audit import audit_agent_api
from ...services.bibliography import (
    AUTHOR_ROLE_FILTER_VALUES,
    build_author_filter_q,
    build_author_role_filter_q,
    build_journal_filter_q,
)
from ...services.exports import (
    MAX_COMPILATION_ITEMS,
    bibliography,
    build_collection_zip,
    build_compilation_bundle,
    export_response,
    format_citation_apa,
    format_citation_gbt7714,
)
from ...services.folders import build_folder_path_map
from ...services.material_query import (
    CAS_UNCLASSIFIED_SENTINEL,
    CCF_UNCLASSIFIED_SENTINEL,
    VALID_MATERIAL_STATUS_FILTERS,
    PublicationFilterValidationError,
    apply_material_list_filters,
    apply_material_queryset_filters,
    build_meili_material_filters,
    normalize_cas_partition,
    normalize_ccf_rank,
    parse_year_bound,
    validate_year_range,
    year_date_bounds,
)
from ...services.publication_compile import (
    VALID_COMPILE_CITATION_FORMATS,
    build_configured_compilation_bundle,
)
from ...services.search import search_materials
from ...services.validation import MAX_DB_INT32, parse_ascii_int, strip_nul
from ...templatetags.library_extras import split_tags
from ..auth import api_error, api_json_response
from ..serializers import PUBLICATION_SUMMARY_FIELDS, serialize_citations, serialize_material_summary
from ._common import (
    _PUBLICATION_EXPORT_FORMATS,
    _enrich_publication_payload,
    _paginate_sequence,
    _parse_fields_or_error,
    _parse_optional_bool,
    _parse_optional_int,
    _parse_pagination,
    _parse_tag_filters,
    _pkg_attr,
    _user_access_context,
)


def _format_citations_response(
    request, items, fmt: str, *, requested_ids: list[int] | None = None, allowed_group_ids=None
):
    if fmt in {"bibtex", "gbt7714", "apa"}:
        if fmt == "bibtex":
            bib_fn = _pkg_attr("bibliography", bibliography)
            content = "\n".join(bib_fn(item) for item in items)
            content_type = "application/x-bibtex; charset=utf-8"
        elif fmt == "gbt7714":
            gbt_fn = _pkg_attr("format_citation_gbt7714", format_citation_gbt7714)
            content = "\n".join(gbt_fn(item) for item in items)
            content_type = "text/plain; charset=utf-8"
        else:
            apa_fn = _pkg_attr("format_citation_apa", format_citation_apa)
            content = "\n".join(apa_fn(item) for item in items)
            content_type = "text/plain; charset=utf-8"
        response = HttpResponse(content, content_type=content_type)
    else:
        response = _pkg_attr("export_response", export_response)(
            items,
            fmt,
            user=request.agent_user,
            allowed_group_ids=allowed_group_ids,
        )

    _pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "publication.export",
        details={
            "format": fmt,
            "material_ids": requested_ids if requested_ids is not None else [item.pk for item in items],
            "count": len(items),
        },
    )
    return response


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

    fmt = strip_nul(request.GET.get("format") or "json").strip().lower()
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
        _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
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

    need_folder = fmt == "json" and (fields is None or "folder" in fields)
    folder_map_fn = _pkg_attr("build_folder_path_map", build_folder_path_map)
    fmt_resp_fn = _pkg_attr("_format_citations_response", _format_citations_response)

    if "ids" in request.GET:
        unique_ids, err = _parse_publication_ids(request)
        if err is not None:
            return err

        found = {m.pk: m for m in base_qs.filter(pk__in=unique_ids)}
        if len(found) != len(unique_ids):
            return api_error("NOT_FOUND", "One or more publications were not found.", status=404)
        items = [found[pk] for pk in unique_ids]

        if fmt != "json":
            return fmt_resp_fn(request, items, fmt, requested_ids=unique_ids, allowed_group_ids=allowed_group_id_set)

        folder_path_map = folder_map_fn([item.folder_id for item in items if item.folder_id]) if need_folder else {}
        starred_ids = set(
            StarredMaterial.objects.filter(user=user, material_id__in=unique_ids).values_list("material_id", flat=True)
        )
        serialized = [
            _enrich_publication_payload(
                serialize_material_summary(
                    item,
                    allowed_group_id_set=allowed_group_id_set,
                    allowed_collection_id_set=allowed_collection_id_set,
                    starred_ids=starred_ids,
                    folder_path_map=folder_path_map,
                    fields=fields,
                    extra_fields={"citations": serialize_citations(item)},
                ),
                item,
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
            _pkg_attr("accessible_groups", accessible_groups)(user, token=token).filter(pk=group_pk).exists()
            if is_admin
            else (group_pk in allowed_group_id_set)
        )
        if not group_ok:
            return api_error("NOT_FOUND", "Project group not found.", status=404)

    author_filter = strip_nul(request.GET.get("author", "")).strip()[:200]
    author_role_filter = strip_nul(request.GET.get("author_role", "")).strip()
    if author_role_filter and author_role_filter not in AUTHOR_ROLE_FILTER_VALUES:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid author_role filter.",
            details={"field": "author_role", "allowed_values": sorted(AUTHOR_ROLE_FILTER_VALUES)},
        )
    journal_filter = strip_nul(request.GET.get("journal", "")).strip()[:200]
    try:
        cas_partition, cas_variants = normalize_cas_partition(
            request.GET.get("cas_partition", ""), allow_unclassified=True
        )
        ccf_rank = normalize_ccf_rank(request.GET.get("ccf_rank", ""), allow_unclassified=True)
        year_from = parse_year_bound(request.GET.get("year_from"), field_name="year_from")
        year_to = parse_year_bound(request.GET.get("year_to"), field_name="year_to")
        validate_year_range(year_from, year_to)
    except PublicationFilterValidationError as exc:
        return api_error("VALIDATION_ERROR", exc.message, details={"field": exc.field})
    query = strip_nul(request.GET.get("q", "")).strip()[:200]

    if query:
        meili_filters = _pkg_attr("build_meili_material_filters", build_meili_material_filters)(
            record_type=Material.RecordType.PUBLICATION,
            group_pk=group_pk,
            year_from=year_from,
            year_to=year_to,
            author_role_filter=author_role_filter,
            cas_partition=cas_partition,
            ccf_rank=ccf_rank,
        )
        if year_int is not None:
            meili_filters.append(f"publication_year = {year_int}")
        results = _pkg_attr("search_materials", search_materials)(user, query, meili_filters=meili_filters, token=token)
    else:
        results = base_qs.order_by("-publication__publication_year", "-created_at", "-pk")

    if isinstance(results, list):
        results = _pkg_attr("apply_material_list_filters", apply_material_list_filters)(
            results,
            user=user,
            group_pk=group_pk,
            record_type=Material.RecordType.PUBLICATION,
            year_int=year_int,
            year_from=year_from,
            year_to=year_to,
            author_filter=author_filter,
            author_role_filter=author_role_filter,
            journal_filter=journal_filter,
            cas_partition=cas_partition,
            ccf_rank=ccf_rank,
        )
    else:
        results = results.filter(record_type=Material.RecordType.PUBLICATION)
        if group_pk is not None:
            results = results.filter(groups__id=group_pk).distinct()
        if year_int is not None:
            if year_int < 9999:
                year_start, year_end = year_date_bounds(year_int)
                pub_date_q = Q(
                    publication__publication_date__gte=year_start,
                    publication__publication_date__lt=year_end,
                )
            else:
                pub_date_q = Q(
                    publication__publication_date__gte=date(9999, 1, 1),
                    publication__publication_date__lte=date(9999, 12, 31),
                )
            results = results.filter(Q(publication__publication_year=year_int) | pub_date_q)
        if year_from is not None:
            results = results.filter(
                Q(publication__publication_year__gte=year_from)
                | Q(
                    publication__publication_year__isnull=True, publication__publication_date__gte=date(year_from, 1, 1)
                )
            )
        if year_to is not None:
            results = results.filter(
                Q(publication__publication_year__lte=year_to)
                | Q(
                    publication__publication_year__isnull=True, publication__publication_date__lte=date(year_to, 12, 31)
                )
            )
        if author_filter:
            results = results.filter(build_author_filter_q(author_filter))
        if author_role_filter:
            results = results.filter(build_author_role_filter_q(author_role_filter))
        if journal_filter:
            results = results.filter(build_journal_filter_q(journal_filter))
        if cas_partition == CAS_UNCLASSIFIED_SENTINEL:
            results = results.filter(Q(publication__journal__isnull=True) | Q(publication__journal__cas_partition=""))
        elif cas_variants:
            cas_q = Q()
            for variant in cas_variants:
                cas_q |= Q(publication__journal__cas_partition__iexact=variant)
            results = results.filter(cas_q)
        if ccf_rank == CCF_UNCLASSIFIED_SENTINEL:
            results = results.filter(Q(publication__journal__isnull=True) | Q(publication__journal__ccf_rank=""))
        elif ccf_rank:
            results = results.filter(publication__journal__ccf_rank__iexact=ccf_rank)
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
        return fmt_resp_fn(request, matched_items, fmt, allowed_group_ids=allowed_group_id_set)

    page_items, pagination = _paginate_sequence(results, page, page_size)
    if isinstance(results, list) and page_items:
        prefetch_related_objects(page_items, "groups", "current_version__created_by")

    folder_path_map = (
        folder_map_fn([item.folder_id for item in page_items if item.folder_id]) if need_folder and page_items else {}
    )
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
        _enrich_publication_payload(
            serialize_material_summary(
                item,
                allowed_group_id_set=allowed_group_id_set,
                allowed_collection_id_set=allowed_collection_id_set,
                starred_ids=starred_ids,
                folder_path_map=folder_path_map,
                fields=fields,
                extra_fields={"citations": serialize_citations(item)},
            ),
            item,
        )
        for item in page_items
    ]
    return api_json_response({"format": "json", "items": serialized, "pagination": pagination})


def _publications_compile_view(request):
    user = request.agent_user
    token = request.agent_token
    is_admin, _, allowed_group_id_set, _ = _user_access_context(user, token=token)

    base_qs = (
        _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
        .filter(record_type=Material.RecordType.PUBLICATION)
        .select_related(
            "publication",
            "publication__journal",
            "category",
            "current_version",
        )
        .defer("current_version__extracted_text")
        .prefetch_related("groups")
    )
    raw_bundle_title = request.GET.get("bundle_title") if "bundle_title" in request.GET else request.GET.get("title")
    compile_title = strip_nul(raw_bundle_title or "").strip()[:120] or "年度 / 基金科研成果汇编"
    include_pdfs, err = _parse_optional_bool(request.GET.get("include_pdfs"), field_name="include_pdfs", default=True)
    if err is not None:
        return err
    include_notes, err = _parse_optional_bool(
        request.GET.get("include_notes"), field_name="include_notes", default=False
    )
    if err is not None:
        return err
    include_stats_sheet, err = _parse_optional_bool(
        request.GET.get("include_stats_sheet"), field_name="include_stats_sheet", default=True
    )
    if err is not None:
        return err
    raw_citation_format = strip_nul(request.GET.get("format") or "").strip().lower()
    allowed_compile_formats = (*VALID_COMPILE_CITATION_FORMATS, "md", "markdown")
    if raw_citation_format and raw_citation_format not in allowed_compile_formats:
        return api_error(
            "VALIDATION_ERROR",
            f"Unsupported citation format: {raw_citation_format!r}.",
            details={"field": "format", "allowed_formats": list(allowed_compile_formats)},
        )
    citation_format = "bibtex" if raw_citation_format in {"", "md", "markdown"} else raw_citation_format
    active_filters: dict[str, str] = {}

    if "ids" in request.GET:
        unique_ids, err = _parse_publication_ids(request)
        if err is not None:
            return err
        found = {m.pk: m for m in base_qs.filter(pk__in=unique_ids)}
        if len(found) != len(unique_ids):
            return api_error("NOT_FOUND", "One or more publications were not found.", status=404)
        compiled_items = [found[pk] for pk in unique_ids]
        active_filters["ids"] = ",".join(str(pk) for pk in unique_ids)
    else:
        group_pk, err = _parse_optional_int(request, "group")
        if err is not None:
            return err
        year_int, err = _parse_optional_int(request, "year", min_value=1, max_value=9999)
        if err is not None:
            return err
        if group_pk is not None:
            group_ok = (
                _pkg_attr("accessible_groups", accessible_groups)(user, token=token).filter(pk=group_pk).exists()
                if is_admin
                else (group_pk in allowed_group_id_set)
            )
            if not group_ok:
                return api_error("NOT_FOUND", "Project group not found.", status=404)
            active_filters["group"] = str(group_pk)
        if year_int is not None:
            active_filters["year"] = str(year_int)

        author_filter = strip_nul(request.GET.get("author", "")).strip()[:200]
        author_role_filter = strip_nul(request.GET.get("author_role", "")).strip()
        if author_role_filter and author_role_filter not in AUTHOR_ROLE_FILTER_VALUES:
            return api_error(
                "VALIDATION_ERROR",
                "Invalid author_role filter.",
                details={"field": "author_role", "allowed_values": sorted(AUTHOR_ROLE_FILTER_VALUES)},
            )
        journal_filter = strip_nul(request.GET.get("journal", "")).strip()[:200]
        try:
            cas_partition, _ = normalize_cas_partition(request.GET.get("cas_partition", ""), allow_unclassified=True)
            ccf_rank = normalize_ccf_rank(request.GET.get("ccf_rank", ""), allow_unclassified=True)
            year_from = parse_year_bound(request.GET.get("year_from"), field_name="year_from")
            year_to = parse_year_bound(request.GET.get("year_to"), field_name="year_to")
            validate_year_range(year_from, year_to)
        except PublicationFilterValidationError as exc:
            return api_error("VALIDATION_ERROR", exc.message, details={"field": exc.field})
        query = strip_nul(request.GET.get("q", "")).strip()[:200]
        starred_filter, err = _parse_optional_bool(request.GET.get("starred"), field_name="starred", default=None)
        if err is not None:
            return err
        has_file, err = _parse_optional_bool(request.GET.get("has_file"), field_name="has_file", default=None)
        if err is not None:
            return err
        raw_status = strip_nul(request.GET.get("status", "")).strip().lower()
        if raw_status and raw_status not in VALID_MATERIAL_STATUS_FILTERS:
            return api_error(
                "VALIDATION_ERROR",
                "Invalid status filter.",
                details={"field": "status", "allowed_values": sorted(VALID_MATERIAL_STATUS_FILTERS)},
            )
        tag_filters = _parse_tag_filters(request)

        if query:
            active_filters["q"] = query
        if author_filter:
            active_filters["author"] = author_filter
        if author_role_filter:
            active_filters["author_role"] = author_role_filter
        if journal_filter:
            active_filters["journal"] = journal_filter
        if cas_partition:
            active_filters["cas_partition"] = cas_partition
        if ccf_rank:
            active_filters["ccf_rank"] = ccf_rank
        if year_from is not None:
            active_filters["year_from"] = str(year_from)
        if year_to is not None:
            active_filters["year_to"] = str(year_to)
        if raw_status:
            active_filters["status"] = raw_status
        if starred_filter is not None:
            active_filters["starred"] = "1" if starred_filter else "0"
        if has_file is not None:
            active_filters["has_file"] = "1" if has_file else "0"
        if tag_filters:
            active_filters["tags"] = ", ".join(tag_filters)

        if query:
            meili_filters = _pkg_attr("build_meili_material_filters", build_meili_material_filters)(
                record_type=Material.RecordType.PUBLICATION,
                group_pk=group_pk,
                year_from=year_from,
                year_to=year_to,
                author_role_filter=author_role_filter,
                cas_partition=cas_partition,
                ccf_rank=ccf_rank,
                has_file=has_file,
                status_filter=raw_status,
                tag_filters=tag_filters,
            )
            if year_int is not None:
                meili_filters.append(f"publication_year = {year_int}")
            results = _pkg_attr("search_materials", search_materials)(
                user, query, meili_filters=meili_filters, token=token
            )
        else:
            results = base_qs.order_by("-publication__publication_year", "-created_at", "-pk")

        if isinstance(results, list):
            results = _pkg_attr("apply_material_list_filters", apply_material_list_filters)(
                results,
                user=user,
                group_pk=group_pk,
                record_type=Material.RecordType.PUBLICATION,
                year_int=year_int,
                year_from=year_from,
                year_to=year_to,
                author_filter=author_filter,
                author_role_filter=author_role_filter,
                journal_filter=journal_filter,
                cas_partition=cas_partition,
                ccf_rank=ccf_rank,
                starred_filter=starred_filter,
                has_file=has_file,
                status_filter=raw_status,
                tag_filters=tag_filters,
            )
            compiled_items = results[: MAX_COMPILATION_ITEMS + 1]
        else:
            results = _pkg_attr("apply_material_queryset_filters", apply_material_queryset_filters)(
                results,
                user=user,
                group_pk=group_pk,
                record_type=Material.RecordType.PUBLICATION,
                year_int=year_int,
                year_from=year_from,
                year_to=year_to,
                author_filter=author_filter,
                author_role_filter=author_role_filter,
                journal_filter=journal_filter,
                cas_partition=cas_partition,
                ccf_rank=ccf_rank,
                starred_filter=starred_filter,
                has_file=has_file,
                status_filter=raw_status,
                tag_filters=tag_filters,
            )
            if tag_filters:
                results = [
                    item
                    for item in results
                    if all(tf in {t.casefold() for t in split_tags(item.tags)} for tf in tag_filters)
                ]
                compiled_items = results[: MAX_COMPILATION_ITEMS + 1]
            else:
                compiled_items = list(results[: MAX_COMPILATION_ITEMS + 1])

    try:
        patched_compile = _pkg_attr("build_compilation_bundle", build_compilation_bundle)
        is_default_bundle = (
            bool(include_pdfs) and not bool(include_notes) and bool(include_stats_sheet) and citation_format == "bibtex"
        )
        if patched_compile is not build_compilation_bundle and is_default_bundle:
            output, stats = patched_compile(
                compiled_items,
                user=user,
                title=compile_title,
                filters=active_filters,
                token=token,
            )
        else:
            output, stats = build_configured_compilation_bundle(
                compiled_items,
                user=user,
                title=compile_title,
                filters=active_filters,
                token=token,
                include_pdfs=bool(include_pdfs),
                include_notes=bool(include_notes),
                include_stats_sheet=bool(include_stats_sheet),
                citation_format=citation_format,
            )
    except ValueError as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400)

    _pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "publication.compile",
        details={
            "count": stats["item_count"],
            "attachment_count": stats["attachment_count"],
            "filters": active_filters,
            "bundle_title": compile_title,
            "include_pdfs": bool(include_pdfs),
            "include_notes": bool(include_notes),
            "include_stats_sheet": bool(include_stats_sheet),
            "citation_format": citation_format,
        },
    )
    response = FileResponse(
        output,
        as_attachment=True,
        filename="publications-compilation.zip",
        content_type="application/zip",
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _collection_export_view(request, collection_id: int):
    user = request.agent_user
    token = request.agent_token
    collection = (
        _pkg_attr("accessible_collections", accessible_collections)(user, token=token).filter(pk=collection_id).first()
    )
    if collection is None:
        return api_error("NOT_FOUND", "Collection not found.", status=404)

    include_notes, err = _parse_optional_bool(
        request.GET.get("include_notes"), field_name="include_notes", default=False
    )
    if err is not None:
        return err

    try:
        output, exported_items = _pkg_attr("build_collection_zip", build_collection_zip)(
            collection,
            user,
            token=token,
            include_notes=bool(include_notes),
        )
    except ValueError as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400)

    _pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "collection.export",
        collection,
        details={
            "collection_id": collection.pk,
            "collection_name": collection.name,
            "item_count": len(exported_items),
            "include_notes": bool(include_notes),
        },
    )
    response = FileResponse(
        output,
        as_attachment=True,
        filename=f"collection-{collection.pk}.zip",
        content_type="application/zip",
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


__all__ = [
    "_collection_export_view",
    "_format_citations_response",
    "_parse_publication_ids",
    "_publications_compile_view",
    "_publications_list_view",
]
