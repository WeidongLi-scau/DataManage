from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q

from .models import (
    ArchiveGroup,
    Folder,
    GroupMembership,
    Material,
    MaterialCollection,
    MaterialVersion,
    UserAccountState,
)

_UNSET = object()

ROLE_VIEWER = GroupMembership.Role.VIEWER
ROLE_CONTRIBUTOR = GroupMembership.Role.CONTRIBUTOR
ROLE_EDITOR = GroupMembership.Role.EDITOR
ROLE_MANAGER = GroupMembership.Role.MANAGER

SECURITY_ROLE_STANDARD = UserAccountState.SecurityRole.STANDARD
SECURITY_ROLE_OPS_ADMIN = UserAccountState.SecurityRole.OPS_ADMIN
SECURITY_ROLE_AUDITOR = UserAccountState.SecurityRole.AUDITOR
RESTRICTED_SECURITY_ROLES = frozenset({SECURITY_ROLE_OPS_ADMIN, SECURITY_ROLE_AUDITOR})

SENSITIVITY_NORMAL = ArchiveGroup.Sensitivity.NORMAL
SENSITIVITY_INTERNAL = ArchiveGroup.Sensitivity.INTERNAL
SENSITIVITY_CONFIDENTIAL = ArchiveGroup.Sensitivity.CONFIDENTIAL
SENSITIVITY_SECRET = ArchiveGroup.Sensitivity.SECRET

ROLE_HIERARCHY = {
    ROLE_VIEWER: 1,
    ROLE_CONTRIBUTOR: 2,
    ROLE_EDITOR: 3,
    ROLE_MANAGER: 4,
}


def _is_active_user(user) -> bool:
    return bool(user is not None and getattr(user, "is_authenticated", False) and getattr(user, "is_active", False))


_VALID_SECURITY_ROLES = frozenset({SECURITY_ROLE_STANDARD, SECURITY_ROLE_OPS_ADMIN, SECURITY_ROLE_AUDITOR})


def get_security_role(user) -> str:
    if not _is_active_user(user) or not getattr(user, "pk", None):
        return SECURITY_ROLE_STANDARD
    cached = getattr(user, "_cached_security_role", None)
    if cached in _VALID_SECURITY_ROLES:
        return cached
    fields_cache = getattr(getattr(user, "_state", None), "fields_cache", None)
    if isinstance(fields_cache, dict) and "account_state" in fields_cache:
        state = fields_cache["account_state"]
        raw_role = getattr(state, "security_role", None) if state is not None else None
        role = raw_role if raw_role in _VALID_SECURITY_ROLES else SECURITY_ROLE_STANDARD
        user._cached_security_role = role
        return role
    raw_role = UserAccountState.objects.filter(user_id=user.pk).values_list("security_role", flat=True).first()
    role = raw_role if raw_role in _VALID_SECURITY_ROLES else SECURITY_ROLE_STANDARD
    user._cached_security_role = role
    return role


def is_ops_admin(user) -> bool:
    return _is_active_user(user) and get_security_role(user) == SECURITY_ROLE_OPS_ADMIN


def is_auditor(user) -> bool:
    return _is_active_user(user) and get_security_role(user) == SECURITY_ROLE_AUDITOR


def is_restricted_security_role(user) -> bool:
    return _is_active_user(user) and get_security_role(user) in RESTRICTED_SECURITY_ROLES


def is_unrestricted_staff(user, *, token=None) -> bool:
    return bool(
        _is_active_user(user)
        and (user.is_superuser or user.is_staff)
        and not is_restricted_security_role(user)
        and not (token is not None and token.is_group_scoped)
    )


def can_view_audit_logs(user) -> bool:
    if not _is_active_user(user):
        return False
    if is_auditor(user):
        return True
    if is_restricted_security_role(user):
        return False
    return bool(user.is_superuser or user.is_staff)


def can_manage_system_ops(user) -> bool:
    if not _is_active_user(user):
        return False
    role = get_security_role(user)
    if role == SECURITY_ROLE_AUDITOR:
        return False
    if role == SECURITY_ROLE_OPS_ADMIN:
        return True
    return bool(user.is_superuser or user.is_staff)


def can_assign_security_role(user) -> bool:
    if not _is_active_user(user):
        return False
    return bool(user.is_superuser and get_security_role(user) == SECURITY_ROLE_STANDARD)


def is_folder_tree_locked(folder) -> bool:
    """Return True if folder or any ancestor in its parent chain is locked (cycle-guarded)."""
    if folder is None:
        return False
    seen: set[int] = set()
    curr = folder
    group_map: dict[int, tuple[int | None, bool]] | None = None
    while curr is not None:
        if getattr(curr, "is_locked", False):
            return True
        curr_pk = getattr(curr, "pk", None)
        if curr_pk is not None:
            if curr_pk in seen:
                break
            seen.add(curr_pk)
        parent_id = getattr(curr, "parent_id", None)
        fields_cache = getattr(getattr(curr, "_state", None), "fields_cache", None)
        if parent_id is None:
            if isinstance(fields_cache, dict) and "parent" in fields_cache:
                curr = fields_cache["parent"]
                continue
            return False
        if parent_id in seen:
            break
        if isinstance(fields_cache, dict) and "parent" in fields_cache:
            curr = fields_cache["parent"]
            continue
        if fields_cache is None and "parent" in getattr(curr, "__dict__", {}):
            curr = curr.__dict__["parent"]
            continue
        group_id = getattr(curr, "group_id", None) or getattr(folder, "group_id", None)
        if group_id is None:
            curr = getattr(curr, "parent", None)
            continue
        if group_map is None:
            group_map = {
                pk: (pid, bool(locked))
                for pk, pid, locked in Folder.objects.filter(group_id=group_id).values_list(
                    "pk", "parent_id", "is_locked"
                )
            }
        pid: int | None = parent_id
        while pid is not None and pid not in seen:
            seen.add(pid)
            entry = group_map.get(pid)
            if entry is None:
                break
            next_pid, locked = entry
            if locked:
                return True
            pid = next_pid
        return False
    return False


def locked_folder_tree_id_set(folders) -> set[int]:
    """Return IDs of folders that are locked directly or via any ancestor (O(N), batched)."""
    folder_list = [f for f in (folders or ()) if f is not None and getattr(f, "pk", None) is not None]
    if not folder_list:
        return set()
    parent_map: dict[int, int | None] = {}
    direct_locked: dict[int, bool] = {}
    known_pks = {f.pk for f in folder_list}
    missing_group_ids: set[int] = set()
    for f in folder_list:
        parent_map[f.pk] = getattr(f, "parent_id", None)
        direct_locked[f.pk] = bool(getattr(f, "is_locked", False))
    for f in folder_list:
        pid = parent_map[f.pk]
        if pid is not None and pid not in known_pks:
            gid = getattr(f, "group_id", None)
            if gid is not None:
                missing_group_ids.add(gid)
    if missing_group_ids:
        for pk, pid, is_locked in Folder.objects.filter(group_id__in=missing_group_ids).values_list(
            "pk", "parent_id", "is_locked"
        ):
            parent_map.setdefault(pk, pid)
            if pk not in direct_locked:
                direct_locked[pk] = bool(is_locked)
            elif is_locked:
                direct_locked[pk] = True

    memo: dict[int, bool] = {}
    for f in folder_list:
        pk = f.pk
        if pk in memo:
            continue
        chain: list[int] = []
        seen: set[int] = set()
        curr: int | None = pk
        result = False
        while curr is not None:
            if curr in memo:
                result = memo[curr]
                break
            if direct_locked.get(curr, False):
                chain.append(curr)
                result = True
                break
            if curr in seen:
                break
            seen.add(curr)
            chain.append(curr)
            curr = parent_map.get(curr)
        for node_pk in chain:
            memo[node_pk] = result
    return {f.pk for f in folder_list if memo.get(f.pk, False)}


def _group_is_secret(group) -> bool:
    return bool(group is not None and getattr(group, "sensitivity", None) == SENSITIVITY_SECRET)


def _material_in_secret_group(material) -> bool:
    if material is None:
        return False
    if material.folder_id and getattr(material, "folder", None) is not None:
        folder_group = getattr(material.folder, "group", None)
        if _group_is_secret(folder_group):
            return True
    if "groups" in getattr(material, "_prefetched_objects_cache", {}):
        return any(_group_is_secret(grp) for grp in material.groups.all())
    return material.groups.filter(sensitivity=SENSITIVITY_SECRET).exists()


def token_allowed_group_id_set(user, token=None) -> set[int] | None:
    """Return allowed ArchiveGroup IDs when token is group-scoped, or None when unscoped."""
    if token is None or not token.is_group_scoped:
        return None
    if not _is_active_user(user):
        return set()
    return set(accessible_groups(user, token=token).values_list("pk", flat=True))


def accessible_groups(user, *, token=None, include_public=True):
    if not _is_active_user(user):
        return ArchiveGroup.objects.none()
    groups = ArchiveGroup.objects.filter(is_active=True)
    restricted = is_restricted_security_role(user)
    if restricted:
        groups = groups.exclude(sensitivity=SENSITIVITY_SECRET)
    if not ((user.is_superuser or user.is_staff) and not restricted):
        allowed = Q(members=user) | Q(managers=user) | Q(memberships__user=user)
        if include_public:
            allowed |= Q(is_public=True)
        groups = groups.filter(allowed).distinct()
    if token is not None and token.is_group_scoped:
        scoped_ids = token.configured_allowed_group_ids()
        if not scoped_ids:
            return ArchiveGroup.objects.none()
        groups = groups.filter(pk__in=scoped_ids)
    return groups


def user_group_role(user, group, *, token=None) -> str | None:
    """Return effective role ('viewer', 'contributor', 'editor', 'manager') or None.

    When a GroupMembership row exists for (user, group), its role strictly overrides
    legacy group.members / group.managers M2Ms so a 'viewer' never inherits write rights.
    Restricted security roles ('ops_admin', 'auditor') never inherit ROLE_MANAGER from
    is_staff/is_superuser and any explicit membership is capped at ROLE_VIEWER.
    """
    if not _is_active_user(user) or group is None or not group.is_active:
        return None
    restricted = is_restricted_security_role(user)
    if _group_is_secret(group) and restricted:
        return None
    if token is not None and token.is_group_scoped:
        if group.pk not in token.configured_allowed_group_ids():
            return None
    if not restricted and (user.is_superuser or user.is_staff):
        return ROLE_MANAGER
    membership_role = (
        GroupMembership.objects.filter(user_id=user.pk, group_id=group.pk).values_list("role", flat=True).first()
    )
    if membership_role is not None:
        return ROLE_VIEWER if restricted else membership_role
    if group.managers.filter(pk=user.pk).exists():
        return ROLE_VIEWER if restricted else ROLE_MANAGER
    if group.members.filter(pk=user.pk).exists():
        return ROLE_VIEWER if restricted else ROLE_CONTRIBUTOR
    return None


def user_has_group_role(user, group, min_role: str, *, token=None) -> bool:
    role = user_group_role(user, group, token=token)
    if role is None:
        return False
    return ROLE_HIERARCHY.get(role, 0) >= ROLE_HIERARCHY.get(min_role, 999)


def sync_group_membership_m2ms(group: ArchiveGroup) -> None:
    """Keep legacy ArchiveGroup.members and ArchiveGroup.managers synchronized from GroupMembership."""
    if group is None or not group.pk:
        return
    rows = list(GroupMembership.objects.filter(group_id=group.pk).values_list("user_id", "role"))
    manager_ids = [uid for uid, role in rows if role == ROLE_MANAGER]
    member_ids = [uid for uid, role in rows if role in {ROLE_VIEWER, ROLE_CONTRIBUTOR, ROLE_EDITOR}]
    group.managers.set(manager_ids)
    group.members.set(member_ids)


def sync_group_membership_from_m2ms(group: ArchiveGroup) -> None:
    """Reverse-sync GroupMembership rows when legacy group.members/managers M2Ms are modified."""
    if group is None or not group.pk:
        return
    manager_ids = set(group.managers.values_list("pk", flat=True))
    member_ids = set(group.members.values_list("pk", flat=True)) - manager_ids
    all_ids = manager_ids | member_ids

    existing = {
        uid: role for uid, role in GroupMembership.objects.filter(group_id=group.pk).values_list("user_id", "role")
    }
    if all_ids:
        GroupMembership.objects.filter(group_id=group.pk).exclude(user_id__in=all_ids).delete()
    else:
        GroupMembership.objects.filter(group_id=group.pk).delete()

    to_create = []
    for uid in sorted(manager_ids):
        if uid not in existing:
            to_create.append(GroupMembership(group_id=group.pk, user_id=uid, role=ROLE_MANAGER))
        elif existing[uid] != ROLE_MANAGER:
            GroupMembership.objects.filter(group_id=group.pk, user_id=uid).update(role=ROLE_MANAGER)

    for uid in sorted(member_ids):
        if uid not in existing:
            to_create.append(GroupMembership(group_id=group.pk, user_id=uid, role=ROLE_CONTRIBUTOR))
        elif existing[uid] == ROLE_MANAGER:
            GroupMembership.objects.filter(group_id=group.pk, user_id=uid).update(role=ROLE_CONTRIBUTOR)

    if to_create:
        GroupMembership.objects.bulk_create(to_create, ignore_conflicts=True)


def sync_user_group_memberships(user, selected_groups) -> None:
    """Atomically synchronize a user's GroupMembership rows and legacy ArchiveGroup M2Ms.

    - Preserves existing roles (including EDITOR/MANAGER/VIEWER) for retained groups.
    - Creates CONTRIBUTOR GroupMembership rows for newly selected groups.
    - Deletes GroupMembership rows for unselected groups.
    - Calls sync_group_membership_m2ms(group) on every affected group (including removed groups).
    """
    if user is None or not getattr(user, "pk", None):
        return

    selected_ids = {grp.pk for grp in (selected_groups or ()) if grp is not None and getattr(grp, "pk", None)}
    if is_restricted_security_role(user) and selected_ids:
        if ArchiveGroup.objects.filter(pk__in=selected_ids, sensitivity=SENSITIVITY_SECRET).exists():
            raise ValidationError("系统运维员或安全审计员不能加入绝密分组。")

    with transaction.atomic():
        existing_memberships = {
            gm.group_id: gm for gm in GroupMembership.objects.select_for_update().filter(user_id=user.pk)
        }
        legacy_member_gids = set(user.archive_groups.values_list("pk", flat=True))
        legacy_manager_gids = set(user.managed_archive_groups.values_list("pk", flat=True))

        affected_group_ids = selected_ids | set(existing_memberships.keys()) | legacy_member_gids | legacy_manager_gids
        if not affected_group_ids:
            return

        affected_groups = {
            grp.pk: grp
            for grp in ArchiveGroup.objects.select_for_update().filter(pk__in=affected_group_ids).order_by("pk")
        }

        removed_ids = set(existing_memberships.keys()) - selected_ids
        if removed_ids:
            GroupMembership.objects.filter(user_id=user.pk, group_id__in=removed_ids).delete()

        to_create: list[GroupMembership] = []
        for gid in sorted(selected_ids):
            if gid not in affected_groups or gid in existing_memberships:
                continue
            role = ROLE_MANAGER if gid in legacy_manager_gids else ROLE_CONTRIBUTOR
            to_create.append(GroupMembership(user_id=user.pk, group_id=gid, role=role))
        if to_create:
            GroupMembership.objects.bulk_create(to_create, ignore_conflicts=True)

        for gid in sorted(affected_groups.keys()):
            grp = affected_groups[gid]
            existing_uids = set(GroupMembership.objects.filter(group_id=gid).values_list("user_id", flat=True))
            mgr_uids = set(grp.managers.values_list("pk", flat=True)) - {user.pk}
            mem_uids = (set(grp.members.values_list("pk", flat=True)) - mgr_uids) - {user.pk}
            missing_peers: list[GroupMembership] = []
            for uid in sorted(mgr_uids - existing_uids):
                missing_peers.append(GroupMembership(group_id=gid, user_id=uid, role=ROLE_MANAGER))
            for uid in sorted(mem_uids - existing_uids):
                missing_peers.append(GroupMembership(group_id=gid, user_id=uid, role=ROLE_CONTRIBUTOR))
            if missing_peers:
                GroupMembership.objects.bulk_create(missing_peers, ignore_conflicts=True)
            sync_group_membership_m2ms(grp)


def accessible_materials(
    user,
    include_deleted=False,
    *,
    allowed_group_ids=None,
    include_extracted_text=False,
    token=None,
):
    queryset = Material.objects.select_related("current_version", "uploaded_by").prefetch_related("groups")
    if not include_extracted_text:
        queryset = queryset.defer("current_version__extracted_text")
    if not include_deleted:
        queryset = queryset.filter(deleted_at__isnull=True).filter(
            Q(folder__isnull=True) | Q(folder__deleted_at__isnull=True)
        )
    if not _is_active_user(user):
        return queryset.none()
    restricted = is_restricted_security_role(user)
    group_membership = Material.groups.through.objects.filter(material_id=OuterRef("pk"))
    if restricted:
        queryset = queryset.exclude(
            Exists(group_membership.filter(archivegroup__sensitivity=SENSITIVITY_SECRET))
        ).exclude(folder__group__sensitivity=SENSITIVITY_SECRET)
    if token is not None and token.is_group_scoped:
        effective_ids = token_allowed_group_id_set(user, token)
        if allowed_group_ids is not None:
            effective_ids &= set(allowed_group_ids)
        if not effective_ids:
            return queryset.none()
        return queryset.filter(Exists(group_membership.filter(archivegroup_id__in=effective_ids)))
    if allowed_group_ids is not None:
        if not allowed_group_ids:
            return queryset.none()
        return queryset.filter(Exists(group_membership.filter(archivegroup_id__in=allowed_group_ids)))
    if not restricted and (user.is_superuser or user.is_staff):
        return queryset
    return queryset.filter(Exists(group_membership.filter(archivegroup_id__in=accessible_groups(user).values("pk"))))


def can_publish_to_group(user, group, *, token=None) -> bool:
    if not _is_active_user(user) or group is None or not group.is_active:
        return False
    if is_restricted_security_role(user):
        return False
    if token is not None and token.is_group_scoped:
        if group.pk not in token.configured_allowed_group_ids():
            return False
    if is_unrestricted_staff(user, token=token):
        return True
    role = user_group_role(user, group, token=token)
    if role is not None:
        return role in {ROLE_CONTRIBUTOR, ROLE_EDITOR, ROLE_MANAGER}
    return bool(group.is_public and getattr(group, "allow_public_write", True))


def can_write_folder(user, folder, *, token=None) -> bool:
    if not _is_active_user(user) or folder is None or folder.deleted_at is not None:
        return False
    if not folder.group.is_active:
        return False
    if is_restricted_security_role(user):
        return False
    if token is not None and token.is_group_scoped:
        if folder.group_id not in token.configured_allowed_group_ids():
            return False
    if is_unrestricted_staff(user, token=token):
        return True
    if is_folder_tree_locked(folder):
        return user_group_role(user, folder.group, token=token) == ROLE_MANAGER
    return can_publish_to_group(user, folder.group, token=token)


def can_create_folder_in_group(user, group, parent=None, *, token=None) -> bool:
    if not _is_active_user(user) or group is None or not group.is_active:
        return False
    if is_restricted_security_role(user):
        return False
    if parent is not None and (parent.deleted_at is not None or parent.group_id != group.pk):
        return False
    if token is not None and token.is_group_scoped:
        if group.pk not in token.configured_allowed_group_ids():
            return False
    if is_unrestricted_staff(user, token=token):
        return True
    role = user_group_role(user, group, token=token)
    if role == ROLE_MANAGER:
        return True
    if parent is not None and is_folder_tree_locked(parent):
        return False
    return role in {ROLE_CONTRIBUTOR, ROLE_EDITOR}


def _material_is_locked(material) -> bool:
    if getattr(material, "is_locked", False):
        return True
    if material.folder_id and material.folder is not None and is_folder_tree_locked(material.folder):
        return True
    return False


def _user_role_map_for_groups(user, group_ids: set[int]) -> dict[int, str]:
    if not group_ids or not _is_active_user(user):
        return {}
    restricted = is_restricted_security_role(user)
    if not restricted and (user.is_superuser or user.is_staff):
        return {gid: ROLE_MANAGER for gid in group_ids}
    effective_ids = set(group_ids)
    if restricted:
        effective_ids = set(
            ArchiveGroup.objects.filter(pk__in=group_ids, is_active=True)
            .exclude(sensitivity=SENSITIVITY_SECRET)
            .values_list("pk", flat=True)
        )
        if not effective_ids:
            return {}
    role_map = dict(
        GroupMembership.objects.filter(user_id=user.pk, group_id__in=effective_ids).values_list("group_id", "role")
    )
    missing_ids = effective_ids - set(role_map.keys())
    if missing_ids:
        mgr_ids = set(
            ArchiveGroup.managers.through.objects.filter(user_id=user.pk, archivegroup_id__in=missing_ids).values_list(
                "archivegroup_id", flat=True
            )
        )
        for gid in mgr_ids:
            role_map[gid] = ROLE_MANAGER
        rem_ids = missing_ids - mgr_ids
        if rem_ids:
            mem_ids = set(
                ArchiveGroup.members.through.objects.filter(user_id=user.pk, archivegroup_id__in=rem_ids).values_list(
                    "archivegroup_id", flat=True
                )
            )
            for gid in mem_ids:
                role_map[gid] = ROLE_CONTRIBUTOR
    if restricted:
        return {gid: ROLE_VIEWER for gid in role_map}
    return role_map


def _can_manage_by_group_or_ownership(
    user, material, active_groups, managed_group_ids, *, folder_locked: bool, role_map=None
) -> bool:
    group_ids = {group.pk for group in active_groups}
    if group_ids and managed_group_ids and group_ids.issubset(managed_group_ids):
        return not folder_locked or material.folder.group_id in managed_group_ids
    if folder_locked or getattr(material, "is_locked", False) or material.uploaded_by_id != user.pk:
        return False

    targets = active_groups
    if material.folder_id and material.folder is not None:
        folder_group = material.folder.group
        if not folder_group.is_active:
            return False
        group_ids.add(folder_group.pk)
        targets = [folder_group]
    if role_map is None:
        role_map = _user_role_map_for_groups(user, group_ids)
    # A viewer override in any associated project blocks the uploader, even in a writable folder.
    if any(role_map.get(gid) == ROLE_VIEWER for gid in group_ids):
        return False
    for group in targets:
        role = role_map.get(group.pk)
        if role in {ROLE_CONTRIBUTOR, ROLE_EDITOR, ROLE_MANAGER}:
            return True
        if role is None and group.is_public and getattr(group, "allow_public_write", True):
            return True
    return False


def can_manage_material(user, material, *, managed_group_ids=_UNSET, token=None):
    if not _is_active_user(user) or material is None:
        return False
    if is_restricted_security_role(user):
        return False
    active_groups = [group for group in material.groups.all() if group.is_active]
    if token is not None and token.is_group_scoped:
        active_group_ids = {group.pk for group in active_groups}
        token_allowed_ids = token_allowed_group_id_set(user, token)
        if not active_group_ids or not active_group_ids.issubset(token_allowed_ids):
            return False
    if is_unrestricted_staff(user, token=token):
        return True
    if managed_group_ids is _UNSET:
        managed_group_ids = managed_group_id_set(user, token=token)
    return _can_manage_by_group_or_ownership(
        user,
        material,
        active_groups,
        managed_group_ids,
        folder_locked=bool(material.folder_id and is_folder_tree_locked(material.folder)),
    )


def manageable_material_ids(user, items, *, managed_group_ids=_UNSET) -> set[int]:
    """Evaluate the management predicate for visible materials with folder__group and groups loaded.

    Never authorize writes from display flags. Recompute on locked rows after acquiring group locks.
    Token-scoped requests must call can_manage_material with their token.
    """
    if not items or not _is_active_user(user) or is_restricted_security_role(user):
        return set()
    if is_unrestricted_staff(user):
        return {item.pk for item in items}
    if managed_group_ids is _UNSET:
        managed_group_ids = managed_group_id_set(user)

    rows = [(item, [group for group in item.groups.all() if group.is_active]) for item in items]
    locked_ids = locked_folder_tree_id_set([item.folder for item, _ in rows])
    owner_group_ids = set()
    for item, groups in rows:
        if item.uploaded_by_id == user.pk and not item.is_locked and item.folder_id not in locked_ids:
            owner_group_ids.update(group.pk for group in groups)
            if item.folder_id and item.folder.group.is_active:
                owner_group_ids.add(item.folder.group_id)
    roles = _user_role_map_for_groups(user, owner_group_ids)
    return {
        item.pk
        for item, groups in rows
        if _can_manage_by_group_or_ownership(
            user,
            item,
            groups,
            managed_group_ids,
            folder_locked=item.folder_id in locked_ids,
            role_map=roles,
        )
    }


def can_edit_material(user, material, *, managed_group_ids=_UNSET, token=None) -> bool:
    if can_manage_material(user, material, managed_group_ids=managed_group_ids, token=token):
        return True
    if not _is_active_user(user) or material is None:
        return False
    if is_restricted_security_role(user):
        return False
    if _material_is_locked(material):
        return False
    active_groups = [group for group in material.groups.all() if group.is_active]
    active_group_ids = {group.pk for group in active_groups}
    if not active_group_ids:
        return False
    if token is not None and token.is_group_scoped:
        token_allowed_ids = token_allowed_group_id_set(user, token)
        if not active_group_ids.issubset(token_allowed_ids):
            return False
    check_ids = set(active_group_ids)
    if material.folder_id and material.folder is not None:
        if not material.folder.group.is_active:
            return False
        check_ids.add(material.folder.group_id)
    role_map = _user_role_map_for_groups(user, check_ids)
    return all(role_map.get(gid) in {ROLE_EDITOR, ROLE_MANAGER} for gid in check_ids)


def can_modify_material_content(user, material, *, managed_group_ids=_UNSET, token=None) -> bool:
    if not can_edit_material(user, material, managed_group_ids=managed_group_ids, token=token):
        return False
    if material.lifecycle_status != Material.LifecycleStatus.ARCHIVED:
        return True
    if is_unrestricted_staff(user, token=token):
        return True
    if is_restricted_security_role(user):
        return False
    managed_ids = managed_group_id_set(user, token=token) if managed_group_ids is _UNSET else managed_group_ids
    if not managed_ids:
        return False
    active_gids = {group.pk for group in material.groups.all() if group.is_active}
    if not active_gids or not active_gids.issubset(managed_ids):
        return False
    if material.folder_id and material.folder is not None and material.folder.group_id:
        if material.folder.group_id not in managed_ids:
            return False
    return True


def can_delete_material(user, material, *, managed_group_ids=_UNSET, token=None) -> bool:
    return bool(can_manage_material(user, material, managed_group_ids=managed_group_ids, token=token))


def can_annotate_material(user, material, *, token=None) -> bool:
    if not _is_active_user(user) or material is None:
        return False
    if is_restricted_security_role(user):
        return False
    active_groups = [group for group in material.groups.all() if group.is_active]
    active_group_ids = {group.pk for group in active_groups}
    if not active_group_ids:
        return False
    if token is not None and token.is_group_scoped:
        token_allowed_ids = token_allowed_group_id_set(user, token)
        if not active_group_ids.issubset(token_allowed_ids):
            return False
    if is_unrestricted_staff(user, token=token):
        return True
    role_map = _user_role_map_for_groups(user, active_group_ids)
    for grp in active_groups:
        role = role_map.get(grp.pk)
        if role is not None and role in {ROLE_CONTRIBUTOR, ROLE_EDITOR, ROLE_MANAGER}:
            return True
        if role is None and grp.is_public and getattr(grp, "allow_public_write", True):
            return True
    return False


def can_lock_object(user, obj, *, token=None) -> bool:
    if not _is_active_user(user) or obj is None or is_restricted_security_role(user):
        return False
    if isinstance(obj, ArchiveGroup):
        return can_manage_group_membership(user, obj, token=token)
    if isinstance(obj, Folder):
        if not obj.group.is_active:
            return False
        if token is not None and token.is_group_scoped and obj.group_id not in token.configured_allowed_group_ids():
            return False
        return bool(
            is_unrestricted_staff(user, token=token) or user_group_role(user, obj.group, token=token) == ROLE_MANAGER
        )
    if isinstance(obj, Material):
        active_groups = [group for group in obj.groups.all() if group.is_active]
        active_group_ids = {group.pk for group in active_groups}
        if token is not None and token.is_group_scoped:
            token_allowed_ids = token_allowed_group_id_set(user, token)
            if not active_group_ids or not active_group_ids.issubset(token_allowed_ids):
                return False
        if is_unrestricted_staff(user, token=token):
            return True
        managed_ids = managed_group_id_set(user, token=token)
        if not active_group_ids or not managed_ids or not active_group_ids.issubset(managed_ids):
            return False
        if obj.folder_id and obj.folder is not None and obj.folder.group_id not in managed_ids:
            return False
        return True
    return False


def can_manage_group_membership(user, group, *, token=None) -> bool:
    if not _is_active_user(user) or group is None or not group.is_active:
        return False
    if is_restricted_security_role(user):
        return False
    if token is not None and token.is_group_scoped and group.pk not in token.configured_allowed_group_ids():
        return False
    return bool(is_unrestricted_staff(user, token=token) or user_group_role(user, group, token=token) == ROLE_MANAGER)


def can_cross_group_move(user, source_group, target_group, *, token=None) -> bool:
    if not _is_active_user(user) or source_group is None or target_group is None:
        return False
    if not source_group.is_active or not target_group.is_active:
        return False
    if is_restricted_security_role(user):
        return False
    if token is not None and token.is_group_scoped:
        allowed_ids = token.configured_allowed_group_ids()
        if source_group.pk not in allowed_ids or target_group.pk not in allowed_ids:
            return False
    if is_unrestricted_staff(user, token=token):
        return True
    return bool(
        user_group_role(user, source_group, token=token) == ROLE_MANAGER
        and user_group_role(user, target_group, token=token) == ROLE_MANAGER
    )


def can_transfer_group_ownership(user, group, *, token=None) -> bool:
    return can_manage_group_membership(user, group, token=token)


def can_apply_folder_template(user, group, *, target_folder=None, token=None) -> bool:
    if not can_manage_group_membership(user, group, token=token):
        return False
    if target_folder is not None:
        if target_folder.deleted_at is not None or target_folder.group_id != group.pk:
            return False
    return True


def manageable_groups(user, *, token=None):
    if not _is_active_user(user) or is_restricted_security_role(user):
        return ArchiveGroup.objects.none()
    groups = ArchiveGroup.objects.filter(is_active=True)
    if not (user.is_superuser or user.is_staff):
        non_manager_override = GroupMembership.objects.filter(
            group_id=OuterRef("pk"),
            user=user,
        ).exclude(role=ROLE_MANAGER)
        manager_membership = GroupMembership.objects.filter(
            group_id=OuterRef("pk"),
            user=user,
            role=ROLE_MANAGER,
        )
        groups = groups.filter(
            Exists(manager_membership) | (Q(managers=user) & ~Exists(non_manager_override))
        ).distinct()
    if token is not None and token.is_group_scoped:
        scoped_ids = token.configured_allowed_group_ids()
        if not scoped_ids:
            return ArchiveGroup.objects.none()
        groups = groups.filter(pk__in=scoped_ids)
    return groups


def can_access_recycle_bin(user) -> bool:
    return _is_active_user(user)


def can_purge_recycle_bin(user) -> bool:
    return is_unrestricted_staff(user)


def accessible_recycle_bin_materials(user, *, managed_group_ids=_UNSET, token=None):
    base_qs = accessible_materials(user, include_deleted=True, token=token).filter(deleted_at__isnull=False)
    if not _is_active_user(user) or is_restricted_security_role(user):
        return base_qs.none()
    if is_unrestricted_staff(user, token=token):
        return base_qs
    if token is not None and token.is_group_scoped:
        token_allowed_ids = token_allowed_group_id_set(user, token)
        if not token_allowed_ids:
            return base_qs.none()
        base_qs = base_qs.exclude(
            Exists(
                Material.groups.through.objects.filter(
                    material_id=OuterRef("pk"),
                    archivegroup__is_active=True,
                ).exclude(archivegroup_id__in=token_allowed_ids)
            )
        )
    if managed_group_ids is _UNSET:
        managed_ids = managed_group_id_set(user, token=token)
    else:
        managed_ids = managed_group_ids
    if managed_ids is None:
        return base_qs
    own_folder_group_ids = set(
        base_qs.filter(uploaded_by=user, is_locked=False, folder__isnull=False)
        .values_list("folder__group_id", flat=True)
        .distinct()
    )
    tree_locked_ids: set[int] = set()
    if own_folder_group_ids:
        tree_locked_ids = locked_folder_tree_id_set(
            list(
                Folder.objects.filter(group_id__in=own_folder_group_ids).only(
                    "id", "group_id", "parent_id", "is_locked"
                )
            )
        )
    folder_unlocked_q = Q(folder__isnull=True) | Q(folder__is_locked=False)
    if tree_locked_ids:
        folder_unlocked_q &= Q(folder__isnull=True) | ~Q(folder_id__in=tree_locked_ids)
    own_q = Q(uploaded_by=user) & Q(is_locked=False) & folder_unlocked_q
    # Also ensure downgraded viewer cannot restore own items in recycle bin
    viewer_groups = GroupMembership.objects.filter(user=user, role=ROLE_VIEWER).values("group_id")
    own_q &= ~Exists(
        Material.groups.through.objects.filter(
            material_id=OuterRef("pk"),
            archivegroup_id__in=viewer_groups,
        )
    )
    if not managed_ids:
        return base_qs.filter(own_q)
    managed_q = (
        Exists(
            Material.groups.through.objects.filter(
                material_id=OuterRef("pk"),
                archivegroup_id__in=managed_ids,
            )
        )
        & (Q(folder__isnull=True) | Q(folder__group_id__in=managed_ids))
        & ~Exists(
            Material.groups.through.objects.filter(
                material_id=OuterRef("pk"),
                archivegroup__is_active=True,
            ).exclude(archivegroup_id__in=managed_ids)
        )
    )
    return base_qs.filter(own_q | managed_q)


def accessible_recycle_bin_folders(user, *, managed_group_ids=_UNSET, token=None):
    if not _is_active_user(user) or is_restricted_security_role(user):
        return Folder.objects.none()
    if is_unrestricted_staff(user, token=token):
        return Folder.objects.filter(deleted_at__isnull=False)
    if managed_group_ids is _UNSET:
        managed_ids = managed_group_id_set(user, token=token)
    else:
        managed_ids = managed_group_ids
    if managed_ids is None:
        return Folder.objects.filter(deleted_at__isnull=False)
    if not managed_ids:
        return Folder.objects.none()
    return Folder.objects.filter(deleted_at__isnull=False, group_id__in=managed_ids)


def can_restore_deleted_material(user, material, *, managed_group_ids=_UNSET, token=None) -> bool:
    if not _is_active_user(user) or material is None or material.deleted_at is None:
        return False
    if is_restricted_security_role(user):
        return False
    if managed_group_ids is _UNSET:
        managed_ids = managed_group_id_set(user, token=token)
    else:
        managed_ids = managed_group_ids
    if not can_manage_material(user, material, managed_group_ids=managed_ids, token=token):
        return False
    if not is_unrestricted_staff(user, token=token):
        allowed_ids = set(accessible_groups(user, token=token).values_list("pk", flat=True))
        active_group_ids = {group.pk for group in material.groups.all() if group.is_active}
        if not (active_group_ids & allowed_ids):
            return False
    if managed_ids is not None and material.uploaded_by_id != user.pk:
        if material.folder_id and material.folder and material.folder.group_id not in managed_ids:
            return False
    return True


def accessible_collections(user, *, allowed_group_ids=None, token=None):
    if not _is_active_user(user):
        return MaterialCollection.objects.none()
    qs = MaterialCollection.objects.filter(is_active=True)
    through = MaterialCollection.groups.through.objects.filter(materialcollection_id=OuterRef("pk"))
    if is_restricted_security_role(user):
        qs = qs.exclude(Exists(through.filter(archivegroup__sensitivity=SENSITIVITY_SECRET)))
    if token is not None and token.is_group_scoped:
        effective_ids = token_allowed_group_id_set(user, token)
        if allowed_group_ids is not None:
            effective_ids &= set(allowed_group_ids)
        if not effective_ids:
            return qs.none()
        return qs.filter(Exists(through.filter(archivegroup_id__in=effective_ids)))

    personal_q = ~Exists(through) & Q(created_by=user)
    if allowed_group_ids is not None:
        allowed_list = list(allowed_group_ids)
        if not allowed_list:
            return qs.filter(personal_q)
        return qs.filter(Exists(through.filter(archivegroup_id__in=allowed_list)) | personal_q)
    return qs.filter(Exists(through.filter(archivegroup_id__in=accessible_groups(user).values("pk"))) | personal_q)


def can_manage_collection(user, collection):
    if not _is_active_user(user) or collection is None or not collection.is_active:
        return False
    restricted = is_restricted_security_role(user)
    if "groups" in getattr(collection, "_prefetched_objects_cache", {}):
        groups_list = list(collection.groups.all())
        if not groups_list:
            return collection.created_by_id == user.pk
        if restricted:
            return False
        if is_unrestricted_staff(user):
            return True
        managed_ids = managed_group_id_set(user)
        if not managed_ids:
            return False
        return any(g.is_active and g.pk in managed_ids for g in groups_list)
    if not collection.groups.exists():
        return collection.created_by_id == user.pk
    if restricted:
        return False
    if is_unrestricted_staff(user):
        return True
    managed_ids = managed_group_id_set(user)
    if not managed_ids:
        return False
    return collection.groups.filter(is_active=True, pk__in=managed_ids).exists()


def visible_group_id_set(user, *, token=None):
    """Return allowed ArchiveGroup IDs for UI/export display, or None if unrestricted (staff/superuser)."""
    if not _is_active_user(user):
        return set()
    if is_unrestricted_staff(user, token=token):
        return None
    return set(accessible_groups(user, token=token).values_list("pk", flat=True))


def visible_collection_id_set(user, *, allowed_group_ids=_UNSET, token=None):
    """Return allowed MaterialCollection IDs for UI display, or None if unrestricted (staff/superuser)."""
    if not _is_active_user(user):
        return set()
    if is_unrestricted_staff(user, token=token):
        return None
    if allowed_group_ids is _UNSET:
        group_ids = list(accessible_groups(user, token=token).values_list("pk", flat=True))
    elif allowed_group_ids is None:
        return None
    else:
        group_ids = list(allowed_group_ids)
    return set(accessible_collections(user, allowed_group_ids=group_ids, token=token).values_list("pk", flat=True))


def managed_group_id_set(user, *, token=None):
    """Return manageable ArchiveGroup IDs for collection management UI, or None if unrestricted."""
    if not _is_active_user(user) or is_restricted_security_role(user):
        return set()
    if is_unrestricted_staff(user, token=token):
        return None
    return set(manageable_groups(user, token=token).values_list("pk", flat=True))


def requires_public_upload_confirmation(allowed_groups, selected_groups) -> bool:
    """Require explicit confirmation when uploading/importing to a public group while also having private groups."""
    if not any(getattr(group, "is_public", False) for group in selected_groups):
        return False
    if hasattr(allowed_groups, "filter"):
        return allowed_groups.filter(is_public=False).exists()
    return any(not getattr(group, "is_public", False) for group in allowed_groups)


def requires_public_exposure_confirmation(existing_groups, selected_groups) -> bool:
    """Require explicit confirmation when transitioning an existing material from private-only to public."""
    was_public = any(getattr(group, "is_public", False) for group in existing_groups)
    will_be_public = any(getattr(group, "is_public", False) for group in selected_groups)
    return (not was_public) and will_be_public


def visible_material_groups(user, material, *, allowed_group_ids=_UNSET):
    if allowed_group_ids is _UNSET:
        allowed_group_ids = visible_group_id_set(user)
    groups = sorted(material.groups.all(), key=lambda item: (item.name.casefold(), item.pk))
    return [
        group for group in groups if group.is_active and (allowed_group_ids is None or group.pk in allowed_group_ids)
    ]


def visible_material_collections(user, material, *, allowed_collection_ids=_UNSET):
    if allowed_collection_ids is _UNSET:
        allowed_collection_ids = visible_collection_id_set(user)
    collections = sorted(material.collections.all(), key=lambda item: (item.name.casefold(), item.pk))
    result = []
    for collection in collections:
        if not collection.is_active:
            continue
        if allowed_collection_ids is not None:
            if collection.pk in allowed_collection_ids:
                result.append(collection)
            continue
        # When allowed_collection_ids is None (staff/superuser), still hide personal collections owned by others
        if user is not None and collection.created_by_id != user.pk and not collection.groups.exists():
            continue
        result.append(collection)
    return result


def visible_collection_groups(user, collection, *, allowed_group_ids=_UNSET):
    if allowed_group_ids is _UNSET:
        allowed_group_ids = managed_group_id_set(user)
    groups = sorted(collection.groups.all(), key=lambda item: (item.name.casefold(), item.pk))
    if allowed_group_ids is None:
        return groups
    return [group for group in groups if group.pk in allowed_group_ids]


def find_accessible_hash_matches(
    user,
    hashes,
    *,
    token=None,
    include_can_manage: bool = False,
) -> dict[str, list[dict]]:
    unique_hashes: list[str] = []
    seen_hashes: set[str] = set()
    for raw_hash in hashes or ():
        if not isinstance(raw_hash, str):
            continue
        cleaned = raw_hash.strip().lower()
        if len(cleaned) != 64 or not all(ch in "0123456789abcdef" for ch in cleaned):
            continue
        if cleaned not in seen_hashes:
            seen_hashes.add(cleaned)
            unique_hashes.append(cleaned)
    matches_by_hash: dict[str, list[dict]] = {h: [] for h in unique_hashes}
    if not _is_active_user(user) or not unique_hashes:
        return matches_by_hash

    accessible_qs = accessible_materials(user, token=token)
    versions_qs = (
        MaterialVersion.objects.filter(material__in=accessible_qs, sha256__in=unique_hashes)
        .select_related("material")
        .defer("extracted_text")
        .order_by("material_id", "-version_number", "-pk")
    )
    if include_can_manage:
        versions_qs = versions_qs.prefetch_related("material__groups")
        managed_ids = managed_group_id_set(user, token=token)
    else:
        managed_ids = _UNSET

    seen_per_hash: dict[str, set[int]] = {h: set() for h in unique_hashes}
    for ver in versions_qs:
        if ver.material_id in seen_per_hash[ver.sha256]:
            continue
        seen_per_hash[ver.sha256].add(ver.material_id)
        entry = {
            "material_id": ver.material_id,
            "title": ver.material.title,
            "version_id": ver.pk,
            "version_number": ver.version_number,
            "is_current": ver.pk == ver.material.current_version_id,
        }
        if include_can_manage:
            entry["can_manage"] = can_manage_material(
                user,
                ver.material,
                managed_group_ids=managed_ids,
                token=token,
            )
        matches_by_hash[ver.sha256].append(entry)
    return matches_by_hash
