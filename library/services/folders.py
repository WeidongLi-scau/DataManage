import unicodedata

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count

from library.models import ArchiveGroup, Folder
from library.permissions import accessible_groups, accessible_materials, token_allowed_group_id_set

MAX_FOLDER_DEPTH = 20
MAX_FOLDER_PATH_LENGTH = 2048


def clean_name(value):
    value = unicodedata.normalize("NFC", value).strip()
    if (
        not value
        or value in {".", ".."}
        or len(value) > 160
        or any(char in value for char in "/\\\x00")
        or any(ord(char) < 32 for char in value)
    ):
        raise ValidationError("名称须为 1–160 个字符，不能包含斜杠、控制字符或使用 .、..。")
    return value


def visible_folders(user, *, allowed_group_ids=None, token=None):
    qs = Folder.objects.filter(deleted_at__isnull=True).select_related("group", "parent")
    if token is not None and token.is_group_scoped:
        effective_ids = token_allowed_group_id_set(user, token)
        if allowed_group_ids is not None:
            effective_ids &= set(allowed_group_ids)
        if not effective_ids:
            return qs.none()
        return qs.filter(group_id__in=effective_ids)
    if allowed_group_ids is not None:
        if not allowed_group_ids:
            return qs.none()
        return qs.filter(group_id__in=allowed_group_ids)
    return qs.filter(group__in=accessible_groups(user))


def folder_choices(user, group=None, *, allowed_group_ids=None, group_verified=False, token=None, group_map=None):
    if group is not None and group_verified:
        if token is not None and token.is_group_scoped and group.pk not in token.configured_allowed_group_ids():
            folders = []
        else:
            folders = list(Folder.objects.filter(group=group, deleted_at__isnull=True).select_related("group"))
    elif group_map is not None and group is None and token is None and allowed_group_ids is not None:
        if not allowed_group_ids:
            folders = []
        else:
            folders = list(Folder.objects.filter(deleted_at__isnull=True, group_id__in=allowed_group_ids))
            for folder in folders:
                if folder.group_id in group_map:
                    Folder.group.field.set_cached_value(folder, group_map[folder.group_id])
    else:
        qs = (
            visible_folders(user, allowed_group_ids=allowed_group_ids, token=token)
            .select_related(None)
            .select_related("group")
        )
        folders = list(qs.filter(group=group) if group else qs)
    by_id = {folder.pk: folder for folder in folders}
    for folder in folders:
        names, seen, current = [], set(), folder
        while current and current.pk not in seen:
            seen.add(current.pk)
            names.append(current.name)
            current = by_id.get(current.parent_id)
        folder.display_path = " / ".join(reversed(names))
    return sorted(folders, key=lambda folder: (folder.group_id, folder.display_path.casefold()))


def can_create(user, group, *, token=None):
    if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return False
    if group is None or not group.is_active:
        return False
    if token is not None and token.is_group_scoped:
        if group.pk not in token.configured_allowed_group_ids():
            return False
    return (
        user.is_staff
        or user.is_superuser
        or group.members.filter(pk=user.pk).exists()
        or group.managers.filter(pk=user.pk).exists()
    )


def can_manage_folder(user, folder, *, token=None):
    if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return False
    if folder is None or not folder.group.is_active:
        return False
    if token is not None and token.is_group_scoped:
        if folder.group_id not in token.configured_allowed_group_ids():
            return False
    return (
        user.is_staff
        or user.is_superuser
        or folder.created_by_id == user.pk
        or folder.group.managers.filter(pk=user.pk).exists()
    )


def descendants(folder, include_deleted=False):
    query = Folder.objects.filter(group_id=folder.group_id)
    if not include_deleted:
        query = query.filter(deleted_at__isnull=True)
    children = {}
    for pk, parent in query.values_list("pk", "parent_id"):
        children.setdefault(parent, []).append(pk)
    found, pending = set(), [folder.pk]
    while pending:
        pk = pending.pop()
        if pk in found:
            continue
        found.add(pk)
        pending.extend(children.get(pk, []))
    return found


def ancestors(folder):
    result, seen = [], set()
    while folder and folder.pk not in seen:
        seen.add(folder.pk)
        result.append(folder)
        folder = folder.parent
    return list(reversed(result))


def folder_path(folder):
    return " / ".join([folder.group.name] + [item.name for item in ancestors(folder)]) if folder else "待整理"


def build_folder_path_map(folder_ids) -> dict[int, str]:
    requested = [int(fid) for fid in dict.fromkeys(folder_ids) if fid is not None]
    if not requested:
        return {}
    by_id: dict[int, Folder] = {}
    pending = set(requested)
    for _ in range(32):
        missing = pending - set(by_id)
        if not missing:
            break
        loaded = list(Folder.objects.filter(pk__in=missing).select_related("group"))
        if not loaded:
            break
        next_pending: set[int] = set()
        for folder in loaded:
            by_id[folder.pk] = folder
            if folder.parent_id is not None and folder.parent_id not in by_id:
                next_pending.add(folder.parent_id)
        pending = next_pending

    path_map: dict[int, str] = {}
    for fid in requested:
        curr = by_id.get(fid)
        if curr is None:
            continue
        names: list[str] = []
        seen: set[int] = set()
        root = curr
        while curr is not None and curr.pk not in seen:
            seen.add(curr.pk)
            names.append(curr.name)
            root = curr
            curr = by_id.get(curr.parent_id) if curr.parent_id is not None else None
        names.reverse()
        path_map[fid] = " / ".join([root.group.name, *names])
    return path_map


def folder_depth_and_path(parent_folder, name: str) -> tuple[int, str]:
    if parent_folder is None:
        return 1, name
    chain = ancestors(parent_folder)
    names = [item.name for item in chain] + [name]
    return len(names), "/".join(names)


def validate_folder_depth_and_path(
    parent_folder,
    name: str,
    *,
    max_depth: int = MAX_FOLDER_DEPTH,
    max_path_length: int = MAX_FOLDER_PATH_LENGTH,
) -> tuple[int, str]:
    depth, rel_path = folder_depth_and_path(parent_folder, name)
    if depth > max_depth or len(rel_path) > max_path_length:
        raise ValidationError(f"目录层级（最多 {max_depth} 层）或路径长度（最多 {max_path_length} 字符）超出限制。")
    return depth, rel_path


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


def validate_subtree_depth_and_path(
    folder,
    new_parent,
    new_name: str,
    *,
    deletion_batch=None,
    max_depth: int = MAX_FOLDER_DEPTH,
    max_path_length: int = MAX_FOLDER_PATH_LENGTH,
) -> tuple[int, int]:
    max_depth_val, max_path_len = subtree_max_depth_and_path(
        folder,
        new_parent,
        new_name,
        deletion_batch=deletion_batch,
    )
    if max_depth_val > max_depth or max_path_len > max_path_length:
        raise ValidationError(f"目录层级（最多 {max_depth} 层）或路径长度（最多 {max_path_length} 字符）超出限制。")
    return max_depth_val, max_path_len


def folder_material_counts(
    user,
    folders,
    *,
    all_folders=None,
    allowed_group_ids=None,
    token=None,
) -> tuple[dict[int, int], dict[int, int]]:
    target_folders = list(folders)
    if not target_folders:
        return {}, {}
    tree_folders = list(all_folders) if all_folders is not None else target_folders
    tree_by_id = {folder.pk: folder for folder in tree_folders if getattr(folder, "pk", None) is not None}
    for folder in target_folders:
        if getattr(folder, "pk", None) is not None and folder.pk not in tree_by_id:
            tree_by_id[folder.pk] = folder
    if not tree_by_id:
        return {}, {}

    group_ids = {folder.group_id for folder in tree_by_id.values() if getattr(folder, "group_id", None) is not None}
    if not group_ids:
        empty = {pk: 0 for pk in tree_by_id}
        return empty, dict(empty)

    base_qs = (
        accessible_materials(user, allowed_group_ids=allowed_group_ids, token=token)
        .select_related(None)
        .prefetch_related(None)
        .defer(None)
        .filter(folder_id__isnull=False, folder__deleted_at__isnull=True, folder__group_id__in=group_ids)
    )
    raw_counts = dict(base_qs.values("folder_id").annotate(total=Count("pk")).values_list("folder_id", "total"))

    direct_counts = {pk: int(raw_counts.get(pk, 0)) for pk in tree_by_id}
    children_map: dict[int, list[int]] = {}
    for folder in tree_by_id.values():
        if folder.parent_id in tree_by_id:
            children_map.setdefault(folder.parent_id, []).append(folder.pk)

    subtree_counts: dict[int, int] = {}
    visited: set[int] = set()
    for root_pk in tree_by_id:
        if root_pk in visited:
            continue
        stack: list[tuple[int, bool]] = [(root_pk, False)]
        in_path: set[int] = set()
        while stack:
            curr_pk, expanded = stack.pop()
            if expanded:
                in_path.discard(curr_pk)
                if curr_pk in visited:
                    continue
                visited.add(curr_pk)
                total = direct_counts.get(curr_pk, 0)
                for child_pk in children_map.get(curr_pk, []):
                    total += subtree_counts.get(child_pk, 0)
                subtree_counts[curr_pk] = total
            else:
                if curr_pk in visited or curr_pk in in_path:
                    continue
                in_path.add(curr_pk)
                stack.append((curr_pk, True))
                for child_pk in children_map.get(curr_pk, []):
                    if child_pk not in visited and child_pk not in in_path:
                        stack.append((child_pk, False))
    return direct_counts, subtree_counts


def annotate_folder_material_counts(
    user,
    folders,
    *,
    all_folders=None,
    allowed_group_ids=None,
    token=None,
) -> tuple[dict[int, int], dict[int, int]]:
    target_folders = list(folders)
    all_list = list(all_folders) if all_folders is not None else None
    direct_counts, subtree_counts = folder_material_counts(
        user,
        target_folders,
        all_folders=all_list,
        allowed_group_ids=allowed_group_ids,
        token=token,
    )
    for folder in target_folders:
        folder.direct_material_count = direct_counts.get(folder.pk, 0)
        folder.subtree_material_count = subtree_counts.get(folder.pk, 0)
    if all_list is not None:
        for folder in all_list:
            folder.direct_material_count = direct_counts.get(folder.pk, 0)
            folder.subtree_material_count = subtree_counts.get(folder.pk, 0)
    return direct_counts, subtree_counts


def create_folder(group, parent, name, user, description=""):
    name = clean_name(name)
    normalized = name.casefold()
    if parent is not None and parent.group_id != group.pk:
        raise ValidationError("上级目录不属于当前项目或已删除。")
    with transaction.atomic():
        ArchiveGroup.objects.select_for_update().get(pk=group.pk)
        locked_parent = None
        if parent is not None:
            locked_parent = (
                Folder.objects.select_for_update().filter(pk=parent.pk, group=group, deleted_at__isnull=True).first()
            )
            if locked_parent is None:
                raise ValidationError("上级目录不属于当前项目或已删除。")
        validate_folder_depth_and_path(locked_parent, name)
        if Folder.objects.filter(
            group=group, parent=locked_parent, normalized_name=normalized, deleted_at__isnull=True
        ).exists():
            raise ValidationError("同级目录已有相同名称，请更换名称。")
        try:
            with transaction.atomic():
                return Folder.objects.create(
                    group=group, parent=locked_parent, name=name, description=description, created_by=user
                )
        except IntegrityError as exc:
            raise ValidationError("同级目录已有相同名称，请更换名称。") from exc


def get_or_create_folder(group, parent, name, user, description=""):
    name = clean_name(name)
    normalized = name.casefold()
    if parent is not None and parent.group_id != group.pk:
        raise ValidationError("上级目录不属于当前项目或已删除。")
    with transaction.atomic():
        ArchiveGroup.objects.select_for_update().get(pk=group.pk)
        locked_parent = None
        if parent is not None:
            locked_parent = (
                Folder.objects.select_for_update().filter(pk=parent.pk, group=group, deleted_at__isnull=True).first()
            )
            if locked_parent is None:
                raise ValidationError("上级目录不属于当前项目或已删除。")
        existing = (
            Folder.objects.select_for_update()
            .filter(
                group=group,
                parent=locked_parent,
                normalized_name=normalized,
                deleted_at__isnull=True,
            )
            .first()
        )
        if existing is not None:
            return existing, False
        validate_folder_depth_and_path(locked_parent, name)
        try:
            with transaction.atomic():
                folder = Folder.objects.create(
                    group=group,
                    parent=locked_parent,
                    name=name,
                    description=description,
                    created_by=user,
                )
            return folder, True
        except IntegrityError:
            existing = Folder.objects.filter(
                group=group,
                parent=locked_parent,
                normalized_name=normalized,
                deleted_at__isnull=True,
            ).first()
            if existing is not None:
                return existing, False
            raise


def upload_parts(raw_path):
    if not raw_path:
        return []
    if len(raw_path) > MAX_FOLDER_PATH_LENGTH or "\\" in raw_path or raw_path.startswith("/"):
        raise ValidationError("文件夹路径无效。")
    parts = raw_path.split("/")
    if len(parts) > (MAX_FOLDER_DEPTH + 1) or any(not part or part in {".", ".."} for part in parts):
        raise ValidationError(f"文件夹路径无效或层级超过 {MAX_FOLDER_DEPTH} 层。")
    for part in parts[:-1]:
        clean_name(part)
    if any(ord(char) < 32 for char in parts[-1]):
        raise ValidationError("文件名包含无效字符。")
    return parts


def resolve_upload_folder(base, parts, user):
    with transaction.atomic():
        ArchiveGroup.objects.select_for_update().get(pk=base.group_id)
        parent = (
            Folder.objects.select_for_update()
            .filter(pk=base.pk, group_id=base.group_id, deleted_at__isnull=True)
            .first()
        )
        if parent is None:
            raise ValidationError("目标文件夹已删除或不可用。")
        for name in parts[:-1]:
            parent, _ = get_or_create_folder(base.group, parent, name, user)
        return parent
