from datetime import date

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from ...models import (
    ArchiveGroup,
    AuditLog,
    CollectionItem,
    Folder,
    GroupMembership,
    Material,
    MaterialCategory,
    MaterialCollection,
    StarredMaterial,
    Tag,
    build_unique_tag_slug,
    normalize_tag_name,
)
from ...permissions import (
    _UNSET,
    RESTRICTED_SECURITY_ROLES,
    _user_role_map_for_groups,
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_cross_group_move,
    can_manage_material,
    can_publish_to_group,
    can_write_folder,
    is_restricted_security_role,
    is_unrestricted_staff,
    managed_group_id_set,
    requires_public_exposure_confirmation,
)
from ...templatetags.library_extras import split_tags
from ..audit import build_audit_diff
from ..folders import visible_folders
from ..notifications import notify_review_assigned
from ..validation import COLLECTION_CURATOR_NOTE_MAX_LENGTH, parse_safe_date, strip_nul
from ._common import (
    MAX_TAGS_LENGTH,
    BulkOrganizeConflictError,
    BulkOrganizeNotFoundError,
    BulkOrganizePermissionError,
    BulkOrganizePublicConfirmationError,
    BulkOrganizeValidationError,
    _dedupe_positive_ints,
    _normalize_bulk_items,
    _pkg_attr,
    _schedule_material_reindex,
    matches_version_token,
    merge_tags_value,
    resolve_bulk_tag_operations,
    user_access_sets,
    version_token_for_datetime,
)
from .lifecycle import (
    _check_lifecycle_transition_permission,
    _emit_lifecycle_notifications,
    _normalize_due_date_value,
    _normalize_due_note_value,
)


def eligible_reviewers_for_groups(groups, *, limit: int = 200):
    """Return an unsliced queryset of active non-restricted users eligible to review across all given active groups."""
    user_model = get_user_model()
    base_qs = (
        user_model.objects.filter(is_active=True)
        .exclude(account_state__security_role__in=RESTRICTED_SECURITY_ROLES)
        .only("id", "username", "first_name", "last_name")
        .order_by("username", "pk")
    )
    active_groups = [g for g in (groups or []) if getattr(g, "is_active", True)]
    private_gids = {g.pk for g in active_groups if not getattr(g, "is_public", False)}
    if not private_gids:
        if limit:
            ids = list(base_qs.values_list("pk", flat=True)[:limit])
            return base_qs.filter(pk__in=ids)
        return base_qs

    by_gid: dict[int, set[int]] = {gid: set() for gid in private_gids}
    for uid, gid in GroupMembership.objects.filter(group_id__in=private_gids).values_list("user_id", "group_id"):
        by_gid[gid].add(uid)
    for uid, gid in ArchiveGroup.members.through.objects.filter(archivegroup_id__in=private_gids).values_list(
        "user_id", "archivegroup_id"
    ):
        by_gid[gid].add(uid)
    for uid, gid in ArchiveGroup.managers.through.objects.filter(archivegroup_id__in=private_gids).values_list(
        "user_id", "archivegroup_id"
    ):
        by_gid[gid].add(uid)

    common_member_ids = set.intersection(*(by_gid[gid] for gid in private_gids)) if private_gids else set()
    qs = base_qs.filter(Q(is_staff=True) | Q(is_superuser=True) | Q(pk__in=common_member_ids))
    if limit:
        ids = list(qs.values_list("pk", flat=True)[:limit])
        return base_qs.filter(pk__in=ids)
    return qs


def apply_material_star(user, material: Material, *, starred: bool) -> tuple[bool, int]:
    with transaction.atomic():
        if starred:
            _, changed = StarredMaterial.objects.get_or_create(user=user, material=material)
        else:
            deleted, _ = StarredMaterial.objects.filter(user=user, material=material).delete()
            changed = bool(deleted)
        star_count = StarredMaterial.objects.filter(material=material).count()
    return bool(changed), star_count


def execute_bulk_organize(
    user,
    items,
    *,
    folder_id=_UNSET,
    category_id=_UNSET,
    record_type=_UNSET,
    document_date=_UNSET,
    lifecycle_status=_UNSET,
    assigned_reviewer=_UNSET,
    due_date=_UNSET,
    due_note=_UNSET,
    expected_updated_ats: dict | None = None,
    add_tags=None,
    remove_tags=None,
    set_tags=_UNSET,
    tags_mode: str | None = None,
    tags_value=None,
    add_group_ids=None,
    remove_group_ids=None,
    set_group_ids=_UNSET,
    add_collection_ids=None,
    remove_collection_ids=None,
    authorization_confirmed: bool = False,
    confirm_public: bool = False,
    dry_run: bool = False,
    require_expected_updated_at: bool = True,
    token=None,
    audit_fn=None,
    enqueue_index_fn=None,
    access_sets=None,
) -> dict:
    parsed_items = _normalize_bulk_items(items)
    if expected_updated_ats:
        parsed_items = [
            (
                mat_id,
                raw_expected
                if raw_expected not in (None, "")
                else (expected_updated_ats.get(mat_id) or expected_updated_ats.get(str(mat_id))),
            )
            for mat_id, raw_expected in parsed_items
        ]
    add_tags, remove_tags, set_tags = _pkg_attr("resolve_bulk_tag_operations", resolve_bulk_tag_operations)(
        tags_mode=tags_mode,
        tags_value=tags_value,
        add_tags=add_tags,
        remove_tags=remove_tags,
        set_tags=set_tags,
    )

    if set_tags is not _UNSET and (add_tags is not None or remove_tags is not None):
        raise BulkOrganizeValidationError(
            "Cannot combine set_tags with add_tags or remove_tags.",
            details={"field": "operations"},
        )
    if set_group_ids is not _UNSET and (add_group_ids or remove_group_ids):
        raise BulkOrganizeValidationError(
            "Cannot combine set_group_ids with add_group_ids or remove_group_ids.",
            details={"field": "operations"},
        )

    resolved_access_sets = (
        access_sets if access_sets is not None else _pkg_attr("user_access_sets", user_access_sets)(user, token=token)
    )
    is_admin, allowed_group_id_set, allowed_collection_id_set = resolved_access_sets

    acc_groups_fn = _pkg_attr("accessible_groups", accessible_groups)
    acc_cols_fn = _pkg_attr("accessible_collections", accessible_collections)
    acc_mats_fn = _pkg_attr("accessible_materials", accessible_materials)
    vis_folders_fn = _pkg_attr("visible_folders", visible_folders)
    can_write_fn = _pkg_attr("can_write_folder", can_write_folder)
    can_manage_fn = _pkg_attr("can_manage_material", can_manage_material)
    can_publish_fn = _pkg_attr("can_publish_to_group", can_publish_to_group)
    unrestricted_fn = _pkg_attr("is_unrestricted_staff", is_unrestricted_staff)
    managed_ids_fn = _pkg_attr("managed_group_id_set", managed_group_id_set)
    match_fn = _pkg_attr("matches_version_token", matches_version_token)
    tok_fn = _pkg_attr("version_token_for_datetime", version_token_for_datetime)
    diff_fn = _pkg_attr("build_audit_diff", build_audit_diff)
    merge_tags_fn = _pkg_attr("merge_tags_value", merge_tags_value)
    pub_confirm_fn = _pkg_attr("requires_public_exposure_confirmation", requires_public_exposure_confirmation)

    target_folder = None
    if folder_id is not _UNSET and folder_id is not None:
        if isinstance(folder_id, bool) or not isinstance(folder_id, int) or folder_id < 1:
            raise BulkOrganizeValidationError("Invalid folder_id.", details={"field": "folder_id"})
        target_folder = vis_folders_fn(user, token=token).filter(pk=folder_id).first()
        if target_folder is None:
            raise BulkOrganizeNotFoundError("Target folder not found.", details={"field": "folder_id"})
        if not is_admin and not can_write_fn(user, target_folder, token=token):
            raise BulkOrganizePermissionError(
                "You do not have permission to move materials into this folder.",
                details={"field": "folder_id", "group_id": target_folder.group_id},
            )

    new_category = _UNSET
    if category_id is not _UNSET:
        if category_id is None or category_id == "":
            new_category = None
        else:
            if isinstance(category_id, bool) or not isinstance(category_id, int) or category_id < 1:
                raise BulkOrganizeValidationError("Invalid category_id.", details={"field": "category_id"})
            cat_obj = MaterialCategory.objects.filter(pk=category_id, is_active=True).first()
            if cat_obj is None:
                raise BulkOrganizeValidationError(
                    "Category does not exist or is inactive.",
                    details={"field": "category_id"},
                )
            new_category = cat_obj

    new_record_type = _UNSET
    if record_type is not _UNSET:
        if not isinstance(record_type, str) or record_type.strip() not in Material.RecordType.values:
            raise BulkOrganizeValidationError(
                "Invalid record_type.",
                details={"field": "record_type", "allowed": list(Material.RecordType.values)},
            )
        new_record_type = record_type.strip()

    new_doc_date = _UNSET
    if document_date is not _UNSET:
        if document_date is None or document_date == "":
            new_doc_date = None
        elif isinstance(document_date, date):
            new_doc_date = document_date
        elif isinstance(document_date, str):
            parsed_dd = parse_safe_date(document_date)
            if parsed_dd is None:
                raise BulkOrganizeValidationError(
                    "document_date must be YYYY-MM-DD.",
                    details={"field": "document_date"},
                )
            new_doc_date = parsed_dd
        else:
            raise BulkOrganizeValidationError(
                "document_date must be YYYY-MM-DD.",
                details={"field": "document_date"},
            )

    new_lifecycle_status = _UNSET
    if lifecycle_status is not _UNSET:
        if (
            not isinstance(lifecycle_status, str)
            or lifecycle_status.strip().lower() not in Material.LifecycleStatus.values
        ):
            raise BulkOrganizeValidationError(
                "Invalid lifecycle_status.",
                details={"field": "lifecycle_status", "allowed": list(Material.LifecycleStatus.values)},
            )
        new_lifecycle_status = lifecycle_status.strip().lower()

    new_due_date = _normalize_due_date_value(due_date) if due_date is not _UNSET else _UNSET
    new_due_note = _normalize_due_note_value(due_note) if due_note is not _UNSET else _UNSET

    new_reviewer = _UNSET
    if assigned_reviewer is not _UNSET:
        if assigned_reviewer is None or assigned_reviewer == "":
            new_reviewer = None
        else:
            user_model = get_user_model()
            if isinstance(assigned_reviewer, user_model):
                candidate_reviewer = assigned_reviewer
            elif isinstance(assigned_reviewer, bool):
                raise BulkOrganizeValidationError("Invalid assigned_reviewer.", details={"field": "assigned_reviewer"})
            elif isinstance(assigned_reviewer, int):
                candidate_reviewer = user_model.objects.filter(pk=assigned_reviewer).first()
            elif isinstance(assigned_reviewer, str) and assigned_reviewer.strip().isdigit():
                candidate_reviewer = user_model.objects.filter(pk=int(assigned_reviewer.strip())).first()
            elif isinstance(assigned_reviewer, str) and assigned_reviewer.strip():
                candidate_reviewer = user_model.objects.filter(
                    username__iexact=strip_nul(assigned_reviewer).strip()
                ).first()
            else:
                raise BulkOrganizeValidationError("Invalid assigned_reviewer.", details={"field": "assigned_reviewer"})
            if candidate_reviewer is None or not getattr(candidate_reviewer, "is_active", False):
                raise BulkOrganizeValidationError(
                    "指派审阅人不存在或已停用。",
                    details={"field": "assigned_reviewer"},
                )
            if _pkg_attr("is_restricted_security_role", is_restricted_security_role)(candidate_reviewer):
                raise BulkOrganizeValidationError(
                    "系统运维员或安全审计员不能作为资料审阅人。",
                    details={"field": "assigned_reviewer"},
                )
            new_reviewer = candidate_reviewer

    add_gids = _dedupe_positive_ints(add_group_ids, field_name="add_group_ids")
    remove_gids = _dedupe_positive_ints(remove_group_ids, field_name="remove_group_ids")
    set_gids: list[int] | None = None
    if set_group_ids is not _UNSET:
        if set_group_ids is None:
            raise BulkOrganizeValidationError("set_group_ids cannot be empty.", details={"field": "set_group_ids"})
        set_gids = _dedupe_positive_ints(set_group_ids, field_name="set_group_ids")
        if not set_gids:
            raise BulkOrganizeValidationError("set_group_ids cannot be empty.", details={"field": "set_group_ids"})

    allowed_groups_qs = ArchiveGroup.objects.filter(is_active=True) if is_admin else acc_groups_fn(user, token=token)
    allowed_collections_qs = acc_cols_fn(user, token=token).distinct()

    all_op_group_ids = list(dict.fromkeys(add_gids + remove_gids + (set_gids or [])))
    op_groups_by_id: dict[int, ArchiveGroup] = {}
    if all_op_group_ids:
        op_groups_by_id = {g.pk: g for g in allowed_groups_qs.filter(pk__in=all_op_group_ids)}
        if len(op_groups_by_id) != len(all_op_group_ids):
            raise BulkOrganizeNotFoundError("One or more groups not found.")

    add_cids = _dedupe_positive_ints(add_collection_ids, field_name="add_collection_ids")
    remove_cids = _dedupe_positive_ints(remove_collection_ids, field_name="remove_collection_ids")
    all_op_col_ids = list(dict.fromkeys(add_cids + remove_cids))
    op_cols_by_id: dict[int, MaterialCollection] = {}
    if all_op_col_ids:
        if allowed_collection_id_set is not None:
            allowed_op_col_ids = [pk for pk in all_op_col_ids if pk in allowed_collection_id_set]
            op_cols_by_id = (
                {c.pk: c for c in MaterialCollection.objects.filter(is_active=True, pk__in=allowed_op_col_ids)}
                if allowed_op_col_ids
                else {}
            )
        else:
            op_cols_by_id = {c.pk: c for c in allowed_collections_qs.filter(pk__in=all_op_col_ids)}
        if len(op_cols_by_id) != len(all_op_col_ids):
            raise BulkOrganizeNotFoundError("One or more collections not found.")

    has_tag_op = set_tags is not _UNSET or add_tags is not None or remove_tags is not None
    has_mutation_op = bool(
        target_folder is not None
        or new_category is not _UNSET
        or new_record_type is not _UNSET
        or new_doc_date is not _UNSET
        or new_lifecycle_status is not _UNSET
        or new_reviewer is not _UNSET
        or new_due_date is not _UNSET
        or new_due_note is not _UNSET
        or all_op_group_ids
        or all_op_col_ids
        or has_tag_op
    )
    if not has_mutation_op:
        raise BulkOrganizeValidationError("No organize operations specified.", details={"field": "operations"})

    item_pks = sorted(mat_id for mat_id, _ in parsed_items)
    with transaction.atomic():
        group_ids_to_lock = sorted(
            set(all_op_group_ids)
            | ({target_folder.group_id} if target_folder is not None else set())
            | set(
                Folder.objects.filter(materials__in=item_pks, deleted_at__isnull=True).values_list(
                    "group_id", flat=True
                )
            )
            | set(ArchiveGroup.objects.filter(materials__in=item_pks).values_list("pk", flat=True))
        )
        if group_ids_to_lock:
            list(ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk"))

        folder_ids_to_lock = sorted(
            ({target_folder.pk} if target_folder is not None else set())
            | set(Material.objects.filter(pk__in=item_pks, folder__isnull=False).values_list("folder_id", flat=True))
        )
        locked_folders = (
            {f.pk: f for f in Folder.objects.select_for_update().filter(pk__in=folder_ids_to_lock).order_by("pk")}
            if folder_ids_to_lock
            else {}
        )
        if target_folder is not None:
            locked_target = locked_folders.get(target_folder.pk)
            if (
                locked_target is None
                or locked_target.deleted_at is not None
                or not acc_groups_fn(user, token=token).filter(pk=locked_target.group_id).exists()
            ):
                raise BulkOrganizeNotFoundError("Target folder not found.", details={"field": "folder_id"})
            if locked_target.group_id != target_folder.group_id:
                raise BulkOrganizeConflictError(
                    [
                        {
                            "folder_id": locked_target.pk,
                            "reason": "target_folder_group_changed",
                            "current_updated_at": locked_target.updated_at.isoformat()
                            if locked_target.updated_at
                            else None,
                            "current_version_token": tok_fn(locked_target.updated_at),
                        }
                    ],
                    message="Target folder group changed concurrently.",
                )
            if not is_admin and not can_write_fn(user, locked_target, token=token):
                raise BulkOrganizePermissionError(
                    "You do not have permission to move materials into this folder.",
                    details={"field": "folder_id", "group_id": locked_target.group_id},
                )
            target_folder = locked_target

        locked_items = list(
            Material.objects.select_for_update(of=("self",))
            .select_related(
                "folder",
                "folder__group",
                "category",
                "uploaded_by",
                "assigned_reviewer",
                "current_version",
                "publication",
            )
            .defer("current_version__extracted_text")
            .prefetch_related("groups", "collections")
            .filter(pk__in=item_pks, deleted_at__isnull=True)
            .order_by("pk")
        )
        visible_ids = set(acc_mats_fn(user, token=token).filter(pk__in=item_pks).values_list("pk", flat=True))
        if (
            len(locked_items) != len(item_pks)
            or len(visible_ids) != len(item_pks)
            or any(item.folder_id and item.folder.deleted_at is not None for item in locked_items)
        ):
            raise BulkOrganizeNotFoundError("One or more materials not found.")

        managed_ids = managed_ids_fn(user, token=token)
        for item in locked_items:
            if not can_manage_fn(user, item, managed_group_ids=managed_ids, token=token):
                raise BulkOrganizePermissionError(
                    f"You do not have permission to manage material {item.pk}.",
                    details={"material_id": item.pk},
                )

        locked_by_pk = {item.pk: item for item in locked_items}
        conflicts: list[dict] = []
        for mat_id, raw_expected in parsed_items:
            if not require_expected_updated_at and (raw_expected is None or raw_expected == ""):
                continue
            item = locked_by_pk[mat_id]
            matched, reason = match_fn(raw_expected, item.updated_at)
            if not matched:
                conflicts.append(
                    {
                        "material_id": item.pk,
                        "reason": reason,
                        "expected_updated_at": raw_expected if raw_expected not in (None, "") else None,
                        "current_updated_at": item.updated_at.isoformat() if item.updated_at else None,
                        "current_version_token": tok_fn(item.updated_at),
                        "material": item,
                    }
                )
        if conflicts:
            raise BulkOrganizeConflictError(conflicts)

        if new_lifecycle_status is not _UNSET:
            lc_perm_fn = _pkg_attr("_check_lifecycle_transition_permission", _check_lifecycle_transition_permission)
            for item in locked_items:
                allowed, deny_reason = lc_perm_fn(
                    user,
                    item,
                    item.lifecycle_status,
                    new_lifecycle_status,
                    is_admin=is_admin,
                    managed_ids=managed_ids,
                    token=token,
                )
                if not allowed:
                    raise BulkOrganizePermissionError(
                        deny_reason or f"You do not have permission to update lifecycle for material {item.pk}.",
                        details={"material_id": item.pk, "field": "lifecycle_status"},
                    )

        reviewer_group_ids = None
        reviewer_is_staff = False
        if new_reviewer is not _UNSET and new_reviewer is not None:
            reviewer_group_ids = set(acc_groups_fn(new_reviewer).values_list("pk", flat=True))
            reviewer_is_staff = unrestricted_fn(new_reviewer)

        if target_folder is not None:
            cross_items = [
                item
                for item in locked_items
                if (item.folder_id is not None and item.folder.group_id != target_folder.group_id)
                or (item.folder_id is None and target_folder.group_id not in {g.pk for g in item.groups.all()})
            ]
            if cross_items:
                if not unrestricted_fn(user, token=token):
                    raise BulkOrganizePermissionError(
                        "Cross-project folder moves require staff or superuser privileges."
                    )
                if not authorization_confirmed:
                    raise BulkOrganizeValidationError(
                        "Cross-project folder move changes group authorization; set authorization_confirmed=true.",
                        details={"reason": "authorization_confirmation_required"},
                    )

        all_candidate_col_ids = set(add_cids) | {c.pk for item in locked_items for c in item.collections.all()}
        col_group_map: dict[int, set[int]] = {}
        if all_candidate_col_ids:
            for col_id, grp_id in MaterialCollection.groups.through.objects.filter(
                materialcollection_id__in=all_candidate_col_ids
            ).values_list("materialcollection_id", "archivegroup_id"):
                col_group_map.setdefault(col_id, set()).add(grp_id)

        planned: list[dict] = []
        for mat_id, _ in parsed_items:
            item = locked_by_pk[mat_id]
            final_folder = target_folder if target_folder is not None else item.folder

            existing_group_ids = {g.pk for g in item.groups.all()}
            current_groups = {g.pk: g for g in item.groups.all()}
            current_cols = {c.pk: c for c in item.collections.all()}
            if target_folder is not None:
                if item.folder_id and item.folder.group_id != target_folder.group_id:
                    current_groups = {target_folder.group.pk: target_folder.group}
                    current_cols = {}
                elif not item.folder_id:
                    current_groups[target_folder.group.pk] = target_folder.group

            if set_gids is not None:
                if not is_admin:
                    for pk in set_gids:
                        if pk not in existing_group_ids and not can_publish_fn(user, op_groups_by_id[pk], token=token):
                            raise BulkOrganizePermissionError(
                                f"You do not have permission to publish or add materials to group {pk}.",
                                details={"material_id": item.pk, "field": "set_group_ids", "group_id": pk},
                            )
                preserved = {
                    pk: g for pk, g in current_groups.items() if not is_admin and pk not in allowed_group_id_set
                }
                final_groups = {**preserved, **{pk: op_groups_by_id[pk] for pk in set_gids}}
            else:
                if not is_admin:
                    for pk in add_gids:
                        if pk not in existing_group_ids and not can_publish_fn(user, op_groups_by_id[pk], token=token):
                            raise BulkOrganizePermissionError(
                                f"You do not have permission to publish or add materials to group {pk}.",
                                details={"material_id": item.pk, "field": "add_group_ids", "group_id": pk},
                            )
                final_groups = dict(current_groups)
                for pk in add_gids:
                    final_groups[pk] = op_groups_by_id[pk]
                for pk in remove_gids:
                    final_groups.pop(pk, None)

            if not final_groups:
                raise BulkOrganizeValidationError(
                    f"Material {item.pk} would have no remaining groups.",
                    details={"material_id": item.pk, "field": "groups"},
                )
            if final_folder is not None and final_folder.group_id not in final_groups:
                raise BulkOrganizeValidationError(
                    f"Material {item.pk} cannot remove folder group {final_folder.group_id}.",
                    details={"material_id": item.pk, "folder_group_id": final_folder.group_id},
                )

            final_cols = dict(current_cols)
            for pk in add_cids:
                final_cols[pk] = op_cols_by_id[pk]
            for pk in remove_cids:
                final_cols.pop(pk, None)

            final_group_id_set = set(final_groups.keys())
            for col in final_cols.values():
                col_groups = col_group_map.get(col.pk, set())
                if col_groups and not (col_groups & final_group_id_set):
                    raise BulkOrganizeValidationError(
                        f"Collection {col.pk} is incompatible with final groups for material {item.pk}.",
                        details={"material_id": item.pk, "collection_id": col.pk},
                    )

            final_tags = item.tags
            if has_tag_op:
                final_tags = merge_tags_fn(
                    item.tags,
                    add_raw=add_tags,
                    remove_raw=remove_tags,
                    set_raw=None if set_tags is _UNSET else set_tags,
                )

            final_category = new_category if new_category is not _UNSET else item.category
            final_record_type = new_record_type if new_record_type is not _UNSET else item.record_type
            if final_record_type == Material.RecordType.PUBLICATION:
                final_document_date = None
            elif new_doc_date is not _UNSET:
                final_document_date = new_doc_date
            else:
                final_document_date = item.document_date

            final_group_list = list(final_groups.values())
            final_col_list = list(final_cols.values())
            if new_lifecycle_status is not _UNSET and not is_admin:
                involves_archive = (
                    new_lifecycle_status == Material.LifecycleStatus.ARCHIVED
                    or item.lifecycle_status == Material.LifecycleStatus.ARCHIVED
                )
                if involves_archive and (
                    not final_group_id_set or not final_group_id_set.issubset(managed_ids or set())
                ):
                    raise BulkOrganizePermissionError(
                        "Only group managers or staff can archive or unarchive materials.",
                        details={"material_id": item.pk, "field": "lifecycle_status"},
                    )
            if new_reviewer is not _UNSET and new_reviewer is not None:
                active_final_gids = {g.pk for g in final_group_list if g.is_active}
                if final_folder is not None and final_folder.group.is_active:
                    active_final_gids.add(final_folder.group_id)
                if not active_final_gids or not active_final_gids.issubset(reviewer_group_ids or set()):
                    raise BulkOrganizeValidationError(
                        "指派审阅人必须是该资料所属项目组的有效成员。",
                        details={"material_id": item.pk, "field": "assigned_reviewer"},
                    )
                if not reviewer_is_staff:
                    non_public_final_gids = {g.pk for g in final_group_list if g.is_active and not g.is_public}
                    if final_folder is not None and final_folder.group.is_active and not final_folder.group.is_public:
                        non_public_final_gids.add(final_folder.group_id)
                    if non_public_final_gids:
                        rev_role_map = _user_role_map_for_groups(new_reviewer, non_public_final_gids)
                        if any(rev_role_map.get(gid) is None for gid in non_public_final_gids):
                            raise BulkOrganizeValidationError(
                                "指派审阅人必须是该资料所属项目组的有效成员。",
                                details={"material_id": item.pk, "field": "assigned_reviewer"},
                            )

            final_lifecycle_status = (
                new_lifecycle_status if new_lifecycle_status is not _UNSET else item.lifecycle_status
            )
            final_reviewer = new_reviewer if new_reviewer is not _UNSET else item.assigned_reviewer
            final_due_date = new_due_date if new_due_date is not _UNSET else item.due_date
            final_due_note = new_due_note if new_due_note is not _UNSET else item.due_note

            before_plan = {
                "folder_id": item.folder_id,
                "category_id": item.category_id,
                "record_type": item.record_type,
                "document_date": item.document_date.isoformat() if item.document_date else None,
                "group_ids": sorted(existing_group_ids),
                "collection_ids": sorted(c.pk for c in item.collections.all()),
                "tags": item.tags,
            }
            after_plan = {
                "folder_id": final_folder.pk if final_folder else None,
                "category_id": final_category.pk if final_category else None,
                "record_type": final_record_type,
                "document_date": final_document_date.isoformat() if final_document_date else None,
                "group_ids": sorted(g.pk for g in final_group_list),
                "collection_ids": sorted(c.pk for c in final_col_list),
                "tags": final_tags,
            }
            if new_lifecycle_status is not _UNSET:
                before_plan["lifecycle_status"] = item.lifecycle_status
                after_plan["lifecycle_status"] = final_lifecycle_status
            if new_reviewer is not _UNSET:
                before_plan["assigned_reviewer_id"] = item.assigned_reviewer_id
                after_plan["assigned_reviewer_id"] = final_reviewer.pk if final_reviewer else None
            if new_due_date is not _UNSET:
                before_plan["due_date"] = item.due_date.isoformat() if item.due_date else None
                after_plan["due_date"] = final_due_date.isoformat() if final_due_date else None
            if new_due_note is not _UNSET:
                before_plan["due_note"] = item.due_note
                after_plan["due_note"] = final_due_note

            planned.append(
                {
                    "item": item,
                    "final_folder": final_folder,
                    "final_category": final_category,
                    "final_record_type": final_record_type,
                    "final_document_date": final_document_date,
                    "final_tags": final_tags,
                    "final_groups": final_group_list,
                    "final_cols": final_col_list,
                    "final_lifecycle_status": final_lifecycle_status,
                    "final_reviewer": final_reviewer,
                    "final_due_date": final_due_date,
                    "final_due_note": final_due_note,
                    "old_lifecycle_status": item.lifecycle_status,
                    "old_reviewer_id": item.assigned_reviewer_id,
                    "exposes_public": pub_confirm_fn(list(item.groups.all()), final_group_list),
                    "before": before_plan,
                    "after": after_plan,
                    "diff": diff_fn(before_plan, after_plan),
                }
            )

        exposed_material_ids = [plan["item"].pk for plan in planned if plan["exposes_public"]]
        if dry_run:
            return {
                "dry_run": True,
                "item_count": len(planned),
                "public_exposure_confirmation_required": bool(exposed_material_ids),
                "exposed_material_ids": exposed_material_ids,
                "planned_items": planned,
                "access_sets": resolved_access_sets,
            }

        if exposed_material_ids and not confirm_public:
            public_groups: dict[int, ArchiveGroup] = {}
            for plan in planned:
                if plan["exposes_public"]:
                    for grp in plan["final_groups"]:
                        if grp.is_public:
                            public_groups[grp.pk] = grp
            raise BulkOrganizePublicConfirmationError(exposed_material_ids, list(public_groups.values()))

        material_ids: list[int] = []
        version_ids: list[int] = []
        updated_items: list[Material] = []
        for plan in planned:
            item = plan["item"]
            item.folder = plan["final_folder"]
            item.category = plan["final_category"]
            item.record_type = plan["final_record_type"]
            item.document_date = plan["final_document_date"]
            item.tags = plan["final_tags"]
            update_fields = ["folder", "category", "record_type", "document_date", "tags", "updated_at"]
            if new_lifecycle_status is not _UNSET:
                item.lifecycle_status = plan["final_lifecycle_status"]
                update_fields.append("lifecycle_status")
            if new_reviewer is not _UNSET:
                item.assigned_reviewer = plan["final_reviewer"]
                update_fields.append("assigned_reviewer")
            if new_due_date is not _UNSET:
                item.due_date = plan["final_due_date"]
                update_fields.append("due_date")
            if new_due_note is not _UNSET:
                item.due_note = plan["final_due_note"]
                update_fields.append("due_note")
            item.save(update_fields=update_fields)
            item.groups.set(plan["final_groups"])
            item.collections.set(plan["final_cols"])
            audit_details = {
                "folder_id": item.folder_id,
                "category_id": item.category_id,
                "record_type": item.record_type,
                "document_date": item.document_date.isoformat() if item.document_date else None,
                "group_ids": sorted(g.pk for g in plan["final_groups"]),
                "collection_ids": sorted(c.pk for c in plan["final_cols"]),
                **plan["diff"],
            }
            if new_lifecycle_status is not _UNSET:
                audit_details["lifecycle_status"] = item.lifecycle_status
            if new_reviewer is not _UNSET:
                audit_details["assigned_reviewer_id"] = item.assigned_reviewer_id
            if new_due_date is not _UNSET:
                audit_details["due_date"] = item.due_date.isoformat() if item.due_date else None
            if new_due_note is not _UNSET:
                audit_details["due_note"] = item.due_note
            if audit_fn is not None:
                audit_fn(item, audit_details)
            else:
                AuditLog.objects.create(
                    actor=user,
                    action="material.batch_organize",
                    object_type="Material",
                    object_id=str(item.pk),
                    details=audit_details,
                )
            if new_lifecycle_status is not _UNSET and plan["old_lifecycle_status"] != item.lifecycle_status:
                _pkg_attr("_emit_lifecycle_notifications", _emit_lifecycle_notifications)(
                    user,
                    item,
                    before_status=plan["old_lifecycle_status"],
                    target_status=item.lifecycle_status,
                )
            if (
                new_reviewer is not _UNSET
                and item.assigned_reviewer is not None
                and item.assigned_reviewer_id != plan["old_reviewer_id"]
            ):
                AuditLog.objects.create(
                    actor=user,
                    action="material.reviewer.assign",
                    object_type="Material",
                    object_id=str(item.pk),
                    details=diff_fn(
                        {"assigned_reviewer_id": plan["old_reviewer_id"]},
                        {"assigned_reviewer_id": item.assigned_reviewer_id},
                    ),
                )
                _pkg_attr("notify_review_assigned", notify_review_assigned)(item, item.assigned_reviewer, actor=user)
            material_ids.append(item.pk)
            if item.current_version_id:
                version_ids.append(item.current_version_id)
            updated_items.append(item)

        if material_ids and enqueue_index_fn is not None:
            transaction.on_commit(
                lambda mids=material_ids, vids=version_ids, fn=enqueue_index_fn: fn(mids, version_ids=vids)
            )

    return {
        "dry_run": False,
        "updated_count": len(updated_items),
        "material_ids": material_ids,
        "version_ids": version_ids,
        "items": updated_items,
        "diffs": [plan["diff"] for plan in planned],
        "access_sets": resolved_access_sets,
    }


def cross_group_move_material(
    user,
    material: Material,
    target_group: ArchiveGroup,
    *,
    target_folder: Folder | None = None,
    shared_group_mode: str = "replace",
    expected_updated_at: str | None = None,
    confirm_public: bool = False,
    token=None,
    enqueue_index_fn=None,
) -> dict:
    """Move a material across groups with dual-manager ACL and explicit shared_group_mode."""
    mode = (shared_group_mode or "replace").strip().lower()
    if mode not in {"replace", "preserve", "append_source"}:
        raise BulkOrganizeValidationError(
            f"Unsupported shared_group_mode: {shared_group_mode}.",
            details={"field": "shared_group_mode", "allowed": ["replace", "preserve", "append_source"]},
        )
    if target_group is None or not target_group.is_active:
        raise BulkOrganizeNotFoundError("Target group not found.", details={"field": "target_group_id"})
    if target_folder is not None and (
        target_folder.group_id != target_group.pk or target_folder.deleted_at is not None
    ):
        raise BulkOrganizeValidationError(
            "Target folder does not belong to target group or is deleted.",
            details={"field": "target_folder_id"},
        )

    is_admin = _pkg_attr("is_unrestricted_staff", is_unrestricted_staff)(user, token=token)
    match_fn = _pkg_attr("matches_version_token", matches_version_token)
    tok_fn = _pkg_attr("version_token_for_datetime", version_token_for_datetime)
    diff_fn = _pkg_attr("build_audit_diff", build_audit_diff)

    with transaction.atomic():
        group_ids_to_lock = sorted(
            {target_group.pk}
            | ({material.folder.group_id} if material.folder_id and material.folder else set())
            | set(ArchiveGroup.objects.filter(materials=material.pk).values_list("pk", flat=True))
        )
        locked_groups = {
            g.pk: g for g in ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk")
        }
        locked_target_group = locked_groups.get(target_group.pk)
        if locked_target_group is None or not locked_target_group.is_active:
            raise BulkOrganizeNotFoundError("Target group not found.", details={"field": "target_group_id"})

        folder_ids_to_lock = sorted(
            ({material.folder_id} if material.folder_id else set())
            | ({target_folder.pk} if target_folder is not None else set())
        )
        locked_folders = (
            {f.pk: f for f in Folder.objects.select_for_update().filter(pk__in=folder_ids_to_lock).order_by("pk")}
            if folder_ids_to_lock
            else {}
        )
        locked_target_folder = None
        if target_folder is not None:
            locked_target_folder = locked_folders.get(target_folder.pk)
            if (
                locked_target_folder is None
                or locked_target_folder.deleted_at is not None
                or locked_target_folder.group_id != locked_target_group.pk
            ):
                raise BulkOrganizeNotFoundError("Target folder not found.", details={"field": "target_folder_id"})

        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder", "folder__group", "current_version")
            .prefetch_related("groups", "collections")
            .filter(pk=material.pk, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
            .filter(pk=locked.pk)
            .exists()
        ):
            raise BulkOrganizeNotFoundError("Material not found.", details={"material_id": material.pk})

        if expected_updated_at is not None:
            matched, reason = match_fn(expected_updated_at, locked.updated_at)
            if not matched:
                raise BulkOrganizeConflictError(
                    [
                        {
                            "material_id": locked.pk,
                            "reason": reason,
                            "expected_updated_at": expected_updated_at,
                            "current_updated_at": locked.updated_at.isoformat() if locked.updated_at else None,
                            "current_version_token": tok_fn(locked.updated_at),
                        }
                    ]
                )

        active_groups = [g for g in locked.groups.all() if g.is_active]
        source_group = locked.folder.group if locked.folder_id else (active_groups[0] if active_groups else None)
        if source_group is None:
            raise BulkOrganizeValidationError(
                "Material has no active source group.", details={"material_id": locked.pk}
            )

        if not is_admin:
            if not _pkg_attr("can_cross_group_move", can_cross_group_move)(
                user, source_group, locked_target_group, token=token
            ):
                raise BulkOrganizePermissionError(
                    "Cross-group move requires manager permissions in both source and target groups.",
                    details={"source_group_id": source_group.pk, "target_group_id": locked_target_group.pk},
                )
            if mode == "replace":
                managed_ids = _pkg_attr("managed_group_id_set", managed_group_id_set)(user, token=token) or set()
                if any(g.pk not in managed_ids for g in active_groups):
                    raise BulkOrganizePermissionError(
                        "Replace mode cannot remove groups you do not manage.",
                        details={"material_id": locked.pk},
                    )
            if locked_target_folder is not None and not _pkg_attr("can_write_folder", can_write_folder)(
                user, locked_target_folder, token=token
            ):
                raise BulkOrganizePermissionError(
                    "You do not have permission to move materials into the target folder.",
                    details={"field": "target_folder_id"},
                )

        before_groups = list(locked.groups.all())
        if mode == "replace":
            after_groups_map = {locked_target_group.pk: locked_target_group}
        elif mode == "preserve":
            after_groups_map = {g.pk: g for g in before_groups if g.pk != source_group.pk}
            after_groups_map[locked_target_group.pk] = locked_target_group
        else:  # append_source
            after_groups_map = {g.pk: g for g in before_groups}
            after_groups_map[locked_target_group.pk] = locked_target_group

        after_groups = list(after_groups_map.values())
        if (
            _pkg_attr("requires_public_exposure_confirmation", requires_public_exposure_confirmation)(
                before_groups, after_groups
            )
            and not confirm_public
        ):
            raise BulkOrganizePublicConfirmationError(
                [locked.pk],
                [g for g in after_groups if g.is_public],
            )

        after_group_ids = set(after_groups_map.keys())
        current_cols = list(locked.collections.all())
        col_group_map: dict[int, set[int]] = {}
        if current_cols:
            for cid, gid in MaterialCollection.groups.through.objects.filter(
                materialcollection_id__in=[c.pk for c in current_cols]
            ).values_list("materialcollection_id", "archivegroup_id"):
                col_group_map.setdefault(cid, set()).add(gid)
        compatible_cols = [
            col for col in current_cols if not col_group_map.get(col.pk) or (col_group_map[col.pk] & after_group_ids)
        ]

        before_snapshot = {
            "folder_id": locked.folder_id,
            "group_ids": sorted(g.pk for g in before_groups),
            "collection_ids": sorted(c.pk for c in current_cols),
        }
        locked.folder = locked_target_folder
        locked.save(update_fields=["folder", "updated_at"])
        locked.groups.set(after_groups)
        locked.collections.set(compatible_cols)

        after_snapshot = {
            "folder_id": locked.folder_id,
            "group_ids": sorted(g.pk for g in after_groups),
            "collection_ids": sorted(c.pk for c in compatible_cols),
        }
        AuditLog.objects.create(
            actor=user,
            action="material.cross_group_move",
            object_type="Material",
            object_id=str(locked.pk),
            details={
                "source_group_id": source_group.pk,
                "target_group_id": locked_target_group.pk,
                "shared_group_mode": mode,
                **diff_fn(before_snapshot, after_snapshot),
            },
        )
        vids = [locked.current_version_id] if locked.current_version_id else []
        _pkg_attr("_schedule_material_reindex", _schedule_material_reindex)(
            [locked.pk], vids, enqueue_index_fn=enqueue_index_fn
        )

    return {
        "material": locked,
        "source_group_id": source_group.pk,
        "target_group_id": locked_target_group.pk,
        "shared_group_mode": mode,
        "group_ids": after_snapshot["group_ids"],
        "folder_id": locked.folder_id,
    }


def rename_or_merge_tag(
    actor,
    source_tag: Tag | str | int,
    target_name: str,
    *,
    token=None,
    enqueue_index_fn=None,
) -> dict:
    """Atomically rename or merge a Tag across manageable materials without exceeding Material.tags max_length."""
    is_admin = _pkg_attr("is_unrestricted_staff", is_unrestricted_staff)(actor, token=token)
    managed_ids = (
        None if is_admin else (_pkg_attr("managed_group_id_set", managed_group_id_set)(actor, token=token) or set())
    )
    if not is_admin and not managed_ids:
        raise BulkOrganizePermissionError("Only group managers or staff can rename or merge tags.")

    cleaned_target = normalize_tag_name(strip_nul(str(target_name or "")))
    if not cleaned_target:
        raise BulkOrganizeValidationError("目标标签名称不能为空。", details={"field": "target_name"})
    if len(cleaned_target) > 80:
        raise BulkOrganizeValidationError("标签名称不能超过 80 个字符。", details={"field": "target_name"})

    if isinstance(source_tag, Tag):
        src_obj = source_tag
    elif isinstance(source_tag, int):
        src_obj = Tag.objects.filter(pk=source_tag).first()
    else:
        src_name = normalize_tag_name(strip_nul(str(source_tag or "")))
        src_obj = Tag.objects.filter(name__iexact=src_name).order_by("pk").first()
    if src_obj is None:
        raise BulkOrganizeNotFoundError("Source tag not found.")

    diff_fn = _pkg_attr("build_audit_diff", build_audit_diff)
    can_manage_fn = _pkg_attr("can_manage_material", can_manage_material)

    with transaction.atomic():
        src_obj = Tag.objects.select_for_update().filter(pk=src_obj.pk).first()
        if src_obj is None:
            raise BulkOrganizeNotFoundError("Source tag not found.")

        candidate_qs = (
            Material.objects.select_for_update(of=("self",))
            .prefetch_related("groups", "tag_items")
            .filter(tag_items=src_obj)
            .order_by("pk")
        )
        if not is_admin:
            accessible_pks = _pkg_attr("accessible_materials", accessible_materials)(
                actor, include_deleted=True, token=token
            ).values("pk")
            candidate_qs = candidate_qs.filter(pk__in=accessible_pks)

        all_linked = list(candidate_qs)
        if is_admin:
            affected = all_linked
            has_unmanaged_links = False
        else:
            affected = []
            for mat in all_linked:
                if can_manage_fn(actor, mat, managed_group_ids=managed_ids, token=token):
                    affected.append(mat)
            has_unmanaged_links = (
                Material.tag_items.through.objects.filter(tag_id=src_obj.pk)
                .exclude(material_id__in=[m.pk for m in affected])
                .exists()
            )

        if not affected and not is_admin:
            raise BulkOrganizeNotFoundError("No manageable materials use this tag.")

        existing_target = Tag.objects.filter(name__iexact=cleaned_target).exclude(pk=src_obj.pk).order_by("pk").first()
        src_cf = src_obj.name.casefold()
        target_cf = cleaned_target.casefold()

        # Pre-validate Material.tags max_length=500 across ALL affected materials before mutating anything
        planned_updates: list[tuple[Material, str, str]] = []
        for mat in affected:
            before_tags = mat.tags or ""
            parts = split_tags(before_tags)
            rebuilt: list[str] = []
            seen_cf: set[str] = set()
            replaced = False
            for part in parts:
                part_clean = normalize_tag_name(part)
                if not part_clean:
                    continue
                if part_clean.casefold() == src_cf:
                    candidate_val = cleaned_target
                    replaced = True
                else:
                    candidate_val = part_clean
                cand_cf = candidate_val.casefold()
                if cand_cf not in seen_cf:
                    seen_cf.add(cand_cf)
                    rebuilt.append(candidate_val)
            if not replaced and target_cf not in seen_cf:
                rebuilt.append(cleaned_target)
            joined = ", ".join(rebuilt)
            if len(joined) > MAX_TAGS_LENGTH:
                raise BulkOrganizeValidationError(
                    f"资料 #{mat.pk} 合并后的标签总长度超过 {MAX_TAGS_LENGTH} 字符限制，已中止操作。",
                    details={"material_id": mat.pk, "max_length": MAX_TAGS_LENGTH},
                )
            planned_updates.append((mat, before_tags, joined))

        if existing_target is not None:
            target_obj = existing_target
        elif is_admin and not has_unmanaged_links:
            src_obj.name = cleaned_target
            src_obj.slug = build_unique_tag_slug(cleaned_target, exclude_pk=src_obj.pk)
            src_obj.save(update_fields=["name", "slug"])
            target_obj = src_obj
        else:
            target_obj = Tag.get_or_create_normalized(cleaned_target)

        now = timezone.now()
        updated_material_ids: list[int] = []
        version_ids: list[int] = []
        for mat, before_tags, after_tags in planned_updates:
            if mat.tags != after_tags:
                mat.tags = after_tags
                mat.updated_at = now
                mat._skip_tag_sync = True
                try:
                    mat.save(update_fields=["tags", "updated_at"])
                finally:
                    mat._skip_tag_sync = False
            if target_obj.pk != src_obj.pk:
                mat.tag_items.add(target_obj)
                mat.tag_items.remove(src_obj)
            updated_material_ids.append(mat.pk)
            if mat.current_version_id:
                version_ids.append(mat.current_version_id)
            AuditLog.objects.create(
                actor=actor,
                action="material.tag.merge" if target_obj.pk != src_obj.pk else "material.tag.rename",
                object_type="Material",
                object_id=str(mat.pk),
                details=diff_fn({"tags": before_tags}, {"tags": after_tags}),
            )

        deleted_source_tag = False
        if target_obj.pk != src_obj.pk and not Material.tag_items.through.objects.filter(tag_id=src_obj.pk).exists():
            src_obj.delete()
            deleted_source_tag = True

        AuditLog.objects.create(
            actor=actor,
            action="tag.merge" if existing_target is not None else "tag.rename",
            object_type="Tag",
            object_id=str(target_obj.pk),
            details={
                "source_tag": src_obj.name,
                "target_tag": target_obj.name,
                "updated_count": len(updated_material_ids),
                "deleted_source_tag": deleted_source_tag,
            },
        )
        _pkg_attr("_schedule_material_reindex", _schedule_material_reindex)(
            updated_material_ids, version_ids, enqueue_index_fn=enqueue_index_fn
        )

    return {
        "source_tag": src_obj.name,
        "target_tag": target_obj.name,
        "target_tag_id": target_obj.pk,
        "updated_count": len(updated_material_ids),
        "material_ids": updated_material_ids,
        "deleted_source_tag": deleted_source_tag,
    }


def upsert_collection_item(
    collection: MaterialCollection,
    material: Material,
    *,
    added_by=None,
    position: int | None = None,
    curator_note: str | None = None,
) -> CollectionItem:
    """Add or update a Material inside a MaterialCollection with position and curator_note."""
    if curator_note is not None:
        cleaned_note = strip_nul(str(curator_note)).strip()
        if len(cleaned_note) > COLLECTION_CURATOR_NOTE_MAX_LENGTH:
            raise BulkOrganizeValidationError(
                f"导读备注不能超过 {COLLECTION_CURATOR_NOTE_MAX_LENGTH} 个字符。",
                details={"field": "curator_note", "max_length": COLLECTION_CURATOR_NOTE_MAX_LENGTH},
            )
    else:
        cleaned_note = None

    with transaction.atomic():
        existing = CollectionItem.objects.filter(collection=collection, material=material).first()
        if existing is not None:
            update_fields: list[str] = []
            if position is not None:
                existing.position = max(0, int(position))
                update_fields.append("position")
            if cleaned_note is not None:
                existing.curator_note = cleaned_note
                update_fields.append("curator_note")
            if update_fields:
                existing.save(update_fields=update_fields)
            return existing
        if position is None:
            max_pos = (
                CollectionItem.objects.filter(collection=collection)
                .order_by("-position")
                .values_list("position", flat=True)
                .first()
            )
            next_pos = 0 if max_pos is None else int(max_pos) + 1
        else:
            next_pos = max(0, int(position))
        return CollectionItem.objects.create(
            collection=collection,
            material=material,
            position=next_pos,
            curator_note=cleaned_note or "",
            added_by=added_by,
        )


__all__ = [
    "apply_material_star",
    "cross_group_move_material",
    "execute_bulk_organize",
    "rename_or_merge_tag",
    "upsert_collection_item",
]
