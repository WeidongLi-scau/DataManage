from django.db.models import Count, Q

from ...models import Journal
from ...permissions import is_unrestricted_staff
from ...services.journal_rankings import export_journals_csv_xlsx
from ...services.material_query import (
    CAS_UNCLASSIFIED_SENTINEL,
    CCF_UNCLASSIFIED_SENTINEL,
    PublicationFilterValidationError,
    normalize_cas_partition,
    normalize_ccf_rank,
)
from ...services.validation import strip_nul
from ..auth import api_error, api_json_response, parse_bool_value
from ..serializers import serialize_journal_detail
from ._common import _paginate_sequence, _parse_pagination


def _build_filtered_journal_queryset(request, *, is_staff_actor: bool):
    qs = Journal.objects.annotate(
        publication_count=Count(
            "publications",
            filter=Q(publications__material__deleted_at__isnull=True),
            distinct=True,
        )
    )
    include_inactive_raw = request.GET.get("include_inactive")
    include_inactive = False
    if include_inactive_raw is not None and str(include_inactive_raw).strip() != "":
        parsed_inactive, err = parse_bool_value(include_inactive_raw, field_name="include_inactive")
        if err is not None:
            return None, err
        include_inactive = bool(parsed_inactive) and is_staff_actor
    if not include_inactive:
        qs = qs.filter(is_active=True)

    query = strip_nul(request.GET.get("q", "")).strip()[:200]
    if query:
        qs = qs.filter(
            Q(name__icontains=query)
            | Q(normalized_name__icontains=query.casefold())
            | Q(abbreviation__icontains=query)
            | Q(issn__icontains=query)
            | Q(aliases__icontains=query)
        )

    filter_mode = strip_nul(request.GET.get("filter", "")).strip().lower()
    if filter_mode:
        if filter_mode != "unclassified":
            return None, api_error(
                "VALIDATION_ERROR",
                "Invalid filter parameter.",
                details={"field": "filter", "allowed_values": ["unclassified"]},
            )
        qs = qs.filter(Q(cas_partition="") | Q(ccf_rank=""))

    raw_cas = strip_nul(request.GET.get("cas_partition", "")).strip()
    if raw_cas:
        try:
            cas_canon, cas_variants = normalize_cas_partition(raw_cas, allow_unclassified=True)
        except PublicationFilterValidationError as exc:
            return None, api_error("VALIDATION_ERROR", exc.message, details={"field": "cas_partition"})
        if cas_canon == CAS_UNCLASSIFIED_SENTINEL:
            qs = qs.filter(cas_partition="")
        elif cas_variants:
            cas_q = Q()
            for variant in cas_variants:
                cas_q |= Q(cas_partition__iexact=variant)
            qs = qs.filter(cas_q)

    raw_ccf = strip_nul(request.GET.get("ccf_rank", "")).strip()
    if raw_ccf:
        try:
            ccf_canon = normalize_ccf_rank(raw_ccf, allow_unclassified=True)
        except PublicationFilterValidationError as exc:
            return None, api_error("VALIDATION_ERROR", exc.message, details={"field": "ccf_rank"})
        if ccf_canon == CCF_UNCLASSIFIED_SENTINEL:
            qs = qs.filter(ccf_rank="")
        elif ccf_canon:
            qs = qs.filter(ccf_rank__iexact=ccf_canon)

    raw_is_top = request.GET.get("is_top")
    if raw_is_top is not None and str(raw_is_top).strip() != "":
        parsed_top, err = parse_bool_value(raw_is_top, field_name="is_top")
        if err is not None:
            return None, err
        if parsed_top is not None:
            qs = qs.filter(is_top=bool(parsed_top))

    return qs.order_by("name", "pk"), None


def _journals_list_view(request):
    user = request.agent_user
    token = getattr(request, "agent_token", None)
    is_staff_actor = is_unrestricted_staff(user, token=token)
    qs, err = _build_filtered_journal_queryset(request, is_staff_actor=is_staff_actor)
    if err is not None:
        return err

    (page, page_size), err = _parse_pagination(request)
    if err is not None:
        return err

    page_items, pagination = _paginate_sequence(qs, page, page_size)
    return api_json_response(
        {
            "items": [serialize_journal_detail(j) for j in page_items],
            "pagination": pagination,
        }
    )


def _journal_detail_view(request, journal_id: int):
    user = request.agent_user
    token = getattr(request, "agent_token", None)
    is_staff_actor = is_unrestricted_staff(user, token=token)
    qs = Journal.objects.annotate(
        publication_count=Count(
            "publications",
            filter=Q(publications__material__deleted_at__isnull=True),
            distinct=True,
        )
    )
    if not is_staff_actor:
        qs = qs.filter(is_active=True)
    journal = qs.filter(pk=journal_id).first()
    if journal is None:
        return api_error("NOT_FOUND", "Journal not found.", status=404)
    return api_json_response({"journal": serialize_journal_detail(journal)})


def _journal_io_export_view(request):
    user = request.agent_user
    token = getattr(request, "agent_token", None)
    is_staff_actor = is_unrestricted_staff(user, token=token)
    fmt = strip_nul(request.GET.get("format", "csv")).strip().lower() or "csv"
    if fmt not in {"csv", "xlsx", "template"}:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid export format. Expected csv, xlsx, or template.",
            details={"field": "format", "allowed_values": ["csv", "xlsx", "template"]},
        )
    if fmt == "template":
        return export_journals_csv_xlsx(Journal.objects.none(), "template")

    qs, err = _build_filtered_journal_queryset(request, is_staff_actor=is_staff_actor)
    if err is not None:
        return err
    return export_journals_csv_xlsx(qs, fmt)
