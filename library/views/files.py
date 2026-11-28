import logging
from pathlib import Path
import struct
import zlib

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import content_disposition_header
from django.views.decorators.cache import never_cache
from PIL import Image

from ..permissions import accessible_materials
from ._helpers import _audit, _call_audit, _compat

logger = logging.getLogger(__name__)


def _preview_asset(version):
    if not version or not version.original_file:
        raise Http404
    extension = version.extension.lower()
    if extension == ".pdf":
        file_field = version.original_file
        filename = version.original_name
    elif extension == ".docx" and version.preview_file:
        file_field = version.preview_file
        filename = f"{Path(version.original_name).stem}.pdf"
    elif extension == ".png":
        file_field = version.original_file
        filename = version.original_name
    else:
        raise Http404

    with file_field.open("rb") as source:
        signature = source.read(8)
        source.seek(0)
        if extension == ".png":
            if signature != b"\x89PNG\r\n\x1a\n":
                raise Http404
            try:
                with Image.open(source) as image:
                    image.verify()
            except (
                OSError,
                ValueError,
                SyntaxError,
                EOFError,
                zlib.error,
                struct.error,
                Image.DecompressionBombError,
            ) as exc:
                raise Http404 from exc
            return file_field, filename, "image/png"
        if not signature.startswith(b"%PDF-"):
            raise Http404
    return file_field, filename, "application/pdf"


_ORIG_PREVIEW_ASSET = _preview_asset


@login_required
def download_material(request, material_id, version_id=None):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    version = get_object_or_404(material.versions, pk=version_id) if version_id else material.current_version
    if not version or not version.original_file:
        raise Http404
    try:
        file_handle = version.original_file.open("rb")
    except OSError:
        logger.warning("Missing or unreadable file for material %s version %s", material.pk, version.pk, exc_info=True)
        messages.error(request, "原文件暂时无法读取，请联系管理员检查存储。")
        return redirect("material_detail", material_id=material.pk)
    _call_audit(_audit, request, "material.download", material, version=version.version_number)
    response = FileResponse(
        file_handle,
        as_attachment=True,
        filename=version.original_name,
        content_type="application/octet-stream",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@never_cache
def preview_material(request, material_id, version_id=None):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    version = get_object_or_404(material.versions, pk=version_id) if version_id else material.current_version
    try:
        file_field, filename, content_type = _compat(
            "_preview_asset", _preview_asset, _ORIG_PREVIEW_ASSET, "library.views"
        )(version)
    except (Http404, OSError, ValueError):
        messages.info(request, "该文件类型暂不支持在线预览，请下载查看。")
        return redirect("material_detail", material_id=material.pk)
    _call_audit(_audit, request, "material.preview", material, version=version.version_number)
    return render(
        request,
        "library/preview.html",
        {
            "material": material,
            "preview_name": filename,
            "preview_type": content_type,
            "preview_url": (
                reverse("version_preview_content", args=[material.pk, version.pk])
                if version_id
                else reverse("preview_content", args=[material.pk])
            ),
            "preview_version": version,
            "download_url": (
                reverse("version_download", args=[material.pk, version.pk])
                if version_id
                else reverse("download_material", args=[material.pk])
            ),
        },
    )


@login_required
def preview_content(request, material_id, version_id=None):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    version = get_object_or_404(material.versions, pk=version_id) if version_id else material.current_version
    try:
        file_field, filename, content_type = _compat(
            "_preview_asset", _preview_asset, _ORIG_PREVIEW_ASSET, "library.views"
        )(version)
    except (Http404, OSError, ValueError) as exc:
        raise Http404 from exc
    _call_audit(_audit, request, "material.preview.content", material, version=version.version_number)
    response = FileResponse(file_field.open("rb"), content_type=content_type)
    response["Content-Disposition"] = content_disposition_header(False, filename)
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    response["Content-Security-Policy"] = (
        "default-src 'none'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'"
    )
    return response
