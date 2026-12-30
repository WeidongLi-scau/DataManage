import json
import logging
from pathlib import Path
import tempfile
import time as time_mod
import uuid

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.storage import default_storage
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from ...forms import UploadMetadataForm
from ...models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    Journal,
    Material,
    MaterialCategory,
    MaterialVersion,
    StoredFile,
    UploadBatch,
    UploadBatchItem,
)
from ...permissions import (
    _user_role_map_for_groups,
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_manage_material,
    can_publish_to_group,
    can_write_folder,
    find_accessible_hash_matches,
    is_restricted_security_role,
    is_unrestricted_staff,
    requires_public_upload_confirmation,
)
from ...services import uploads as uploads_service
from ...services.archives import detect_archive_format, extract_archive_to_folder
from ...services.bibliography import find_publication_duplicates
from ...services.folders import (
    DEFAULT_INBOX_NAME,
    folder_choices,
    get_or_create_folder,
    resolve_upload_folder,
    upload_parts,
    visible_folders,
)
from ...services.material_ops import create_material_version_with_notes, normalize_version_notes
from ...services.material_ops.organize import eligible_reviewers_for_groups
from ...services.metadata_schemas import build_extra_metadata_form_groups, extract_extra_metadata_from_post
from ...services.notifications import notify_review_assigned
from ...services.uploads import (
    ContentSecurityBlockedError,
    StagedUploadedFile,
    checksum,
    clean_upload_filename,
    cleanup_expired_pending_uploads,
    create_material_with_initial_version,
    format_size_limit,
    has_valid_upload_signature,
    parse_duplicate_resolution,
    record_security_flag_audit,
    rollback_blob_cleanup,
    scan_upload_content_security,
)
from ...services.validation import parse_ascii_int as _parse_ascii_int
from ...services.validation import parse_safe_date, strip_nul
from .._helpers import (
    _audit,
    _call_audit,
    _call_enqueue_index_materials,
    _call_enqueue_processing,
    _call_group_queryset,
    _call_save_publication,
    _group_queryset,
)
from ._helpers import (
    _PENDING_UPLOAD_PREFIX,
    _SHA256_RE,
    _pkg_attr,
    _PublicConfirmRequired,
    _safe_reverse_upload,
)

logger = logging.getLogger(__name__)


@login_required
@require_POST
def upload_check_hash(request):
    content_type = (request.content_type or "").split(";")[0].strip().lower()
    raw_hashes: list[str] = []
    if content_type == "application/json":
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JsonResponse({"ok": False, "error": "请求体 JSON 格式无效。"}, status=400)
        if not isinstance(payload, dict):
            return JsonResponse({"ok": False, "error": "请求体必须是 JSON 对象。"}, status=400)
        if "hashes" in payload:
            if not isinstance(payload["hashes"], list) or not payload["hashes"]:
                return JsonResponse({"ok": False, "error": "hashes 必须是非空列表。"}, status=400)
            raw_hashes = payload["hashes"]
        elif "sha256" in payload:
            raw_hashes = [payload["sha256"]]
        else:
            return JsonResponse({"ok": False, "error": "请提供 hashes 或 sha256 参数。"}, status=400)
    else:
        raw_hashes = request.POST.getlist("hashes")
        if not raw_hashes and request.POST.get("sha256"):
            raw_hashes = [request.POST.get("sha256", "")]
        if not raw_hashes:
            return JsonResponse({"ok": False, "error": "请提供 hashes 或 sha256 参数。"}, status=400)

    max_items = max(1, int(getattr(settings, "MAX_UPLOAD_FILES", 500)))
    if len(raw_hashes) > max_items:
        return JsonResponse({"ok": False, "error": f"单次最多校验 {max_items} 个文件哈希。"}, status=400)

    normalized_hashes: list[str] = []
    for raw_h in raw_hashes:
        if not isinstance(raw_h, str):
            return JsonResponse({"ok": False, "error": "哈希值必须是 64 位十六进制字符串。"}, status=400)
        cleaned = strip_nul(raw_h).strip().lower()
        if not _SHA256_RE.fullmatch(cleaned):
            return JsonResponse({"ok": False, "error": "存在无效的 SHA-256 哈希格式。"}, status=400)
        normalized_hashes.append(cleaned)

    unique_hashes = list(dict.fromkeys(normalized_hashes))
    matches_by_hash = find_accessible_hash_matches(request.user, unique_hashes, include_can_manage=True)
    for hits in matches_by_hash.values():
        for entry in hits:
            entry["detail_url"] = reverse("material_detail", args=[entry["material_id"]])

    results = [
        {
            "sha256": h,
            "duplicate": bool(matches_by_hash.get(h)),
            "matches": matches_by_hash.get(h, []),
        }
        for h in normalized_hashes
    ]
    return JsonResponse(
        {
            "ok": True,
            "has_duplicates": any(item["duplicate"] for item in results),
            "matches": matches_by_hash,
            "results": results,
        }
    )


@login_required
def upload(request):
    folder_id = request.POST.get("folder") if request.method == "POST" else request.GET.get("folder")
    folder_pk = _parse_ascii_int(folder_id)
    if folder_id and folder_pk is None:
        raise Http404
    selected_folder = get_object_or_404(visible_folders(request.user), pk=folder_pk) if folder_pk is not None else None
    if selected_folder and not can_write_folder(request.user, selected_folder):
        raise Http404
    call_group_qs_fn = _pkg_attr("_call_group_queryset", _call_group_queryset)
    group_qs_fn = _pkg_attr("_group_queryset", _group_queryset)
    allowed_groups = call_group_qs_fn(group_qs_fn, request.user)
    allowed_group_list = list(allowed_groups)
    public_group_ids = [group.pk for group in allowed_group_list if group.is_public]
    has_private_groups = any(not group.is_public for group in allowed_group_list)
    allowed_collections = accessible_collections(request.user).filter(groups__in=allowed_groups).distinct()
    reviewer_qs = eligible_reviewers_for_groups(allowed_group_list)
    form = UploadMetadataForm(
        request.POST if request.method == "POST" else None,
        group_queryset=allowed_groups,
        collection_queryset=allowed_collections,
        reviewer_queryset=reviewer_qs,
    )
    if request.method == "GET":
        private_groups = [group for group in allowed_group_list if not group.is_public][:2]
        requested_group_pk = _parse_ascii_int(request.GET.get("group")) if not selected_folder else None
        allowed_group_pk_set = {group.pk for group in allowed_group_list}
        if selected_folder:
            form.initial["groups"] = [selected_folder.group_id]
        elif requested_group_pk is not None and requested_group_pk in allowed_group_pk_set:
            form.initial["groups"] = [requested_group_pk]
        elif len(private_groups) == 1:
            form.initial["groups"] = [private_groups[0].pk]
    extra_metadata_values = {}
    extra_metadata_errors = {}
    public_confirm_required = False
    public_group_names = []
    active_categories = None
    duplicate_confirmation_items = []
    publication_duplicate_matches = []
    pending_upload_token = ""

    if request.method == "POST":
        _pkg_attr("_cleanup_expired_pending_uploads", cleanup_expired_pending_uploads)(request.session)
        is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in (
            request.headers.get("Accept", "")
        )
        submitted_pending_token = strip_nul(request.POST.get("pending_upload_token", "")).strip()
        staged_payload = None
        opened_staged_files = []
        cleanup_staged_paths = []

        staged_file_cls = _pkg_attr("_StagedUploadedFile", StagedUploadedFile)
        parse_dup_fn = _pkg_attr("_parse_duplicate_resolution", parse_duplicate_resolution)
        scan_fn = _pkg_attr("scan_upload_content_security", scan_upload_content_security)
        record_sec_fn = _pkg_attr("record_security_flag_audit", record_security_flag_audit)
        rollback_fn = _pkg_attr("rollback_blob_cleanup", rollback_blob_cleanup)
        call_audit_fn = _pkg_attr("_call_audit", _call_audit)
        audit_fn = _pkg_attr("_audit", _audit)
        enqueue_proc_fn = _pkg_attr("_call_enqueue_processing", _call_enqueue_processing)
        enqueue_idx_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
        call_save_pub_fn = _pkg_attr("_call_save_publication", _call_save_publication)
        uploads_mod = _pkg_attr("uploads_service", uploads_service)

        if submitted_pending_token:
            form = UploadMetadataForm(
                None,
                group_queryset=allowed_groups,
                collection_queryset=allowed_collections,
            )
            form.cleaned_data = {}
            raw_staged = request.session.get(f"{_PENDING_UPLOAD_PREFIX}{submitted_pending_token}")
            if not isinstance(raw_staged, dict) or raw_staged.get("user_id") != request.user.pk:
                form.add_error(None, "待确认的上传会话已过期或无效，请重新选择文件上传。")
            else:
                staged_payload = raw_staged

        if staged_payload is not None:
            staged_folder_id = staged_payload.get("folder_id")
            selected_folder = (
                get_object_or_404(visible_folders(request.user), pk=staged_folder_id)
                if staged_folder_id is not None
                else None
            )
            if selected_folder and not can_write_folder(request.user, selected_folder):
                raise Http404
            staged_group_ids = [int(gid) for gid in staged_payload.get("group_ids", [])]
            locked_groups_check = list(allowed_groups.filter(pk__in=staged_group_ids).order_by("pk"))
            if len(locked_groups_check) != len(staged_group_ids) or any(
                not can_publish_to_group(request.user, g) for g in locked_groups_check
            ):
                raise Http404
            staged_col_ids = [int(cid) for cid in staged_payload.get("collection_ids", [])]
            staged_collections = list(allowed_collections.filter(pk__in=staged_col_ids))
            staged_batch_id = staged_payload.get("batch_id")
            existing_batch = (
                UploadBatch.objects.filter(pk=staged_batch_id, created_by=request.user).first()
                if staged_batch_id
                else None
            )
            extra_metadata_values = dict(staged_payload.get("extra_metadata") or {})
            staged_items = staged_payload.get("items", [])
            global_res = strip_nul(request.POST.get("duplicate_resolution", "")).strip()
            global_target = strip_nul(request.POST.get("duplicate_target_material_id", "")).strip()

            file_resolutions = []
            unresolved_dup_items = []
            for item_meta in staged_items:
                idx = item_meta["index"]
                hits = item_meta.get("matches") or []
                raw_res = strip_nul(request.POST.get(f"file_{idx}_duplicate_resolution", "")).strip() or global_res
                raw_tgt = strip_nul(request.POST.get(f"file_{idx}_target_material_id", "")).strip() or global_target
                mode, target_pk, ok_parse = parse_dup_fn(raw_res, raw_tgt)
                if not ok_parse:
                    form.add_error(None, "重复文件处理方式参数无效。")
                    file_resolutions.append((None, None))
                elif hits and mode is None:
                    unresolved_dup_items.append(
                        {
                            "index": idx,
                            "filename": item_meta["original_name"],
                            "sha256": item_meta["sha256"],
                            "matches": hits,
                        }
                    )
                    file_resolutions.append((None, None))
                else:
                    file_resolutions.append((mode or "separate", target_pk))

            confirm_duplicate_flag = (
                request.POST.get("confirm_duplicate") == "1" or request.POST.get("allow_duplicate") == "1"
            )
            pub_dups_staged: list[dict] = []
            if (
                not unresolved_dup_items
                and not form.errors
                and (staged_payload.get("record_type") or Material.RecordType.MATERIAL)
                == Material.RecordType.PUBLICATION
                and not confirm_duplicate_flag
                and any(mode != "new_version" for mode, _ in file_resolutions)
            ):
                seen_dup_ids: set[int] = set()
                for item_meta, (mode, _) in zip(staged_items, file_resolutions, strict=True):
                    if mode == "new_version":
                        continue
                    iv = item_meta.get("item_values") or {}
                    for hit in find_publication_duplicates(
                        request.user,
                        title=iv.get("title", ""),
                        doi=iv.get("doi", ""),
                        url=iv.get("url", ""),
                        bibtex_raw=iv.get("bibtex_raw", ""),
                        extra_metadata=extra_metadata_values,
                    ):
                        if hit["material_id"] not in seen_dup_ids:
                            seen_dup_ids.add(hit["material_id"])
                            pub_dups_staged.append(hit)

            if unresolved_dup_items:
                pending_upload_token = submitted_pending_token
                duplicate_confirmation_items = unresolved_dup_items
                form.add_error(None, "请为以下内容重复的文件选择处理方式后继续。")
            elif pub_dups_staged:
                pending_upload_token = submitted_pending_token
                publication_duplicate_matches = pub_dups_staged
                duplicate_confirmation_items = [
                    {
                        "index": item_meta["index"],
                        "filename": item_meta["original_name"],
                        "sha256": item_meta["sha256"],
                        "matches": item_meta.get("matches") or [],
                    }
                    for item_meta in staged_items
                ]
                form.add_error(None, "检测到已有相同的学术成果记录，请确认后勾选“仍作为新记录上传”再继续。")
            elif not form.errors:
                for mode, target_pk in file_resolutions:
                    if mode == "new_version":
                        target_mat = (
                            accessible_materials(request.user).filter(pk=target_pk).prefetch_related("groups").first()
                        )
                        if target_mat is None or not can_manage_material(request.user, target_mat):
                            raise Http404

                try:
                    batch = existing_batch
                    failed_count = 0
                    upgraded_targets = []
                    created_materials = []
                    active_categories = {c.pk: c for c in MaterialCategory.objects.filter(is_active=True)}
                    journals_by_id = {j.pk: j for j in Journal.objects.filter(is_active=True)}
                    confirm_public_flag = bool(staged_payload.get("confirm_public"))
                    record_type_val = staged_payload.get("record_type") or Material.RecordType.MATERIAL
                    staged_reviewer_id = staged_payload.get("assigned_reviewer_id")
                    staged_reviewer_obj = (
                        reviewer_qs.filter(pk=staged_reviewer_id).first() if staged_reviewer_id else None
                    )
                    staged_due_date = parse_safe_date(staged_payload.get("due_date") or "")
                    staged_due_note = strip_nul(staged_payload.get("due_note") or "").strip()[:255]

                    for item_meta, (mode, target_pk) in zip(staged_items, file_resolutions, strict=True):
                        staged_path = item_meta.get("staged_path")
                        if staged_path:
                            cleanup_staged_paths.append(staged_path)
                        file_handle = None
                        if staged_path and default_storage.exists(staged_path):
                            file_handle = default_storage.open(staged_path, "rb")
                        else:
                            sf = StoredFile.objects.filter(sha256=item_meta["sha256"]).first()
                            if sf is None or not sf.file:
                                raise ValidationError("待确认的暂存文件已失效，请重新上传。")
                            file_handle = sf.file.open("rb")
                        opened_staged_files.append(file_handle)
                        uploaded = staged_file_cls(
                            file_handle,
                            name=item_meta["original_name"],
                            size=int(item_meta["file_size"]),
                            content_type=item_meta.get("content_type") or "application/octet-stream",
                        )
                        clean_name = clean_upload_filename(uploaded.name)
                        raw_iv = item_meta["item_values"]
                        item_values = {
                            **raw_iv,
                            "category": active_categories.get(raw_iv.get("category_id")),
                            "document_date": parse_safe_date(raw_iv.get("document_date") or ""),
                            "journal": journals_by_id.get(raw_iv.get("journal_id")),
                            "publication_date": parse_safe_date(raw_iv.get("publication_date") or ""),
                        }
                        item_change_note = item_meta.get("change_note") or ""
                        item_version_label = item_meta.get("version_label") or ""
                        rel_parts = item_meta.get("relative_parts") or []
                        created_new_batch_in_tx = False
                        try:
                            sec_flags = scan_fn(
                                uploaded,
                                filename=clean_name,
                                content_type=uploaded.content_type or "",
                            )
                        except ContentSecurityBlockedError as exc:
                            record_sec_fn(
                                actor=request.user,
                                flags=exc.flags,
                                filename=clean_name,
                            )
                            failed_count += 1
                            if batch is not None or len(staged_items) > 1:
                                if batch is None:
                                    batch = UploadBatch.objects.create(
                                        created_by=request.user,
                                        title=f"批量上传 {timezone.localtime():%Y-%m-%d %H:%M}",
                                    )
                                UploadBatchItem.objects.create(
                                    batch=batch,
                                    original_name=clean_name,
                                    status=MaterialVersion.Status.FAILED,
                                    error_message=exc.detail_message,
                                )
                            else:
                                messages.error(request, f"文件“{clean_name}”：{exc.detail_message}")
                            continue
                        try:
                            with rollback_fn(), transaction.atomic():
                                if mode == "new_version":
                                    target_mat = (
                                        Material.objects.select_for_update(of=("self",))
                                        .select_related("folder")
                                        .prefetch_related("groups")
                                        .filter(pk=target_pk, deleted_at__isnull=True)
                                        .first()
                                    )
                                    if (
                                        target_mat is None
                                        or (target_mat.folder_id and target_mat.folder.deleted_at is not None)
                                        or not accessible_materials(request.user).filter(pk=target_mat.pk).exists()
                                        or not can_manage_material(request.user, target_mat)
                                    ):
                                        raise Http404
                                    version = create_material_version_with_notes(
                                        material=target_mat,
                                        uploaded_file=uploaded,
                                        user=request.user,
                                        change_note=item_change_note,
                                        version_label=item_version_label,
                                        set_as_current=True,
                                    )
                                    if sec_flags.get("risk_level") == "warning":
                                        version.security_flags = dict(sec_flags)
                                        version.save(update_fields=["security_flags", "updated_at"])
                                        record_sec_fn(
                                            actor=request.user,
                                            obj=version,
                                            flags=sec_flags,
                                            filename=clean_name,
                                            material_id=target_mat.pk,
                                            version_number=version.version_number,
                                        )
                                    audit_kwargs = {"version": version.version_number}
                                    if item_change_note:
                                        audit_kwargs["change_note"] = item_change_note
                                    if item_version_label:
                                        audit_kwargs["version_label"] = item_version_label
                                    call_audit_fn(audit_fn, request, "material.replace", target_mat, **audit_kwargs)
                                    transaction.on_commit(
                                        lambda version_id=version.pk, fn=enqueue_proc_fn: fn(version_id)
                                    )
                                    upgraded_targets.append((target_mat, version))
                                else:
                                    locked_groups = list(
                                        ArchiveGroup.objects.select_for_update()
                                        .filter(pk__in=sorted(staged_group_ids), is_active=True)
                                        .order_by("pk")
                                    )
                                    if len(locked_groups) != len(staged_group_ids) or any(
                                        not can_publish_to_group(request.user, grp) for grp in locked_groups
                                    ):
                                        raise ValidationError("所选项目分组已停用或不可用。")
                                    if (
                                        requires_public_upload_confirmation(
                                            accessible_groups(request.user), locked_groups
                                        )
                                        and not confirm_public_flag
                                    ):
                                        raise _PublicConfirmRequired(
                                            [grp.name for grp in locked_groups if grp.is_public]
                                        )
                                    if selected_folder is not None:
                                        locked_folder = (
                                            Folder.objects.select_for_update()
                                            .select_related("group")
                                            .filter(pk=selected_folder.pk, deleted_at__isnull=True)
                                            .first()
                                        )
                                        if locked_folder is None or not locked_folder.group.is_active:
                                            raise ValidationError("目标文件夹已删除或不可用。")
                                        if not can_write_folder(request.user, locked_folder):
                                            raise ValidationError("目标文件夹已锁定，仅项目组负责人或管理员可写入。")
                                        target_folder = resolve_upload_folder(locked_folder, rel_parts, request.user)
                                    else:
                                        primary_group = sorted(locked_groups, key=lambda g: (g.is_public, g.pk))[0]
                                        if len(rel_parts) > 1:
                                            curr_parent = None
                                            for part in rel_parts[:-1]:
                                                curr_parent, _ = get_or_create_folder(
                                                    primary_group, curr_parent, part, request.user
                                                )
                                            target_folder = curr_parent
                                        else:
                                            target_folder, _ = get_or_create_folder(
                                                primary_group,
                                                None,
                                                DEFAULT_INBOX_NAME,
                                                request.user,
                                                allow_public_root_inbox=True,
                                            )
                                    if target_folder is not None and not can_write_folder(request.user, target_folder):
                                        raise ValidationError("目标文件夹已锁定，仅项目组负责人或管理员可写入。")
                                    if batch is None:
                                        batch = UploadBatch.objects.create(
                                            created_by=request.user,
                                            title=f"批量上传 {timezone.localtime():%Y-%m-%d %H:%M}",
                                        )
                                        created_new_batch_in_tx = True
                                    material, version = create_material_with_initial_version(
                                        user=request.user,
                                        locked_groups=locked_groups,
                                        target_folder=target_folder,
                                        collections=staged_collections,
                                        batch=batch,
                                        title=item_values["title"],
                                        description=item_values["description"],
                                        category=item_values["category"],
                                        tags=item_values["tags"],
                                        record_type=item_values["record_type"],
                                        lifecycle_status=staged_payload.get("lifecycle_status", ""),
                                        document_date=item_values["document_date"],
                                        extra_metadata=extra_metadata_values,
                                        uploaded_file=uploaded,
                                        security_flags=sec_flags,
                                        change_note=item_change_note,
                                        version_label=item_version_label,
                                        publication_values=(
                                            item_values if record_type_val == Material.RecordType.PUBLICATION else None
                                        ),
                                        save_publication_fn=call_save_pub_fn,
                                        create_version_fn=uploads_mod.create_version,
                                    )
                                    gov_fields: list[str] = []
                                    if staged_reviewer_obj is not None:
                                        material.assigned_reviewer = staged_reviewer_obj
                                        gov_fields.append("assigned_reviewer")
                                    if staged_due_date is not None:
                                        material.due_date = staged_due_date
                                        gov_fields.append("due_date")
                                    if staged_due_note:
                                        material.due_note = staged_due_note
                                        gov_fields.append("due_note")
                                    if gov_fields:
                                        material.save(update_fields=[*gov_fields, "updated_at"])
                                    if staged_reviewer_obj is not None:
                                        AuditLog.objects.create(
                                            actor=request.user,
                                            action="material.reviewer.assign",
                                            object_type="Material",
                                            object_id=str(material.pk),
                                            details={
                                                "before": {"assigned_reviewer_id": None},
                                                "after": {"assigned_reviewer_id": staged_reviewer_obj.pk},
                                                "changed_fields": ["assigned_reviewer_id"],
                                            },
                                        )
                                        notify_review_assigned(material, staged_reviewer_obj, actor=request.user)
                                    audit_kwargs = {
                                        "file_name": clean_name,
                                        "size": uploaded.size,
                                        "batch": batch.pk,
                                    }
                                    if item_change_note:
                                        audit_kwargs["change_note"] = item_change_note
                                    if item_version_label:
                                        audit_kwargs["version_label"] = item_version_label
                                    call_audit_fn(audit_fn, request, "material.upload", material, **audit_kwargs)
                                    transaction.on_commit(
                                        lambda version_id=version.pk, fn=enqueue_proc_fn: fn(version_id)
                                    )
                                    created_materials.append(material)
                        except Http404:
                            raise
                        except Exception as exc:
                            failed_count += 1
                            logger.exception("Could not save staged upload %s", clean_name)
                            if batch is not None or mode == "separate":
                                if batch is None or created_new_batch_in_tx:
                                    batch = UploadBatch.objects.create(
                                        created_by=request.user,
                                        title=f"批量上传 {timezone.localtime():%Y-%m-%d %H:%M}",
                                    )
                                UploadBatchItem.objects.create(
                                    batch=batch,
                                    original_name=clean_name,
                                    status=MaterialVersion.Status.FAILED,
                                    error_message="资料记录创建失败；请检查文件后重试。",
                                )
                                call_audit_fn(
                                    audit_fn,
                                    request,
                                    "material.upload.failure",
                                    batch,
                                    file_name=clean_name,
                                    error=type(exc).__name__,
                                )
                    request.session.pop(f"{_PENDING_UPLOAD_PREFIX}{submitted_pending_token}", None)
                    if upgraded_targets and not created_materials and failed_count == 0:
                        target_mat, new_ver = upgraded_targets[0]
                        messages.success(
                            request,
                            f"已将文件作为新版本 v{new_ver.version_number} 上传至“{target_mat.title}”。",
                        )
                        return redirect("material_detail", material_id=target_mat.pk)
                    if batch is not None:
                        if upgraded_targets:
                            for tmat, tver in upgraded_targets:
                                linked = None if UploadBatchItem.objects.filter(material=tmat).exists() else tmat
                                UploadBatchItem.objects.create(
                                    batch=batch,
                                    material=linked,
                                    original_name=f"{tver.original_name} (v{tver.version_number})",
                                    status=tver.status,
                                )
                        success_count = len(staged_items) - failed_count
                        messages.success(request, f"批量上传已处理：{success_count} 个成功，{failed_count} 个失败。")
                        return redirect("upload_batch_detail", batch_id=batch.pk)
                    messages.error(request, "上传失败，请重新选择文件后重试。")
                    return redirect("upload")
                finally:
                    for fh in opened_staged_files:
                        try:
                            fh.close()
                        except Exception:
                            pass
                    for spath in cleanup_staged_paths:
                        try:
                            default_storage.delete(spath)
                        except Exception:
                            pass

        files = (
            request.FILES.getlist("files") + request.FILES.getlist("directory_files")
            if staged_payload is None and not submitted_pending_token
            else []
        )
        relative_paths = []
        if staged_payload is None and not submitted_pending_token:
            form.is_valid()
            submitted_rt = strip_nul(request.POST.get("record_type") or Material.RecordType.MATERIAL).strip()
            extra_metadata_values, extra_metadata_errors = extract_extra_metadata_from_post(
                request.POST, record_type=submitted_rt
            )
            for err_msg in extra_metadata_errors.values():
                form.add_error(None, err_msg)
            try:
                raw_paths = json.loads(request.POST.get("relative_paths", "[]"))
                if (
                    not isinstance(raw_paths, list)
                    or (raw_paths and len(raw_paths) != len(files))
                    or any(not isinstance(path, str) for path in raw_paths)
                ):
                    raise ValidationError("上传文件与目录路径数量不一致，请重新选择文件。")
                relative_paths = [upload_parts(path) for path in raw_paths] if raw_paths else [[] for _ in files]
                if any(
                    parts and parts[-1] != clean_upload_filename(uploaded.name)
                    for parts, uploaded in zip(relative_paths, files, strict=True)
                ):
                    raise ValidationError("文件名与目录路径不一致，请重新选择文件。")
            except (ValueError, ValidationError) as exc:
                form.add_error(
                    None, "；".join(exc.messages) if isinstance(exc, ValidationError) else "上传路径格式无效。"
                )
            if not files and not submitted_pending_token:
                form.add_error(None, "请选择至少一个文件。")
            raw_batch_id = (request.POST.get("batch_id") or "").strip()
            existing_batch = None
            if raw_batch_id:
                batch_pk = _parse_ascii_int(raw_batch_id, min_value=1)
                existing_batch = (
                    UploadBatch.objects.filter(pk=batch_pk, created_by=request.user).first()
                    if batch_pk is not None
                    else None
                )
                if existing_batch is None:
                    form.add_error(None, "指定的上传批次不存在或无权追加。")
            max_upload_files = getattr(settings, "MAX_UPLOAD_FILES", 500)
            if len(files) > max_upload_files:
                form.add_error(None, f"单次最多上传 {max_upload_files} 个文件，请分批上传。")
            parsed_file_dates = []
            parsed_file_notes = []
            shared_change_note = (
                form.cleaned_data.get("change_note", "")
                if form.is_valid()
                else strip_nul(request.POST.get("change_note", "")).strip()
            )
            shared_version_label = (
                form.cleaned_data.get("version_label", "")
                if form.is_valid()
                else strip_nul(request.POST.get("version_label", "")).strip()
            )
            for file_index in range(len(files)):
                raw_date = request.POST.get(f"file_{file_index}_document_date", "").strip()
                parsed_date = None
                if raw_date:
                    parsed_date = parse_safe_date(raw_date)
                    if parsed_date is None:
                        form.add_error(None, f"第 {file_index + 1} 个文件的资料日期格式无效（应为 YYYY-MM-DD）。")
                parsed_file_dates.append(parsed_date)
                raw_fn_note = request.POST.get(f"file_{file_index}_change_note", "")
                raw_fn_label = request.POST.get(f"file_{file_index}_version_label", "")
                try:
                    fn_note, fn_label = normalize_version_notes(raw_fn_note, raw_fn_label)
                except ValidationError as exc:
                    for msg in exc.messages:
                        form.add_error(None, f"第 {file_index + 1} 个文件：{msg}")
                    fn_note, fn_label = "", ""
                parsed_file_notes.append((fn_note or shared_change_note, fn_label or shared_version_label))

            if form.is_valid() and files and not form.errors:
                if not form.cleaned_data["groups"]:
                    form.add_error("groups", "请至少选择一个可见分组。")
                selected_group_ids = set(form.cleaned_data["groups"].values_list("pk", flat=True))
                for collection in form.cleaned_data["collections"]:
                    if not collection.groups.filter(pk__in=selected_group_ids).exists():
                        form.add_error("collections", f"资料集合“{collection.name}”与所选项目组不匹配。")
                oversized = [item.name for item in files if item.size > settings.MAX_UPLOAD_SIZE]
                if oversized:
                    single_limit_label = format_size_limit(settings.MAX_UPLOAD_SIZE)
                    chunked_limit_label = format_size_limit(
                        getattr(settings, "MAX_CHUNKED_FILE_SIZE", 2 * 1024 * 1024 * 1024)
                    )
                    form.add_error(
                        None,
                        f"以下文件超过单请求 {single_limit_label} 上限（大文件请使用浏览器分片续传，最高支持 {chunked_limit_label}）：{', '.join(oversized[:5])}",
                    )
                max_batch_size = getattr(settings, "MAX_BATCH_UPLOAD_SIZE", 1024 * 1024 * 1024)
                if sum(item.size for item in files) > max_batch_size:
                    form.add_error(
                        None,
                        f"本次批量上传总量超过 {format_size_limit(max_batch_size)} 上限，请分批上传。",
                    )
            if form.is_valid() and files and not form.errors:
                selected_group_objs = list(form.cleaned_data["groups"])
                if not all(can_publish_to_group(request.user, g) for g in selected_group_objs):
                    form.add_error("groups", "包含无权限或不可用的项目分组。")
                elif (
                    requires_public_upload_confirmation(allowed_group_list, selected_group_objs)
                    and request.POST.get("confirm_public") != "yes"
                ):
                    public_confirm_required = True
                    public_group_names = [group.name for group in selected_group_objs if group.is_public]
                    form.add_error(
                        None,
                        "所选分组包含公共资料组，上传后将对全站成员可见；请勾选下方确认框后再提交。",
                    )
            if form.is_valid() and files and not form.errors:
                if selected_folder and set(form.cleaned_data["groups"].values_list("pk", flat=True)) != {
                    selected_folder.group_id
                }:
                    form.add_error("groups", "目录上传只能使用该目录所属项目的授权。")
            if form.is_valid() and files and not form.errors:
                chosen_reviewer = form.cleaned_data.get("assigned_reviewer")
                if chosen_reviewer is not None:
                    if not chosen_reviewer.is_active or is_restricted_security_role(chosen_reviewer):
                        form.add_error("assigned_reviewer", "所选审阅人不可用。")
                    elif not is_unrestricted_staff(chosen_reviewer):
                        priv_gids = {g.pk for g in form.cleaned_data["groups"] if not g.is_public}
                        if priv_gids:
                            rev_roles = _user_role_map_for_groups(chosen_reviewer, priv_gids)
                            if any(rev_roles.get(gid) is None for gid in priv_gids):
                                form.add_error("assigned_reviewer", "所选审阅人不是所选项目组的有效成员。")

            extract_zip_requested = request.POST.get("extract_zip") in {"1", "true", "on", "yes"}
            if form.is_valid() and files and not form.errors and extract_zip_requested:
                selected_group_objs = list(form.cleaned_data["groups"])
                archive_ext = ""
                archive_fmt = None
                if len(files) == 1:
                    lower_archive_name = (files[0].name or "").strip().lower()
                    if lower_archive_name.endswith(".tar.gz"):
                        archive_ext = ".tar.gz"
                    elif lower_archive_name.endswith(".tgz"):
                        archive_ext = ".tgz"
                    else:
                        archive_ext = Path(lower_archive_name).suffix
                    detected_fmt = detect_archive_format(files[0].name, extension=archive_ext)
                    if detected_fmt in {"zip", "tar.gz", "7z"}:
                        archive_fmt = detected_fmt
                if len(files) != 1 or archive_fmt is None:
                    form.add_error(
                        None,
                        "仅支持对单个 ZIP / TAR.GZ / 7Z 压缩包执行解压并保留目录结构导入。",
                    )
                elif len(selected_group_objs) != 1:
                    form.add_error("groups", "解压压缩包并保留目录结构时仅支持选择 1 个目标项目/课题组。")
                else:
                    target_group = selected_group_objs[0]
                    try:
                        with tempfile.NamedTemporaryFile(suffix=archive_ext or ".zip") as tmp_archive:
                            for chunk in files[0].chunks():
                                tmp_archive.write(chunk)
                            tmp_archive.flush()

                            class _ReopenableArchiveFile:
                                def __init__(self, path: str, name: str, size: int):
                                    self._path = path
                                    self.name = name
                                    self.size = size

                                def open(self, mode="rb"):
                                    return open(self._path, mode)

                            archive_source = _ReopenableArchiveFile(tmp_archive.name, files[0].name, files[0].size)
                            extract_result = extract_archive_to_folder(
                                request.user,
                                archive_source,
                                filename=files[0].name,
                                extension=archive_ext,
                                group=target_group,
                                target_folder=selected_folder,
                                tags=form.cleaned_data.get("tags", ""),
                                category=form.cleaned_data.get("category"),
                                record_type=form.cleaned_data.get("record_type") or Material.RecordType.MATERIAL,
                                enqueue_index_fn=enqueue_idx_fn,
                            )
                        selected_collections = list(form.cleaned_data["collections"])
                        if selected_collections and extract_result["created_materials"]:
                            for mat in extract_result["created_materials"]:
                                mat.collections.add(*selected_collections)
                        for vid in extract_result["version_ids"]:
                            enqueue_proc_fn(vid)
                        from .. import search as search_views

                        search_views.bump_facet_catalog_version()
                        target_url = (
                            reverse("folder_browse", args=[target_group.pk, selected_folder.pk])
                            if selected_folder
                            else (
                                reverse(
                                    "folder_browse", args=[target_group.pk, extract_result["created_folders"][0].pk]
                                )
                                if extract_result["created_folders"]
                                else reverse("folder_root", args=[target_group.pk])
                            )
                        )
                        archive_label = archive_fmt.upper() if archive_fmt else "ZIP"
                        msg = (
                            f"已解压 {archive_label} 并导入 {extract_result['file_count']} 份资料"
                            f"（新建 {len(extract_result['created_folders'])} 个目录）。"
                        )
                        if is_ajax:
                            return JsonResponse(
                                {
                                    "ok": True,
                                    "partial": False,
                                    "batch_id": None,
                                    "batch_url": target_url,
                                    "redirect_url": target_url,
                                    "success_count": extract_result["file_count"],
                                    "failed_count": 0,
                                    "message": msg,
                                }
                            )
                        messages.success(request, msg)
                        return redirect(target_url)
                    except (ValidationError, PermissionDenied, ValueError, OSError) as exc:
                        err_msg = (
                            "；".join(exc.messages)
                            if isinstance(exc, ValidationError)
                            else (str(exc) or "ZIP 压缩包解压预检失败，请检查包内路径与大小限制。")
                        )
                        form.add_error(None, err_msg)
                        if is_ajax:
                            return JsonResponse({"ok": False, "errors": [err_msg]}, status=400)

            file_resolutions = []
            unresolved_duplicates = []
            file_hashes = []
            if form.is_valid() and files and not form.errors:
                sig_fn = _pkg_attr("_has_valid_upload_signature_for_duplicate_check", has_valid_upload_signature)
                sig_valid_flags = [sig_fn(uploaded) for uploaded in files]
                file_hashes = [
                    checksum(uploaded) if sig_ok else ""
                    for uploaded, sig_ok in zip(files, sig_valid_flags, strict=True)
                ]
                non_empty_hashes = [h for h in file_hashes if h]
                matches_by_hash = (
                    find_accessible_hash_matches(request.user, non_empty_hashes, include_can_manage=True)
                    if non_empty_hashes
                    else {}
                )
                all_hit_version_ids = [
                    entry["version_id"]
                    for hits in matches_by_hash.values()
                    for entry in hits
                    if entry.get("version_id")
                ]
                non_failed_version_ids = (
                    set(
                        MaterialVersion.objects.filter(pk__in=all_hit_version_ids)
                        .exclude(status=MaterialVersion.Status.FAILED)
                        .values_list("pk", flat=True)
                    )
                    if all_hit_version_ids
                    else set()
                )
                existing_batch_material_ids = (
                    (
                        set(existing_batch.items.exclude(material__isnull=True).values_list("material_id", flat=True))
                        | set(Material.objects.filter(upload_batch=existing_batch).values_list("pk", flat=True))
                    )
                    if existing_batch is not None
                    else set()
                )
                for h_key, hits in list(matches_by_hash.items()):
                    filtered_hits = [
                        entry
                        for entry in hits
                        if entry.get("version_id") in non_failed_version_ids
                        and entry.get("material_id") not in existing_batch_material_ids
                    ]
                    for entry in filtered_hits:
                        entry["detail_url"] = reverse("material_detail", args=[entry["material_id"]])
                    matches_by_hash[h_key] = filtered_hits
                global_res = strip_nul(request.POST.get("duplicate_resolution", "")).strip()
                global_target = strip_nul(request.POST.get("duplicate_target_material_id", "")).strip()

                for file_index, uploaded in enumerate(files):
                    sha = file_hashes[file_index]
                    hits = matches_by_hash.get(sha, []) if sha and sig_valid_flags[file_index] else []
                    raw_res = (
                        strip_nul(request.POST.get(f"file_{file_index}_duplicate_resolution", "")).strip() or global_res
                    )
                    raw_tgt = (
                        strip_nul(request.POST.get(f"file_{file_index}_target_material_id", "")).strip()
                        or global_target
                    )
                    mode, target_pk, ok_parse = parse_dup_fn(raw_res, raw_tgt)
                    if not ok_parse:
                        form.add_error(None, f"第 {file_index + 1} 个文件的重复处理方式参数无效。")
                        file_resolutions.append((None, None))
                        continue
                    if hits and mode is None:
                        unresolved_duplicates.append(
                            {
                                "index": file_index,
                                "filename": clean_upload_filename(uploaded.name),
                                "sha256": sha,
                                "matches": hits,
                            }
                        )
                        file_resolutions.append((None, None))
                    else:
                        file_resolutions.append((mode or "separate", target_pk))

                if not form.errors:
                    for mode, target_pk in file_resolutions:
                        if mode == "new_version":
                            target_mat = (
                                accessible_materials(request.user)
                                .filter(pk=target_pk)
                                .prefetch_related("groups")
                                .first()
                            )
                            if target_mat is None or not can_manage_material(request.user, target_mat):
                                if is_ajax:
                                    return JsonResponse(
                                        {"ok": False, "errors": ["目标资料不存在或无权覆盖为新版本。"]}, status=404
                                    )
                                raise Http404

            confirm_duplicate_flag = (
                request.POST.get("confirm_duplicate") == "1" or request.POST.get("allow_duplicate") == "1"
            )
            if (
                form.is_valid()
                and files
                and not form.errors
                and not unresolved_duplicates
                and form.cleaned_data.get("record_type") == Material.RecordType.PUBLICATION
                and not confirm_duplicate_flag
                and any(mode != "new_version" for mode, _ in file_resolutions)
            ):
                seen_pub_dup_ids: set[int] = set()
                shared_pub_title = (form.cleaned_data.get("title") or "").strip()
                for file_index, _uploaded in enumerate(files):
                    mode, _ = file_resolutions[file_index]
                    if mode == "new_version":
                        continue
                    candidate_title = (
                        strip_nul(request.POST.get(f"file_{file_index}_title", "")).strip() or shared_pub_title
                    )
                    for hit in find_publication_duplicates(
                        request.user,
                        title=candidate_title,
                        doi=form.cleaned_data.get("doi", ""),
                        url=form.cleaned_data.get("url", ""),
                        bibtex_raw=form.cleaned_data.get("bibtex_raw", ""),
                        extra_metadata=extra_metadata_values,
                    ):
                        if hit["material_id"] not in seen_pub_dup_ids:
                            seen_pub_dup_ids.add(hit["material_id"])
                            publication_duplicate_matches.append(hit)
                if publication_duplicate_matches:
                    if is_ajax:
                        return JsonResponse(
                            {
                                "ok": False,
                                "publication_duplicate_required": True,
                                "duplicate_conflict": True,
                                "publication_duplicates": publication_duplicate_matches,
                                "duplicates": publication_duplicate_matches,
                                "errors": [
                                    "检测到仓库中已有相同DOI、arXiv ID或标题的学术成果，请确认是否仍作为新记录上传。"
                                ],
                            },
                            status=409,
                        )
                    form.add_error(
                        None, "检测到仓库中已有相同DOI、arXiv ID或标题的学术成果，请核对或勾选“仍作为新记录上传”。"
                    )

            if form.is_valid() and files and not form.errors and unresolved_duplicates:
                if is_ajax:
                    return JsonResponse(
                        {
                            "ok": False,
                            "duplicate_confirmation_required": True,
                            "duplicates": unresolved_duplicates,
                            "errors": ["检测到仓库中已有相同内容的文件，请选择查看、作为新版本上传或创建独立条目。"],
                        },
                        status=409,
                    )
                pending_upload_token = uuid.uuid4().hex
                active_categories = {c.pk: c for c in MaterialCategory.objects.filter(is_active=True)}
                shared_title = form.cleaned_data["title"].strip()
                staged_items = []
                for file_index, uploaded in enumerate(files):
                    clean_name = clean_upload_filename(uploaded.name)
                    prefix = f"file_{file_index}"
                    file_category_id = request.POST.get(f"{prefix}_category", "")
                    file_category_pk = _parse_ascii_int(file_category_id)
                    file_category = (
                        active_categories.get(file_category_pk)
                        if file_category_pk is not None
                        else form.cleaned_data["category"]
                    )
                    sha = file_hashes[file_index]
                    hits = matches_by_hash.get(sha, [])
                    staged_path = ""
                    if not hits or not StoredFile.objects.filter(sha256=sha).exists():
                        uploaded.seek(0)
                        staged_path = default_storage.save(
                            f"_pending_uploads/{request.user.pk}/{pending_upload_token}/{file_index}",
                            uploaded,
                        )
                        uploaded.seek(0)
                    item_note, item_label = parsed_file_notes[file_index]
                    doc_date_val = parsed_file_dates[file_index] or form.cleaned_data["document_date"]
                    pub_date_val = form.cleaned_data["publication_date"]
                    staged_items.append(
                        {
                            "index": file_index,
                            "original_name": clean_name,
                            "file_size": uploaded.size,
                            "content_type": uploaded.content_type or "application/octet-stream",
                            "sha256": sha,
                            "staged_path": staged_path,
                            "matches": hits,
                            "relative_parts": relative_paths[file_index],
                            "change_note": item_note,
                            "version_label": item_label,
                            "item_values": {
                                "title": (
                                    strip_nul(request.POST.get(f"{prefix}_title", "")).strip()
                                    or shared_title
                                    or Path(clean_name).stem
                                )[:255],
                                "description": strip_nul(request.POST.get(f"{prefix}_description", "")).strip()
                                or form.cleaned_data["description"],
                                "category_id": file_category.pk if file_category else None,
                                "tags": (
                                    strip_nul(request.POST.get(f"{prefix}_tags", "")).strip()
                                    or form.cleaned_data["tags"]
                                )[:500],
                                "record_type": form.cleaned_data["record_type"],
                                "document_date": doc_date_val.isoformat() if doc_date_val else "",
                                "journal_id": form.cleaned_data["journal"].pk if form.cleaned_data["journal"] else None,
                                "journal_name": form.cleaned_data["journal_name"],
                                "authors": form.cleaned_data["authors"],
                                "author_role": form.cleaned_data["author_role"],
                                "corresponding_authors": form.cleaned_data["corresponding_authors"],
                                "publication_date": pub_date_val.isoformat() if pub_date_val else "",
                                "publication_year": form.cleaned_data["publication_year"],
                                "publication_month": form.cleaned_data["publication_month"],
                                "bibtex_raw": form.cleaned_data["bibtex_raw"],
                                "volume": form.cleaned_data["volume"],
                                "issue": form.cleaned_data["issue"],
                                "pages": form.cleaned_data["pages"],
                                "doi": form.cleaned_data["doi"],
                                "url": form.cleaned_data["url"],
                            },
                        }
                    )
                explicit_lifecycle = (
                    strip_nul(form.cleaned_data.get("lifecycle_status") or request.POST.get("lifecycle_status") or "")
                    .strip()
                    .lower()
                )
                if explicit_lifecycle not in Material.LifecycleStatus.values:
                    explicit_lifecycle = ""
                chosen_reviewer = form.cleaned_data.get("assigned_reviewer")
                chosen_due_date = form.cleaned_data.get("due_date")
                chosen_due_note = strip_nul(form.cleaned_data.get("due_note") or "").strip()[:255]
                request.session[f"{_PENDING_UPLOAD_PREFIX}{pending_upload_token}"] = {
                    "user_id": request.user.pk,
                    "created_at": time_mod.time(),
                    "folder_id": selected_folder.pk if selected_folder else None,
                    "group_ids": sorted(form.cleaned_data["groups"].values_list("pk", flat=True)),
                    "collection_ids": [c.pk for c in form.cleaned_data["collections"]],
                    "confirm_public": request.POST.get("confirm_public") == "yes",
                    "record_type": form.cleaned_data["record_type"],
                    "lifecycle_status": explicit_lifecycle,
                    "assigned_reviewer_id": chosen_reviewer.pk if chosen_reviewer else None,
                    "due_date": chosen_due_date.isoformat() if chosen_due_date else "",
                    "due_note": chosen_due_note,
                    "extra_metadata": dict(extra_metadata_values),
                    "batch_id": existing_batch.pk if existing_batch else None,
                    "items": staged_items,
                }
                duplicate_confirmation_items = unresolved_duplicates
            elif form.is_valid() and files and not form.errors:
                explicit_lifecycle = (
                    strip_nul(form.cleaned_data.get("lifecycle_status") or request.POST.get("lifecycle_status") or "")
                    .strip()
                    .lower()
                )
                if explicit_lifecycle not in Material.LifecycleStatus.values:
                    explicit_lifecycle = ""
                chosen_reviewer = form.cleaned_data.get("assigned_reviewer")
                chosen_due_date = form.cleaned_data.get("due_date")
                chosen_due_note = strip_nul(form.cleaned_data.get("due_note") or "").strip()[:255]
                batch = existing_batch
                failed_count = 0
                item_results = []
                upgraded_targets = []
                created_materials = []
                selected_group_ids = sorted(form.cleaned_data["groups"].values_list("pk", flat=True))
                shared_title = form.cleaned_data["title"].strip()
                active_categories = {c.pk: c for c in MaterialCategory.objects.filter(is_active=True)}
                for file_index, uploaded in enumerate(files):
                    clean_name = clean_upload_filename(uploaded.name)
                    prefix = f"file_{file_index}"
                    file_category_id = request.POST.get(f"{prefix}_category", "")
                    file_category_pk = _parse_ascii_int(file_category_id)
                    file_category = (
                        active_categories.get(file_category_pk)
                        if file_category_pk is not None
                        else form.cleaned_data["category"]
                    )
                    item_values = {
                        "title": (
                            strip_nul(request.POST.get(f"{prefix}_title", "")).strip()
                            or shared_title
                            or Path(clean_name).stem
                        )[:255],
                        "description": strip_nul(request.POST.get(f"{prefix}_description", "")).strip()
                        or form.cleaned_data["description"],
                        "category": file_category,
                        "tags": (
                            strip_nul(request.POST.get(f"{prefix}_tags", "")).strip() or form.cleaned_data["tags"]
                        )[:500],
                        "record_type": form.cleaned_data["record_type"],
                        "document_date": parsed_file_dates[file_index] or form.cleaned_data["document_date"],
                        "journal": form.cleaned_data["journal"],
                        "journal_name": form.cleaned_data["journal_name"],
                        "authors": form.cleaned_data["authors"],
                        "author_role": form.cleaned_data["author_role"],
                        "corresponding_authors": form.cleaned_data["corresponding_authors"],
                        "publication_date": form.cleaned_data["publication_date"],
                        "publication_year": form.cleaned_data["publication_year"],
                        "publication_month": form.cleaned_data["publication_month"],
                        "bibtex_raw": form.cleaned_data["bibtex_raw"],
                        "volume": form.cleaned_data["volume"],
                        "issue": form.cleaned_data["issue"],
                        "pages": form.cleaned_data["pages"],
                        "doi": form.cleaned_data["doi"],
                        "url": form.cleaned_data["url"],
                    }
                    item_note, item_label = parsed_file_notes[file_index]
                    mode, target_pk = file_resolutions[file_index]
                    created_new_batch_in_tx = False
                    security_blocked_single = False
                    try:
                        try:
                            sec_flags = scan_fn(
                                uploaded,
                                filename=clean_name,
                                content_type=uploaded.content_type or "application/octet-stream",
                            )
                        except ContentSecurityBlockedError as sec_exc:
                            record_sec_fn(
                                actor=request.user,
                                flags=sec_exc.flags,
                                filename=clean_name,
                            )
                            if (
                                len(files) == 1
                                and existing_batch is None
                                and not upgraded_targets
                                and not created_materials
                            ):
                                form.add_error(None, sec_exc.detail_message)
                                security_blocked_single = True
                                break
                            raise
                        with rollback_fn(), transaction.atomic():
                            if mode == "new_version":
                                target_mat = (
                                    Material.objects.select_for_update(of=("self",))
                                    .select_related("folder")
                                    .prefetch_related("groups")
                                    .filter(pk=target_pk, deleted_at__isnull=True)
                                    .first()
                                )
                                if (
                                    target_mat is None
                                    or (target_mat.folder_id and target_mat.folder.deleted_at is not None)
                                    or not accessible_materials(request.user).filter(pk=target_mat.pk).exists()
                                    or not can_manage_material(request.user, target_mat)
                                ):
                                    raise Http404
                                version = create_material_version_with_notes(
                                    material=target_mat,
                                    uploaded_file=uploaded,
                                    user=request.user,
                                    change_note=item_note,
                                    version_label=item_label,
                                    set_as_current=True,
                                )
                                if isinstance(sec_flags, dict) and sec_flags.get("risk_level") == "warning":
                                    version.security_flags = dict(sec_flags)
                                    version.save(update_fields=["security_flags", "updated_at"])
                                    record_sec_fn(
                                        actor=request.user,
                                        obj=version,
                                        flags=sec_flags,
                                        filename=clean_name,
                                        material_id=target_mat.pk,
                                        version_number=version.version_number,
                                    )
                                audit_kwargs = {"version": version.version_number}
                                if item_note:
                                    audit_kwargs["change_note"] = item_note
                                if item_label:
                                    audit_kwargs["version_label"] = item_label
                                call_audit_fn(audit_fn, request, "material.replace", target_mat, **audit_kwargs)
                                transaction.on_commit(lambda version_id=version.pk, fn=enqueue_proc_fn: fn(version_id))
                                upgraded_targets.append((target_mat, version))
                                item_results.append(
                                    {
                                        "index": file_index,
                                        "name": clean_name,
                                        "ok": True,
                                        "material_id": target_mat.pk,
                                        "version_number": version.version_number,
                                        "material_url": reverse("material_detail", args=[target_mat.pk]),
                                    }
                                )
                            else:
                                locked_groups = list(
                                    ArchiveGroup.objects.select_for_update()
                                    .filter(pk__in=selected_group_ids, is_active=True)
                                    .order_by("pk")
                                )
                                if len(locked_groups) != len(selected_group_ids) or any(
                                    not can_publish_to_group(request.user, grp) for grp in locked_groups
                                ):
                                    raise ValidationError("所选项目分组已停用或不可用。")
                                if (
                                    requires_public_upload_confirmation(accessible_groups(request.user), locked_groups)
                                    and request.POST.get("confirm_public") != "yes"
                                ):
                                    raise _PublicConfirmRequired([grp.name for grp in locked_groups if grp.is_public])
                                if selected_folder is not None:
                                    locked_folder = (
                                        Folder.objects.select_for_update()
                                        .select_related("group")
                                        .filter(pk=selected_folder.pk, deleted_at__isnull=True)
                                        .first()
                                    )
                                    if locked_folder is None or not locked_folder.group.is_active:
                                        raise ValidationError("目标文件夹已删除或不可用。")
                                    if not can_write_folder(request.user, locked_folder):
                                        raise ValidationError("目标文件夹已锁定，仅项目组负责人或管理员可写入。")
                                    target_folder = resolve_upload_folder(
                                        locked_folder, relative_paths[file_index], request.user
                                    )
                                else:
                                    primary_group = sorted(locked_groups, key=lambda g: (g.is_public, g.pk))[0]
                                    rel_parts = relative_paths[file_index]
                                    if len(rel_parts) > 1:
                                        curr_parent = None
                                        for part in rel_parts[:-1]:
                                            curr_parent, _ = get_or_create_folder(
                                                primary_group, curr_parent, part, request.user
                                            )
                                        target_folder = curr_parent
                                    else:
                                        target_folder, _ = get_or_create_folder(
                                            primary_group,
                                            None,
                                            DEFAULT_INBOX_NAME,
                                            request.user,
                                            allow_public_root_inbox=True,
                                        )
                                if target_folder is not None and not can_write_folder(request.user, target_folder):
                                    raise ValidationError("目标文件夹已锁定，仅项目组负责人或管理员可写入。")
                                if batch is None:
                                    batch = UploadBatch.objects.create(
                                        created_by=request.user, title=f"批量上传 {timezone.localtime():%Y-%m-%d %H:%M}"
                                    )
                                    created_new_batch_in_tx = True
                                material, version = create_material_with_initial_version(
                                    user=request.user,
                                    locked_groups=locked_groups,
                                    target_folder=target_folder,
                                    collections=list(form.cleaned_data["collections"]),
                                    batch=batch,
                                    title=item_values["title"],
                                    description=item_values["description"],
                                    category=item_values["category"],
                                    tags=item_values["tags"],
                                    record_type=item_values["record_type"],
                                    lifecycle_status=explicit_lifecycle,
                                    document_date=item_values["document_date"],
                                    extra_metadata=dict(extra_metadata_values),
                                    uploaded_file=uploaded,
                                    security_flags=sec_flags,
                                    change_note=item_note,
                                    version_label=item_label,
                                    publication_values=item_values,
                                    save_publication_fn=call_save_pub_fn,
                                    create_version_fn=uploads_mod.create_version,
                                )
                                gov_fields: list[str] = []
                                if chosen_reviewer is not None:
                                    material.assigned_reviewer = chosen_reviewer
                                    gov_fields.append("assigned_reviewer")
                                if chosen_due_date is not None:
                                    material.due_date = chosen_due_date
                                    gov_fields.append("due_date")
                                if chosen_due_note:
                                    material.due_note = chosen_due_note
                                    gov_fields.append("due_note")
                                if gov_fields:
                                    material.save(update_fields=[*gov_fields, "updated_at"])
                                if chosen_reviewer is not None:
                                    AuditLog.objects.create(
                                        actor=request.user,
                                        action="material.reviewer.assign",
                                        object_type="Material",
                                        object_id=str(material.pk),
                                        details={
                                            "before": {"assigned_reviewer_id": None},
                                            "after": {"assigned_reviewer_id": chosen_reviewer.pk},
                                            "changed_fields": ["assigned_reviewer_id"],
                                        },
                                    )
                                    notify_review_assigned(material, chosen_reviewer, actor=request.user)
                                audit_kwargs = {
                                    "file_name": clean_name,
                                    "size": uploaded.size,
                                    "batch": batch.pk,
                                }
                                if item_note:
                                    audit_kwargs["change_note"] = item_note
                                if item_label:
                                    audit_kwargs["version_label"] = item_label
                                call_audit_fn(
                                    audit_fn,
                                    request,
                                    "material.upload",
                                    material,
                                    **audit_kwargs,
                                )
                                transaction.on_commit(lambda version_id=version.pk, fn=enqueue_proc_fn: fn(version_id))
                                created_materials.append(material)
                                item_results.append(
                                    {
                                        "index": file_index,
                                        "name": clean_name,
                                        "ok": True,
                                        "material_id": material.pk,
                                        "material_url": reverse("material_detail", args=[material.pk]),
                                    }
                                )
                    except Http404:
                        if is_ajax:
                            return JsonResponse(
                                {"ok": False, "errors": ["目标资料不存在或无权覆盖为新版本。"]}, status=404
                            )
                        raise
                    except _PublicConfirmRequired as exc:
                        if created_new_batch_in_tx:
                            batch = None
                        public_confirm_required = True
                        public_group_names = exc.group_names
                        form.add_error(
                            None,
                            "所选分组包含公共资料组，上传后将对全站成员可见；请勾选下方确认框后再提交。",
                        )
                        break
                    except ContentSecurityBlockedError as sec_exc:
                        if batch is None or created_new_batch_in_tx:
                            batch = UploadBatch.objects.create(
                                created_by=request.user, title=f"批量上传 {timezone.localtime():%Y-%m-%d %H:%M}"
                            )
                        UploadBatchItem.objects.create(
                            batch=batch,
                            original_name=clean_name,
                            status=MaterialVersion.Status.FAILED,
                            error_message=sec_exc.detail_message[:255],
                        )
                        failed_count += 1
                        item_results.append(
                            {
                                "index": file_index,
                                "name": clean_name,
                                "ok": False,
                                "error": sec_exc.detail_message,
                            }
                        )
                    except Exception as exc:
                        if batch is None or created_new_batch_in_tx:
                            batch = UploadBatch.objects.create(
                                created_by=request.user, title=f"批量上传 {timezone.localtime():%Y-%m-%d %H:%M}"
                            )
                        logger.exception("Could not save uploaded file %s in batch %s", clean_name, batch.pk)
                        UploadBatchItem.objects.create(
                            batch=batch,
                            original_name=clean_name,
                            status=MaterialVersion.Status.FAILED,
                            error_message="资料记录创建失败；请检查文件后重试。",
                        )
                        call_audit_fn(
                            audit_fn,
                            request,
                            "material.upload.failure",
                            batch,
                            file_name=clean_name,
                            error=type(exc).__name__,
                        )
                        failed_count += 1
                        item_results.append(
                            {
                                "index": file_index,
                                "name": clean_name,
                                "ok": False,
                                "error": "资料记录创建失败；请检查文件后重试。",
                            }
                        )
                if not public_confirm_required and not security_blocked_single:
                    success_count = len(files) - failed_count
                    if upgraded_targets and not created_materials and failed_count == 0 and batch is None:
                        target_mat, new_ver = upgraded_targets[0]
                        target_url = reverse("material_detail", args=[target_mat.pk])
                        if is_ajax:
                            return JsonResponse(
                                {
                                    "ok": True,
                                    "partial": False,
                                    "batch_id": None,
                                    "batch_url": target_url,
                                    "redirect_url": target_url,
                                    "success_count": success_count,
                                    "failed_count": 0,
                                    "items": item_results,
                                },
                                status=200,
                            )
                        messages.success(
                            request,
                            f"已将文件作为新版本 v{new_ver.version_number} 上传至“{target_mat.title}”。",
                        )
                        return redirect("material_detail", material_id=target_mat.pk)
                    if batch is not None and upgraded_targets:
                        for tmat, tver in upgraded_targets:
                            linked = None if UploadBatchItem.objects.filter(material=tmat).exists() else tmat
                            UploadBatchItem.objects.create(
                                batch=batch,
                                material=linked,
                                original_name=f"{tver.original_name} (v{tver.version_number})",
                                status=tver.status,
                            )
                    batch_url = (
                        reverse("upload_batch_detail", args=[batch.pk]) if batch is not None else reverse("home")
                    )
                    if is_ajax:
                        return JsonResponse(
                            {
                                "ok": failed_count == 0,
                                "partial": failed_count > 0 and success_count > 0,
                                "batch_id": batch.pk if batch is not None else None,
                                "batch_url": batch_url,
                                "success_count": success_count,
                                "failed_count": failed_count,
                                "items": item_results,
                            },
                            status=200 if success_count > 0 or failed_count == 0 else 400,
                        )
                    messages.success(request, f"批量上传已处理：{success_count} 个成功，{failed_count} 个失败。")
                    if batch is not None:
                        return redirect("upload_batch_detail", batch_id=batch.pk)
                    return redirect("home")
        if is_ajax:
            error_messages = [msg for msgs in form.errors.values() for msg in msgs]
            field_errors = {field: list(msgs) for field, msgs in form.errors.items() if field != "__all__"}
            payload = {
                "ok": False,
                "errors": error_messages or ["上传校验未通过，请检查表单。"],
                "field_errors": field_errors,
            }
            if public_confirm_required:
                payload["confirm_public_required"] = True
                payload["field_errors"]["confirm_public"] = ["请勾选确认框后再上传至公共资料组。"]
            return JsonResponse(payload, status=400)
    max_upload_size_bytes = max(1, int(getattr(settings, "MAX_UPLOAD_SIZE", 100 * 1024 * 1024)))
    max_chunked_file_size = max(1, int(getattr(settings, "MAX_CHUNKED_FILE_SIZE", 2 * 1024 * 1024 * 1024)))
    chunked_part_size_bytes = max(1, int(getattr(settings, "UPLOAD_CHUNKED_PART_SIZE", 20 * 1024 * 1024)))
    max_batch_size_bytes = max(1, int(getattr(settings, "MAX_BATCH_UPLOAD_SIZE", 1024 * 1024 * 1024)))
    max_files_cap = max(1, int(getattr(settings, "MAX_UPLOAD_FILES", 500)))
    max_batch_mb_cap = max(1, max_batch_size_bytes // (1024 * 1024))
    chunk_max_files = max(1, min(int(getattr(settings, "UPLOAD_CHUNK_MAX_FILES", 50)), max_files_cap))
    chunk_max_size_mb = max(1, min(int(getattr(settings, "UPLOAD_CHUNK_MAX_SIZE_MB", 200)), max_batch_mb_cap))
    active_record_type = (
        strip_nul(request.POST.get("record_type", Material.RecordType.MATERIAL))
        if request.method == "POST"
        else Material.RecordType.MATERIAL
    )
    return render(
        request,
        "library/upload.html",
        {
            "form": form,
            "categories": (
                list(active_categories.values())
                if active_categories is not None
                else MaterialCategory.objects.filter(is_active=True)
            ),
            "journals": Journal.objects.filter(is_active=True),
            "max_size_mb": max_upload_size_bytes // (1024 * 1024),
            "max_upload_size_bytes": max_upload_size_bytes,
            "single_request_limit_label": format_size_limit(max_upload_size_bytes),
            "max_chunked_file_size": max_chunked_file_size,
            "chunked_limit_label": format_size_limit(max_chunked_file_size),
            "chunked_part_size_bytes": chunked_part_size_bytes,
            "max_files_cap": max_files_cap,
            "max_batch_size_mb": max_batch_mb_cap,
            "max_batch_size_bytes": max_batch_size_bytes,
            "max_batch_limit_label": format_size_limit(max_batch_size_bytes),
            "chunked_init_url": _safe_reverse_upload("chunked_upload_init", fallback="/upload/chunked/init/"),
            "chunk_max_files": chunk_max_files,
            "chunk_max_size_mb": chunk_max_size_mb,
            "selected_folder": selected_folder,
            "folder_choices": [
                (f.pk, f"{f.group.name} / {f.display_path}", f.group_id) for f in folder_choices(request.user)
            ],
            "public_group_ids": public_group_ids,
            "has_private_groups": has_private_groups,
            "public_confirm_required": public_confirm_required,
            "public_group_names": public_group_names,
            "duplicate_confirmation_items": duplicate_confirmation_items,
            "publication_duplicate_matches": publication_duplicate_matches,
            "pending_upload_token": pending_upload_token,
            "extract_zip_checked": request.POST.get("extract_zip") in {"1", "true", "on", "yes"}
            if request.method == "POST"
            else False,
            "extra_metadata_form": build_extra_metadata_form_groups(
                active_record_type, extra_metadata_values, extra_metadata_errors
            ),
        },
    )


__all__ = [
    "upload",
    "upload_check_hash",
]
