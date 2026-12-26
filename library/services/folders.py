import unicodedata

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count
from django.urls import reverse

from library.models import ArchiveGroup, AuditLog, Folder, FolderTemplate
from library.permissions import (
    ROLE_MANAGER,
    accessible_groups,
    accessible_materials,
    can_apply_folder_template,
    can_create_folder_in_group,
    can_publish_to_group,
    can_write_folder,
    is_folder_tree_locked,
    is_restricted_security_role,
    is_unrestricted_staff,
    locked_folder_tree_id_set,
    token_allowed_group_id_set,
    user_group_role,
)

DEFAULT_INBOX_NAME = "待整理资料"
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
    tree_locked_ids = locked_folder_tree_id_set(folders)
    for folder in folders:
        names, seen, current = [], set(), folder
        while current and current.pk not in seen:
            seen.add(current.pk)
            names.append(current.name)
            current = by_id.get(current.parent_id)
        folder.display_path = " / ".join(reversed(names))
        folder.tree_is_locked = folder.pk in tree_locked_ids
    return sorted(folders, key=lambda folder: (folder.group_id, folder.display_path.casefold()))


def can_create(user, group, *, parent=None, token=None):
    return can_create_folder_in_group(user, group, parent=parent, token=token)


def can_manage_folder(user, folder, *, token=None):
    if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return False
    if folder is None or folder.deleted_at is not None or not folder.group.is_active:
        return False
    if is_restricted_security_role(user):
        return False
    if token is not None and token.is_group_scoped:
        if folder.group_id not in token.configured_allowed_group_ids():
            return False
    if is_unrestricted_staff(user, token=token):
        return True
    role = user_group_role(user, folder.group, token=token)
    if role == ROLE_MANAGER:
        return True
    if is_folder_tree_locked(folder):
        return False
    return bool(folder.created_by_id == user.pk and role is not None and role != "viewer")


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
    if user is not None and is_restricted_security_role(user):
        raise ValidationError("系统运维员或安全审计员无权创建业务目录。")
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
        if user is not None and not can_create_folder_in_group(user, group, parent=locked_parent):
            if locked_parent is not None and is_folder_tree_locked(locked_parent):
                raise ValidationError("上级目录已锁定，仅项目组负责人或管理员可创建子目录。")
            raise ValidationError("你没有权限在该项目组创建目录。")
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


def get_or_create_folder(
    group,
    parent,
    name,
    user,
    description="",
    *,
    allow_public_root_inbox: bool = False,
):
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
            if not can_write_folder(user, existing):
                raise ValidationError("目标目录已锁定或你没有写入权限。")
            return existing, False
        if locked_parent is not None and is_folder_tree_locked(locked_parent):
            if not can_create_folder_in_group(user, group, parent=locked_parent):
                raise ValidationError("上级目录已锁定，仅项目组负责人或管理员可创建子目录。")
        is_allowed_public_inbox = bool(
            allow_public_root_inbox
            and locked_parent is None
            and name == DEFAULT_INBOX_NAME
            and can_publish_to_group(user, group)
        )
        if not is_allowed_public_inbox and not can_create_folder_in_group(user, group, parent=locked_parent):
            raise ValidationError("你没有权限在该项目组创建目录。")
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
                if not can_write_folder(user, existing):
                    raise ValidationError("目标目录已锁定或你没有写入权限。")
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
        if not can_write_folder(user, parent):
            raise ValidationError("目标文件夹已锁定或你没有写入权限。")
        for name in parts[:-1]:
            parent, _ = get_or_create_folder(base.group, parent, name, user, allow_public_root_inbox=False)
        return parent


def _parse_template_node_name(raw_value: str) -> tuple[str, bool]:
    text = str(raw_value or "").strip()
    is_required = False
    if text.startswith("*"):
        is_required = True
        text = text[1:].strip()
    lowered = text.casefold()
    for suffix in ("[必交]", "[required]"):
        if lowered.endswith(suffix):
            is_required = True
            text = text[: -len(suffix)].strip()
            break
    return text, is_required


def _parse_template_nodes(
    raw_nodes,
    *,
    base_depth: int,
    base_rel: str,
    max_depth: int = MAX_FOLDER_DEPTH,
    max_path_length: int = MAX_FOLDER_PATH_LENGTH,
) -> list[dict]:
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise ValidationError("目录模板结构不能为空。")

    def _walk(nodes, parent_depth: int, parent_rel: str) -> list[dict]:
        parsed: list[dict] = []
        seen_names: set[str] = set()
        for entry in nodes:
            if isinstance(entry, str):
                raw_name, is_required = _parse_template_node_name(entry)
                desc = ""
                children_raw = []
            elif isinstance(entry, dict):
                raw_name, name_required = _parse_template_node_name(entry.get("name", ""))
                is_required = bool(entry.get("required")) or name_required
                desc = str(entry.get("description") or "").replace("\x00", "").strip()[:500]
                children_raw = entry.get("children") or []
                if not isinstance(children_raw, list):
                    raise ValidationError("目录模板子节点必须是列表。")
            else:
                raise ValidationError("目录模板节点格式无效。")
            cleaned = clean_name(str(raw_name))
            key = cleaned.casefold()
            if key in seen_names:
                raise ValidationError(f"目录模板同级存在重复名称：{cleaned}")
            seen_names.add(key)

            node_depth = parent_depth + 1
            node_rel = f"{parent_rel}/{cleaned}" if parent_rel else cleaned
            if node_depth > max_depth or len(node_rel) > max_path_length:
                raise ValidationError(
                    f"模板目录层级（最多 {max_depth} 层）或路径长度（最多 {max_path_length} 字符）超出限制。"
                )
            parsed_children = _walk(children_raw, node_depth, node_rel) if children_raw else []
            parsed.append(
                {
                    "name": cleaned,
                    "description": desc,
                    "required": is_required,
                    "children": parsed_children,
                }
            )
        return parsed

    return _walk(raw_nodes, base_depth, base_rel)


def _bump_facet_catalog_on_commit() -> None:
    from library.views.search import bump_facet_catalog_version

    bump_facet_catalog_version()


def _node_subtree_has_required(node: dict) -> bool:
    if node.get("required"):
        return True
    return any(_node_subtree_has_required(child) for child in node.get("children") or [])


def preview_folder_template_application(
    user,
    group: ArchiveGroup,
    template: FolderTemplate,
    *,
    parent_folder: Folder | None = None,
    token=None,
) -> dict:
    """Preview applying a FolderTemplate to an existing group/folder (matched existing vs missing)."""
    if not can_apply_folder_template(user, group, target_folder=parent_folder, token=token):
        raise PermissionDenied("仅项目组负责人或管理员可预览或应用目录模板。")
    if template is None or not template.is_active:
        raise ValidationError("目录模板不存在或已停用。")
    if template.group_id is not None and template.group_id != group.pk:
        raise ValidationError("该目录模板不属于当前项目组。")

    if parent_folder is not None:
        if parent_folder.group_id != group.pk or parent_folder.deleted_at is not None:
            raise ValidationError("目标上级目录已删除或不可用。")
        base_depth, base_rel = folder_depth_and_path(parent_folder.parent, parent_folder.name)
    else:
        base_depth, base_rel = 0, ""

    tree = _parse_template_nodes(
        template.structure_json,
        base_depth=base_depth,
        base_rel=base_rel,
        max_depth=MAX_FOLDER_DEPTH,
        max_path_length=MAX_FOLDER_PATH_LENGTH,
    )

    existing_folders = list(
        Folder.objects.filter(group=group, deleted_at__isnull=True)
        .only("id", "group_id", "parent_id", "name", "normalized_name", "template_id")
        .order_by("name", "pk")
    )
    by_id = {f.pk: f for f in existing_folders}
    by_parent_norm: dict[tuple[int | None, str], Folder] = {}
    for f in existing_folders:
        norm = (f.normalized_name or f.name.strip().casefold()).casefold()
        by_parent_norm[(f.parent_id, norm)] = f

    prefix_parts: list[str] = []
    if parent_folder is not None:
        curr = by_id.get(parent_folder.pk)
        seen: set[int] = set()
        while curr is not None and curr.pk not in seen:
            seen.add(curr.pk)
            prefix_parts.append(curr.name)
            curr = by_id.get(curr.parent_id) if curr.parent_id is not None else None
        prefix_parts.reverse()

    matched_items: list[dict] = []
    missing_items: list[dict] = []

    def _walk_preview(nodes: list[dict], curr_parent_id: int | None, rel_parts: list[str]):
        for node in nodes:
            matched = by_parent_norm.get((curr_parent_id, node["name"].casefold())) if curr_parent_id != -1 else None
            next_parts = [*rel_parts, matched.name if matched else node["name"]]
            full_path = " / ".join([*prefix_parts, *next_parts])
            if matched is not None:
                matched_items.append(
                    {
                        "name": matched.name,
                        "path": full_path,
                        "folder_id": matched.pk,
                        "required": bool(node["required"]),
                        "already_bound": matched.template_id == template.pk,
                    }
                )
            else:
                missing_items.append(
                    {
                        "name": node["name"],
                        "path": full_path,
                        "required": bool(node["required"]),
                    }
                )
            if node["children"]:
                _walk_preview(node["children"], matched.pk if matched is not None else -1, next_parts)

    _walk_preview(tree, parent_folder.pk if parent_folder else None, [])
    return {
        "template_id": template.pk,
        "template_name": template.name,
        "group_id": group.pk,
        "parent_folder_id": parent_folder.pk if parent_folder else None,
        "total_count": len(matched_items) + len(missing_items),
        "matched_count": len(matched_items),
        "missing_count": len(missing_items),
        "required_total_count": sum(1 for item in matched_items + missing_items if item["required"]),
        "required_missing_count": sum(1 for item in missing_items if item["required"]),
        "matched_items": matched_items,
        "missing_items": missing_items,
    }


def apply_folder_template(
    user,
    group: ArchiveGroup,
    template: FolderTemplate,
    *,
    parent_folder: Folder | None = None,
    token=None,
) -> dict:
    """Apply a FolderTemplate under group (or parent_folder) enforcing depth, path length, and locks."""
    if not can_apply_folder_template(user, group, target_folder=parent_folder, token=token):
        raise PermissionDenied("仅项目组负责人或管理员可应用目录模板。")
    if template is None or not template.is_active:
        raise ValidationError("目录模板不存在或已停用。")
    if template.group_id is not None and template.group_id != group.pk:
        raise ValidationError("该目录模板不属于当前项目组。")

    if parent_folder is not None:
        base_depth, base_rel = folder_depth_and_path(parent_folder.parent, parent_folder.name)
    else:
        base_depth, base_rel = 0, ""

    tree = _parse_template_nodes(
        template.structure_json,
        base_depth=base_depth,
        base_rel=base_rel,
        max_depth=MAX_FOLDER_DEPTH,
        max_path_length=MAX_FOLDER_PATH_LENGTH,
    )

    created_count = 0
    reused_count = 0
    applied_folders: list[Folder] = []

    with transaction.atomic():
        ArchiveGroup.objects.select_for_update().get(pk=group.pk)
        locked_parent = None
        if parent_folder is not None:
            locked_parent = (
                Folder.objects.select_for_update()
                .filter(pk=parent_folder.pk, group_id=group.pk, deleted_at__isnull=True)
                .first()
            )
            if locked_parent is None:
                raise ValidationError("目标上级目录已删除或不可用。")
            if not can_apply_folder_template(user, group, target_folder=locked_parent, token=token):
                raise PermissionDenied("仅项目组负责人或管理员可应用目录模板。")

        def _create_level(nodes: list[dict], curr_parent: Folder | None):
            nonlocal created_count, reused_count
            for node in nodes:
                folder_obj, was_created = get_or_create_folder(
                    group,
                    curr_parent,
                    node["name"],
                    user,
                    description=node["description"],
                    allow_public_root_inbox=False,
                )
                if folder_obj.template_id != template.pk:
                    folder_obj.template = template
                    folder_obj.save(update_fields=["template"])
                if was_created:
                    created_count += 1
                else:
                    reused_count += 1
                applied_folders.append(folder_obj)
                if node["children"]:
                    _create_level(node["children"], folder_obj)

        _create_level(tree, locked_parent)

        AuditLog.objects.create(
            actor=user,
            action="folder.template.apply",
            object_type="Folder" if locked_parent else "ArchiveGroup",
            object_id=str(locked_parent.pk if locked_parent else group.pk),
            details={
                "template_id": template.pk,
                "template_name": template.name,
                "group_id": group.pk,
                "parent_folder_id": locked_parent.pk if locked_parent else None,
                "created_count": created_count,
                "reused_count": reused_count,
            },
        )
        transaction.on_commit(_bump_facet_catalog_on_commit)

    return {
        "template_id": template.pk,
        "group_id": group.pk,
        "parent_folder_id": locked_parent.pk if locked_parent else None,
        "created_count": created_count,
        "reused_count": reused_count,
        "matched_count": reused_count,
        "folders": applied_folders,
    }


def backfill_missing_template_folders(
    user,
    group: ArchiveGroup,
    *,
    template: FolderTemplate | None = None,
    parent_folder: Folder | None = None,
    token=None,
) -> dict:
    """Create missing required deliverable folders on an existing template-bound project (or bind template)."""
    if not can_apply_folder_template(user, group, target_folder=parent_folder, token=token):
        raise PermissionDenied("仅项目组负责人或管理员可补齐模板必交目录。")
    if template is not None:
        if not template.is_active:
            raise ValidationError("目录模板不存在或已停用。")
        if template.group_id is not None and template.group_id != group.pk:
            raise ValidationError("该目录模板不属于当前项目组。")

    created_count = 0
    reused_count = 0
    backfilled_folders: list[Folder] = []
    processed_template_ids: list[int] = []

    with transaction.atomic():
        ArchiveGroup.objects.select_for_update().get(pk=group.pk)
        locked_parent = None
        if parent_folder is not None:
            locked_parent = (
                Folder.objects.select_for_update()
                .filter(pk=parent_folder.pk, group_id=group.pk, deleted_at__isnull=True)
                .first()
            )
            if locked_parent is None:
                raise ValidationError("目标上级目录已删除或不可用。")
            if not can_apply_folder_template(user, group, target_folder=locked_parent, token=token):
                raise PermissionDenied("仅项目组负责人或管理员可补齐模板必交目录。")

        folders_list = list(
            Folder.objects.filter(group=group, deleted_at__isnull=True)
            .only("id", "group_id", "parent_id", "name", "normalized_name", "template_id")
            .order_by("name", "pk")
        )
        by_id = {f.pk: f for f in folders_list}

        target_runs: list[tuple[FolderTemplate, Folder | None]] = []
        if template is not None:
            target_runs.append((template, locked_parent))
        else:
            bound_template_ids = sorted({f.template_id for f in folders_list if f.template_id})
            if not bound_template_ids:
                raise ValidationError("当前项目尚未关联任何目录模板，请先选择一个目录模板并应用。")
            templates_by_id = {
                t.pk: t
                for t in FolderTemplate.objects.filter(pk__in=bound_template_ids, is_active=True).order_by("name", "pk")
            }
            if not templates_by_id:
                raise ValidationError("当前项目关联的目录模板已停用或不存在，请重新选择模板。")
            for tpl_id, tpl in templates_by_id.items():
                parsed_nodes = _parse_template_nodes(tpl.structure_json, base_depth=0, base_rel="")
                top_norms = {node["name"].casefold() for node in parsed_nodes}
                app_parent_ids: list[int | None] = []
                seen_parents: set[int | None] = set()
                for f in folders_list:
                    if f.template_id != tpl_id:
                        continue
                    p_obj = by_id.get(f.parent_id) if f.parent_id is not None else None
                    norm = (f.normalized_name or f.name.strip().casefold()).casefold()
                    if (p_obj is None or p_obj.template_id != tpl_id) and norm in top_norms:
                        if f.parent_id not in seen_parents:
                            seen_parents.add(f.parent_id)
                            app_parent_ids.append(f.parent_id)
                if not app_parent_ids:
                    app_parent_ids = [locked_parent.pk if locked_parent else None]
                for pid in app_parent_ids:
                    if locked_parent is not None and pid != locked_parent.pk:
                        continue
                    p_folder = by_id.get(pid) if pid is not None else None
                    target_runs.append((tpl, p_folder))

        for tpl, run_parent in target_runs:
            if run_parent is not None:
                base_depth, base_rel = folder_depth_and_path(run_parent.parent, run_parent.name)
            else:
                base_depth, base_rel = 0, ""
            tree = _parse_template_nodes(
                tpl.structure_json,
                base_depth=base_depth,
                base_rel=base_rel,
                max_depth=MAX_FOLDER_DEPTH,
                max_path_length=MAX_FOLDER_PATH_LENGTH,
            )
            has_any_required = any(_node_subtree_has_required(n) for n in tree)

            def _ensure_required_level(
                nodes: list[dict], curr_parent: Folder | None, _tpl=tpl, _req_only=has_any_required
            ):
                nonlocal created_count, reused_count
                for node in nodes:
                    if _req_only and not _node_subtree_has_required(node):
                        continue
                    folder_obj, was_created = get_or_create_folder(
                        group,
                        curr_parent,
                        node["name"],
                        user,
                        description=node["description"],
                        allow_public_root_inbox=False,
                    )
                    if (
                        was_created
                        or folder_obj.template_id is None
                        or (template is not None and folder_obj.template_id != _tpl.pk)
                    ):
                        if folder_obj.template_id != _tpl.pk:
                            folder_obj.template = _tpl
                            folder_obj.save(update_fields=["template"])
                    if was_created:
                        created_count += 1
                    else:
                        reused_count += 1
                    backfilled_folders.append(folder_obj)
                    if node["children"]:
                        _ensure_required_level(node["children"], folder_obj)

            _ensure_required_level(tree, run_parent)
            if tpl.pk not in processed_template_ids:
                processed_template_ids.append(tpl.pk)

        AuditLog.objects.create(
            actor=user,
            action="folder.template.backfill",
            object_type="Folder" if locked_parent else "ArchiveGroup",
            object_id=str(locked_parent.pk if locked_parent else group.pk),
            details={
                "group_id": group.pk,
                "template_ids": processed_template_ids,
                "parent_folder_id": locked_parent.pk if locked_parent else None,
                "created_count": created_count,
                "reused_count": reused_count,
            },
        )
        transaction.on_commit(_bump_facet_catalog_on_commit)

    return {
        "group_id": group.pk,
        "template_ids": processed_template_ids,
        "parent_folder_id": locked_parent.pk if locked_parent else None,
        "created_count": created_count,
        "reused_count": reused_count,
        "matched_count": reused_count,
        "folders": backfilled_folders,
    }


def _extract_required_template_tree(raw_nodes) -> tuple[list[dict], bool]:
    if not isinstance(raw_nodes, list) or not raw_nodes:
        return [], False
    has_required = False

    def _walk(nodes) -> list[dict]:
        nonlocal has_required
        out: list[dict] = []
        for entry in nodes:
            if isinstance(entry, str):
                raw_name, is_required = _parse_template_node_name(entry)
                children_raw = []
            elif isinstance(entry, dict):
                raw_name, name_req = _parse_template_node_name(entry.get("name", ""))
                is_required = bool(entry.get("required")) or name_req
                children_raw = entry.get("children") or []
                if not isinstance(children_raw, list):
                    children_raw = []
            else:
                continue
            cleaned = unicodedata.normalize("NFC", str(raw_name)).strip()
            if not cleaned:
                continue
            if is_required:
                has_required = True
            children = _walk(children_raw) if children_raw else []
            out.append(
                {
                    "name": cleaned,
                    "normalized_name": cleaned.casefold(),
                    "required": is_required,
                    "children": children,
                }
            )
        return out

    return _walk(raw_nodes), has_required


def compute_deliverable_checklist(
    user,
    group: ArchiveGroup,
    *,
    all_folders=None,
    direct_counts: dict[int, int] | None = None,
    subtree_counts: dict[int, int] | None = None,
    parent_folder: Folder | None = None,
    allowed_group_ids=None,
    token=None,
) -> dict | None:
    """Compute batched FolderTemplate deliverable checklist & completion progress (<= 1-2 SQL queries)."""
    if group is None or not getattr(group, "pk", None):
        return None
    if all_folders is not None:
        folders_list = [f for f in all_folders if getattr(f, "group_id", None) == group.pk]
    else:
        folders_list = list(
            Folder.objects.filter(group=group, deleted_at__isnull=True)
            .only("id", "group_id", "parent_id", "name", "normalized_name", "template_id")
            .order_by("name", "pk")
        )
    if not folders_list:
        return None

    template_ids = {f.template_id for f in folders_list if getattr(f, "template_id", None)}
    if not template_ids:
        return None

    templates = {t.pk: t for t in FolderTemplate.objects.filter(pk__in=template_ids, is_active=True)}
    if not templates:
        return None

    parsed_templates: dict[int, tuple[FolderTemplate, list[dict]]] = {}
    for tpl_id, tpl in templates.items():
        tree, has_req = _extract_required_template_tree(tpl.structure_json)
        if has_req and tree:
            parsed_templates[tpl_id] = (tpl, tree)
    if not parsed_templates:
        return None

    if subtree_counts is None:
        direct_counts, subtree_counts = folder_material_counts(
            user,
            folders_list,
            all_folders=folders_list,
            allowed_group_ids=allowed_group_ids,
            token=token,
        )

    by_id = {f.pk: f for f in folders_list}
    by_parent_norm: dict[tuple[int | None, str], Folder] = {}
    for f in folders_list:
        norm = (f.normalized_name or f.name.strip().casefold()).casefold()
        by_parent_norm[(f.parent_id, norm)] = f

    subtree_filter_ids: set[int] | None = None
    if parent_folder is not None and parent_folder.group_id == group.pk:
        children_map: dict[int | None, list[int]] = {}
        for f in folders_list:
            children_map.setdefault(f.parent_id, []).append(f.pk)
        subtree_filter_ids = set()
        stack = [parent_folder.pk]
        while stack:
            curr = stack.pop()
            if curr in subtree_filter_ids:
                continue
            subtree_filter_ids.add(curr)
            stack.extend(children_map.get(curr, []))

    items: list[dict] = []
    seen_keys: set[tuple] = set()

    for tpl_id, (tpl, tree) in sorted(parsed_templates.items(), key=lambda kv: (kv[1][0].name.casefold(), kv[0])):
        top_norm_names = {node["normalized_name"] for node in tree}
        app_parent_ids: list[int | None] = []
        seen_app_parents: set[int | None] = set()
        for f in folders_list:
            if f.template_id != tpl_id:
                continue
            parent_obj = by_id.get(f.parent_id) if f.parent_id is not None else None
            norm = (f.normalized_name or f.name.strip().casefold()).casefold()
            if (parent_obj is None or parent_obj.template_id != tpl_id) and norm in top_norm_names:
                if f.parent_id not in seen_app_parents:
                    seen_app_parents.add(f.parent_id)
                    app_parent_ids.append(f.parent_id)

        if subtree_filter_ids is not None:
            scoped_parents = [pid for pid in app_parent_ids if pid in subtree_filter_ids]
            if scoped_parents:
                app_parent_ids = scoped_parents

        for app_parent_id in app_parent_ids:
            prefix_parts: list[str] = []
            curr_anc = by_id.get(app_parent_id) if app_parent_id is not None else None
            seen_anc: set[int] = set()
            while curr_anc is not None and curr_anc.pk not in seen_anc:
                seen_anc.add(curr_anc.pk)
                prefix_parts.append(curr_anc.name)
                curr_anc = by_id.get(curr_anc.parent_id) if curr_anc.parent_id is not None else None
            prefix_parts.reverse()

            def _collect(
                nodes: list[dict], curr_parent_id: int | None, rel_parts: list[str], *, _tpl=tpl, _prefix=prefix_parts
            ):
                for node in nodes:
                    matched = (
                        by_parent_norm.get((curr_parent_id, node["normalized_name"])) if curr_parent_id != -1 else None
                    )
                    next_parts = [*rel_parts, matched.name if matched else node["name"]]
                    if node["required"]:
                        mat_count = int(subtree_counts.get(matched.pk, 0)) if matched is not None else 0
                        dedup_key = (
                            ("folder", matched.pk) if matched is not None else ("missing", _tpl.pk, tuple(next_parts))
                        )
                        if dedup_key not in seen_keys:
                            seen_keys.add(dedup_key)
                            full_parts = [*_prefix, *next_parts]
                            items.append(
                                {
                                    "name": matched.name if matched else node["name"],
                                    "path": " / ".join(full_parts),
                                    "template_id": _tpl.pk,
                                    "template_name": _tpl.name,
                                    "folder_id": matched.pk if matched is not None else None,
                                    "folder_url": reverse("folder_browse", args=[group.pk, matched.pk])
                                    if matched is not None
                                    else "",
                                    "material_count": mat_count,
                                    "completed": bool(matched is not None and mat_count > 0),
                                    "missing": matched is None,
                                }
                            )
                    if node["children"]:
                        _collect(node["children"], matched.pk if matched is not None else -1, next_parts)

            _collect(tree, app_parent_id, [])

    total_required = len(items)
    if total_required == 0:
        return None
    completed_required = sum(1 for item in items if item["completed"])
    percent = round(completed_required * 100 / total_required)
    return {
        "total_required": total_required,
        "completed_required": completed_required,
        "percent": percent,
        "items": items,
    }
