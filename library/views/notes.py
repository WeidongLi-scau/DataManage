from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from ..permissions import accessible_collections, accessible_materials
from ..services.exports import build_collection_notes_markdown, build_material_notes_markdown


@login_required
@never_cache
@require_GET
def material_export_notes(request, material_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    markdown = build_material_notes_markdown(material, request.user)
    resp = HttpResponse(markdown, content_type="text/markdown; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="material-{material.pk}-notes.md"'
    resp["Cache-Control"] = "private, no-store"
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


@login_required
@never_cache
@require_GET
def collection_export_notes(request, collection_id):
    collection = get_object_or_404(accessible_collections(request.user), pk=collection_id)
    markdown = build_collection_notes_markdown(collection, request.user)
    resp = HttpResponse(markdown, content_type="text/markdown; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="collection-{collection.pk}-notes.md"'
    resp["Cache-Control"] = "private, no-store"
    resp["X-Content-Type-Options"] = "nosniff"
    return resp
