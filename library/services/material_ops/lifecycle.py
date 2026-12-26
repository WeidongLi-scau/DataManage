from datetime import date, timedelta
import uuid

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from ...models import ArchiveGroup, AuditLog, Folder, Material, MaterialVersion, Notification
from ...permissions import (
    _UNSET,
    ROLE_EDITOR,
    ROLE_MANAGER,
    _material_is_locked,
    _user_role_map_for_groups,
    accessible_groups,
    accessible_materials,
    can_edit_material,
    can_manage_material,
    can_modify_material_content,
    is_restricted_security_role,
    is_unrestricted_staff,
    managed_group_id_set,
    user_group_role,
)
from .. import uploads as uploads_service
from ..audit import build_audit_diff
from ..search import sync_version_text_chunks
from ..validation import parse_safe_date, strip_nul
from ._common import (
    MAX_DUE_NOTE_LENGTH,
    MAX_VERSION_CHANGE_NOTE_LENGTH,
    MAX_VERSION_LABEL_LENGTH,
    BulkOrganizeConflictError,
    BulkOrganizeNotFoundError,
    BulkOrganizePermissionError,
    BulkOrganizeValidationError,
    _bump_facet_catalog_on_commit,
    _normalize_bulk_items,
    _notify_non_actor,
    _pkg_attr,
    _primary_material_group,
    _safe_reverse_path,
    _schedule_material_reindex,
    matches_version_token,
    version_token_for_datetime,
)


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
    transaction.on_commit(_pkg_attr("_bump_facet_catalog_on_commit", _bump_facet_catalog_on_commit))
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


def can_retry_material_version(
    user,
    material: Material,
    version: MaterialVersion | None,
    *,
    now=None,
    managed_group_ids=_UNSET,
    token=None,
) -> bool:
    if version is None or not _pkg_attr("can_manage_material", can_manage_material)(
        user, material, managed_group_ids=managed_group_ids, token=token
    ):
        return False
    if version.status == MaterialVersion.Status.FAILED:
        return True
    if version.status in {MaterialVersion.Status.PENDING, MaterialVersion.Status.PROCESSING}:
        if _pkg_attr("is_unrestricted_staff", is_unrestricted_staff)(user, token=token):
            return True
        now = now or timezone.now()
        return version.created_at <= now - timedelta(minutes=10)
    return False


def normalize_version_notes(change_note="", version_label="") -> tuple[str, str]:
    errors: dict[str, str] = {}
    if change_note is None:
        cleaned_note = ""
    elif not isinstance(change_note, str):
        errors["change_note"] = "版本说明必须是文本。"
        cleaned_note = ""
    else:
        cleaned_note = strip_nul(change_note).strip()
        if len(cleaned_note) > MAX_VERSION_CHANGE_NOTE_LENGTH:
            errors["change_note"] = f"版本说明不能超过 {MAX_VERSION_CHANGE_NOTE_LENGTH} 个字符。"

    if version_label is None:
        cleaned_label = ""
    elif not isinstance(version_label, str):
        errors["version_label"] = "版本标签必须是文本。"
        cleaned_label = ""
    else:
        cleaned_label = strip_nul(version_label).strip()
        if len(cleaned_label) > MAX_VERSION_LABEL_LENGTH:
            errors["version_label"] = f"版本标签不能超过 {MAX_VERSION_LABEL_LENGTH} 个字符。"

    if errors:
        raise ValidationError(errors)
    return cleaned_note, cleaned_label


def create_material_version_with_notes(
    *,
    material: Material,
    uploaded_file,
    user,
    version_number: int | None = None,
    change_note: str = "",
    version_label: str = "",
    set_as_current: bool = True,
) -> MaterialVersion:
    cleaned_note, cleaned_label = _pkg_attr("normalize_version_notes", normalize_version_notes)(
        change_note, version_label
    )
    if version_number is None:
        latest_num = material.versions.order_by("-version_number").values_list("version_number", flat=True).first() or 0
        version_number = latest_num + 1
    up_svc = _pkg_attr("uploads_service", uploads_service)
    version = up_svc.create_version(
        material=material,
        uploaded_file=uploaded_file,
        user=user,
        version_number=version_number,
    )
    if cleaned_note or cleaned_label:
        version.change_note = cleaned_note
        version.version_label = cleaned_label
        version.save(update_fields=["change_note", "version_label"])
    if set_as_current:
        material.current_version = version
        material.save(update_fields=["current_version", "updated_at"])
    return version


def replace_material_version(
    material: Material,
    *,
    uploaded_file,
    user,
    change_note: str = "",
    version_label: str = "",
) -> MaterialVersion:
    return _pkg_attr("create_material_version_with_notes", create_material_version_with_notes)(
        material=material,
        uploaded_file=uploaded_file,
        user=user,
        version_number=None,
        change_note=change_note,
        version_label=version_label,
        set_as_current=True,
    )


def restore_material_version(
    material: Material,
    source: MaterialVersion,
    *,
    user,
    change_note: str = "",
    version_label: str = "",
) -> MaterialVersion:
    if source.material_id != material.pk:
        raise ValidationError("目标历史版本不属于当前资料。")
    cleaned_note, cleaned_label = _pkg_attr("normalize_version_notes", normalize_version_notes)(
        change_note, version_label
    )
    number = (material.versions.order_by("-version_number").values_list("version_number", flat=True).first() or 0) + 1
    version = MaterialVersion(
        material=material,
        version_number=number,
        original_file=source.original_file.name,
        stored_file=source.stored_file,
        preview_file=source.preview_file.name,
        original_name=source.original_name,
        extension=source.extension,
        content_type=source.content_type,
        file_size=source.file_size,
        sha256=source.sha256,
        extracted_text=source.extracted_text,
        status=source.status,
        error_message=source.error_message,
        change_note=cleaned_note,
        version_label=cleaned_label,
        created_by=user,
    )
    version._skip_text_chunk_sync = True
    try:
        version.save()
    finally:
        version._skip_text_chunk_sync = False
    _pkg_attr("sync_version_text_chunks", sync_version_text_chunks)(version)
    material.current_version = version
    material.save(update_fields=["current_version", "updated_at"])
    return version


def _check_lifecycle_transition_permission(
    actor,
    locked_material: Material,
    before_status: str,
    target_status: str,
    *,
    is_admin: bool,
    managed_ids: set[int] | None,
    token=None,
) -> tuple[bool, str | None]:
    if _pkg_attr("is_restricted_security_role", is_restricted_security_role)(actor):
        return False, "Restricted security roles cannot modify material lifecycle."
    if is_admin:
        return True, None

    is_locked = _material_is_locked(locked_material)
    if is_locked and not _pkg_attr("can_manage_material", can_manage_material)(
        actor, locked_material, managed_group_ids=managed_ids, token=token
    ):
        return False, "Material or folder is locked."

    active_gids = {g.pk for g in locked_material.groups.all() if g.is_active}
    is_manager = bool(active_gids) and managed_ids is not None and active_gids.issubset(managed_ids)
    involves_archive = (
        target_status == Material.LifecycleStatus.ARCHIVED or before_status == Material.LifecycleStatus.ARCHIVED
    )
    if involves_archive and not is_manager:
        return False, "Only group managers or staff can archive or unarchive materials."

    role_map = _user_role_map_for_groups(actor, active_gids)
    is_editor_or_manager = bool(active_gids) and all(
        role_map.get(gid) in {ROLE_EDITOR, ROLE_MANAGER} for gid in active_gids
    )
    is_assigned_reviewer = bool(not is_locked and locked_material.assigned_reviewer_id == actor.pk)
    can_edit = _pkg_attr("can_edit_material", can_edit_material)(
        actor, locked_material, managed_group_ids=managed_ids, token=token
    )

    if not (can_edit or is_assigned_reviewer):
        return False, "You do not have permission to update this material's lifecycle."

    if before_status == target_status:
        return True, None

    if is_assigned_reviewer and not can_edit:
        if before_status != Material.LifecycleStatus.IN_REVIEW or target_status not in {
            Material.LifecycleStatus.APPROVED,
            Material.LifecycleStatus.FINAL,
            Material.LifecycleStatus.DRAFT,
        }:
            return False, "Assigned reviewer can only approve, finalize, or return items currently in review."

    if target_status in {Material.LifecycleStatus.APPROVED, Material.LifecycleStatus.FINAL}:
        can_approve = is_editor_or_manager or (
            is_assigned_reviewer and before_status == Material.LifecycleStatus.IN_REVIEW
        )
        if not can_approve:
            return (
                False,
                "Only the assigned reviewer, group editors, or group managers can approve or finalize materials.",
            )

    return True, None


def _emit_lifecycle_notifications(
    actor,
    material: Material,
    *,
    before_status: str,
    target_status: str,
) -> None:
    if before_status == target_status:
        return
    status_labels = dict(Material.LifecycleStatus.choices)
    before_label = status_labels.get(before_status, before_status)
    after_label = status_labels.get(target_status, target_status)
    primary_group = _primary_material_group(material)
    link_url = _safe_reverse_path("material_detail", material.pk)
    recipients = []
    seen_pks: set[int] = set()
    for candidate in (material.uploaded_by, material.assigned_reviewer):
        if candidate is not None and candidate.pk not in seen_pks:
            seen_pks.add(candidate.pk)
            recipients.append(candidate)
    notify_fn = _pkg_attr("_notify_non_actor", _notify_non_actor)
    for recipient in recipients:
        notify_fn(
            recipient=recipient,
            actor=actor,
            group=primary_group,
            material=material,
            kind=Notification.Kind.LIFECYCLE_CHANGED,
            title=f"「{material.title[:120]}」状态已变更为{after_label}",
            body=f"生命周期状态由「{before_label}」变更为「{after_label}」。",
            link_url=link_url,
            metadata={"before": before_status, "after": target_status},
        )


def _resolve_reviewer_user(raw_reviewer, locked_material: Material):
    if raw_reviewer is None or raw_reviewer == "":
        return None
    user_model = get_user_model()
    if isinstance(raw_reviewer, user_model):
        reviewer = raw_reviewer
    elif isinstance(raw_reviewer, bool):
        raise BulkOrganizeValidationError("Invalid assigned_reviewer.", details={"field": "assigned_reviewer"})
    elif isinstance(raw_reviewer, int):
        reviewer = user_model.objects.filter(pk=raw_reviewer).first()
    elif isinstance(raw_reviewer, str) and raw_reviewer.strip().isdigit():
        reviewer = user_model.objects.filter(pk=int(raw_reviewer.strip())).first()
    else:
        raise BulkOrganizeValidationError("Invalid assigned_reviewer.", details={"field": "assigned_reviewer"})

    if reviewer is None or not getattr(reviewer, "is_active", False):
        raise BulkOrganizeValidationError(
            "指派审阅人不存在或已停用。",
            details={"field": "assigned_reviewer"},
        )

    active_groups = [g for g in locked_material.groups.all() if g.is_active]
    active_gids = {g.pk for g in active_groups}
    if locked_material.folder_id and locked_material.folder is not None and locked_material.folder.group.is_active:
        active_gids.add(locked_material.folder.group_id)
        if locked_material.folder.group_id not in {g.pk for g in active_groups}:
            active_groups.append(locked_material.folder.group)
    if not active_gids:
        raise BulkOrganizeValidationError("Material has no active groups.", details={"field": "assigned_reviewer"})

    if _pkg_attr("is_restricted_security_role", is_restricted_security_role)(reviewer):
        raise BulkOrganizeValidationError(
            "系统运维员或安全审计员不能作为资料审阅人。",
            details={"field": "assigned_reviewer"},
        )
    reviewer_group_ids = set(_pkg_attr("accessible_groups", accessible_groups)(reviewer).values_list("pk", flat=True))
    if not active_gids.issubset(reviewer_group_ids):
        raise BulkOrganizeValidationError(
            "指派审阅人必须是该资料所属项目组的有效成员。",
            details={"field": "assigned_reviewer"},
        )
    if not _pkg_attr("is_unrestricted_staff", is_unrestricted_staff)(reviewer):
        role_fn = _pkg_attr("user_group_role", user_group_role)
        for grp in active_groups:
            if not grp.is_public and role_fn(reviewer, grp) is None:
                raise BulkOrganizeValidationError(
                    "指派审阅人必须是该资料所属项目组的有效成员。",
                    details={"field": "assigned_reviewer"},
                )
    return reviewer


def _normalize_due_date_value(raw_due_date) -> date | None:
    if raw_due_date is None or raw_due_date == "":
        return None
    if isinstance(raw_due_date, date):
        return raw_due_date
    if isinstance(raw_due_date, str):
        parsed = parse_safe_date(raw_due_date)
        if parsed is None:
            raise BulkOrganizeValidationError(
                "due_date must be YYYY-MM-DD.",
                details={"field": "due_date"},
            )
        return parsed
    raise BulkOrganizeValidationError("due_date must be YYYY-MM-DD.", details={"field": "due_date"})


def _normalize_due_note_value(raw_due_note) -> str:
    if raw_due_note is None:
        return ""
    if not isinstance(raw_due_note, str):
        raise BulkOrganizeValidationError("due_note must be a string.", details={"field": "due_note"})
    cleaned = strip_nul(raw_due_note).strip()
    if len(cleaned) > MAX_DUE_NOTE_LENGTH:
        raise BulkOrganizeValidationError(
            f"due_note exceeds maximum length of {MAX_DUE_NOTE_LENGTH} characters.",
            details={"field": "due_note", "max_length": MAX_DUE_NOTE_LENGTH},
        )
    return cleaned


def update_material_review_metadata(
    actor,
    material: Material,
    *,
    due_date=_UNSET,
    due_note=_UNSET,
    assigned_reviewer=_UNSET,
    expected_updated_at: str | None = None,
    token=None,
    enqueue_index_fn=None,
) -> Material:
    """Update Material due_date, due_note, and/or assigned_reviewer with ACL, lock, 409, audit & notification."""
    if due_date is _UNSET and due_note is _UNSET and assigned_reviewer is _UNSET:
        raise BulkOrganizeValidationError("No review metadata fields specified.")

    parsed_due_date = _normalize_due_date_value(due_date) if due_date is not _UNSET else _UNSET
    parsed_due_note = _normalize_due_note_value(due_note) if due_note is not _UNSET else _UNSET
    match_fn = _pkg_attr("matches_version_token", matches_version_token)
    tok_fn = _pkg_attr("version_token_for_datetime", version_token_for_datetime)
    with transaction.atomic():
        if material.folder_id:
            Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder", "folder__group", "uploaded_by", "assigned_reviewer")
            .prefetch_related("groups")
            .filter(pk=material.pk, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not _pkg_attr("accessible_materials", accessible_materials)(actor, token=token)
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

        edit_fn = _pkg_attr("can_edit_material", can_edit_material)
        modify_fn = (
            edit_fn
            if edit_fn is not can_edit_material
            else _pkg_attr("can_modify_material_content", can_modify_material_content)
        )
        if not modify_fn(actor, locked, token=token):
            raise BulkOrganizePermissionError("You do not have permission to update this material's review settings.")

        if assigned_reviewer is not _UNSET:
            assigned_reviewer = _pkg_attr("_resolve_reviewer_user", _resolve_reviewer_user)(assigned_reviewer, locked)
        if _save_review_metadata(
            actor,
            locked,
            assigned_reviewer=assigned_reviewer,
            parsed_due_date=parsed_due_date,
            parsed_due_note=parsed_due_note,
        ):
            vids = [locked.current_version_id] if locked.current_version_id else []
            _pkg_attr("_schedule_material_reindex", _schedule_material_reindex)(
                [locked.pk], vids, enqueue_index_fn=enqueue_index_fn
            )

    return locked


def _save_review_metadata(actor, locked, *, assigned_reviewer, parsed_due_date, parsed_due_note=_UNSET, notify=None):
    """Persist one locked, permission-checked change inside the caller's atomic block."""
    diff_fn = _pkg_attr("build_audit_diff", build_audit_diff)
    if notify is None:
        notify = _pkg_attr("_notify_non_actor", _notify_non_actor)
    before_snapshot = {
        "due_date": locked.due_date.isoformat() if locked.due_date else None,
        "due_note": locked.due_note,
        "assigned_reviewer_id": locked.assigned_reviewer_id,
    }
    update_fields: list[str] = []
    reviewer_changed_to = None

    if parsed_due_date is not _UNSET and locked.due_date != parsed_due_date:
        locked.due_date = parsed_due_date
        update_fields.append("due_date")
    if parsed_due_note is not _UNSET and locked.due_note != parsed_due_note:
        locked.due_note = parsed_due_note
        update_fields.append("due_note")
    if assigned_reviewer is not _UNSET:
        new_rev_id = assigned_reviewer.pk if assigned_reviewer is not None else None
        if locked.assigned_reviewer_id != new_rev_id:
            locked.assigned_reviewer = assigned_reviewer
            update_fields.append("assigned_reviewer")
            if assigned_reviewer is not None:
                reviewer_changed_to = assigned_reviewer

    if update_fields:
        locked.save(update_fields=[*update_fields, "updated_at"])
        after_snapshot = {
            "due_date": locked.due_date.isoformat() if locked.due_date else None,
            "due_note": locked.due_note,
            "assigned_reviewer_id": locked.assigned_reviewer_id,
        }
        if "assigned_reviewer" in update_fields:
            AuditLog.objects.create(
                actor=actor,
                action="material.reviewer.assign",
                object_type="Material",
                object_id=str(locked.pk),
                details=diff_fn(
                    {"assigned_reviewer_id": before_snapshot["assigned_reviewer_id"]},
                    {"assigned_reviewer_id": after_snapshot["assigned_reviewer_id"]},
                ),
            )
        if "due_date" in update_fields or "due_note" in update_fields:
            AuditLog.objects.create(
                actor=actor,
                action="material.update",
                object_type="Material",
                object_id=str(locked.pk),
                details=diff_fn(
                    {"due_date": before_snapshot["due_date"], "due_note": before_snapshot["due_note"]},
                    {"due_date": after_snapshot["due_date"], "due_note": after_snapshot["due_note"]},
                ),
            )
        if reviewer_changed_to is not None:
            primary_group = _primary_material_group(locked)
            due_hint = f"（截止日期：{locked.due_date.isoformat()}）" if locked.due_date else ""
            notify(
                recipient=reviewer_changed_to,
                actor=actor,
                group=primary_group,
                material=locked,
                kind=Notification.Kind.REVIEW_ASSIGNED,
                title=f"指派审阅：{locked.title[:120]}",
                body=f"{actor.username} 指派你审阅资料「{locked.title}」{due_hint}。",
                link_url=_safe_reverse_path("material_detail", locked.pk),
                metadata={
                    "due_date": locked.due_date.isoformat() if locked.due_date else None,
                    "due_note": locked.due_note,
                },
            )
    return bool(update_fields)


def transition_material_lifecycle(
    actor,
    material: Material,
    new_status: str,
    *,
    due_date=_UNSET,
    due_note=_UNSET,
    assigned_reviewer=_UNSET,
    expected_updated_at: str | None = None,
    token=None,
    enqueue_index_fn=None,
) -> Material:
    """Transition Material.lifecycle_status with role/reviewer checks, lock checks, HTTP 409 guard, AuditLog & notifications."""
    target_status = strip_nul(str(new_status or "")).strip().lower()
    if target_status not in Material.LifecycleStatus.values:
        raise BulkOrganizeValidationError(
            f"Unsupported lifecycle_status: {new_status}.",
            details={"field": "lifecycle_status", "allowed": list(Material.LifecycleStatus.values)},
        )

    parsed_due_date = _normalize_due_date_value(due_date) if due_date is not _UNSET else _UNSET
    parsed_due_note = _normalize_due_note_value(due_note) if due_note is not _UNSET else _UNSET

    is_admin = _pkg_attr("is_unrestricted_staff", is_unrestricted_staff)(actor, token=token)
    managed_ids = None if is_admin else _pkg_attr("managed_group_id_set", managed_group_id_set)(actor, token=token)
    match_fn = _pkg_attr("matches_version_token", matches_version_token)
    tok_fn = _pkg_attr("version_token_for_datetime", version_token_for_datetime)
    diff_fn = _pkg_attr("build_audit_diff", build_audit_diff)

    with transaction.atomic():
        if material.folder_id:
            Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder", "folder__group", "uploaded_by", "assigned_reviewer")
            .prefetch_related("groups")
            .filter(pk=material.pk, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not _pkg_attr("accessible_materials", accessible_materials)(actor, token=token)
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

        before_status = locked.lifecycle_status
        allowed, deny_reason = _pkg_attr(
            "_check_lifecycle_transition_permission", _check_lifecycle_transition_permission
        )(
            actor,
            locked,
            before_status,
            target_status,
            is_admin=is_admin,
            managed_ids=managed_ids,
            token=token,
        )
        if not allowed:
            raise BulkOrganizePermissionError(
                deny_reason or "You do not have permission to update this material's lifecycle.",
                details={"field": "lifecycle_status"},
            )

        update_fields: list[str] = []
        reviewer_changed_to = None
        before_rev_id = locked.assigned_reviewer_id
        before_due_date = locked.due_date.isoformat() if locked.due_date else None
        before_due_note = locked.due_note

        if before_status != target_status:
            locked.lifecycle_status = target_status
            update_fields.append("lifecycle_status")

        if parsed_due_date is not _UNSET or parsed_due_note is not _UNSET or assigned_reviewer is not _UNSET:
            if not _pkg_attr("can_edit_material", can_edit_material)(
                actor, locked, managed_group_ids=managed_ids, token=token
            ):
                raise BulkOrganizePermissionError(
                    "You do not have permission to update this material's review settings."
                )
            if parsed_due_date is not _UNSET and locked.due_date != parsed_due_date:
                locked.due_date = parsed_due_date
                update_fields.append("due_date")
            if parsed_due_note is not _UNSET and locked.due_note != parsed_due_note:
                locked.due_note = parsed_due_note
                update_fields.append("due_note")
            if assigned_reviewer is not _UNSET:
                resolved_reviewer = _pkg_attr("_resolve_reviewer_user", _resolve_reviewer_user)(
                    assigned_reviewer, locked
                )
                new_rev_id = resolved_reviewer.pk if resolved_reviewer is not None else None
                if locked.assigned_reviewer_id != new_rev_id:
                    locked.assigned_reviewer = resolved_reviewer
                    update_fields.append("assigned_reviewer")
                    if resolved_reviewer is not None:
                        reviewer_changed_to = resolved_reviewer

        if update_fields:
            locked.save(update_fields=[*update_fields, "updated_at"])
            if "lifecycle_status" in update_fields:
                AuditLog.objects.create(
                    actor=actor,
                    action="material.lifecycle.update",
                    object_type="Material",
                    object_id=str(locked.pk),
                    details=diff_fn(
                        {"lifecycle_status": before_status},
                        {"lifecycle_status": target_status},
                    ),
                )
                _pkg_attr("_emit_lifecycle_notifications", _emit_lifecycle_notifications)(
                    actor,
                    locked,
                    before_status=before_status,
                    target_status=target_status,
                )
            if "assigned_reviewer" in update_fields:
                AuditLog.objects.create(
                    actor=actor,
                    action="material.reviewer.assign",
                    object_type="Material",
                    object_id=str(locked.pk),
                    details=diff_fn(
                        {"assigned_reviewer_id": before_rev_id},
                        {"assigned_reviewer_id": locked.assigned_reviewer_id},
                    ),
                )
                if reviewer_changed_to is not None:
                    primary_group = _primary_material_group(locked)
                    _pkg_attr("_notify_non_actor", _notify_non_actor)(
                        recipient=reviewer_changed_to,
                        actor=actor,
                        group=primary_group,
                        material=locked,
                        kind=Notification.Kind.REVIEW_ASSIGNED,
                        title=f"指派审阅：{locked.title[:120]}",
                        body=f"{actor.username} 指派你审阅资料「{locked.title}」。",
                        link_url=_safe_reverse_path("material_detail", locked.pk),
                    )
            if "due_date" in update_fields or "due_note" in update_fields:
                AuditLog.objects.create(
                    actor=actor,
                    action="material.update",
                    object_type="Material",
                    object_id=str(locked.pk),
                    details=diff_fn(
                        {"due_date": before_due_date, "due_note": before_due_note},
                        {
                            "due_date": locked.due_date.isoformat() if locked.due_date else None,
                            "due_note": locked.due_note,
                        },
                    ),
                )
            vids = [locked.current_version_id] if locked.current_version_id else []
            _pkg_attr("_schedule_material_reindex", _schedule_material_reindex)(
                [locked.pk], vids, enqueue_index_fn=enqueue_index_fn
            )

    return locked


def bulk_update_lifecycle(
    materials,
    target_status: str,
    actor,
    *,
    expected_updated_at_map: dict[int, str | None] | None = None,
    require_expected_updated_at: bool = False,
    token=None,
    audit_fn=None,
    enqueue_index_fn=None,
) -> dict:
    """Bulk update Material.lifecycle_status with per-item ACL, lock, 409 guard, AuditLog & notifications."""
    cleaned_status = strip_nul(str(target_status or "")).strip().lower()
    if cleaned_status not in Material.LifecycleStatus.values:
        raise BulkOrganizeValidationError(
            f"Unsupported lifecycle_status: {target_status}.",
            details={"field": "lifecycle_status", "allowed": list(Material.LifecycleStatus.values)},
        )

    parsed_items = _normalize_bulk_items(list(materials))
    if expected_updated_at_map:
        parsed_items = [
            (mat_id, tok if tok is not None else expected_updated_at_map.get(mat_id)) for mat_id, tok in parsed_items
        ]
    item_pks = sorted(mat_id for mat_id, _ in parsed_items)
    is_admin = _pkg_attr("is_unrestricted_staff", is_unrestricted_staff)(actor, token=token)
    managed_ids = None if is_admin else _pkg_attr("managed_group_id_set", managed_group_id_set)(actor, token=token)
    match_fn = _pkg_attr("matches_version_token", matches_version_token)
    tok_fn = _pkg_attr("version_token_for_datetime", version_token_for_datetime)
    diff_fn = _pkg_attr("build_audit_diff", build_audit_diff)

    with transaction.atomic():
        group_ids_to_lock = sorted(
            set(
                Folder.objects.filter(materials__in=item_pks, deleted_at__isnull=True).values_list(
                    "group_id", flat=True
                )
            )
            | set(ArchiveGroup.objects.filter(materials__in=item_pks).values_list("pk", flat=True))
        )
        if group_ids_to_lock:
            list(ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk"))

        folder_ids_to_lock = sorted(
            set(Material.objects.filter(pk__in=item_pks, folder__isnull=False).values_list("folder_id", flat=True))
        )
        if folder_ids_to_lock:
            list(Folder.objects.select_for_update().filter(pk__in=folder_ids_to_lock).order_by("pk"))

        locked_items = list(
            Material.objects.select_for_update(of=("self",))
            .select_related("folder", "folder__group", "uploaded_by", "assigned_reviewer", "current_version")
            .defer("current_version__extracted_text")
            .prefetch_related("groups")
            .filter(pk__in=item_pks, deleted_at__isnull=True)
            .order_by("pk")
        )
        visible_ids = set(
            _pkg_attr("accessible_materials", accessible_materials)(actor, token=token)
            .filter(pk__in=item_pks)
            .values_list("pk", flat=True)
        )
        if (
            len(locked_items) != len(item_pks)
            or len(visible_ids) != len(item_pks)
            or any(item.folder_id and item.folder.deleted_at is not None for item in locked_items)
        ):
            raise BulkOrganizeNotFoundError("One or more materials not found.")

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

        perm_fn = _pkg_attr("_check_lifecycle_transition_permission", _check_lifecycle_transition_permission)
        for item in locked_items:
            allowed, deny_reason = perm_fn(
                actor,
                item,
                item.lifecycle_status,
                cleaned_status,
                is_admin=is_admin,
                managed_ids=managed_ids,
                token=token,
            )
            if not allowed:
                raise BulkOrganizePermissionError(
                    deny_reason or f"You do not have permission to update lifecycle for material {item.pk}.",
                    details={"material_id": item.pk, "field": "lifecycle_status"},
                )

        now = timezone.now()
        updated_items: list[Material] = []
        updated_ids: list[int] = []
        version_ids: list[int] = []
        unchanged_count = 0
        emit_fn = _pkg_attr("_emit_lifecycle_notifications", _emit_lifecycle_notifications)
        for mat_id, _ in parsed_items:
            item = locked_by_pk[mat_id]
            before_status = item.lifecycle_status
            if before_status == cleaned_status:
                unchanged_count += 1
                continue
            item.lifecycle_status = cleaned_status
            item.updated_at = now
            updated_items.append(item)
            updated_ids.append(item.pk)
            if item.current_version_id:
                version_ids.append(item.current_version_id)

            diff_details = diff_fn(
                {"lifecycle_status": before_status},
                {"lifecycle_status": cleaned_status},
            )
            if audit_fn is not None:
                audit_fn(item, diff_details)
            else:
                AuditLog.objects.create(
                    actor=actor,
                    action="material.bulk.lifecycle",
                    object_type="Material",
                    object_id=str(item.pk),
                    details=diff_details,
                )
            emit_fn(
                actor,
                item,
                before_status=before_status,
                target_status=cleaned_status,
            )

        if updated_items:
            Material.objects.bulk_update(updated_items, ["lifecycle_status", "updated_at"])
            _pkg_attr("_schedule_material_reindex", _schedule_material_reindex)(
                updated_ids, version_ids, enqueue_index_fn=enqueue_index_fn
            )

    return {
        "target_status": cleaned_status,
        "updated_count": len(updated_items),
        "unchanged_count": unchanged_count,
        "material_ids": updated_ids,
        "version_ids": version_ids,
        "items": updated_items,
    }


__all__ = [
    "_check_lifecycle_transition_permission",
    "_emit_lifecycle_notifications",
    "_normalize_due_date_value",
    "_normalize_due_note_value",
    "_resolve_reviewer_user",
    "bulk_update_lifecycle",
    "can_retry_material_version",
    "create_material_version_with_notes",
    "normalize_version_notes",
    "replace_material_version",
    "restore_folder_batch",
    "restore_material_version",
    "restore_single_material",
    "soft_delete_folder_subtree",
    "soft_delete_material",
    "transition_material_lifecycle",
    "update_material_review_metadata",
]
