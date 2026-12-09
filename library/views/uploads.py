import json
import logging
from pathlib import Path
import re
import tempfile
import time as time_mod
import uuid

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.storage import default_storage
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from ..forms import UploadMetadataForm
from ..models import (
    ArchiveGroup,
    Folder,
    Journal,
    Material,
    MaterialCategory,
    MaterialVersion,
    PublicationMetadata,
    StoredFile,
    UploadBatch,
    UploadBatchItem,
)
from ..permissions import (
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_manage_material,
    can_publish_to_group,
    can_write_folder,
    find_accessible_hash_matches,
    is_restricted_security_role,
    managed_group_id_set,
    requires_public_upload_confirmation,
    visible_group_id_set,
)
from ..services import uploads as uploads_service
from ..services.archives import detect_archive_format, extract_archive_to_folder
from ..services.bib_import import (
    create_imported_publications,
    extract_pdf_match_signals,
    match_pdfs_to_bib_entries,
    prepare_bibtex_preview_entries,
)
from ..services.bibliography import (
    annotate_bib_duplicates,
    build_publication_duplicate_maps,
    decode_bib_bytes,
    match_active_journal,
    save_publication,
)
from ..services.bibliography import (
    parse_bibtex as parse_entry,
)
from ..services.folders import (
    folder_choices,
    get_or_create_folder,
    resolve_upload_folder,
    upload_parts,
    visible_folders,
)
from ..services.material_ops import create_material_version_with_notes, normalize_version_notes
from ..services.metadata_schemas import build_extra_metadata_form_groups, extract_extra_metadata_from_post
from ..services.uploads import (
    PENDING_UPLOAD_PREFIX as _PENDING_UPLOAD_PREFIX,
)
from ..services.uploads import (
    ChunkUploadError,
    ContentSecurityBlockedError,
    StagedUploadedFile,
    abort_chunked_upload,
    checksum,
    clean_upload_filename,
    cleanup_expired_pending_uploads,
    complete_chunked_upload,
    create_material_with_initial_version,
    format_size_limit,
    get_chunked_upload_status,
    has_valid_upload_signature,
    init_chunked_upload,
    parse_duplicate_resolution,
    record_security_flag_audit,
    resolve_upload_lifecycle_status,
    rollback_blob_cleanup,
    scan_upload_content_security,
    store_chunk,
)
from ..services.validation import parse_ascii_int as _parse_ascii_int
from ..services.validation import parse_safe_date, strip_nul
from ._helpers import (
    _audit,
    _call_audit,
    _call_enqueue_index_materials,
    _call_enqueue_processing,
    _call_group_queryset,
    _call_save_publication,
    _group_queryset,
)

logger = logging.getLogger(__name__)


class _PublicConfirmRequired(Exception):
    def __init__(self, group_names):
        super().__init__("public_confirm_required")
        self.group_names = group_names


def _save_publication(material, values):
    return save_publication(material, values)


_ORIG_SAVE_PUBLICATION = _save_publication
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PENDING_UPLOAD_TTL_SECONDS = 1800
_StagedUploadedFile = StagedUploadedFile
_has_valid_upload_signature_for_duplicate_check = has_valid_upload_signature
_cleanup_expired_pending_uploads = cleanup_expired_pending_uploads
_parse_duplicate_resolution = parse_duplicate_resolution
_resolve_upload_lifecycle_status = resolve_upload_lifecycle_status


def _safe_reverse_upload(viewname: str, *args, fallback: str = "") -> str:
    try:
        return reverse(viewname, args=args)
    except NoReverseMatch:
        return fallback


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
    allowed_groups = _call_group_queryset(_group_queryset, request.user)
    allowed_group_list = list(allowed_groups)
    public_group_ids = [group.pk for group in allowed_group_list if group.is_public]
    has_private_groups = any(not group.is_public for group in allowed_group_list)
    allowed_collections = accessible_collections(request.user).filter(groups__in=allowed_groups).distinct()
    form = UploadMetadataForm(
        request.POST if request.method == "POST" else None,
        group_queryset=allowed_groups,
        collection_queryset=allowed_collections,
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
    pending_upload_token = ""

    if request.method == "POST":
        _cleanup_expired_pending_uploads(request.session)
        is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in (
            request.headers.get("Accept", "")
        )
        submitted_pending_token = strip_nul(request.POST.get("pending_upload_token", "")).strip()
        staged_payload = None
        opened_staged_files = []
        cleanup_staged_paths = []

        if submitted_pending_token:
            form = UploadMetadataForm(
                None,
                group_queryset=allowed_groups,
                collection_queryset=allowed_collections,
            )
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
                mode, target_pk, ok_parse = _parse_duplicate_resolution(raw_res, raw_tgt)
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

            if unresolved_dup_items:
                pending_upload_token = submitted_pending_token
                duplicate_confirmation_items = unresolved_dup_items
                form.add_error(None, "请为以下内容重复的文件选择处理方式后继续。")
            elif not form.errors:
                # Validate all new_version targets before creating anything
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
                    item_results = []
                    upgraded_targets = []
                    created_materials = []
                    active_categories = {c.pk: c for c in MaterialCategory.objects.filter(is_active=True)}
                    journals_by_id = {j.pk: j for j in Journal.objects.filter(is_active=True)}
                    confirm_public_flag = bool(staged_payload.get("confirm_public"))
                    record_type_val = staged_payload.get("record_type") or Material.RecordType.MATERIAL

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
                        uploaded = _StagedUploadedFile(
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
                            sec_flags = scan_upload_content_security(
                                uploaded,
                                filename=clean_name,
                                content_type=uploaded.content_type or "",
                            )
                        except ContentSecurityBlockedError as exc:
                            record_security_flag_audit(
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
                            with rollback_blob_cleanup(), transaction.atomic():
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
                                        record_security_flag_audit(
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
                                    _call_audit(_audit, request, "material.replace", target_mat, **audit_kwargs)
                                    transaction.on_commit(
                                        lambda version_id=version.pk: _call_enqueue_processing(version_id)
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
                                            .filter(pk=selected_folder.pk, deleted_at__isnull=True)
                                            .first()
                                        )
                                        if locked_folder is None:
                                            raise ValidationError("目标文件夹已删除或不可用。")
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
                                                primary_group, None, "待整理资料", request.user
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
                                        save_publication_fn=_call_save_publication,
                                        create_version_fn=uploads_service.create_version,
                                    )
                                    audit_kwargs = {
                                        "file_name": clean_name,
                                        "size": uploaded.size,
                                        "batch": batch.pk,
                                    }
                                    if item_change_note:
                                        audit_kwargs["change_note"] = item_change_note
                                    if item_version_label:
                                        audit_kwargs["version_label"] = item_version_label
                                    _call_audit(_audit, request, "material.upload", material, **audit_kwargs)
                                    transaction.on_commit(
                                        lambda version_id=version.pk: _call_enqueue_processing(version_id)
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
                                _call_audit(
                                    _audit,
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
                        "启用“解压并保留目录结构”时，请仅上传 1 个 .zip / .tar.gz / .tgz / .7z 压缩包。",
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
                                enqueue_index_fn=_call_enqueue_index_materials,
                            )
                        selected_collections = list(form.cleaned_data["collections"])
                        if selected_collections and extract_result["created_materials"]:
                            for mat in extract_result["created_materials"]:
                                mat.collections.add(*selected_collections)
                        for vid in extract_result["version_ids"]:
                            _call_enqueue_processing(vid)
                        from . import search as search_views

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
                sig_valid_flags = [_has_valid_upload_signature_for_duplicate_check(uploaded) for uploaded in files]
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
                    mode, target_pk, ok_parse = _parse_duplicate_resolution(raw_res, raw_tgt)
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
                explicit_lifecycle = strip_nul(request.POST.get("lifecycle_status") or "").strip().lower()
                if explicit_lifecycle not in Material.LifecycleStatus.values:
                    explicit_lifecycle = ""
                request.session[f"{_PENDING_UPLOAD_PREFIX}{pending_upload_token}"] = {
                    "user_id": request.user.pk,
                    "created_at": time_mod.time(),
                    "folder_id": selected_folder.pk if selected_folder else None,
                    "group_ids": sorted(form.cleaned_data["groups"].values_list("pk", flat=True)),
                    "collection_ids": [c.pk for c in form.cleaned_data["collections"]],
                    "confirm_public": request.POST.get("confirm_public") == "yes",
                    "record_type": form.cleaned_data["record_type"],
                    "lifecycle_status": explicit_lifecycle,
                    "extra_metadata": dict(extra_metadata_values),
                    "batch_id": existing_batch.pk if existing_batch else None,
                    "items": staged_items,
                }
                duplicate_confirmation_items = unresolved_duplicates
            elif form.is_valid() and files and not form.errors:
                explicit_lifecycle = strip_nul(request.POST.get("lifecycle_status") or "").strip().lower()
                if explicit_lifecycle not in Material.LifecycleStatus.values:
                    explicit_lifecycle = ""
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
                            sec_flags = scan_upload_content_security(
                                uploaded,
                                filename=clean_name,
                                content_type=uploaded.content_type or "application/octet-stream",
                            )
                        except ContentSecurityBlockedError as sec_exc:
                            record_security_flag_audit(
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
                        with rollback_blob_cleanup(), transaction.atomic():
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
                                    record_security_flag_audit(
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
                                _call_audit(_audit, request, "material.replace", target_mat, **audit_kwargs)
                                transaction.on_commit(
                                    lambda version_id=version.pk: _call_enqueue_processing(version_id)
                                )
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
                                        .filter(pk=selected_folder.pk, deleted_at__isnull=True)
                                        .first()
                                    )
                                    if locked_folder is None:
                                        raise ValidationError("目标文件夹已删除或不可用。")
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
                                            primary_group, None, "待整理资料", request.user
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
                                    save_publication_fn=_call_save_publication,
                                    create_version_fn=uploads_service.create_version,
                                )
                                audit_kwargs = {
                                    "file_name": clean_name,
                                    "size": uploaded.size,
                                    "batch": batch.pk,
                                }
                                if item_note:
                                    audit_kwargs["change_note"] = item_note
                                if item_label:
                                    audit_kwargs["version_label"] = item_label
                                _call_audit(
                                    _audit,
                                    request,
                                    "material.upload",
                                    material,
                                    **audit_kwargs,
                                )
                                transaction.on_commit(
                                    lambda version_id=version.pk: _call_enqueue_processing(version_id)
                                )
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
                        _call_audit(
                            _audit,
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
            "pending_upload_token": pending_upload_token,
            "extract_zip_checked": request.POST.get("extract_zip") in {"1", "true", "on", "yes"}
            if request.method == "POST"
            else False,
            "extra_metadata_form": build_extra_metadata_form_groups(
                active_record_type, extra_metadata_values, extra_metadata_errors
            ),
        },
    )


def _ensure_batch_items_accessible(user, items) -> None:
    active_mats = [item.material for item in items if item.material_id and item.material.deleted_at is None]
    if not active_mats:
        return
    restricted = is_restricted_security_role(user)
    allowed_ids = visible_group_id_set(user)
    for mat in active_mats:
        if mat.folder_id and mat.folder is not None:
            if mat.folder.deleted_at is not None:
                raise Http404
            f_group = getattr(mat.folder, "group", None)
            if f_group is not None and restricted and f_group.sensitivity == ArchiveGroup.Sensitivity.SECRET:
                raise Http404
            if allowed_ids is not None and mat.folder.group_id not in allowed_ids:
                raise Http404
        mat_groups = list(mat.groups.all())
        if restricted and any(g.sensitivity == ArchiveGroup.Sensitivity.SECRET for g in mat_groups):
            raise Http404
        if allowed_ids is not None and not any(g.is_active and g.pk in allowed_ids for g in mat_groups):
            raise Http404


@login_required
@never_cache
def upload_batch_detail(request, batch_id):
    batch = get_object_or_404(
        UploadBatch.objects.prefetch_related(
            Prefetch(
                "items",
                queryset=UploadBatchItem.objects.select_related(
                    "material",
                    "material__folder",
                    "material__folder__group",
                    "material__current_version",
                )
                .defer("material__current_version__extracted_text")
                .prefetch_related("material__groups"),
            )
        ),
        pk=batch_id,
    )
    is_admin = bool(
        (request.user.is_staff or request.user.is_superuser) and not is_restricted_security_role(request.user)
    )
    if not (is_admin or batch.created_by_id == request.user.id):
        raise Http404
    managed_ids = None if is_admin else managed_group_id_set(request.user)
    all_items = list(batch.items.all())
    if not is_admin:
        _ensure_batch_items_accessible(request.user, all_items)
    for item in all_items:
        ver = item.material.current_version if item.material_id and item.material.current_version_id else None
        if ver is not None:
            item.status = ver.status
            item.error_message = ver.error_message
            item.can_retry = bool(
                ver.status == MaterialVersion.Status.FAILED
                and (is_admin or can_manage_material(request.user, item.material, managed_group_ids=managed_ids))
            )
        else:
            item.can_retry = False
    status_filter = strip_nul(request.GET.get("status", "")).strip().lower()
    if status_filter not in {"", "failed", "pending", "ready"}:
        status_filter = ""
    ready_count = sum(1 for item in all_items if item.status == MaterialVersion.Status.READY)
    failed_count = sum(1 for item in all_items if item.status == MaterialVersion.Status.FAILED)
    pending_count = sum(
        1 for item in all_items if item.status in {MaterialVersion.Status.PENDING, MaterialVersion.Status.PROCESSING}
    )
    if status_filter == "failed":
        filtered_items = [item for item in all_items if item.status == MaterialVersion.Status.FAILED]
    elif status_filter == "pending":
        filtered_items = [
            item
            for item in all_items
            if item.status in {MaterialVersion.Status.PENDING, MaterialVersion.Status.PROCESSING}
        ]
    elif status_filter == "ready":
        filtered_items = [item for item in all_items if item.status == MaterialVersion.Status.READY]
    else:
        filtered_items = all_items
    target_folder_id = next(
        (
            item.material.folder_id
            for item in all_items
            if item.material_id
            and item.material.folder_id
            and item.material.folder
            and item.material.folder.deleted_at is None
        ),
        None,
    )
    reupload_url = f"{reverse('upload')}?folder={target_folder_id}" if target_folder_id else reverse("upload")
    return render(
        request,
        "library/upload_batch.html",
        {
            "batch": batch,
            "items": filtered_items,
            "total_count": len(all_items),
            "ready_count": ready_count,
            "failed_count": failed_count,
            "pending_count": pending_count,
            "status_filter": status_filter,
            "reupload_url": reupload_url,
        },
    )


@login_required
def upload_batch_status(request, batch_id):
    batch = get_object_or_404(UploadBatch.objects.select_related("created_by"), pk=batch_id)
    is_admin = bool(
        (request.user.is_staff or request.user.is_superuser) and not is_restricted_security_role(request.user)
    )
    if not (is_admin or batch.created_by_id == request.user.id):
        raise Http404
    items = list(
        batch.items.select_related(
            "material",
            "material__folder",
            "material__folder__group",
            "material__current_version",
        )
        .defer("material__current_version__extracted_text")
        .prefetch_related("material__groups")
        .order_by("id")
    )
    if not is_admin:
        _ensure_batch_items_accessible(request.user, items)
    managed_ids = None if is_admin else managed_group_id_set(request.user)
    status_labels = dict(MaterialVersion.Status.choices)
    ready_count = 0
    pending_count = 0
    failed_count = 0
    serialized_items = []
    for item in items:
        ver = item.material.current_version if item.material_id and item.material.current_version_id else None
        effective_status = ver.status if ver is not None else item.status
        err_msg = (ver.error_message if ver is not None else item.error_message) or ""
        if effective_status == MaterialVersion.Status.READY:
            ready_count += 1
        elif effective_status == MaterialVersion.Status.FAILED:
            failed_count += 1
        else:
            pending_count += 1
        can_retry = bool(
            item.material_id
            and ver is not None
            and ver.status == MaterialVersion.Status.FAILED
            and (is_admin or can_manage_material(request.user, item.material, managed_group_ids=managed_ids))
        )
        serialized_items.append(
            {
                "id": item.pk,
                "material_id": item.material_id,
                "original_name": item.original_name,
                "status": effective_status,
                "status_label": status_labels.get(effective_status, effective_status),
                "error_message": err_msg,
                "can_retry": can_retry,
                "retry_url": reverse("retry_processing", args=[item.material_id, ver.pk])
                if can_retry and item.material_id and ver is not None
                else "",
                "detail_url": reverse("material_detail", args=[item.material_id]) if item.material_id else "",
            }
        )
    response = JsonResponse(
        {
            "ok": True,
            "batch_id": batch.pk,
            "total_count": len(items),
            "ready_count": ready_count,
            "pending_count": pending_count,
            "failed_count": failed_count,
            "is_terminal": pending_count == 0,
            "is_complete": pending_count == 0,
            "items": serialized_items,
        }
    )
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def my_upload_batches(request):
    batches = (
        UploadBatch.objects.filter(created_by=request.user)
        .annotate(
            item_count=Count("items"),
            ready_count=Count("items", filter=Q(items__status=MaterialVersion.Status.READY)),
            failed_count=Count("items", filter=Q(items__status=MaterialVersion.Status.FAILED)),
            pending_count=Count(
                "items",
                filter=Q(items__status__in=[MaterialVersion.Status.PENDING, MaterialVersion.Status.PROCESSING]),
            ),
        )
        .order_by("-created_at", "-pk")
    )
    return render(
        request,
        "library/my_upload_batches.html",
        {"page_obj": Paginator(batches, 20).get_page(request.GET.get("page"))},
    )


@login_required
@require_POST
def parse_bibtex(request):
    try:
        values = parse_entry(strip_nul(request.POST.get("bibtex", "")))
    except Exception:
        return JsonResponse({"error": "无法识别这段 BibTeX；可保留原文并手动填写书目信息。"}, status=400)
    journal_name = values.get("journal_name", "")
    journal = match_active_journal(journal_name)
    values["journal_id"] = journal.pk if journal else None
    values["journal_name"] = journal.name if journal else journal_name
    values["journal_matched"] = bool(journal)
    for field in ("publication_date",):
        if values[field]:
            values[field] = values[field].isoformat()
    return JsonResponse(values)


_decode_bib_bytes = decode_bib_bytes
_build_publication_duplicate_maps = build_publication_duplicate_maps
_annotate_bib_duplicates = annotate_bib_duplicates
_PENDING_BIB_PDF_PREFIX = "pending_bib_pdfs:"


def _cleanup_expired_pending_bib_pdfs(session) -> None:
    now_ts = time_mod.time()
    expired_keys = []
    for key, val in list(session.items()):
        if not isinstance(key, str) or not key.startswith(_PENDING_BIB_PDF_PREFIX):
            continue
        if not isinstance(val, dict) or (now_ts - float(val.get("created_at", 0))) > _PENDING_UPLOAD_TTL_SECONDS:
            expired_keys.append(key)
    for key in expired_keys:
        entry = session.pop(key, None)
        if isinstance(entry, dict):
            for item in entry.get("items", []):
                staged_path = item.get("staged_path")
                if staged_path:
                    try:
                        default_storage.delete(staged_path)
                    except Exception:
                        pass


def _validate_bib_pdf_uploads(pdf_files) -> list[str]:
    errors = []
    max_files = min(200, max(1, int(getattr(settings, "MAX_UPLOAD_FILES", 500))))
    if len(pdf_files) > max_files:
        errors.append(f"单次最多附带上传 {max_files} 份 PDF 文件。")
        return errors
    max_batch_size = getattr(settings, "MAX_BATCH_UPLOAD_SIZE", 1024 * 1024 * 1024)
    if sum(item.size for item in pdf_files) > max_batch_size:
        errors.append("附带 PDF 文件总大小超过批量上传上限。")
        return errors
    max_size = settings.MAX_UPLOAD_SIZE
    for uploaded in pdf_files:
        clean_name = clean_upload_filename(uploaded.name)
        if Path(clean_name).suffix.lower() != ".pdf":
            errors.append(f"附带文件“{clean_name}”不是 .pdf 格式。")
            continue
        if uploaded.size > max_size:
            errors.append(f"附带 PDF“{clean_name}”超过单文件大小上限。")
            continue
        if not _has_valid_upload_signature_for_duplicate_check(uploaded):
            errors.append(f"附带 PDF“{clean_name}”文件头签名无效。")
    return errors


@login_required
@never_cache
def publications_import_bib(request):
    allowed_groups = list(_call_group_queryset(_group_queryset, request.user))
    allowed_group_map = {group.pk: group for group in allowed_groups}
    allowed_collections = list(accessible_collections(request.user).filter(groups__in=allowed_groups).distinct())
    allowed_collection_map = {col.pk: col for col in allowed_collections}
    categories = list(MaterialCategory.objects.filter(is_active=True))
    category_map = {cat.pk: cat for cat in categories}
    writable_folders = [folder for folder in folder_choices(request.user) if can_write_folder(request.user, folder)]

    private_groups = [group.pk for group in allowed_groups if not group.is_public]
    default_group_ids = [private_groups[0]] if len(private_groups) == 1 else []

    context = {
        "step": "upload",
        "groups": allowed_groups,
        "collections": allowed_collections,
        "categories": categories,
        "writable_folders": writable_folders,
        "selected_group_ids": set(default_group_ids),
        "selected_collection_ids": set(),
        "selected_category_id": "",
        "selected_folder_id": "",
        "bibtex_text": "",
        "entries": [],
        "failed_count": 0,
        "errors": [],
        "public_confirm_required": False,
        "public_group_names": [],
        "author_role_choices": PublicationMetadata.AuthorRole.choices,
        "pending_pdf_token": "",
        "staged_pdfs": [],
        "unmatched_pdfs": [],
        "matched_pdf_count": 0,
    }

    if request.method != "POST":
        return render(request, "library/publications_import_bib.html", context)

    _cleanup_expired_pending_bib_pdfs(request.session)
    step = strip_nul(request.POST.get("step") or "preview").strip().lower()
    raw_group_ids = request.POST.getlist("groups")
    parsed_group_ids = [_parse_ascii_int(val) for val in raw_group_ids]
    selected_group_ids = [gid for gid in parsed_group_ids if gid is not None and gid in allowed_group_map]
    if raw_group_ids and len(selected_group_ids) != len(raw_group_ids):
        context["errors"].append("包含无权限或无效的项目分组。")
    context["selected_group_ids"] = set(selected_group_ids) if raw_group_ids else set(default_group_ids)

    raw_folder_id = strip_nul(request.POST.get("folder_id") or "").strip()
    selected_folder = None
    if raw_folder_id:
        folder_pk = _parse_ascii_int(raw_folder_id, min_value=1)
        if folder_pk is None:
            raise Http404
        selected_folder = get_object_or_404(visible_folders(request.user), pk=folder_pk)
        if not can_write_folder(request.user, selected_folder):
            raise Http404
        if not raw_group_ids:
            selected_group_ids = [selected_folder.group_id]
            context["selected_group_ids"] = {selected_folder.group_id}
        elif selected_folder.group_id not in selected_group_ids:
            context["errors"].append("所选目标文件夹不属于已选项目/课题组。")
    context["selected_folder_id"] = str(selected_folder.pk) if selected_folder else ""

    raw_cat_id = (request.POST.get("category") or "").strip()
    cat_pk = _parse_ascii_int(raw_cat_id) if raw_cat_id else None
    selected_category = category_map.get(cat_pk) if cat_pk is not None else None
    if raw_cat_id and selected_category is None:
        context["errors"].append("所选资料分类无效。")
    context["selected_category_id"] = str(selected_category.pk) if selected_category else ""

    raw_collection_ids = request.POST.getlist("collections")
    parsed_col_ids = [_parse_ascii_int(val) for val in raw_collection_ids]
    selected_collections = [
        allowed_collection_map[cid] for cid in parsed_col_ids if cid is not None and cid in allowed_collection_map
    ]
    if raw_collection_ids and len(selected_collections) != len(raw_collection_ids):
        context["errors"].append("包含无权限或无效的资料集合。")
    context["selected_collection_ids"] = {col.pk for col in selected_collections}

    if step == "confirm":
        raw_indices = request.POST.getlist("entry_indices")
        parsed_indices = [_parse_ascii_int(val, min_value=0, max_value=199) for val in raw_indices]
        all_indices = list(dict.fromkeys(idx for idx in parsed_indices if idx is not None))
        raw_selected = request.POST.getlist("selected_entries")
        parsed_selected = [_parse_ascii_int(val, min_value=0, max_value=199) for val in raw_selected]
        selected_set = {idx for idx in parsed_selected if idx is not None}

        if not selected_group_ids:
            context["errors"].append("请至少选择一个所属项目/课题组。")
        elif any(not col.groups.filter(pk__in=selected_group_ids).exists() for col in selected_collections):
            context["errors"].append("所选资料集合与项目分组不匹配，请调整。")
        if not raw_selected or any(idx is None for idx in parsed_selected):
            context["errors"].append("请至少勾选 1 条待导入文献。")
        if len(selected_set) > 200:
            context["errors"].append("单次最多导入 200 条文献。")

        pending_pdf_token = strip_nul(request.POST.get("pending_pdf_token") or "").strip()
        staged_pdf_items: list[dict] = []
        direct_pdf_files = request.FILES.getlist("pdf_files")
        if pending_pdf_token:
            raw_pdf_session = request.session.get(f"{_PENDING_BIB_PDF_PREFIX}{pending_pdf_token}")
            if not isinstance(raw_pdf_session, dict) or raw_pdf_session.get("user_id") != request.user.pk:
                context["errors"].append("待匹配的 PDF 上传会话已过期或无效，请重新上传。")
            else:
                staged_pdf_items = list(raw_pdf_session.get("items") or [])
        elif direct_pdf_files:
            pdf_errs = _validate_bib_pdf_uploads(direct_pdf_files)
            if pdf_errs:
                context["errors"].extend(pdf_errs)
        staged_pdf_by_idx = {int(item["pdf_index"]): item for item in staged_pdf_items}
        context["pending_pdf_token"] = pending_pdf_token
        context["staged_pdfs"] = staged_pdf_items

        url_validator = forms.URLField(required=False, max_length=500, assume_scheme="https")
        entries_for_render = []
        rows_to_create = []
        chosen_pdf_map: dict[int, int] = {}
        used_pdf_indices: set[int] = set()
        for idx in all_indices:
            prefix = f"entry_{idx}_"
            title = strip_nul(request.POST.get(f"{prefix}title") or "").strip()
            authors = strip_nul(request.POST.get(f"{prefix}authors") or "").strip()
            author_role = strip_nul(request.POST.get(f"{prefix}author_role") or "").strip()
            if author_role not in set(PublicationMetadata.AuthorRole.values):
                author_role = ""
            corresponding_authors = strip_nul(request.POST.get(f"{prefix}corresponding_authors") or "").strip()[:500]
            journal_name = strip_nul(request.POST.get(f"{prefix}journal_name") or "").strip()[:255]
            year_raw = strip_nul(request.POST.get(f"{prefix}publication_year") or "").strip()
            month_raw = strip_nul(request.POST.get(f"{prefix}publication_month") or "").strip()
            date_raw = strip_nul(request.POST.get(f"{prefix}publication_date") or "").strip()
            volume = strip_nul(request.POST.get(f"{prefix}volume") or "").strip()[:80]
            issue = strip_nul(request.POST.get(f"{prefix}issue") or "").strip()[:80]
            pages = strip_nul(request.POST.get(f"{prefix}pages") or "").strip()[:120]
            doi = strip_nul(request.POST.get(f"{prefix}doi") or "").strip()[:255]
            url_raw = strip_nul(request.POST.get(f"{prefix}url") or "").strip()
            citation_key = strip_nul(request.POST.get(f"{prefix}citation_key") or "").strip()[:120]
            bibtex_raw = strip_nul(request.POST.get(f"{prefix}bibtex_raw") or "").strip()
            entry_type = strip_nul(request.POST.get(f"{prefix}entry_type") or "").strip().lower()[:64]
            booktitle = strip_nul(request.POST.get(f"{prefix}booktitle") or "").strip()[:255]
            publisher = strip_nul(request.POST.get(f"{prefix}publisher") or "").strip()[:255]
            abstract = strip_nul(request.POST.get(f"{prefix}abstract") or "").strip()
            keywords = strip_nul(request.POST.get(f"{prefix}keywords") or "").strip()
            raw_pdf_idx = strip_nul(request.POST.get(f"{prefix}pdf_index") or "").strip()
            matched_pdf_idx = None
            if raw_pdf_idx and staged_pdf_by_idx:
                parsed_pdf_idx = _parse_ascii_int(raw_pdf_idx, min_value=0, max_value=199)
                if parsed_pdf_idx is None or parsed_pdf_idx not in staged_pdf_by_idx:
                    context["errors"].append(f"第 {idx + 1} 条文献关联的 PDF 索引无效。")
                else:
                    matched_pdf_idx = parsed_pdf_idx

            if bibtex_raw and not (entry_type and booktitle and publisher and abstract and keywords):
                try:
                    raw_parsed = parse_entry(bibtex_raw)
                except Exception:
                    raw_parsed = {}
                if not entry_type:
                    entry_type = (raw_parsed.get("entry_type") or "").strip().lower()[:64]
                if not citation_key:
                    citation_key = (raw_parsed.get("citation_key") or "").strip()[:120]
                if not booktitle:
                    booktitle = (raw_parsed.get("booktitle") or "").strip()[:255]
                if not publisher:
                    publisher = (
                        raw_parsed.get("publisher") or raw_parsed.get("school") or raw_parsed.get("institution") or ""
                    ).strip()[:255]
                if not abstract:
                    abstract = (raw_parsed.get("abstract") or "").strip()
                if not keywords:
                    keywords = (raw_parsed.get("keywords") or "").strip()

            row_errors = []
            pub_year = None
            if year_raw:
                pub_year = _parse_ascii_int(year_raw, min_value=1500, max_value=2200)
                if pub_year is None:
                    row_errors.append("发表年份须为 1500–2200。")
            pub_month = None
            if month_raw:
                pub_month = _parse_ascii_int(month_raw, min_value=1, max_value=12)
                if pub_month is None:
                    row_errors.append("发表月份须为 1–12。")
            pub_date = None
            if date_raw:
                pub_date = parse_safe_date(date_raw)
                if pub_date is None:
                    row_errors.append("发表日期格式无效（应为 YYYY-MM-DD）。")
            cleaned_url = ""
            if url_raw:
                try:
                    cleaned_url = url_validator.clean(url_raw)
                except ValidationError:
                    row_errors.append("成果链接格式无效。")

            is_checked = idx in selected_set
            if is_checked:
                if not title:
                    row_errors.append("标题不能为空。")
                elif len(title) > 255:
                    row_errors.append("标题不能超过 255 个字符。")
                if matched_pdf_idx is not None:
                    if matched_pdf_idx in used_pdf_indices:
                        row_errors.append("同一份 PDF 不能同时挂载到多条文献。")
                    else:
                        used_pdf_indices.add(matched_pdf_idx)
                        chosen_pdf_map[idx] = matched_pdf_idx

            entry_obj = {
                "index": idx,
                "title": title,
                "authors": authors,
                "author_role": author_role,
                "corresponding_authors": corresponding_authors,
                "journal_name": journal_name,
                "publication_year": pub_year if pub_year is not None else year_raw,
                "publication_month": pub_month if pub_month is not None else month_raw,
                "publication_date": pub_date.isoformat() if pub_date else date_raw,
                "volume": volume,
                "issue": issue,
                "pages": pages,
                "doi": doi,
                "url": cleaned_url or url_raw,
                "citation_key": citation_key,
                "bibtex_raw": bibtex_raw,
                "row_errors": row_errors,
                "selected": is_checked,
                "matched_pdf_index": matched_pdf_idx,
                "matched_pdf": staged_pdf_by_idx.get(matched_pdf_idx) if matched_pdf_idx is not None else None,
            }
            entries_for_render.append(entry_obj)
            if is_checked and row_errors:
                context["errors"].append(f"第 {idx + 1} 条文献校验未通过：{'；'.join(row_errors)}")
            elif is_checked:
                rows_to_create.append(
                    {
                        "index": idx,
                        "title": title,
                        "authors": authors,
                        "author_role": author_role,
                        "corresponding_authors": corresponding_authors,
                        "journal_name": journal_name,
                        "publication_year": pub_year,
                        "publication_month": pub_month,
                        "publication_date": pub_date,
                        "volume": volume,
                        "issue": issue,
                        "pages": pages,
                        "doi": doi,
                        "url": cleaned_url,
                        "entry_type": entry_type,
                        "citation_key": citation_key,
                        "booktitle": booktitle,
                        "publisher": publisher,
                        "abstract": abstract,
                        "keywords": keywords,
                        "bibtex_raw": bibtex_raw,
                    }
                )

        if not context["errors"] and rows_to_create:
            selected_group_objs = [allowed_group_map[gid] for gid in selected_group_ids]
            if not all(can_publish_to_group(request.user, g) for g in selected_group_objs):
                context["errors"].append("包含无权限或无效的项目分组。")
            elif (
                requires_public_upload_confirmation(allowed_groups, selected_group_objs)
                and request.POST.get("confirm_public") != "yes"
            ):
                context["public_confirm_required"] = True
                context["public_group_names"] = [group.name for group in selected_group_objs if group.is_public]
                context["errors"].append("所选分组包含公共资料组，导入后将对全站成员可见；请勾选下方确认框后再提交。")

        if not context["errors"] and rows_to_create:
            created_materials = []
            attached_pdf_count = 0
            opened_handles = []
            cleanup_paths = []
            matched_pdf_files: dict[int, object] = {}
            try:
                if staged_pdf_by_idx and chosen_pdf_map:
                    for entry_idx, pdf_idx in chosen_pdf_map.items():
                        pdf_item = staged_pdf_by_idx[pdf_idx]
                        spath = pdf_item.get("staged_path") or ""
                        if not spath or not default_storage.exists(spath):
                            raise ValidationError("暂存的 PDF 文件已失效，请重新上传。")
                        fh = default_storage.open(spath, "rb")
                        opened_handles.append(fh)
                        matched_pdf_files[entry_idx] = _StagedUploadedFile(
                            fh,
                            name=pdf_item["original_name"],
                            size=int(pdf_item["file_size"]),
                            content_type="application/pdf",
                        )
                elif direct_pdf_files:
                    direct_signals = [
                        extract_pdf_match_signals(f, filename=clean_upload_filename(f.name)) for f in direct_pdf_files
                    ]
                    direct_match = match_pdfs_to_bib_entries(rows_to_create, direct_signals)
                    for entry_idx, minfo in direct_match["entry_matches"].items():
                        matched_pdf_files[entry_idx] = direct_pdf_files[minfo["pdf_index"]]

                attached_pdf_count = len(matched_pdf_files)
                with transaction.atomic():
                    locked_groups = list(
                        ArchiveGroup.objects.select_for_update()
                        .filter(pk__in=sorted(selected_group_ids), is_active=True)
                        .order_by("pk")
                    )
                    if len(locked_groups) != len(selected_group_ids) or any(
                        not can_publish_to_group(request.user, grp) for grp in locked_groups
                    ):
                        context["errors"].append("所选项目分组已停用或不可用。")
                    elif (
                        requires_public_upload_confirmation(accessible_groups(request.user), locked_groups)
                        and request.POST.get("confirm_public") != "yes"
                    ):
                        context["public_confirm_required"] = True
                        context["public_group_names"] = [group.name for group in locked_groups if group.is_public]
                        context["errors"].append(
                            "所选分组包含公共资料组，导入后将对全站成员可见；请勾选下方确认框后再提交。"
                        )
                    else:
                        locked_folder = None
                        if selected_folder is not None:
                            locked_folder = (
                                Folder.objects.select_for_update()
                                .filter(pk=selected_folder.pk, deleted_at__isnull=True)
                                .first()
                            )
                            if locked_folder is None or not can_write_folder(request.user, locked_folder):
                                context["errors"].append("目标文件夹已锁定、已删除或无写入权限。")
                        if not context["errors"]:

                            def _on_version_created(version, _row, material):
                                transaction.on_commit(lambda vid=version.pk: _call_enqueue_processing(vid))
                                _call_audit(
                                    _audit,
                                    request,
                                    "material.upload",
                                    material,
                                    file_name=version.original_name,
                                    size=version.file_size,
                                    source="bib_import",
                                )

                            created_materials = create_imported_publications(
                                rows_to_create,
                                user=request.user,
                                locked_groups=locked_groups,
                                selected_category=selected_category,
                                selected_collections=selected_collections,
                                target_folder=locked_folder,
                                matched_pdf_files=matched_pdf_files,
                                save_publication_fn=_save_publication,
                                orig_save_publication_fn=_ORIG_SAVE_PUBLICATION,
                                on_version_created=_on_version_created,
                                on_created=lambda row, material: _call_audit(
                                    _audit,
                                    request,
                                    "publication.import_bib",
                                    material,
                                    citation_key=row["citation_key"],
                                    doi=row["doi"],
                                    folder_id=locked_folder.pk if locked_folder else None,
                                    has_pdf=row.get("index") in matched_pdf_files,
                                ),
                            )
                            created_ids = [m.pk for m in created_materials]
                            if created_ids:
                                transaction.on_commit(lambda ids=list(created_ids): _call_enqueue_index_materials(ids))
                if not context["errors"]:
                    if pending_pdf_token:
                        request.session.pop(f"{_PENDING_BIB_PDF_PREFIX}{pending_pdf_token}", None)
                    cleanup_paths.extend(item["staged_path"] for item in staged_pdf_items if item.get("staged_path"))
            except ValidationError as exc:
                context["errors"].extend(exc.messages)
            finally:
                for fh in opened_handles:
                    try:
                        fh.close()
                    except Exception:
                        pass
                for spath in cleanup_paths:
                    try:
                        default_storage.delete(spath)
                    except Exception:
                        pass

            if not context["errors"]:
                if attached_pdf_count:
                    messages.success(
                        request,
                        f"已成功导入 {len(created_materials)} 条学术成果（其中 {attached_pdf_count} 条已挂载匹配 PDF）。",
                    )
                else:
                    messages.success(request, f"已成功导入 {len(created_materials)} 条学术成果。")
                return redirect("publications")

        doi_map, title_map = _build_publication_duplicate_maps(request.user)
        _annotate_bib_duplicates(entries_for_render, doi_map, title_map)
        for entry_obj in entries_for_render:
            entry_obj["selected"] = entry_obj["index"] in selected_set
        used_render_pdfs = {
            entry_obj["matched_pdf_index"]
            for entry_obj in entries_for_render
            if entry_obj.get("matched_pdf_index") is not None
        }
        context["unmatched_pdfs"] = [item for item in staged_pdf_items if item.get("pdf_index") not in used_render_pdfs]
        context["matched_pdf_count"] = len(used_render_pdfs)
        context["step"] = "preview"
        context["entries"] = entries_for_render
        return render(request, "library/publications_import_bib.html", context)

    # Preview step (upload .bib or paste BibTeX text + optional PDF files)
    bibtex_text = strip_nul(request.POST.get("bibtex_text") or "").strip()
    bib_file = request.FILES.get("bib_file")
    if bib_file is not None:
        if bib_file.size > 2 * 1024 * 1024:
            context["errors"].append("BibTeX 文件不能超过 2 MB。")
            return render(request, "library/publications_import_bib.html", context)
        raw_content = strip_nul(_decode_bib_bytes(bib_file.read())).strip()
        if raw_content:
            bibtex_text = raw_content
    context["bibtex_text"] = bibtex_text

    if not bibtex_text:
        context["errors"].append("请上传 .bib 文件或粘贴 BibTeX 内容。")
        return render(request, "library/publications_import_bib.html", context)

    pdf_files = request.FILES.getlist("pdf_files")
    if pdf_files:
        pdf_errors = _validate_bib_pdf_uploads(pdf_files)
        if pdf_errors:
            context["errors"].extend(pdf_errors)
            return render(request, "library/publications_import_bib.html", context)

    try:
        parsed_batch = prepare_bibtex_preview_entries(
            bibtex_text,
            user=request.user,
            max_entries=200,
            dup_maps_fn=_build_publication_duplicate_maps,
            annotate_dup_fn=_annotate_bib_duplicates,
            empty_date_value="",
        )
    except ValueError as exc:
        context["errors"].append(str(exc))
        return render(request, "library/publications_import_bib.html", context)
    except Exception:
        context["errors"].append("BibTeX 内容解析失败，请检查条目语法是否完整。")
        return render(request, "library/publications_import_bib.html", context)

    if pdf_files:
        pending_pdf_token = uuid.uuid4().hex
        pdf_signals = []
        staged_pdf_items = []
        for pdf_idx, uploaded_pdf in enumerate(pdf_files):
            clean_name = clean_upload_filename(uploaded_pdf.name)
            signals = extract_pdf_match_signals(uploaded_pdf, filename=clean_name)
            uploaded_pdf.seek(0)
            staged_path = default_storage.save(
                f"_pending_uploads/{request.user.pk}/bib_{pending_pdf_token}/{pdf_idx}.pdf",
                uploaded_pdf,
            )
            uploaded_pdf.seek(0)
            pdf_signals.append(signals)
            staged_pdf_items.append(
                {
                    "pdf_index": pdf_idx,
                    "original_name": clean_name,
                    "file_size": uploaded_pdf.size,
                    "staged_path": staged_path,
                    "doi": signals.get("raw_doi", ""),
                    "title": signals.get("title", ""),
                }
            )
        match_result = match_pdfs_to_bib_entries(parsed_batch["entries"], pdf_signals)
        entry_matches = match_result["entry_matches"]
        for entry in parsed_batch["entries"]:
            matched = entry_matches.get(entry["index"])
            entry["matched_pdf"] = matched
            entry["matched_pdf_index"] = matched["pdf_index"] if matched else None
        request.session[f"{_PENDING_BIB_PDF_PREFIX}{pending_pdf_token}"] = {
            "user_id": request.user.pk,
            "created_at": time_mod.time(),
            "items": staged_pdf_items,
        }
        context["pending_pdf_token"] = pending_pdf_token
        context["staged_pdfs"] = staged_pdf_items
        context["unmatched_pdfs"] = match_result["unmatched_pdfs"]
        context["matched_pdf_count"] = match_result["matched_count"]

    context["step"] = "preview"
    context["entries"] = parsed_batch["entries"]
    context["failed_count"] = parsed_batch["failed_count"]
    return render(request, "library/publications_import_bib.html", context)


def _chunk_json_body(request) -> tuple[dict, bool]:
    ctype = (request.content_type or "").split(";")[0].strip().lower()
    if ctype == "application/json":
        try:
            raw = request.body.decode("utf-8") if request.body else "{}"
            parsed = json.loads(raw or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}, False
        if not isinstance(parsed, dict):
            return {}, False
        return parsed, True
    return {}, True


def _chunk_error_json(exc: ChunkUploadError) -> JsonResponse:
    payload = {"ok": False, "error": exc.message, "code": exc.code}
    if exc.details:
        payload.update(exc.details)
    return JsonResponse(payload, status=exc.status)


@login_required
@require_POST
def chunked_upload_init(request):
    payload, valid_json = _chunk_json_body(request)
    if not valid_json:
        return JsonResponse({"ok": False, "error": "请求体 JSON 格式无效。"}, status=400)
    data = payload if payload else request.POST

    filename = strip_nul(str(data.get("filename") or "")).strip()
    total_size = _parse_ascii_int(data.get("total_size"), min_value=0)
    if total_size is None:
        return JsonResponse({"ok": False, "error": "total_size 必须是非负整数。"}, status=400)
    raw_chunk_size = data.get("chunk_size")
    chunk_size = None
    if raw_chunk_size not in (None, ""):
        chunk_size = _parse_ascii_int(raw_chunk_size, min_value=1)
        if chunk_size is None:
            return JsonResponse({"ok": False, "error": "chunk_size 必须是正整数。"}, status=400)

    expected_sha256 = strip_nul(str(data.get("expected_sha256") or "")).strip()

    target_material = None
    raw_material_id = data.get("material_id")
    if raw_material_id not in (None, ""):
        mat_pk = _parse_ascii_int(raw_material_id, min_value=1)
        if mat_pk is None:
            return JsonResponse({"ok": False, "error": "material_id 参数无效。"}, status=400)
        target_material = Material.objects.filter(pk=mat_pk, deleted_at__isnull=True).first()
        if target_material is None:
            return JsonResponse({"ok": False, "error": "目标资料不存在。"}, status=404)

    target_folder = None
    raw_folder_id = data.get("folder_id")
    if raw_folder_id not in (None, ""):
        fld_pk = _parse_ascii_int(raw_folder_id, min_value=1)
        if fld_pk is None:
            return JsonResponse({"ok": False, "error": "folder_id 参数无效。"}, status=400)
        target_folder = Folder.objects.filter(pk=fld_pk, deleted_at__isnull=True).first()
        if target_folder is None:
            return JsonResponse({"ok": False, "error": "目标文件夹不存在。"}, status=404)

    target_group = None
    raw_group_id = data.get("group_id")
    if raw_group_id not in (None, ""):
        grp_pk = _parse_ascii_int(raw_group_id, min_value=1)
        if grp_pk is None:
            return JsonResponse({"ok": False, "error": "group_id 参数无效。"}, status=400)
        target_group = ArchiveGroup.objects.filter(pk=grp_pk, is_active=True).first()
        if target_group is None:
            return JsonResponse({"ok": False, "error": "目标项目分组不存在。"}, status=404)

    group_ids: list[int] | None = None
    raw_group_ids = payload.get("group_ids") if payload else request.POST.getlist("group_ids")
    if raw_group_ids not in (None, "", []):
        if not isinstance(raw_group_ids, list):
            return JsonResponse({"ok": False, "error": "group_ids 必须是列表。"}, status=400)
        group_ids = []
        for raw_gid in raw_group_ids:
            gid = _parse_ascii_int(raw_gid, min_value=1)
            if gid is None:
                return JsonResponse({"ok": False, "error": "group_ids 包含无效 ID。"}, status=400)
            if gid not in group_ids:
                group_ids.append(gid)

    raw_meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    metadata = dict(raw_meta)
    for meta_key in (
        "title",
        "description",
        "tags",
        "record_type",
        "lifecycle_status",
        "category_id",
        "document_date",
        "extra_metadata",
        "change_note",
        "version_label",
        "relative_path",
        "content_type",
        "batch_id",
        "collection_ids",
        "publication",
        "expected_updated_at",
    ):
        if meta_key not in metadata and data.get(meta_key) not in (None, ""):
            metadata[meta_key] = data.get(meta_key)

    confirm_public = bool(
        data.get("confirm_public") in {True, "true", "True", "1", "yes", "on"} or metadata.get("confirm_public")
    )

    try:
        session = init_chunked_upload(
            request.user,
            filename=filename,
            total_size=total_size,
            group=target_group,
            group_ids=group_ids,
            folder=target_folder,
            material=target_material,
            chunk_size=chunk_size,
            expected_sha256=expected_sha256,
            metadata=metadata,
            confirm_public=confirm_public,
        )
    except ChunkUploadError as exc:
        return _chunk_error_json(exc)
    return JsonResponse(
        {"ok": True, **uploads_service.serialize_chunked_session_status(session, is_api=False)},
        status=201,
    )


@login_required
@require_http_methods(["PUT", "POST"])
def chunked_upload_part(request, upload_id, chunk_index):
    parsed_idx = _parse_ascii_int(chunk_index, min_value=0)
    if parsed_idx is None:
        return JsonResponse({"ok": False, "error": "chunk_index 必须是非负整数。"}, status=400)
    chunk_sha256 = strip_nul(
        request.META.get("HTTP_X_CHUNK_SHA256")
        or request.GET.get("chunk_sha256")
        or request.POST.get("chunk_sha256")
        or ""
    ).strip()
    chunk_file = request.FILES.get("chunk") or request.FILES.get("file")
    chunk_data = chunk_file if chunk_file is not None else request.body
    try:
        status_payload = store_chunk(
            request.user,
            upload_id,
            parsed_idx,
            chunk_data,
            chunk_sha256=chunk_sha256,
            is_api=False,
        )
    except ChunkUploadError as exc:
        return _chunk_error_json(exc)
    return JsonResponse({"ok": True, **status_payload}, status=200)


@login_required
@require_http_methods(["GET"])
@never_cache
def chunked_upload_status(request, upload_id):
    try:
        status_payload = get_chunked_upload_status(request.user, upload_id, is_api=False)
    except ChunkUploadError as exc:
        return _chunk_error_json(exc)
    return JsonResponse({"ok": True, **status_payload}, status=200)


@login_required
@require_POST
def chunked_upload_complete(request, upload_id):
    payload, valid_json = _chunk_json_body(request)
    if not valid_json:
        return JsonResponse({"ok": False, "error": "请求体 JSON 格式无效。"}, status=400)
    data = payload if payload else request.POST

    expected_sha256 = strip_nul(str(data.get("expected_sha256") or "")).strip()
    allow_duplicate = data.get("allow_duplicate") in {True, "true", "True", "1", "yes", "on"}
    duplicate_resolution = strip_nul(str(data.get("duplicate_resolution") or "")).strip()
    raw_target = data.get("duplicate_target_material_id")
    duplicate_target_material_id = None
    if raw_target not in (None, ""):
        duplicate_target_material_id = _parse_ascii_int(raw_target, min_value=1)
        if duplicate_target_material_id is None:
            return JsonResponse({"ok": False, "error": "duplicate_target_material_id 参数无效。"}, status=400)
    confirm_public = data.get("confirm_public") in {True, "true", "True", "1", "yes", "on"}

    try:
        result = complete_chunked_upload(
            request.user,
            upload_id,
            expected_sha256=expected_sha256,
            allow_duplicate=allow_duplicate,
            duplicate_resolution=duplicate_resolution,
            duplicate_target_material_id=duplicate_target_material_id,
            confirm_public=confirm_public,
            enqueue_processing_fn=_call_enqueue_processing,
            save_publication_fn=_call_save_publication,
            is_api=False,
        )
    except ChunkUploadError as exc:
        return _chunk_error_json(exc)
    response_payload = {k: v for k, v in result.items() if k not in {"material", "version", "session"}}
    return JsonResponse({"ok": True, **response_payload}, status=200)


@login_required
@require_http_methods(["POST", "DELETE"])
def chunked_upload_abort(request, upload_id):
    try:
        status_payload = abort_chunked_upload(request.user, upload_id, is_api=False)
    except ChunkUploadError as exc:
        return _chunk_error_json(exc)
    return JsonResponse({"ok": True, **status_payload}, status=200)
