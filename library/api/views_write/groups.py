from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q

from ...models import ArchiveGroup, FolderTemplate, GroupMembership
from ...permissions import (
    ROLE_CONTRIBUTOR,
    ROLE_EDITOR,
    ROLE_MANAGER,
    ROLE_VIEWER,
    accessible_groups,
    can_apply_folder_template,
    can_manage_group_membership,
    can_transfer_group_ownership,
    is_unrestricted_staff,
)
from ...services.audit import audit_agent_api
from ...services.folders import (
    MAX_FOLDER_DEPTH,
    backfill_missing_template_folders,
    clean_name,
    folder_path,
    preview_folder_template_application,
    visible_folders,
)
from ...services.folders import apply_folder_template as apply_folder_template_service
from ...services.material_ops import (
    BulkOrganizeNotFoundError,
    BulkOrganizePermissionError,
    BulkOrganizeValidationError,
    batch_transfer_material_ownership,
    manage_group_membership,
)
from ...views._helpers import _call_enqueue_index_materials
from ..auth import api_error, api_json_response, parse_bool_value, parse_json_body
from ..serializers import serialize_folder
from ._common import _MAX_BATCH_ITEMS, _parse_int_list, _parse_int_value, _pkg_attr

VALID_GROUP_ROLES = {ROLE_VIEWER, ROLE_CONTRIBUTOR, ROLE_EDITOR, ROLE_MANAGER}


def _resolve_target_user(payload: dict, *, id_key: str = "user_id", name_key: str = "username"):
    user_model = get_user_model()
    raw_id = payload.get(id_key)
    raw_name = payload.get(name_key)
    if raw_id is not None and raw_name is not None:
        return None, api_error(
            "VALIDATION_ERROR",
            f"Provide either '{id_key}' or '{name_key}', not both.",
            details={"fields": [id_key, name_key]},
        )
    if raw_id is not None:
        uid, err = _parse_int_value(raw_id, field_name=id_key)
        if err is not None:
            return None, err
        target = user_model.objects.filter(pk=uid).first()
        if target is None:
            return None, api_error("NOT_FOUND", "Target user not found.", status=404)
        return target, None
    if isinstance(raw_name, str) and raw_name.strip():
        target = user_model.objects.filter(username=raw_name.strip()).first()
        if target is None:
            return None, api_error("NOT_FOUND", "Target user not found.", status=404)
        return target, None
    return None, api_error(
        "VALIDATION_ERROR",
        f"'{id_key}' or '{name_key}' is required.",
        details={"fields": [id_key, name_key]},
    )


def _serialize_membership_row(membership: GroupMembership) -> dict:
    return {
        "user_id": membership.user_id,
        "username": membership.user.username,
        "group_id": membership.group_id,
        "role": membership.role,
        "updated_at": membership.updated_at.isoformat() if membership.updated_at else None,
    }


def _serialize_folder_template(template: FolderTemplate) -> dict:
    return {
        "id": template.pk,
        "name": template.name,
        "description": template.description or "",
        "group_id": template.group_id,
        "structure_json": template.structure_json,
        "created_by_id": template.created_by_id,
        "created_at": template.created_at.isoformat() if template.created_at else None,
    }


def _validate_template_nodes(nodes, *, clean_name_fn, depth: int = 1):
    if not isinstance(nodes, list):
        raise ValidationError("structure_json entries must be a list.")
    if depth > MAX_FOLDER_DEPTH:
        raise ValidationError(f"Template folder depth exceeds {MAX_FOLDER_DEPTH}.")
    normalized = []
    seen_names: set[str] = set()
    for node in nodes:
        if isinstance(node, str):
            raw_name = node
            raw_desc = ""
            raw_children = []
        elif isinstance(node, dict):
            raw_name = node.get("name")
            if not isinstance(raw_name, str):
                raise ValidationError("Template node 'name' must be a string.")
            raw_desc = node.get("description") or ""
            if not isinstance(raw_desc, str):
                raise ValidationError("Template node 'description' must be a string.")
            raw_children = node.get("children") or []
        else:
            raise ValidationError("Template node must be a string or object.")

        cleaned = clean_name_fn(raw_name)
        key = " ".join(cleaned.split()).casefold()
        if key in seen_names:
            raise ValidationError(f"Duplicate sibling folder name in template: {cleaned}")
        seen_names.add(key)

        desc = raw_desc.strip()[:500]
        children = _validate_template_nodes(raw_children, clean_name_fn=clean_name_fn, depth=depth + 1)
        entry = {"name": cleaned}
        if desc:
            entry["description"] = desc
        if children:
            entry["children"] = children
        normalized.append(entry)
    return normalized


def _project_memberships_list_view(request, group_id: int):
    user = request.agent_user
    token = request.agent_token
    group = _pkg_attr("accessible_groups", accessible_groups)(user, token=token).filter(pk=group_id).first()
    if group is None:
        return api_error("NOT_FOUND", "Project group not found.", status=404)
    if not can_manage_group_membership(user, group, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to view group memberships.", status=403)

    rows = list(GroupMembership.objects.filter(group=group).select_related("user").order_by("user__username", "pk"))
    items = [_serialize_membership_row(row) for row in rows]
    seen_user_ids = {row.user_id for row in rows}

    # Include legacy M2M members/managers not yet materialized into GroupMembership rows
    for mgr in group.managers.order_by("username", "pk"):
        if mgr.pk not in seen_user_ids:
            seen_user_ids.add(mgr.pk)
            items.append(
                {
                    "user_id": mgr.pk,
                    "username": mgr.username,
                    "group_id": group.pk,
                    "role": ROLE_MANAGER,
                    "updated_at": None,
                }
            )
    for mem in group.members.order_by("username", "pk"):
        if mem.pk not in seen_user_ids:
            seen_user_ids.add(mem.pk)
            items.append(
                {
                    "user_id": mem.pk,
                    "username": mem.username,
                    "group_id": group.pk,
                    "role": ROLE_CONTRIBUTOR,
                    "updated_at": None,
                }
            )

    return api_json_response(
        {
            "group_id": group.pk,
            "allow_public_write": bool(group.allow_public_write),
            "items": items,
        }
    )


def _project_membership_upsert_view(request, group_id: int):
    user = request.agent_user
    token = request.agent_token
    group = _pkg_attr("accessible_groups", accessible_groups)(user, token=token).filter(pk=group_id).first()
    if group is None:
        return api_error("NOT_FOUND", "Project group not found.", status=404)
    if not can_manage_group_membership(user, group, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to manage group memberships.", status=403)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    target_user, err = _resolve_target_user(payload)
    if err is not None:
        return err

    raw_role = payload.get("role")
    if not isinstance(raw_role, str) or raw_role.strip().lower() not in VALID_GROUP_ROLES:
        return api_error(
            "VALIDATION_ERROR",
            "role must be one of viewer, contributor, editor, manager.",
            details={"field": "role", "allowed_values": sorted(VALID_GROUP_ROLES)},
        )
    role = raw_role.strip().lower()

    try:
        result = manage_group_membership(user, group, target_user, role, token=token)
    except BulkOrganizePermissionError as exc:
        return api_error("PERMISSION_DENIED", str(exc), status=403)
    except BulkOrganizeNotFoundError as exc:
        return api_error("NOT_FOUND", str(exc), status=404)
    except BulkOrganizeValidationError as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400)

    _pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "group.membership.upsert",
        group,
        details=result,
    )
    return api_json_response(result)


def _project_membership_remove(request, group_id: int, target_user_id: int | None = None):
    user = request.agent_user
    token = request.agent_token
    group = _pkg_attr("accessible_groups", accessible_groups)(user, token=token).filter(pk=group_id).first()
    if group is None:
        return api_error("NOT_FOUND", "Project group not found.", status=404)
    if not can_manage_group_membership(user, group, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to manage group memberships.", status=403)

    user_model = get_user_model()
    if target_user_id is not None:
        target_user = user_model.objects.filter(pk=target_user_id).first()
        if target_user is None:
            return api_error("NOT_FOUND", "Target user not found.", status=404)
    else:
        payload = {}
        if request.body:
            payload, err = parse_json_body(request, required=False)
            if err is not None:
                return err
        if not payload and ("user_id" in request.GET or "username" in request.GET):
            payload = {
                "user_id": request.GET.get("user_id"),
                "username": request.GET.get("username"),
            }
        target_user, err = _resolve_target_user(payload)
        if err is not None:
            return err

    try:
        result = manage_group_membership(user, group, target_user, None, token=token)
    except BulkOrganizePermissionError as exc:
        return api_error("PERMISSION_DENIED", str(exc), status=403)
    except BulkOrganizeNotFoundError as exc:
        return api_error("NOT_FOUND", str(exc), status=404)
    except BulkOrganizeValidationError as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400)

    _pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "group.membership.remove",
        group,
        details=result,
    )
    return api_json_response(result)


def _project_membership_delete_view(request, group_id: int):
    return _project_membership_remove(request, group_id, target_user_id=None)


def _project_membership_detail_patch_view(request, group_id: int, user_id: int):
    user = request.agent_user
    token = request.agent_token
    group = _pkg_attr("accessible_groups", accessible_groups)(user, token=token).filter(pk=group_id).first()
    if group is None:
        return api_error("NOT_FOUND", "Project group not found.", status=404)
    if not can_manage_group_membership(user, group, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to manage group memberships.", status=403)

    target_user = get_user_model().objects.filter(pk=user_id).first()
    if target_user is None:
        return api_error("NOT_FOUND", "Target user not found.", status=404)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    raw_role = payload.get("role")
    if not isinstance(raw_role, str) or raw_role.strip().lower() not in VALID_GROUP_ROLES:
        return api_error(
            "VALIDATION_ERROR",
            "role must be one of viewer, contributor, editor, manager.",
            details={"field": "role", "allowed_values": sorted(VALID_GROUP_ROLES)},
        )

    try:
        result = manage_group_membership(user, group, target_user, raw_role.strip().lower(), token=token)
    except BulkOrganizePermissionError as exc:
        return api_error("PERMISSION_DENIED", str(exc), status=403)
    except BulkOrganizeNotFoundError as exc:
        return api_error("NOT_FOUND", str(exc), status=404)
    except BulkOrganizeValidationError as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400)

    _pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "group.membership.upsert",
        group,
        details=result,
    )
    return api_json_response(result)


def _project_membership_detail_delete_view(request, group_id: int, user_id: int):
    return _project_membership_remove(request, group_id, target_user_id=user_id)


def _project_settings_update_view(request, group_id: int):
    user = request.agent_user
    token = request.agent_token
    group = _pkg_attr("accessible_groups", accessible_groups)(user, token=token).filter(pk=group_id).first()
    if group is None:
        return api_error("NOT_FOUND", "Project group not found.", status=404)
    if not can_manage_group_membership(user, group, token=token):
        return api_error(
            "PERMISSION_DENIED", "You do not have permission to update project group settings.", status=403
        )

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    has_allow_public_write = "allow_public_write" in payload
    has_description = "description" in payload
    if not has_allow_public_write and not has_description:
        return api_error(
            "VALIDATION_ERROR",
            "Provide at least one field to update (allow_public_write or description).",
        )

    update_fields: list[str] = []
    details: dict = {}
    if has_allow_public_write:
        val, err = parse_bool_value(
            payload.get("allow_public_write"),
            field_name="allow_public_write",
        )
        if err is not None:
            return err
        if val is None:
            return api_error(
                "VALIDATION_ERROR",
                "allow_public_write must be a boolean.",
                details={"field": "allow_public_write"},
            )
        group.allow_public_write = bool(val)
        update_fields.append("allow_public_write")
        details["allow_public_write"] = group.allow_public_write

    if has_description:
        raw_desc = payload.get("description")
        if raw_desc is None:
            raw_desc = ""
        if not isinstance(raw_desc, str):
            return api_error("VALIDATION_ERROR", "description must be a string.", details={"field": "description"})
        cleaned_desc = raw_desc.strip()
        if len(cleaned_desc) > 500:
            return api_error(
                "VALIDATION_ERROR",
                "description exceeds 500 characters.",
                details={"field": "description", "max_length": 500},
            )
        group.description = cleaned_desc
        update_fields.append("description")
        details["description"] = cleaned_desc

    with transaction.atomic():
        locked_group = ArchiveGroup.objects.select_for_update().get(pk=group.pk)
        for field in update_fields:
            setattr(locked_group, field, getattr(group, field))
        locked_group.save(update_fields=update_fields)
        _pkg_attr("audit_agent_api", audit_agent_api)(
            request,
            "group.settings.update",
            locked_group,
            details=details,
        )

    return api_json_response(
        {
            "group_id": locked_group.pk,
            "name": locked_group.name,
            "is_public": bool(locked_group.is_public),
            "allow_public_write": bool(locked_group.allow_public_write),
            "description": locked_group.description,
        }
    )


def _project_transfer_ownership_view(request, group_id: int):
    user = request.agent_user
    token = request.agent_token
    group = _pkg_attr("accessible_groups", accessible_groups)(user, token=token).filter(pk=group_id).first()
    if group is None:
        return api_error("NOT_FOUND", "Project group not found.", status=404)
    if not can_transfer_group_ownership(user, group, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to transfer material ownership.", status=403)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    from_user, err = _resolve_target_user(payload, id_key="from_user_id", name_key="from_username")
    if err is not None:
        return err
    to_user, err = _resolve_target_user(payload, id_key="to_user_id", name_key="to_username")
    if err is not None:
        return err

    material_ids = None
    if "material_ids" in payload and payload["material_ids"] is not None:
        material_ids, err = _parse_int_list(payload["material_ids"], field_name="material_ids")
        if err is not None:
            return err
        if len(material_ids) > _MAX_BATCH_ITEMS:
            return api_error(
                "VALIDATION_ERROR",
                f"material_ids exceeds {_MAX_BATCH_ITEMS} items.",
                details={"field": "material_ids", "max_items": _MAX_BATCH_ITEMS},
            )

    try:
        result = batch_transfer_material_ownership(
            user,
            group,
            from_user,
            to_user,
            material_ids=material_ids,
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
        "group.ownership.transfer",
        group,
        details=result,
    )
    return api_json_response(result)


def _folder_templates_list_view(request):
    user = request.agent_user
    token = request.agent_token
    accessible_qs = _pkg_attr("accessible_groups", accessible_groups)(user, token=token)

    raw_group = request.GET.get("group") or request.GET.get("group_id")
    qs = FolderTemplate.objects.filter(is_active=True).filter(Q(group__isnull=True) | Q(group__in=accessible_qs))
    if raw_group is not None and str(raw_group).strip():
        gid, err = _parse_int_value(raw_group, field_name="group_id")
        if err is not None:
            return err
        group = accessible_qs.filter(pk=gid).first()
        if group is None:
            return api_error("NOT_FOUND", "Project group not found.", status=404)
        qs = qs.filter(Q(group__isnull=True) | Q(group=group))

    templates = list(qs.order_by("group_id", "name", "pk"))
    return api_json_response({"items": [_serialize_folder_template(tpl) for tpl in templates]})


def _folder_templates_create_view(request):
    user = request.agent_user
    token = request.agent_token
    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    raw_name = payload.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return api_error("VALIDATION_ERROR", "Template name is required.", details={"field": "name"})
    cleaned_name = raw_name.strip()
    if len(cleaned_name) > 120:
        return api_error(
            "VALIDATION_ERROR",
            "Template name exceeds 120 characters.",
            details={"field": "name", "max_length": 120},
        )

    raw_desc = payload.get("description", "")
    if raw_desc is None:
        raw_desc = ""
    if not isinstance(raw_desc, str):
        return api_error("VALIDATION_ERROR", "description must be a string.", details={"field": "description"})
    cleaned_desc = raw_desc.strip()[:500]

    group = None
    raw_group_id = payload.get("group_id")
    if raw_group_id is not None:
        gid, err = _parse_int_value(raw_group_id, field_name="group_id")
        if err is not None:
            return err
        group = _pkg_attr("accessible_groups", accessible_groups)(user, token=token).filter(pk=gid).first()
        if group is None:
            return api_error("NOT_FOUND", "Project group not found.", status=404)
        if not can_manage_group_membership(user, group, token=token):
            return api_error(
                "PERMISSION_DENIED",
                "You do not have permission to create templates for this group.",
                status=403,
            )
    else:
        if not is_unrestricted_staff(user, token=token):
            return api_error(
                "PERMISSION_DENIED",
                "Only unrestricted staff users can create global folder templates.",
                status=403,
            )

    clean_name_fn = _pkg_attr("clean_name", clean_name)
    try:
        normalized_structure = _validate_template_nodes(
            payload.get("structure_json"),
            clean_name_fn=clean_name_fn,
        )
    except ValidationError as exc:
        return api_error("VALIDATION_ERROR", "; ".join(exc.messages), details={"field": "structure_json"})

    if not normalized_structure:
        return api_error(
            "VALIDATION_ERROR",
            "structure_json must contain at least one folder.",
            details={"field": "structure_json"},
        )

    try:
        with transaction.atomic():
            template = FolderTemplate(
                name=cleaned_name,
                description=cleaned_desc,
                group=group,
                structure_json=normalized_structure,
                created_by=user,
                is_active=True,
            )
            template.full_clean()
            template.save()
    except ValidationError as exc:
        return api_error("VALIDATION_ERROR", "; ".join(exc.messages))
    except IntegrityError:
        return api_error(
            "CONFLICT",
            "A folder template with that name already exists in this scope.",
            status=409,
            details={"field": "name"},
        )

    _pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "folder.template.create",
        template,
        details={"template_id": template.pk, "group_id": template.group_id, "name": template.name},
    )
    return api_json_response(_serialize_folder_template(template), status=201)


def _project_apply_template_view(request, group_id: int):
    user = request.agent_user
    token = request.agent_token
    group = _pkg_attr("accessible_groups", accessible_groups)(user, token=token).filter(pk=group_id).first()
    if group is None:
        return api_error("NOT_FOUND", "Project group not found.", status=404)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    template_id, err = _parse_int_value(payload.get("template_id"), field_name="template_id")
    if err is not None:
        return err

    template = (
        FolderTemplate.objects.filter(is_active=True, pk=template_id)
        .filter(Q(group__isnull=True) | Q(group=group))
        .first()
    )
    if template is None:
        return api_error("NOT_FOUND", "Folder template not found.", status=404)

    parent_folder = None
    raw_parent_id = payload.get("parent_folder_id")
    if raw_parent_id is not None:
        parent_id, err = _parse_int_value(raw_parent_id, field_name="parent_folder_id")
        if err is not None:
            return err
        parent_folder = (
            _pkg_attr("visible_folders", visible_folders)(user, token=token).filter(group=group, pk=parent_id).first()
        )
        if parent_folder is None:
            return api_error("NOT_FOUND", "Parent folder not found.", status=404)

    if not can_apply_folder_template(user, group, target_folder=parent_folder, token=token):
        return api_error(
            "PERMISSION_DENIED",
            "You do not have permission to apply folder templates in this group.",
            status=403,
        )

    dry_run, err = parse_bool_value(payload.get("dry_run"), field_name="dry_run", default=False)
    if err is not None:
        return err

    if dry_run:
        try:
            preview = preview_folder_template_application(
                user, group, template, parent_folder=parent_folder, token=token
            )
        except PermissionDenied as exc:
            return api_error("PERMISSION_DENIED", str(exc) or "Permission denied.", status=403)
        except ValidationError as exc:
            return api_error("VALIDATION_ERROR", "; ".join(exc.messages), status=400)
        return api_json_response({"ok": True, "dry_run": True, **preview})

    try:
        result = apply_folder_template_service(user, group, template, parent_folder=parent_folder, token=token)
    except PermissionDenied as exc:
        return api_error("PERMISSION_DENIED", str(exc) or "Permission denied.", status=403)
    except ValidationError as exc:
        return api_error("VALIDATION_ERROR", "; ".join(exc.messages), status=400)

    folders_payload = []
    for folder in result["folders"]:
        item = serialize_folder(folder, display_path=folder_path(folder))
        item["is_locked"] = bool(folder.is_locked)
        folders_payload.append(item)

    _pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "folder.template.apply",
        group,
        details={
            "template_id": template.pk,
            "parent_folder_id": parent_folder.pk if parent_folder else None,
            "created_count": result["created_count"],
            "reused_count": result["reused_count"],
        },
    )
    return api_json_response(
        {
            "group_id": group.pk,
            "template_id": template.pk,
            "parent_folder_id": parent_folder.pk if parent_folder else None,
            "created_count": result["created_count"],
            "reused_count": result["reused_count"],
            "folders": folders_payload,
        }
    )


def _project_backfill_template_view(request, group_id: int):
    user = request.agent_user
    token = request.agent_token
    group = _pkg_attr("accessible_groups", accessible_groups)(user, token=token).filter(pk=group_id).first()
    if group is None:
        return api_error("NOT_FOUND", "Project group not found.", status=404)

    payload = {}
    if request.body:
        payload, err = parse_json_body(request, required=False)
        if err is not None:
            return err

    template = None
    raw_template_id = payload.get("template_id")
    if raw_template_id is not None and raw_template_id != "":
        template_id, err = _parse_int_value(raw_template_id, field_name="template_id")
        if err is not None:
            return err
        template = (
            FolderTemplate.objects.filter(is_active=True, pk=template_id)
            .filter(Q(group__isnull=True) | Q(group=group))
            .first()
        )
        if template is None:
            return api_error("NOT_FOUND", "Folder template not found.", status=404)

    parent_folder = None
    raw_parent_id = payload.get("parent_folder_id")
    if raw_parent_id is not None and raw_parent_id != "":
        parent_id, err = _parse_int_value(raw_parent_id, field_name="parent_folder_id")
        if err is not None:
            return err
        parent_folder = (
            _pkg_attr("visible_folders", visible_folders)(user, token=token).filter(group=group, pk=parent_id).first()
        )
        if parent_folder is None:
            return api_error("NOT_FOUND", "Parent folder not found.", status=404)

    if not can_apply_folder_template(user, group, target_folder=parent_folder, token=token):
        return api_error(
            "PERMISSION_DENIED",
            "You do not have permission to backfill folder templates in this group.",
            status=403,
        )

    dry_run, err = parse_bool_value(payload.get("dry_run"), field_name="dry_run", default=False)
    if err is not None:
        return err

    if dry_run:
        target_tpl = template
        if target_tpl is None:
            from ...models import Folder

            bound_ids = list(
                Folder.objects.filter(group=group, deleted_at__isnull=True, template_id__isnull=False)
                .values_list("template_id", flat=True)
                .distinct()
            )
            if not bound_ids:
                return api_error(
                    "VALIDATION_ERROR",
                    "当前项目尚未关联任何目录模板，请先选择一个目录模板并应用。",
                    status=400,
                )
            target_tpl = FolderTemplate.objects.filter(pk__in=bound_ids, is_active=True).order_by("name", "pk").first()
            if target_tpl is None:
                return api_error(
                    "VALIDATION_ERROR",
                    "当前项目关联的目录模板已停用或不存在，请重新选择模板。",
                    status=400,
                )
        try:
            preview = preview_folder_template_application(
                user, group, target_tpl, parent_folder=parent_folder, token=token
            )
        except PermissionDenied as exc:
            return api_error("PERMISSION_DENIED", str(exc) or "Permission denied.", status=403)
        except ValidationError as exc:
            return api_error("VALIDATION_ERROR", "; ".join(exc.messages), status=400)
        return api_json_response({"ok": True, "dry_run": True, **preview})

    try:
        result = backfill_missing_template_folders(
            user, group, template=template, parent_folder=parent_folder, token=token
        )
    except PermissionDenied as exc:
        return api_error("PERMISSION_DENIED", str(exc) or "Permission denied.", status=403)
    except ValidationError as exc:
        return api_error("VALIDATION_ERROR", "; ".join(exc.messages), status=400)

    folders_payload = []
    for folder in result["folders"]:
        item = serialize_folder(folder, display_path=folder_path(folder))
        item["is_locked"] = bool(folder.is_locked)
        folders_payload.append(item)

    _pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "folder.template.backfill",
        group,
        details={
            "template_ids": result["template_ids"],
            "parent_folder_id": result["parent_folder_id"],
            "created_count": result["created_count"],
            "reused_count": result["reused_count"],
        },
    )
    return api_json_response(
        {
            "ok": True,
            "group_id": group.pk,
            "template_ids": result["template_ids"],
            "parent_folder_id": result["parent_folder_id"],
            "created_count": result["created_count"],
            "reused_count": result["reused_count"],
            "matched_count": result["matched_count"],
            "folders": folders_payload,
        }
    )
