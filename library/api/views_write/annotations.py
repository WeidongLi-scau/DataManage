from django.db import transaction
from django.utils import timezone

from ...models import Material, MaterialAnnotation
from ...permissions import (
    accessible_materials,
    can_annotate_material,
    can_edit_material,
    is_restricted_security_role,
    is_unrestricted_staff,
)
from ...services.audit import audit_agent_api
from ..auth import (
    agent_method_dispatch,
    api_error,
    api_json_response,
    matches_expected_updated_at,
    optimistic_lock_error,
    parse_bool_value,
    parse_json_body,
)
from ..serializers import iso_dt, serialize_annotation, serialize_user_summary
from ._common import _MAX_ANNOTATION_LEN, _parse_int_value, _pkg_attr

_MAX_LOCATION_HINT_LEN = 120


def _serialize_annotation_payload(ann: MaterialAnnotation, *, user, token=None) -> dict:
    data = serialize_annotation(ann, user=user, token=token)
    data["parent_id"] = ann.parent_id
    data["location_hint"] = ann.location_hint or ""
    data["is_resolved"] = bool(ann.is_resolved)
    data["resolved_by"] = serialize_user_summary(ann.resolved_by) if ann.resolved_by_id else None
    data["resolved_at"] = iso_dt(ann.resolved_at)
    return data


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
        material.annotations.select_related("author", "edited_by", "resolved_by", "version")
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
            "annotations": [_serialize_annotation_payload(ann, user=user, token=token) for ann in qs],
        }
    )


def _material_annotation_create_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
    material = (
        accessible_materials_fn(user, token=token)
        .select_related("current_version")
        .prefetch_related("groups")
        .defer("current_version__extracted_text")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)
    if not can_annotate_material(user, material, token=token):
        return api_error(
            "PERMISSION_DENIED",
            "You do not have permission to annotate this material.",
            status=403,
        )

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

    location_hint = ""
    if "location_hint" in payload and payload["location_hint"] is not None:
        if not isinstance(payload["location_hint"], str):
            return api_error(
                "VALIDATION_ERROR",
                "location_hint must be a string.",
                details={"field": "location_hint"},
            )
        location_hint = payload["location_hint"].strip()
        if len(location_hint) > _MAX_LOCATION_HINT_LEN:
            return api_error(
                "VALIDATION_ERROR",
                f"location_hint exceeds {_MAX_LOCATION_HINT_LEN} characters.",
                details={"field": "location_hint", "max_length": _MAX_LOCATION_HINT_LEN},
            )

    parent_id = None
    if "parent_id" in payload and payload["parent_id"] is not None:
        parent_id, err = _parse_int_value(payload["parent_id"], field_name="parent_id")
        if err is not None:
            return err

    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    with transaction.atomic():
        locked_material = (
            Material.objects.select_for_update(of=("self",))
            .select_related("current_version")
            .prefetch_related("groups")
            .defer("current_version__extracted_text")
            .filter(pk=material_id)
            .first()
        )
        if (
            locked_material is None
            or not accessible_materials_fn(user, token=token).filter(pk=locked_material.pk).exists()
        ):
            return api_error("NOT_FOUND", "Material not found.", status=404)

        parent_ann = None
        if parent_id is not None:
            parent_ann = locked_material.annotations.filter(pk=parent_id).first()
            if parent_ann is None:
                return api_error("NOT_FOUND", "Parent annotation not found.", status=404)
            if parent_ann.parent_id is not None:
                return api_error(
                    "VALIDATION_ERROR",
                    "Threaded annotation replies cannot be nested more than one level deep.",
                    details={"field": "parent_id", "max_depth": 1},
                )

        version, err = _resolve_annotation_version(locked_material, payload)
        if err is not None:
            return err

        annotation = MaterialAnnotation(
            material=locked_material,
            version=version,
            version_number=version.version_number if version else 1,
            parent=parent_ann,
            location_hint=location_hint,
            author=user,
            body=cleaned_body,
        )
        annotation.full_clean()
        annotation.save()
        audit_fn(
            request,
            "material.annotation.create",
            locked_material,
            details={
                "annotation_id": annotation.pk,
                "version_number": annotation.version_number,
                "parent_id": annotation.parent_id,
            },
        )
    return api_json_response(_serialize_annotation_payload(annotation, user=user, token=token), status=201)


def _annotation_update_view(request, annotation_id: int):
    user = request.agent_user
    token = getattr(request, "agent_token", None)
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
            .select_related("material", "material__current_version", "version", "author", "edited_by", "resolved_by")
            .defer("material__current_version__extracted_text", "version__extracted_text")
            .filter(pk=annotation_id)
            .first()
        )
        if ann is None or not accessible_materials_fn(user, token=token).filter(pk=ann.material_id).exists():
            return api_error("NOT_FOUND", "Annotation not found.", status=404)
        if is_restricted_security_role(user) or not (
            is_unrestricted_staff(user, token=token) or ann.author_id == user.pk
        ):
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
                latest_snapshot=_serialize_annotation_payload(ann, user=user, token=token),
                reason=reason,
            )

        changed = False
        if has_body:
            ann.body = cleaned_body
            changed = True

        if "location_hint" in payload:
            raw_hint = payload.get("location_hint")
            if raw_hint is None:
                cleaned_hint = ""
            elif not isinstance(raw_hint, str):
                return api_error(
                    "VALIDATION_ERROR",
                    "location_hint must be a string.",
                    details={"field": "location_hint"},
                )
            else:
                cleaned_hint = raw_hint.strip()
                if len(cleaned_hint) > _MAX_LOCATION_HINT_LEN:
                    return api_error(
                        "VALIDATION_ERROR",
                        f"location_hint exceeds {_MAX_LOCATION_HINT_LEN} characters.",
                        details={"field": "location_hint", "max_length": _MAX_LOCATION_HINT_LEN},
                    )
            ann.location_hint = cleaned_hint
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
                details={"fields": ["body", "location_hint", "version_id", "version_number"]},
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
    return api_json_response(_serialize_annotation_payload(ann, user=user, token=token))


def _annotation_delete_view(request, annotation_id: int):
    user = request.agent_user
    token = getattr(request, "agent_token", None)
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
        if is_restricted_security_role(user) or not (
            is_unrestricted_staff(user, token=token) or ann.author_id == user.pk
        ):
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


def _annotation_resolve_view(request, annotation_id: int, material_id: int | None = None):
    user = request.agent_user
    token = request.agent_token
    payload = {}
    if request.body:
        payload, err = parse_json_body(request, required=False)
        if err is not None:
            return err

    is_resolved, err = parse_bool_value(payload.get("is_resolved"), field_name="is_resolved", default=True)
    if err is not None:
        return err

    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    with transaction.atomic():
        qs = (
            MaterialAnnotation.objects.select_for_update(of=("self",))
            .select_related(
                "material",
                "material__folder",
                "material__folder__group",
                "material__current_version",
                "version",
                "author",
                "edited_by",
                "resolved_by",
            )
            .prefetch_related("material__groups")
            .defer("material__current_version__extracted_text", "version__extracted_text")
        )
        ann = qs.filter(pk=annotation_id).first()
        if (
            ann is None
            or (material_id is not None and ann.material_id != material_id)
            or not accessible_materials_fn(user, token=token).filter(pk=ann.material_id).exists()
        ):
            return api_error("NOT_FOUND", "Annotation not found.", status=404)

        if not (ann.author_id == user.pk or can_edit_material(user, ann.material, token=token)):
            return api_error(
                "PERMISSION_DENIED",
                "Only the annotation author, an editor, or a group manager may resolve this annotation.",
                status=403,
            )

        if "expected_updated_at" in payload and payload["expected_updated_at"] is not None:
            matched, reason = matches_expected_updated_at(payload.get("expected_updated_at"), ann.updated_at)
            if not matched:
                return optimistic_lock_error(
                    payload.get("expected_updated_at"),
                    ann.updated_at,
                    latest_snapshot=_serialize_annotation_payload(ann, user=user, token=token),
                    reason=reason,
                )

        ann.is_resolved = bool(is_resolved)
        if ann.is_resolved:
            ann.resolved_by = user
            ann.resolved_at = timezone.now()
        else:
            ann.resolved_by = None
            ann.resolved_at = None
        ann.save(update_fields=["is_resolved", "resolved_by", "resolved_at", "updated_at"])
        audit_fn(
            request,
            "material.annotation.resolve" if ann.is_resolved else "material.annotation.reopen",
            ann.material,
            details={"annotation_id": ann.pk, "is_resolved": ann.is_resolved},
        )
    return api_json_response(_serialize_annotation_payload(ann, user=user, token=token))


annotation_resolve = agent_method_dispatch({"POST": ("write", _annotation_resolve_view)})
