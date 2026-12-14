from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils import timezone

from ...models import Journal, Material
from ...permissions import is_unrestricted_staff
from ...services.audit import audit_agent_api
from ...services.journal_rankings import (
    detect_duplicate_journals,
    import_journals_csv_xlsx,
    merge_journals,
    normalize_issn,
    sync_journals_from_builtin,
)
from ...services.material_query import (
    PublicationFilterValidationError,
    normalize_ccf_rank,
    parse_cas_partition_input,
)
from ...services.validation import strip_nul
from ...views._helpers import _call_enqueue_index_materials
from ...views.search import bump_facet_catalog_version
from ..auth import api_error, api_json_response, parse_bool_value, parse_json_body, parse_multipart_request
from ..serializers import serialize_journal_detail
from ._common import _parse_int_list, _parse_int_value, _pkg_attr


def _require_journal_staff(user, *, token=None):
    if not is_unrestricted_staff(user, token=token):
        return api_error(
            "PERMISSION_DENIED",
            "Only unrestricted staff administrators may manage the journal ranking catalog.",
            status=403,
        )
    return None


def _parse_aliases_payload(raw_aliases):
    if raw_aliases is None:
        return None, None
    if isinstance(raw_aliases, str):
        items = [strip_nul(part).strip() for part in raw_aliases.replace("\n", ",").split(",")]
    elif isinstance(raw_aliases, list):
        items = []
        for item in raw_aliases:
            if not isinstance(item, str):
                return None, api_error(
                    "VALIDATION_ERROR",
                    "aliases entries must be strings.",
                    details={"field": "aliases"},
                )
            cleaned = strip_nul(item).strip()
            if cleaned:
                items.append(cleaned)
    else:
        return None, api_error(
            "VALIDATION_ERROR",
            "aliases must be a list of strings or comma-separated string.",
            details={"field": "aliases"},
        )
    deduped: list[str] = []
    seen: set[str] = set()
    for val in items:
        if not val:
            continue
        cf = val.casefold()
        if cf not in seen:
            seen.add(cf)
            deduped.append(val[:255])
    return deduped, None


def _parse_cas_and_top_fields(payload: dict, *, current_cas: str = "", current_top: bool = False):
    has_cas = "cas_partition" in payload
    has_top = "is_top" in payload
    cas_val = current_cas
    parsed_top = False

    if has_cas:
        raw_cas = payload.get("cas_partition")
        if raw_cas is None:
            cas_val = ""
        elif not isinstance(raw_cas, str):
            return (
                None,
                None,
                api_error(
                    "VALIDATION_ERROR",
                    "cas_partition must be a string.",
                    details={"field": "cas_partition"},
                ),
            )
        else:
            raw_cas = strip_nul(raw_cas).strip()
            if raw_cas:
                try:
                    cas_val, parsed_top = parse_cas_partition_input(raw_cas, allow_bare_top=False)
                except ValueError as exc:
                    return (
                        None,
                        None,
                        api_error(
                            "VALIDATION_ERROR",
                            str(exc),
                            details={"field": "cas_partition"},
                        ),
                    )
            else:
                cas_val = ""

    if has_top:
        parsed_explicit_top, err = parse_bool_value(payload.get("is_top"), field_name="is_top", default=False)
        if err is not None:
            return None, None, err
        is_top = bool(parsed_explicit_top or parsed_top)
    else:
        is_top = bool(parsed_top or current_top)

    if is_top and not cas_val:
        return (
            None,
            None,
            api_error(
                "VALIDATION_ERROR",
                "标注为 Top 时请同时明确具体中科院分区（1区–4区），不支持无分区信息的 Top。",
                details={"field": "is_top"},
            ),
        )
    return cas_val, is_top, None


def _parse_ccf_field(payload: dict, *, current_ccf: str = ""):
    if "ccf_rank" not in payload:
        return current_ccf, None
    raw_ccf = payload.get("ccf_rank")
    if raw_ccf is None:
        return "", None
    if not isinstance(raw_ccf, str):
        return None, api_error("VALIDATION_ERROR", "ccf_rank must be a string.", details={"field": "ccf_rank"})
    cleaned = strip_nul(raw_ccf).strip()
    if not cleaned:
        return "", None
    try:
        return normalize_ccf_rank(cleaned, allow_unclassified=False), None
    except PublicationFilterValidationError as exc:
        return None, api_error("VALIDATION_ERROR", exc.message, details={"field": "ccf_rank"})


def _parse_impact_factor_field(payload: dict, *, current_if=None):
    if "impact_factor" not in payload:
        return current_if, None
    raw_if = payload.get("impact_factor")
    if raw_if is None or (isinstance(raw_if, str) and not raw_if.strip()):
        return None, None
    if isinstance(raw_if, bool):
        return None, api_error(
            "VALIDATION_ERROR",
            "impact_factor must be a valid decimal number.",
            details={"field": "impact_factor"},
        )
    try:
        dec = Decimal(str(raw_if).strip())
        if not dec.is_finite():
            raise ValueError("impact_factor must be finite.")
    except (InvalidOperation, ValueError):
        return None, api_error(
            "VALIDATION_ERROR",
            "impact_factor must be a valid decimal number.",
            details={"field": "impact_factor"},
        )
    if dec < 0 or dec >= Decimal("1000"):
        return None, api_error(
            "VALIDATION_ERROR",
            "impact_factor must be between 0 and 999.999.",
            details={"field": "impact_factor"},
        )
    return dec.quantize(Decimal("0.001")), None


def _journal_create_view(request):
    user = request.agent_user
    token = getattr(request, "agent_token", None)
    perm_err = _require_journal_staff(user, token=token)
    if perm_err is not None:
        return perm_err

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    raw_name = payload.get("name")
    if not isinstance(raw_name, str) or not strip_nul(raw_name).strip():
        return api_error("VALIDATION_ERROR", "name is required.", details={"field": "name"})
    name = " ".join(strip_nul(raw_name).split())[:255]
    norm = name.casefold()
    if Journal.objects.filter(normalized_name=norm).exists():
        return api_error(
            "VALIDATION_ERROR",
            f"已存在同名期刊（包含已停用记录）：{name}",
            details={"field": "name"},
        )

    abbreviation = ""
    if "abbreviation" in payload and payload.get("abbreviation") is not None:
        if not isinstance(payload["abbreviation"], str):
            return api_error("VALIDATION_ERROR", "abbreviation must be a string.", details={"field": "abbreviation"})
        abbreviation = strip_nul(payload["abbreviation"]).strip()[:80]

    aliases, err = _parse_aliases_payload(payload.get("aliases"))
    if err is not None:
        return err
    if aliases is None:
        aliases = []

    cas_partition, is_top, err = _parse_cas_and_top_fields(payload)
    if err is not None:
        return err

    ccf_rank, err = _parse_ccf_field(payload)
    if err is not None:
        return err

    impact_factor, err = _parse_impact_factor_field(payload)
    if err is not None:
        return err

    raw_issn = payload.get("issn")
    if raw_issn is not None and not isinstance(raw_issn, str):
        return api_error("VALIDATION_ERROR", "issn must be a string.", details={"field": "issn"})
    issn = normalize_issn(strip_nul(raw_issn or ""))[:32]

    raw_source = payload.get("ranking_source")
    if raw_source is not None and not isinstance(raw_source, str):
        return api_error("VALIDATION_ERROR", "ranking_source must be a string.", details={"field": "ranking_source"})
    ranking_source = strip_nul(raw_source or "API 人工维护").strip()[:120]

    is_active = True
    if "is_active" in payload:
        parsed_active, err = parse_bool_value(payload.get("is_active"), field_name="is_active", default=True)
        if err is not None:
            return err
        is_active = bool(parsed_active)

    try:
        with transaction.atomic():
            journal = Journal.objects.create(
                name=name,
                abbreviation=abbreviation,
                aliases=aliases,
                cas_partition=cas_partition,
                is_top=is_top,
                ccf_rank=ccf_rank,
                impact_factor=impact_factor,
                issn=issn,
                ranking_source=ranking_source,
                ranking_updated_at=timezone.now(),
                is_active=is_active,
            )
    except (IntegrityError, ValidationError) as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400)

    transaction.on_commit(bump_facet_catalog_version)
    _pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "journal.create",
        journal,
        details={"name": journal.name, "cas_partition": journal.cas_partition, "ccf_rank": journal.ccf_rank},
    )
    return api_json_response({"ok": True, "journal": serialize_journal_detail(journal)}, status=201)


def _journal_update_view(request, journal_id: int):
    user = request.agent_user
    token = getattr(request, "agent_token", None)
    perm_err = _require_journal_staff(user, token=token)
    if perm_err is not None:
        return perm_err

    journal = (
        Journal.objects.annotate(
            publication_count=Count(
                "publications",
                filter=Q(publications__material__deleted_at__isnull=True),
                distinct=True,
            )
        )
        .filter(pk=journal_id)
        .first()
    )
    if journal is None:
        return api_error("NOT_FOUND", "Journal not found.", status=404)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    if "name" in payload:
        raw_name = payload.get("name")
        if not isinstance(raw_name, str) or not strip_nul(raw_name).strip():
            return api_error("VALIDATION_ERROR", "name cannot be empty.", details={"field": "name"})
        new_name = " ".join(strip_nul(raw_name).split())[:255]
        new_norm = new_name.casefold()
        if Journal.objects.filter(normalized_name=new_norm).exclude(pk=journal.pk).exists():
            return api_error(
                "VALIDATION_ERROR",
                f"已存在同名期刊（包含已停用记录）：{new_name}",
                details={"field": "name"},
            )
        journal.name = new_name

    if "abbreviation" in payload:
        raw_abbr = payload.get("abbreviation")
        if raw_abbr is not None and not isinstance(raw_abbr, str):
            return api_error("VALIDATION_ERROR", "abbreviation must be a string.", details={"field": "abbreviation"})
        journal.abbreviation = strip_nul(raw_abbr or "").strip()[:80]

    if "aliases" in payload:
        aliases, err = _parse_aliases_payload(payload.get("aliases"))
        if err is not None:
            return err
        journal.aliases = aliases or []

    cas_partition, is_top, err = _parse_cas_and_top_fields(
        payload,
        current_cas=journal.cas_partition,
        current_top=bool(journal.is_top),
    )
    if err is not None:
        return err
    journal.cas_partition = cas_partition
    journal.is_top = is_top

    ccf_rank, err = _parse_ccf_field(payload, current_ccf=journal.ccf_rank)
    if err is not None:
        return err
    journal.ccf_rank = ccf_rank

    impact_factor, err = _parse_impact_factor_field(payload, current_if=journal.impact_factor)
    if err is not None:
        return err
    journal.impact_factor = impact_factor

    if "issn" in payload:
        raw_issn = payload.get("issn")
        if raw_issn is not None and not isinstance(raw_issn, str):
            return api_error("VALIDATION_ERROR", "issn must be a string.", details={"field": "issn"})
        journal.issn = normalize_issn(strip_nul(raw_issn or ""))[:32]

    if "ranking_source" in payload:
        raw_source = payload.get("ranking_source")
        if raw_source is not None and not isinstance(raw_source, str):
            return api_error(
                "VALIDATION_ERROR", "ranking_source must be a string.", details={"field": "ranking_source"}
            )
        journal.ranking_source = strip_nul(raw_source or "").strip()[:120]

    if "is_active" in payload:
        parsed_active, err = parse_bool_value(
            payload.get("is_active"), field_name="is_active", default=journal.is_active
        )
        if err is not None:
            return err
        journal.is_active = bool(parsed_active)

    journal.ranking_updated_at = timezone.now()
    try:
        with transaction.atomic():
            journal.save()
    except (IntegrityError, ValidationError) as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400)

    affected_ids = list(
        Material.objects.filter(
            deleted_at__isnull=True,
            record_type=Material.RecordType.PUBLICATION,
            publication__journal=journal,
        ).values_list("pk", flat=True)
    )
    if affected_ids:
        _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)(affected_ids)
    bump_facet_catalog_version()
    _pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "journal.update",
        journal,
        details={"name": journal.name, "cas_partition": journal.cas_partition, "ccf_rank": journal.ccf_rank},
    )
    return api_json_response({"ok": True, "journal": serialize_journal_detail(journal)})


def _journal_delete_view(request, journal_id: int):
    user = request.agent_user
    token = getattr(request, "agent_token", None)
    perm_err = _require_journal_staff(user, token=token)
    if perm_err is not None:
        return perm_err

    journal = Journal.objects.filter(pk=journal_id).first()
    if journal is None:
        return api_error("NOT_FOUND", "Journal not found.", status=404)

    if journal.is_active:
        journal.is_active = False
        journal.save(update_fields=["is_active"])
        bump_facet_catalog_version()
        _pkg_attr("audit_agent_api", audit_agent_api)(
            request,
            "journal.deactivate",
            journal,
            details={"name": journal.name},
        )
    return api_json_response(
        {"ok": True, "id": journal.pk, "is_active": False, "journal": serialize_journal_detail(journal)}
    )


def _journal_sync_view(request):
    user = request.agent_user
    token = getattr(request, "agent_token", None)
    perm_err = _require_journal_staff(user, token=token)
    if perm_err is not None:
        return perm_err

    payload, err = parse_json_body(request, required=False)
    if err is not None:
        return err

    dry_run = True
    if "dry_run" in payload:
        parsed_dry, err = parse_bool_value(payload.get("dry_run"), field_name="dry_run", default=True)
        if err is not None:
            return err
        dry_run = bool(parsed_dry)

    overwrite = False
    if "overwrite" in payload:
        parsed_overwrite, err = parse_bool_value(payload.get("overwrite"), field_name="overwrite", default=False)
        if err is not None:
            return err
        overwrite = bool(parsed_overwrite)

    merge_conferences = False
    if "merge_conferences" in payload:
        parsed_merge, err = parse_bool_value(
            payload.get("merge_conferences"), field_name="merge_conferences", default=False
        )
        if err is not None:
            return err
        merge_conferences = bool(parsed_merge)

    create_missing = True
    if "create_missing" in payload:
        parsed_create, err = parse_bool_value(payload.get("create_missing"), field_name="create_missing", default=True)
        if err is not None:
            return err
        create_missing = bool(parsed_create)

    result = sync_journals_from_builtin(
        overwrite=overwrite,
        dry_run=dry_run,
        merge_conferences=merge_conferences,
        create_missing=create_missing,
        actor=user,
        source_channel="api",
    )
    if dry_run:
        result["duplicate_groups"] = detect_duplicate_journals()
    return api_json_response({"ok": True, **result})


def _journal_merge_view(request):
    user = request.agent_user
    token = getattr(request, "agent_token", None)
    perm_err = _require_journal_staff(user, token=token)
    if perm_err is not None:
        return perm_err

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    if payload.get("target_id") is None:
        return api_error("VALIDATION_ERROR", "target_id is required.", details={"field": "target_id"})
    target_id, err = _parse_int_value(payload.get("target_id"), field_name="target_id")
    if err is not None:
        return err
    source_ids, err = _parse_int_list(payload.get("source_ids"), field_name="source_ids")
    if err is not None:
        return err
    if not source_ids:
        return api_error("VALIDATION_ERROR", "source_ids must be a non-empty list.", details={"field": "source_ids"})
    if len(source_ids) > 100:
        return api_error("VALIDATION_ERROR", "source_ids cannot exceed 100 items.", details={"field": "source_ids"})

    try:
        result = merge_journals(target_id, source_ids, actor=user, source_channel="api")
    except LookupError as exc:
        return api_error("NOT_FOUND", str(exc), status=404)
    except ValueError as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400)
    return api_json_response({"ok": True, **result})


def _journal_io_import_view(request):
    user = request.agent_user
    token = getattr(request, "agent_token", None)
    perm_err = _require_journal_staff(user, token=token)
    if perm_err is not None:
        return perm_err

    post_data, files_data, err = parse_multipart_request(request)
    if err is not None:
        return err

    uploaded = files_data.get("file") or files_data.get("ranking_file")
    if uploaded is None:
        return api_error(
            "VALIDATION_ERROR",
            "Multipart upload requires a 'file' (CSV or XLSX).",
            details={"field": "file"},
        )

    dry_run = True
    if "dry_run" in post_data and str(post_data.get("dry_run")).strip() != "":
        parsed_dry, err = parse_bool_value(post_data.get("dry_run"), field_name="dry_run", default=True)
        if err is not None:
            return err
        dry_run = bool(parsed_dry)

    overwrite = False
    if "overwrite" in post_data and str(post_data.get("overwrite")).strip() != "":
        parsed_overwrite, err = parse_bool_value(post_data.get("overwrite"), field_name="overwrite", default=False)
        if err is not None:
            return err
        overwrite = bool(parsed_overwrite)

    try:
        result = import_journals_csv_xlsx(
            uploaded,
            dry_run=dry_run,
            overwrite=overwrite,
            actor=user,
            source_channel="api",
        )
    except ValueError as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400)

    status_code = 400 if (not dry_run and result.get("errors")) else 200
    return api_json_response({"ok": not result.get("errors"), **result}, status=status_code)
