from django.http import HttpResponse

from ..permissions import accessible_collections, accessible_materials
from ..services.exports import build_collection_notes_markdown, build_material_notes_markdown
from ..services.validation import strip_nul
from .auth import agent_method_dispatch, api_error, api_json_response

_ALLOWED_NOTES_FORMATS = frozenset({"json", "md", "markdown"})


def _resolve_notes_format(request) -> tuple[str | None, HttpResponse | None]:
    raw_fmt = strip_nul(request.GET.get("format") or "").strip().lower()
    if raw_fmt:
        if raw_fmt not in _ALLOWED_NOTES_FORMATS:
            return None, api_error(
                "VALIDATION_ERROR",
                f"Unsupported format: {raw_fmt!r}.",
                details={"field": "format", "allowed_formats": ["json", "markdown", "md"]},
            )
        return ("markdown" if raw_fmt in {"md", "markdown"} else "json"), None
    accept = (request.headers.get("Accept") or "").lower()
    if "text/markdown" in accept:
        return "markdown", None
    return "json", None


def _markdown_response(markdown: str, *, filename: str) -> HttpResponse:
    resp = HttpResponse(markdown, content_type="text/markdown; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="{filename}"'
    resp["Cache-Control"] = "private, no-store"
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


def _material_notes_get_view(request, material_id):
    fmt, err = _resolve_notes_format(request)
    if err is not None:
        return err
    material = accessible_materials(request.agent_user, token=request.agent_token).filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)
    markdown = build_material_notes_markdown(material, request.agent_user, token=request.agent_token)
    if fmt == "markdown":
        return _markdown_response(markdown, filename=f"material-{material.pk}-notes.md")
    return api_json_response({"material_id": material.pk, "title": material.title, "markdown": markdown})


def _collection_notes_get_view(request, collection_id):
    fmt, err = _resolve_notes_format(request)
    if err is not None:
        return err
    collection = accessible_collections(request.agent_user, token=request.agent_token).filter(pk=collection_id).first()
    if collection is None:
        return api_error("NOT_FOUND", "Collection not found.", status=404)
    markdown = build_collection_notes_markdown(collection, request.agent_user, token=request.agent_token)
    if fmt == "markdown":
        return _markdown_response(markdown, filename=f"collection-{collection.pk}-notes.md")
    return api_json_response({"collection_id": collection.pk, "name": collection.name, "markdown": markdown})


material_notes = agent_method_dispatch({"GET": ("read", _material_notes_get_view)})
collection_notes = agent_method_dispatch({"GET": ("read", _collection_notes_get_view)})
