from datetime import timedelta
import uuid

from django.db import transaction
from django.utils import timezone

from ..models import Folder, Material, MaterialVersion, StarredMaterial
from ..permissions import _UNSET, accessible_collections, accessible_groups, can_manage_material
from .folders import ancestors


def user_access_sets(user, *, token=None):
    is_unrestricted = bool((user.is_staff or user.is_superuser) and not (token is not None and token.is_group_scoped))
    if is_unrestricted:
        return True, None, None
    allowed_group_ids = list(accessible_groups(user, token=token).values_list("pk", flat=True))
    allowed_group_id_set = set(allowed_group_ids)
    allowed_collection_id_set = set(
        accessible_collections(user, allowed_group_ids=allowed_group_ids, token=token).values_list("pk", flat=True)
    )
    return False, allowed_group_id_set, allowed_collection_id_set


def folder_depth_and_path(parent_folder, name: str) -> tuple[int, str]:
    if parent_folder is None:
        return 1, name
    chain = ancestors(parent_folder)
    names = [item.name for item in chain] + [name]
    return len(names), "/".join(names)


def subtree_max_depth_and_path(folder, new_parent, new_name: str, *, deletion_batch=None) -> tuple[int, int]:
    base_depth, base_path = folder_depth_and_path(new_parent, new_name)
    children_map: dict[int, list[tuple[int, str]]] = {}
    qs = Folder.objects.filter(group_id=folder.group_id)
    if deletion_batch is not None:
        qs = qs.filter(deletion_batch=deletion_batch, deleted_at__isnull=False)
    else:
        qs = qs.filter(deleted_at__isnull=True)
    for pk, parent_id, child_name in qs.values_list("pk", "parent_id", "name"):
        if parent_id is not None:
            children_map.setdefault(parent_id, []).append((pk, child_name))

    max_depth = base_depth
    max_path_len = len(base_path)
    stack = [(folder.pk, base_depth, len(base_path))]
    seen = {folder.pk}
    while stack:
        curr_pk, curr_depth, curr_len = stack.pop()
        for child_pk, child_name in children_map.get(curr_pk, []):
            if child_pk in seen:
                continue
            seen.add(child_pk)
            next_depth = curr_depth + 1
            next_len = curr_len + 1 + len(child_name)
            max_depth = max(max_depth, next_depth)
            max_path_len = max(max_path_len, next_len)
            stack.append((child_pk, next_depth, next_len))
    return max_depth, max_path_len


def soft_delete_material(material: Material, *, actor, now=None) -> tuple[str | None, list[int], list[int]]:
    now = now or timezone.now()
    before_deleted_at = material.deleted_at.isoformat() if material.deleted_at else None
    material.deleted_at = now
    material.deleted_by = actor
    material.save(update_fields=["deleted_at", "deleted_by", "updated_at"])
    vids = [material.current_version_id] if material.current_version_id else []
    return before_deleted_at, [material.pk], vids


def restore_single_material(
    material: Material, *, clear_folder_batch: bool = True
) -> tuple[str | None, list[int], list[int]]:
    before_deleted_at = material.deleted_at.isoformat() if material.deleted_at else None
    material.deleted_at = None
    material.deleted_by = None
    update_fields = ["deleted_at", "deleted_by", "updated_at"]
    if clear_folder_batch:
        material.folder_deletion_batch = None
        update_fields.append("folder_deletion_batch")
    material.save(update_fields=update_fields)
    vids = [material.current_version_id] if material.current_version_id else []
    return before_deleted_at, [material.pk], vids


def _bump_facet_catalog_on_commit() -> None:
    from ..views.search import bump_facet_catalog_version

    bump_facet_catalog_version()


def soft_delete_folder_subtree(
    affected_ids: set[int], locked_records: list[Material], *, actor, now=None
) -> tuple[uuid.UUID, list[int], list[int]]:
    token = uuid.uuid4()
    now = now or timezone.now()
    Folder.objects.filter(pk__in=affected_ids).update(deleted_at=now, deletion_batch=token)
    material_ids = []
    version_ids = []
    for item in locked_records:
        item.deleted_at = now
        item.deleted_by = actor
        item.folder_deletion_batch = token
        item.updated_at = now
        material_ids.append(item.pk)
        if item.current_version_id:
            version_ids.append(item.current_version_id)
    if locked_records:
        Material.objects.bulk_update(
            locked_records,
            ["deleted_at", "deleted_by", "folder_deletion_batch", "updated_at"],
        )
    transaction.on_commit(_bump_facet_catalog_on_commit)
    return token, material_ids, version_ids


def restore_folder_batch(
    folder: Folder,
    *,
    final_name: str,
    target_parent: Folder | None,
    batch_folder_ids: set[int],
    locked_materials: list[Material],
    now=None,
) -> tuple[list[int], list[int]]:
    now = now or timezone.now()
    folder.name = final_name
    folder.parent = target_parent
    folder.save()
    Folder.objects.filter(pk__in=batch_folder_ids).update(deleted_at=None, deletion_batch=None)
    material_ids = [item.pk for item in locked_materials]
    version_ids = [item.current_version_id for item in locked_materials if item.current_version_id]
    if material_ids:
        Material.objects.filter(pk__in=material_ids).update(
            deleted_at=None,
            deleted_by=None,
            folder_deletion_batch=None,
            updated_at=now,
        )
    return material_ids, version_ids


def apply_material_star(user, material: Material, *, starred: bool) -> tuple[bool, int]:
    with transaction.atomic():
        if starred:
            _, changed = StarredMaterial.objects.get_or_create(user=user, material=material)
        else:
            deleted, _ = StarredMaterial.objects.filter(user=user, material=material).delete()
            changed = bool(deleted)
        star_count = StarredMaterial.objects.filter(material=material).count()
    return bool(changed), star_count


def can_retry_material_version(
    user,
    material: Material,
    version: MaterialVersion | None,
    *,
    now=None,
    managed_group_ids=_UNSET,
    token=None,
) -> bool:
    if version is None or not can_manage_material(user, material, managed_group_ids=managed_group_ids, token=token):
        return False
    if version.status == MaterialVersion.Status.FAILED:
        return True
    if version.status in {MaterialVersion.Status.PENDING, MaterialVersion.Status.PROCESSING}:
        if user.is_staff or user.is_superuser:
            return True
        now = now or timezone.now()
        return version.created_at <= now - timedelta(minutes=10)
    return False
