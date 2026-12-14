from django.core.exceptions import ValidationError

from ...permissions import accessible_materials
from ...services.archives import build_archive_member_response, detect_archive_format, inspect_archive
from ...services.audit import audit_agent_api
from ...services.diff import diff_material_versions
from ...services.preview import build_zip_member_response, list_zip_entries
from ...services.validation import MAX_DB_INT32
from ..auth import api_error, api_json_response
from ._common import _parse_optional_bool, _parse_optional_int, _pkg_attr


def _material_zip_entries_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = (
        _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
        .select_related("current_version")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    version = material.current_version
    if version is None or not version.original_file:
        return api_error("VALIDATION_ERROR", "Material has no attached file.", details={"material_id": material.pk})

    fmt = _pkg_attr("detect_archive_format", detect_archive_format)(
        version.original_name or "", version.extension or ""
    )
    try:
        if fmt in (None, "zip"):
            listing = _pkg_attr("list_zip_entries", list_zip_entries)(version.original_file)
        else:
            listing = _pkg_attr("inspect_archive", inspect_archive)(
                version.original_file,
                filename=version.original_name or "",
                extension=version.extension or "",
            )
    except (ValueError, RuntimeError) as exc:
        return api_error("VALIDATION_ERROR", str(exc), details={"material_id": material.pk})
    except OSError:
        return api_error("NOT_FOUND", "Material file is unavailable.", status=404)

    return api_json_response(
        {
            "material_id": material.pk,
            "version_id": version.pk,
            "version_number": version.version_number,
            **listing,
        }
    )


def _material_zip_entry_download_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = (
        _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
        .select_related("current_version")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    version = material.current_version
    if version is None or not version.original_file:
        return api_error("VALIDATION_ERROR", "Material has no attached file.", details={"material_id": material.pk})

    raw_input_path = request.GET.get("path", "")
    if "\x00" in raw_input_path:
        return api_error(
            "VALIDATION_ERROR",
            "Archive member path must not contain null bytes.",
            details={"field": "path"},
        )
    raw_path = raw_input_path.strip()
    if not raw_path:
        return api_error("VALIDATION_ERROR", "Query parameter 'path' is required.", details={"field": "path"})

    as_download, err = _parse_optional_bool(request.GET.get("download"), field_name="download", default=True)
    if err is not None:
        return err

    fmt = _pkg_attr("detect_archive_format", detect_archive_format)(
        version.original_name or "", version.extension or ""
    )
    try:
        if fmt in (None, "zip"):
            response = _pkg_attr("build_zip_member_response", build_zip_member_response)(
                version.original_file, raw_path, download=bool(as_download)
            )
        else:
            response = _pkg_attr("build_archive_member_response", build_archive_member_response)(
                version.original_file,
                raw_path,
                filename=version.original_name or "",
                extension=version.extension or "",
                download=bool(as_download),
            )
    except FileNotFoundError:
        return api_error("NOT_FOUND", "Archive member not found.", status=404)
    except (ValueError, RuntimeError) as exc:
        return api_error("VALIDATION_ERROR", str(exc), details={"field": "path"})
    except OSError:
        return api_error("NOT_FOUND", "Material file is unavailable.", status=404)

    _pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "material.zip.member_download",
        material,
        details={"material_id": material.pk, "version_id": version.pk, "path": raw_path},
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response.setdefault("Content-Security-Policy", "default-src 'none'; sandbox; object-src 'none'; base-uri 'none'")
    return response


def _material_diff_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = (
        _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
        .select_related("current_version")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    versions = list(material.versions.defer("extracted_text").order_by("version_number", "pk"))
    by_num = {v.version_number: v for v in versions}
    by_pk = {v.pk: v for v in versions}

    v1_num, err = _parse_optional_int(request, "v1", min_value=1, max_value=MAX_DB_INT32)
    if err is not None:
        return err
    v2_num, err = _parse_optional_int(request, "v2", min_value=1, max_value=MAX_DB_INT32)
    if err is not None:
        return err
    context_lines, err = _parse_optional_int(request, "context", min_value=0, max_value=20)
    if err is not None:
        return err
    if context_lines is None:
        context_lines = 3

    if v1_num is None and v2_num is None:
        if len(versions) < 2:
            return api_error(
                "VALIDATION_ERROR",
                "At least two versions are required to diff, or pass v1 and v2.",
                details={"material_id": material.pk},
            )
        left_version = versions[-2]
        right_version = versions[-1]
    elif v1_num is None or v2_num is None:
        return api_error(
            "VALIDATION_ERROR",
            "Both v1 and v2 version numbers must be provided together.",
            details={"fields": ["v1", "v2"]},
        )
    else:
        left_version = by_num.get(v1_num)
        if left_version is None:
            left_version = by_pk.get(v1_num)
        right_version = by_num.get(v2_num)
        if right_version is None:
            right_version = by_pk.get(v2_num)
        if left_version is None or right_version is None:
            return api_error("NOT_FOUND", "Requested material version not found.", status=404)

    try:
        diff_payload = _pkg_attr("diff_material_versions", diff_material_versions)(
            material, left_version, right_version, context_lines=context_lines
        )
    except ValidationError as exc:
        return api_error("VALIDATION_ERROR", "; ".join(exc.messages), status=400)
    except OSError:
        return api_error("NOT_FOUND", "One or more version files are unavailable.", status=404)

    return api_json_response({"material_id": material.pk, **diff_payload})


__all__ = [
    "_material_diff_view",
    "_material_zip_entries_view",
    "_material_zip_entry_download_view",
]
