from django.db import transaction

from ...models import Material, MaterialAnnotation
from ...permissions import accessible_materials
from ...services.audit import audit_agent_api
from ..auth import (
    api_error,
    api_json_response,
    matches_expected_updated_at,
    optimistic_lock_error,
    parse_json_body,
)
from ..serializers import serialize_annotation
from ._common import _MAX_ANNOTATION_LEN, _parse_int_value, _pkg_attr


def _resolve_annotation_version(material, payload: dict):
    has_vid = "version_id" in payload and payload["version_id"] is not None
    has_vnum = "version_number" in payload and payload["version_number"] is not None
    if not has_vid and not has_vnum:
        return material.current_version, None

    ver_by_id = None
    if has_vid:
        vid, err = _parse_int_value(payload["version_id"], field_name="version_id")
        if err is not None:
            return None, err
        ver_by_id = material.versions.defer("extracted_text").filter(pk=vid).first()
        if ver_by_id is None:
            return None, api_error("NOT_FOUND", "Material version not found.", status=404)

    ver_by_num = None
    if has_vnum:
        vnum, err = _parse_int_value(payload["version_number"], field_name="version_number")
        if err is not None:
            return None, err
        ver_by_num = material.versions.defer("extracted_text").filter(version_number=vnum).first()
        if ver_by_num is None:
            return None, api_error("NOT_FOUND", "Material version not found.", status=404)

    if ver_by_id is not None and ver_by_num is not None and ver_by_id.pk != ver_by_num.pk:
        return None, api_error(
            "VALIDATION_ERROR",
            "version_id and version_number refer to different versions.",
            details={"fields": ["version_id", "version_number"]},
        )
    return ver_by_id or ver_by_num, None


def _material_annotations_list_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = _pkg_attr("accessible_materials", accessible_materials)(user, token=token).filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    raw_ver = request.GET.get("version_number") or request.GET.get("version") or request.GET.get("ann_version")
    qs = (
        material.annotations.select_related("author", "edited_by", "version")
        .defer("version__extracted_text")
        .order_by("created_at", "pk")
    )
    if raw_ver is not None and raw_ver.strip():
        vnum, err = _parse_int_value(raw_ver, field_name="version_number")
        if err is not None:
            return err
        qs = qs.filter(version_number=vnum)

    return api_json_response(
        {
            "material_id": material.pk,
            "annotations": [serialize_annotation(ann, user=user) for ann in qs],
        }
    )


def _material_annotation_create_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
    material = (
        accessible_materials_fn(user, token=token)
        .select_related("current_version")
        .defer("current_version__extracted_text")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    raw_body = payload.get("body")
    if not isinstance(raw_body, str) or not raw_body.strip():
        return api_error("VALIDATION_ERROR", "Annotation body is required.", details={"field": "body"})
    cleaned_body = raw_body.strip()
    if len(cleaned_body) > _MAX_ANNOTATION_LEN:
        return api_error(
            "VALIDATION_ERROR",
            f"Annotation body exceeds {_MAX_ANNOTATION_LEN} characters.",
            details={"field": "body", "max_length": _MAX_ANNOTATION_LEN},
        )

    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    with transaction.atomic():
        locked_material = (
            Material.objects.select_for_update(of=("self",))
            .select_related("current_version")
            .defer("current_version__extracted_text")
            .filter(pk=material_id)
            .first()
        )
        if (
            locked_material is None
            or not accessible_materials_fn(user, token=token).filter(pk=locked_material.pk).exists()
        ):
            return api_error("NOT_FOUND", "Material not found.", status=404)

        version, err = _resolve_annotation_version(locked_material, payload)
        if err is not None:
            return err

        annotation = MaterialAnnotation(
            material=locked_material,
            version=version,
            version_number=version.version_number if version else 1,
            author=user,
            body=cleaned_body,
        )
        annotation.full_clean()
        annotation.save()
        audit_fn(
            request,
            "material.annotation.create",
            locked_material,
            details={"annotation_id": annotation.pk, "version_number": annotation.version_number},
        )
    return api_json_response(serialize_annotation(annotation, user=user), status=201)


def _annotation_update_view(request, annotation_id: int):
    user = request.agent_user
    token = request.agent_token
    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    has_body = "body" in payload
    cleaned_body = None
    if has_body:
        raw_body = payload["body"]
        if not isinstance(raw_body, str) or not raw_body.strip():
            return api_error("VALIDATION_ERROR", "Annotation body cannot be empty.", details={"field": "body"})
        cleaned_body = raw_body.strip()
        if len(cleaned_body) > _MAX_ANNOTATION_LEN:
            return api_error(
                "VALIDATION_ERROR",
                f"Annotation body exceeds {_MAX_ANNOTATION_LEN} characters.",
                details={"field": "body", "max_length": _MAX_ANNOTATION_LEN},
            )

    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    with transaction.atomic():
        ann = (
            MaterialAnnotation.objects.select_for_update(of=("self",))
            .select_related("material", "material__current_version", "version", "author", "edited_by")
            .defer("material__current_version__extracted_text", "version__extracted_text")
            .filter(pk=annotation_id)
            .first()
        )
        if ann is None or not accessible_materials_fn(user, token=token).filter(pk=ann.material_id).exists():
            return api_error("NOT_FOUND", "Annotation not found.", status=404)
        if not (user.is_staff or user.is_superuser or ann.author_id == user.pk):
            return api_error(
                "PERMISSION_DENIED",
                "Only the annotation author or an administrator may edit this annotation.",
                status=403,
            )

        matched, reason = matches_expected_updated_at(payload.get("expected_updated_at"), ann.updated_at)
        if not matched:
            return optimistic_lock_error(
                payload.get("expected_updated_at"),
                ann.updated_at,
                latest_snapshot=serialize_annotation(ann, user=user),
                reason=reason,
            )

        changed = False
        if has_body:
            ann.body = cleaned_body
            changed = True

        if "version_id" in payload or "version_number" in payload:
            version, err = _resolve_annotation_version(ann.material, payload)
            if err is not None:
                return err
            if version is not None:
                ann.version = version
                ann.version_number = version.version_number
                changed = True

        if not changed:
            return api_error(
                "VALIDATION_ERROR",
                "No updatable fields provided.",
                details={"fields": ["body", "version_id", "version_number"]},
            )

        ann.edited_by = user
        ann.full_clean()
        ann.save()
        audit_fn(
            request,
            "material.annotation.edit",
            ann.material,
            details={"annotation_id": ann.pk, "version_number": ann.version_number},
        )
    return api_json_response(serialize_annotation(ann, user=user))


def _annotation_delete_view(request, annotation_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    with transaction.atomic():
        ann = (
            MaterialAnnotation.objects.select_for_update(of=("self",))
            .select_related("material", "version")
            .defer("version__extracted_text")
            .filter(pk=annotation_id)
            .first()
        )
        if ann is None or not accessible_materials_fn(user, token=token).filter(pk=ann.material_id).exists():
            return api_error("NOT_FOUND", "Annotation not found.", status=404)
        if not (user.is_staff or user.is_superuser or ann.author_id == user.pk):
            return api_error(
                "PERMISSION_DENIED",
                "Only the annotation author or an administrator may delete this annotation.",
                status=403,
            )

        ann_pk = ann.pk
        ver_num = ann.version_number
        material = ann.material
        audit_fn(
            request,
            "material.annotation.delete",
            material,
            details={"annotation_id": ann_pk, "version_number": ver_num},
        )
        ann.delete()
    return api_json_response({"deleted": True, "id": ann_pk})
