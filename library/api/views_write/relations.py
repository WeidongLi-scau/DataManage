from django.core.exceptions import ValidationError
from django.db import transaction

from ...models import MaterialRelation
from ...permissions import accessible_materials, can_manage_material
from ...services.audit import audit_agent_api
from ..auth import api_error, api_json_response, parse_json_body
from ..serializers import serialize_relation
from ._common import _parse_int_value, _pkg_attr


def _material_relations_list_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_qs = _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
    material = accessible_qs.filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    can_manage = _pkg_attr("can_manage_material", can_manage_material)(user, material, token=token)
    pairs = MaterialRelation.relation_pairs_for(material, accessible_qs)
    return api_json_response(
        {
            "material_id": material.pk,
            "relations": [
                serialize_relation(rel, target, material_id=material.pk, user=user, can_manage_source=can_manage)
                for rel, target in pairs
            ],
        }
    )


def _material_relation_create_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_qs = _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
    material = accessible_qs.filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    target_id, err = _parse_int_value(payload.get("target_material_id"), field_name="target_material_id")
    if err is not None:
        return err
    if target_id == material.pk:
        return api_error(
            "VALIDATION_ERROR",
            "Cannot relate a material to itself.",
            details={"field": "target_material_id"},
        )

    target = accessible_qs.filter(pk=target_id).first()
    if target is None:
        return api_error("NOT_FOUND", "Target material not found.", status=404)

    relation_type = payload.get("relation_type", MaterialRelation.RelationType.RELATED)
    if not isinstance(relation_type, str) or relation_type.strip() not in MaterialRelation.RelationType.values:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid relation_type.",
            details={"field": "relation_type", "allowed": list(MaterialRelation.RelationType.values)},
        )
    relation_type = relation_type.strip()

    try:
        relation, created = MaterialRelation.link(
            material,
            target,
            relation_type=relation_type,
            created_by=user,
        )
    except ValidationError as exc:
        return api_error("VALIDATION_ERROR", "; ".join(exc.messages), details={"field": "target_material_id"})

    if created:
        _pkg_attr("audit_agent_api", audit_agent_api)(
            request,
            "material.relation.create",
            material,
            details={
                "relation_id": relation.pk,
                "target_id": target.pk,
                "relation_type": relation.relation_type,
            },
        )
    can_manage = _pkg_attr("can_manage_material", can_manage_material)(user, material, token=token)
    return api_json_response(
        {
            "created": created,
            "relation": serialize_relation(
                relation,
                target,
                material_id=material.pk,
                user=user,
                can_manage_source=can_manage,
            ),
        },
        status=201 if created else 200,
    )


def _material_relation_delete_view(request, material_id: int, relation_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_qs = _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
    material = accessible_qs.filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    relation = MaterialRelation.objects.for_material(material).filter(pk=relation_id).first()
    if relation is None:
        return api_error("NOT_FOUND", "Material relation not found.", status=404)

    other_id = relation.to_material_id if relation.from_material_id == material.pk else relation.from_material_id
    if not accessible_qs.filter(pk=other_id).exists():
        return api_error("NOT_FOUND", "Material relation not found.", status=404)

    if not (
        relation.created_by_id == user.pk
        or _pkg_attr("can_manage_material", can_manage_material)(user, material, token=token)
    ):
        return api_error(
            "PERMISSION_DENIED",
            "You do not have permission to delete this relation.",
            status=403,
        )

    rel_pk = relation.pk
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    with transaction.atomic():
        audit_fn(
            request,
            "material.relation.delete",
            material,
            details={"relation_id": rel_pk, "target_id": other_id},
        )
        relation.delete()
    return api_json_response({"deleted": True, "id": rel_pk})
