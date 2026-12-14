from urllib.parse import urlencode

from django.db import IntegrityError, transaction

from ...models import SavedFilter
from ...services.audit import audit_agent_api
from ...views.workspace import VALID_SAVED_FILTER_SCOPES, parse_saved_filter_scope, sanitize_filter_query
from ..auth import (
    api_error,
    api_json_response,
    matches_expected_updated_at,
    optimistic_lock_error,
    parse_json_body,
)
from ..serializers import serialize_saved_filter
from ._common import _pkg_attr


def _extract_filter_query(payload: dict):
    if "query_string" in payload:
        raw_qs = payload["query_string"]
        if not isinstance(raw_qs, str):
            return (
                None,
                None,
                api_error(
                    "VALIDATION_ERROR",
                    "query_string must be a string.",
                    details={"field": "query_string"},
                ),
            )
        clean_qs, clean_params = sanitize_filter_query(raw_qs)
    elif "query_params" in payload:
        raw_params = payload["query_params"]
        if not isinstance(raw_params, dict):
            return (
                None,
                None,
                api_error(
                    "VALIDATION_ERROR",
                    "query_params must be an object.",
                    details={"field": "query_params"},
                ),
            )
        encoded = urlencode({str(k): str(v) for k, v in raw_params.items() if v is not None and str(v).strip() != ""})
        clean_qs, clean_params = sanitize_filter_query(encoded)
    else:
        return (
            None,
            None,
            api_error(
                "VALIDATION_ERROR",
                "Provide query_string or query_params.",
                details={"fields": ["query_string", "query_params"]},
            ),
        )

    if not clean_qs:
        return (
            None,
            None,
            api_error(
                "VALIDATION_ERROR",
                "Filter query contains no valid filter parameters.",
                details={"field": "query_string"},
            ),
        )
    return clean_qs, clean_params, None


def _saved_filter_create_view(request):
    user = request.agent_user
    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    raw_name = payload.get("name")
    if not isinstance(raw_name, str) or not " ".join(raw_name.split()):
        return api_error("VALIDATION_ERROR", "Saved filter name is required.", details={"field": "name"})
    collapsed = " ".join(raw_name.split())
    if len(collapsed) > 80:
        return api_error(
            "VALIDATION_ERROR",
            "Saved filter name exceeds 80 characters.",
            details={"field": "name", "max_length": 80},
        )

    if "scope" in payload:
        raw_scope = payload.get("scope")
        if raw_scope is None or raw_scope == "":
            scope = SavedFilter.Scope.HOME
        else:
            scope = parse_saved_filter_scope(raw_scope, default=None)
    else:
        scope = SavedFilter.Scope.HOME
    if scope is None:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid scope (expected home or publications).",
            details={"field": "scope", "allowed_values": sorted(VALID_SAVED_FILTER_SCOPES)},
        )

    clean_qs, clean_params, err = _extract_filter_query(payload)
    if err is not None:
        return err

    if SavedFilter.objects.filter(user=user, scope=scope, name=collapsed).exists():
        return api_error(
            "VALIDATION_ERROR",
            "A saved filter with this name already exists.",
            details={"field": "name"},
        )

    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    try:
        with transaction.atomic():
            sf = SavedFilter.objects.create(
                user=user,
                scope=scope,
                name=collapsed,
                query_string=clean_qs,
                query_params=clean_params,
            )
            audit_fn(request, "saved_filter.create", sf, details={"name": sf.name, "scope": sf.scope})
    except IntegrityError:
        return api_error(
            "VALIDATION_ERROR",
            "A saved filter with this name already exists.",
            details={"field": "name"},
        )

    return api_json_response(serialize_saved_filter(sf), status=201)


def _saved_filter_update_view(request, filter_id: int):
    user = request.agent_user
    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    has_name = "name" in payload
    collapsed = None
    if has_name:
        raw_name = payload["name"]
        if not isinstance(raw_name, str) or not " ".join(raw_name.split()):
            return api_error("VALIDATION_ERROR", "Saved filter name cannot be empty.", details={"field": "name"})
        collapsed = " ".join(raw_name.split())
        if len(collapsed) > 80:
            return api_error(
                "VALIDATION_ERROR",
                "Saved filter name exceeds 80 characters.",
                details={"field": "name", "max_length": 80},
            )

    has_query = "query_string" in payload or "query_params" in payload
    clean_qs = None
    clean_params = None
    if has_query:
        clean_qs, clean_params, err = _extract_filter_query(payload)
        if err is not None:
            return err

    has_scope = "scope" in payload
    new_scope = None
    if has_scope:
        new_scope = parse_saved_filter_scope(payload.get("scope"), default=None)
        if new_scope is None:
            return api_error(
                "VALIDATION_ERROR",
                "Invalid scope (expected home or publications).",
                details={"field": "scope", "allowed_values": sorted(VALID_SAVED_FILTER_SCOPES)},
            )

    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    try:
        with transaction.atomic():
            sf = SavedFilter.objects.select_for_update().filter(pk=filter_id, user=user).first()
            if sf is None:
                return api_error("NOT_FOUND", "Saved filter not found.", status=404)

            matched, reason = matches_expected_updated_at(payload.get("expected_updated_at"), sf.updated_at)
            if not matched:
                return optimistic_lock_error(
                    payload.get("expected_updated_at"),
                    sf.updated_at,
                    latest_snapshot=serialize_saved_filter(sf),
                    reason=reason,
                )

            target_scope = new_scope if has_scope else sf.scope
            target_name = collapsed if has_name else sf.name
            update_fields = ["updated_at"]
            if has_scope and new_scope != sf.scope:
                sf.scope = new_scope
                update_fields.append("scope")
            if has_name:
                sf.name = collapsed
                update_fields.append("name")
            if (has_name or has_scope) and SavedFilter.objects.filter(
                user=user, scope=target_scope, name=target_name
            ).exclude(pk=sf.pk).exists():
                return api_error(
                    "VALIDATION_ERROR",
                    "A saved filter with this name already exists.",
                    details={"field": "name"},
                )

            if has_query:
                sf.query_string = clean_qs
                sf.query_params = clean_params
                update_fields.extend(["query_string", "query_params"])

            if len(update_fields) == 1 and not has_scope:
                return api_error(
                    "VALIDATION_ERROR",
                    "No updatable fields provided.",
                    details={"fields": ["name", "scope", "query_string", "query_params"]},
                )

            sf.save(update_fields=update_fields)
            audit_fn(request, "saved_filter.update", sf, details={"name": sf.name, "scope": sf.scope})
    except IntegrityError:
        return api_error(
            "VALIDATION_ERROR",
            "A saved filter with this name already exists.",
            details={"field": "name"},
        )
    return api_json_response(serialize_saved_filter(sf))


def _saved_filter_delete_view(request, filter_id: int):
    user = request.agent_user
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    with transaction.atomic():
        sf = SavedFilter.objects.select_for_update().filter(pk=filter_id, user=user).first()
        if sf is None:
            return api_error("NOT_FOUND", "Saved filter not found.", status=404)

        sf_pk = sf.pk
        sf_name = sf.name
        audit_fn(request, "saved_filter.delete", sf, details={"name": sf_name})
        sf.delete()
    return api_json_response({"deleted": True, "id": sf_pk})
