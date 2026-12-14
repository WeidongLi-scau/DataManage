from ..models import RecentMaterialAccess
from ..permissions import accessible_materials
from ..views.reading_progress import (
    ReadingProgressValidationError,
    save_reading_progress_payload,
    serialize_reading_progress,
)
from .auth import agent_method_dispatch, api_error, api_json_response, parse_json_body


def _material_reading_progress_get_view(request, material_id):
    material = (
        accessible_materials(request.agent_user, token=request.agent_token)
        .select_related(None)
        .prefetch_related(None)
        .only("id", "current_version_id")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)
    entry = (
        RecentMaterialAccess.objects.filter(user=request.agent_user, material=material)
        .values("last_page", "last_scale", "last_version_id", "progress_updated_at")
        .first()
    )
    return api_json_response(serialize_reading_progress(material, entry))


def _material_reading_progress_post_view(request, material_id):
    material = (
        accessible_materials(request.agent_user, token=request.agent_token)
        .select_related("current_version")
        .defer("current_version__extracted_text")
        .prefetch_related(None)
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    try:
        result = save_reading_progress_payload(request.agent_user, material, payload)
    except ReadingProgressValidationError as exc:
        details = {"field": exc.field} if exc.field else {}
        return api_error(exc.code, exc.message, status=exc.status, details=details)

    return api_json_response(result)


material_reading_progress = agent_method_dispatch(
    {
        "GET": ("read", _material_reading_progress_get_view),
        "POST": ("write", _material_reading_progress_post_view),
    }
)
