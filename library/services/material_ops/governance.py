from django.db import transaction
from django.utils import timezone

from ...models import ArchiveGroup, AuditLog, Folder, GroupMembership, Material, Notification
from ...permissions import (
    ROLE_CONTRIBUTOR,
    ROLE_EDITOR,
    ROLE_MANAGER,
    can_lock_object,
    can_manage_group_membership,
    can_manage_material,
    can_transfer_group_ownership,
    is_restricted_security_role,
    is_unrestricted_staff,
    managed_group_id_set,
    sync_group_membership_m2ms,
    user_group_role,
)
from ..audit import build_audit_diff
from ._common import (
    BulkOrganizeNotFoundError,
    BulkOrganizePermissionError,
    BulkOrganizeValidationError,
    _dedupe_positive_ints,
    _notify_non_actor,
    _pkg_attr,
    _safe_reverse_path,
    _schedule_material_reindex,
)


def manage_group_membership(
    actor,
    group: ArchiveGroup,
    target_user,
    role: str | None,
    *,
    token=None,
) -> dict:
    """Create, update, or remove a GroupMembership with last-manager protection and M2M sync."""
    if group is None or not group.is_active:
        raise BulkOrganizeNotFoundError("Group not found.")
    if target_user is None or not getattr(target_user, "pk", None):
        raise BulkOrganizeNotFoundError("Target user not found.")
    if not _pkg_attr("can_manage_group_membership", can_manage_group_membership)(actor, group, token=token):
        raise BulkOrganizePermissionError("Only group managers or staff can manage memberships.")

    raw_role = (role or "").strip().lower()
    if raw_role in {"", "none", "remove"}:
        target_role = None
    elif raw_role in GroupMembership.Role.values:
        target_role = raw_role
    else:
        raise BulkOrganizeValidationError(
            f"Invalid role: {role}.",
            details={"field": "role", "allowed": list(GroupMembership.Role.values)},
        )

    if target_role is not None and not getattr(target_user, "is_active", False):
        raise BulkOrganizeValidationError("Cannot assign a group role to an inactive user.", details={"field": "user"})

    diff_fn = _pkg_attr("build_audit_diff", build_audit_diff)
    sync_fn = _pkg_attr("sync_group_membership_m2ms", sync_group_membership_m2ms)

    with transaction.atomic():
        locked_group = ArchiveGroup.objects.select_for_update().get(pk=group.pk)
        if not locked_group.is_active:
            raise BulkOrganizeNotFoundError("Group not found.")
        if (
            target_role is not None
            and locked_group.sensitivity == ArchiveGroup.Sensitivity.SECRET
            and _pkg_attr("is_restricted_security_role", is_restricted_security_role)(target_user)
        ):
            raise BulkOrganizeValidationError(
                "Restricted security role users cannot hold memberships in SECRET groups.",
                details={"field": "user", "reason": "secret_group_sod"},
            )

        existing = GroupMembership.objects.filter(group=locked_group, user=target_user).first()
        if existing is not None:
            before_role = existing.role
        elif locked_group.managers.filter(pk=target_user.pk).exists():
            before_role = ROLE_MANAGER
        elif locked_group.members.filter(pk=target_user.pk).exists():
            before_role = ROLE_CONTRIBUTOR
        else:
            before_role = None

        if before_role == ROLE_MANAGER and target_role != ROLE_MANAGER:
            # Ensure we count active managers from both GroupMembership and legacy M2M without membership override
            gm_manager_ids = set(
                GroupMembership.objects.filter(
                    group=locked_group,
                    role=ROLE_MANAGER,
                    user__is_active=True,
                )
                .exclude(user=target_user)
                .values_list("user_id", flat=True)
            )
            non_mgr_gm_ids = set(
                GroupMembership.objects.filter(group=locked_group)
                .exclude(role=ROLE_MANAGER)
                .values_list("user_id", flat=True)
            )
            legacy_mgr_ids = (
                set(
                    locked_group.managers.filter(is_active=True).exclude(pk=target_user.pk).values_list("pk", flat=True)
                )
                - non_mgr_gm_ids
            )
            if not (gm_manager_ids | legacy_mgr_ids):
                raise BulkOrganizeValidationError(
                    "项目组至少需要保留一名有效负责人，无法降级或移除最后一位负责人。",
                    details={"field": "role", "reason": "last_manager"},
                )

        if target_role is None:
            GroupMembership.objects.filter(group=locked_group, user=target_user).delete()
        else:
            GroupMembership.objects.update_or_create(
                group=locked_group,
                user=target_user,
                defaults={"role": target_role},
            )

        sync_fn(locked_group)
        AuditLog.objects.create(
            actor=actor,
            action="group.membership.update",
            object_type="ArchiveGroup",
            object_id=str(locked_group.pk),
            details={
                "group_id": locked_group.pk,
                "target_user_id": target_user.pk,
                "target_username": target_user.username,
                **diff_fn({"role": before_role}, {"role": target_role}),
            },
        )

    return {
        "group_id": group.pk,
        "user_id": target_user.pk,
        "before_role": before_role,
        "after_role": target_role,
    }


def batch_transfer_material_ownership(
    actor,
    group: ArchiveGroup,
    from_user,
    to_user,
    *,
    material_ids: list[int] | tuple[int, ...] | None = None,
    token=None,
    enqueue_index_fn=None,
) -> dict:
    """Batch-transfer material uploaded_by ownership inside a managed group."""
    if group is None or not group.is_active:
        raise BulkOrganizeNotFoundError("Group not found.")
    if from_user is None or to_user is None:
        raise BulkOrganizeValidationError("Source and target users are required.")
    if not getattr(to_user, "is_active", False):
        raise BulkOrganizeValidationError("Target owner must be an active user.", details={"field": "to_user"})
    if not _pkg_attr("can_transfer_group_ownership", can_transfer_group_ownership)(actor, group, token=token):
        raise BulkOrganizePermissionError("Only group managers or staff can transfer material ownership.")

    to_role = _pkg_attr("user_group_role", user_group_role)(to_user, group)
    unrestricted_fn = _pkg_attr("is_unrestricted_staff", is_unrestricted_staff)
    if _pkg_attr("is_restricted_security_role", is_restricted_security_role)(to_user) or not (
        unrestricted_fn(to_user) or to_role in {ROLE_CONTRIBUTOR, ROLE_EDITOR, ROLE_MANAGER}
    ):
        raise BulkOrganizeValidationError(
            "目标接收人须为当前项目组的协作成员、编辑者或负责人。",
            details={"field": "to_user", "group_id": group.pk},
        )

    is_admin = unrestricted_fn(actor, token=token)
    managed_ids = (
        None if is_admin else (_pkg_attr("managed_group_id_set", managed_group_id_set)(actor, token=token) or set())
    )
    diff_fn = _pkg_attr("build_audit_diff", build_audit_diff)
    notify_fn = _pkg_attr("_notify_non_actor", _notify_non_actor)

    with transaction.atomic():
        ArchiveGroup.objects.select_for_update().get(pk=group.pk)
        qs = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder")
            .prefetch_related("groups")
            .filter(
                deleted_at__isnull=True,
                groups=group,
                uploaded_by=from_user,
            )
            .order_by("pk")
        )
        if material_ids is not None:
            parsed_ids = _dedupe_positive_ints(list(material_ids), field_name="material_ids")
            qs = qs.filter(pk__in=parsed_ids)

        candidates = list(qs)
        if not is_admin:
            eligible: list[Material] = []
            for mat in candidates:
                active_gids = {g.pk for g in mat.groups.all() if g.is_active}
                if not active_gids or not active_gids.issubset(managed_ids):
                    continue
                if mat.folder_id and mat.folder and mat.folder.group_id not in managed_ids:
                    continue
                eligible.append(mat)
            candidates = eligible

        if material_ids is not None and len(candidates) != len(set(material_ids)):
            raise BulkOrganizeNotFoundError("One or more specified materials are missing or out of managed scope.")

        now = timezone.now()
        updated_ids: list[int] = []
        version_ids: list[int] = []
        for mat in candidates:
            before_owner = mat.uploaded_by_id
            mat.uploaded_by = to_user
            mat.updated_at = now
            updated_ids.append(mat.pk)
            if mat.current_version_id:
                version_ids.append(mat.current_version_id)
            AuditLog.objects.create(
                actor=actor,
                action="material.ownership.transfer",
                object_type="Material",
                object_id=str(mat.pk),
                details={
                    "group_id": group.pk,
                    "from_user_id": before_owner,
                    "to_user_id": to_user.pk,
                    **diff_fn({"uploaded_by_id": before_owner}, {"uploaded_by_id": to_user.pk}),
                },
            )
        if candidates:
            Material.objects.bulk_update(candidates, ["uploaded_by", "updated_at"])
            _pkg_attr("_schedule_material_reindex", _schedule_material_reindex)(
                updated_ids, version_ids, enqueue_index_fn=enqueue_index_fn
            )
            notify_fn(
                recipient=to_user,
                actor=actor,
                group=group,
                kind=Notification.Kind.OWNERSHIP_TRANSFERRED,
                title=f"已向你移交「{group.name}」的 {len(updated_ids)} 份资料所有权",
                body=f"原上传者 {from_user.username} 名下的 {len(updated_ids)} 份资料已移交给你。",
                link_url=_safe_reverse_path("folder_root", group.pk),
                metadata={
                    "group_id": group.pk,
                    "from_user_id": from_user.pk,
                    "to_user_id": to_user.pk,
                    "material_ids": updated_ids[:50],
                    "transferred_count": len(updated_ids),
                },
            )
            if from_user.pk != to_user.pk:
                notify_fn(
                    recipient=from_user,
                    actor=actor,
                    group=group,
                    kind=Notification.Kind.OWNERSHIP_TRANSFERRED,
                    title=f"你在「{group.name}」的 {len(updated_ids)} 份资料所有权已移交",
                    body=f"已移交给 {to_user.username}。",
                    link_url=_safe_reverse_path("folder_root", group.pk),
                    metadata={
                        "group_id": group.pk,
                        "from_user_id": from_user.pk,
                        "to_user_id": to_user.pk,
                        "material_ids": updated_ids[:50],
                        "transferred_count": len(updated_ids),
                    },
                )

    return {
        "group_id": group.pk,
        "from_user_id": from_user.pk,
        "to_user_id": to_user.pk,
        "transferred_count": len(updated_ids),
        "material_ids": updated_ids,
    }


def set_object_lock(
    actor,
    obj,
    *,
    is_locked: bool,
    token=None,
):
    """Lock or unlock a Folder or Material (only group managers or staff/superuser)."""
    if not _pkg_attr("can_lock_object", can_lock_object)(actor, obj, token=token):
        raise BulkOrganizePermissionError("Only group managers or staff can lock or unlock this object.")

    target_locked = bool(is_locked)
    diff_fn = _pkg_attr("build_audit_diff", build_audit_diff)
    with transaction.atomic():
        if isinstance(obj, Folder):
            locked_obj = Folder.objects.select_for_update().filter(pk=obj.pk, deleted_at__isnull=True).first()
            if locked_obj is None:
                raise BulkOrganizeNotFoundError("Folder not found.")
            before_val = locked_obj.is_locked
            if before_val != target_locked:
                locked_obj.is_locked = target_locked
                locked_obj.save(update_fields=["is_locked", "updated_at"])
                AuditLog.objects.create(
                    actor=actor,
                    action="folder.lock.update",
                    object_type="Folder",
                    object_id=str(locked_obj.pk),
                    details=diff_fn({"is_locked": before_val}, {"is_locked": target_locked}),
                )
            return locked_obj
        if isinstance(obj, Material):
            locked_obj = Material.objects.select_for_update().filter(pk=obj.pk, deleted_at__isnull=True).first()
            if locked_obj is None:
                raise BulkOrganizeNotFoundError("Material not found.")
            before_val = locked_obj.is_locked
            if before_val != target_locked:
                locked_obj.is_locked = target_locked
                locked_obj.save(update_fields=["is_locked", "updated_at"])
                AuditLog.objects.create(
                    actor=actor,
                    action="material.lock.update",
                    object_type="Material",
                    object_id=str(locked_obj.pk),
                    details=diff_fn({"is_locked": before_val}, {"is_locked": target_locked}),
                )
            return locked_obj
    raise BulkOrganizeValidationError("Unsupported lockable object.")


__all__ = [
    "batch_transfer_material_ownership",
    "can_manage_material",
    "manage_group_membership",
    "set_object_lock",
]
