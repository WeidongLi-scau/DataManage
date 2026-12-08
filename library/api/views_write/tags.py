from ...permissions import accessible_groups
from ...services.audit import audit_agent_api
from ...services.material_ops import (
    BulkOrganizeNotFoundError,
    BulkOrganizePermissionError,
    BulkOrganizeValidationError,
    rename_or_merge_tag,
)
from ...services.material_query import accessible_tag_counts
from ...views._helpers import _call_enqueue_index_materials
from ..auth import api_error, api_json_response, parse_json_body
from ._common import _parse_int_value, _pkg_attr


def _tags_list_view(request):
    user = request.agent_user
    token = request.agent_token

    query = (request.GET.get("q") or request.GET.get("query") or "").strip()
    limit = 50
    raw_limit = request.GET.get("limit")
    if raw_limit is not None and str(raw_limit).strip():
        parsed_limit, err = _parse_int_value(raw_limit, field_name="limit")
        if err is not None:
            return err
        if parsed_limit < 1 or parsed_limit > 200:
            return api_error(
                "VALIDATION_ERROR",
                "limit must be between 1 and 200.",
                details={"field": "limit", "min": 1, "max": 200},
            )
        limit = parsed_limit

    group_pk = None
    raw_group = request.GET.get("group") or request.GET.get("group_id")
    if raw_group is not None and str(raw_group).strip():
        group_pk, err = _parse_int_value(raw_group, field_name="group_id")
        if err is not None:
            return err
        if not _pkg_attr("accessible_groups", accessible_groups)(user, token=token).filter(pk=group_pk).exists():
            return api_error("NOT_FOUND", "Project group not found.", status=404)

    items = accessible_tag_counts(
        user,
        query=query,
        limit=limit,
        group_pk=group_pk,
        token=token,
    )
    return api_json_response({"items": items})


def _tags_merge_view(request):
    user = request.agent_user
    token = request.agent_token
    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    source = payload.get("source")
    if source is None:
        source = payload.get("source_tag")
    target_name = payload.get("target_name")
    if target_name is None:
        target_name = payload.get("target")

    if source is None or (isinstance(source, str) and not source.strip()):
        return api_error("VALIDATION_ERROR", "source tag is required.", details={"field": "source"})
    if not isinstance(target_name, str) or not target_name.strip():
        return api_error("VALIDATION_ERROR", "target_name is required.", details={"field": "target_name"})

    try:
        result = rename_or_merge_tag(
            user,
            source,
            target_name,
            token=token,
            enqueue_index_fn=_pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials),
        )
    except BulkOrganizePermissionError as exc:
        return api_error("PERMISSION_DENIED", str(exc), status=403)
    except BulkOrganizeNotFoundError as exc:
        return api_error("NOT_FOUND", str(exc), status=404)
    except BulkOrganizeValidationError as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400)

    _pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "tag.merge",
        details=result,
    )
    return api_json_response(result)
