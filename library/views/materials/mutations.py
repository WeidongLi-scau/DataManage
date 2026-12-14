from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from ...forms import MaterialMetadataForm, VersionNotesForm
from ...models import (
    ArchiveGroup,
    Folder,
    Journal,
    Material,
    MaterialCollection,
    MaterialVersion,
    UploadBatchItem,
)
from ...permissions import (
    _material_is_locked,
    accessible_collections,
    accessible_materials,
    can_edit_material,
    can_lock_object,
    can_manage_collection,
    can_manage_material,
    can_publish_to_group,
    is_restricted_security_role,
    is_unrestricted_staff,
    requires_public_exposure_confirmation,
)
from ...services.archives import extract_archive_to_folder, is_extractable_archive
from ...services.audit import build_audit_diff
from ...services.folders import visible_folders
from ...services.material_ops import (
    BulkOrganizeConflictError,
    BulkOrganizeError,
    BulkOrganizeNotFoundError,
    matches_version_token,
    replace_material_version,
    set_object_lock,
    transition_material_lifecycle,
    upsert_collection_item,
)
from ...services.metadata_schemas import build_extra_metadata_form_groups, extract_extra_metadata_from_post
from ...services.uploads import (
    ContentSecurityBlockedError,
    format_size_limit,
    record_security_flag_audit,
    rollback_blob_cleanup,
    scan_upload_content_security,
)
from ...services.validation import COLLECTION_CURATOR_NOTE_MAX_LENGTH, strip_nul
from ...services.validation import parse_ascii_int as _parse_ascii_int
from ...templatetags.library_extras import can_preview_version
from .._helpers import (
    _ORIG_RQ_QUEUE_DEPTH,
    _audit,
    _call_audit,
    _call_enqueue_index_materials,
    _call_enqueue_processing,
    _call_group_queryset,
    _call_save_publication,
    _compat,
    _group_queryset,
    _rq_queue_depth,
    _version_token,
)
from ._helpers import (
    _call_can_retry_version,
    _ConcurrencyConflict,
    _is_json_request,
    _material_audit_snapshot,
    _pkg_attr,
    _safe_retry_redirect,
)
from .detail import _build_material_detail_context


@login_required
@require_POST
def retry_processing(request, material_id, version_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    if not can_manage_material(request.user, material):
        raise Http404
    call_can_retry_fn = _pkg_attr("_call_can_retry_version", _call_can_retry_version)
    call_audit_fn = _pkg_attr("_call_audit", _call_audit)
    audit_fn = _pkg_attr("_audit", _audit)
    enqueue_proc_fn = _pkg_attr("_call_enqueue_processing", _call_enqueue_processing)
    with transaction.atomic():
        if material.folder_id:
            Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder")
            .filter(pk=material.pk, deleted_at__isnull=True)
            .first()
        )
        if (
            not locked
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials(request.user).filter(pk=locked.pk).exists()
            or not can_manage_material(request.user, locked)
        ):
            raise Http404
        version = get_object_or_404(
            MaterialVersion.objects.select_for_update().defer("extracted_text"), pk=version_id, material=locked
        )
        if not call_can_retry_fn(request.user, locked, version):
            messages.info(request, "该版本不需要重新处理。")
        else:
            version.status = MaterialVersion.Status.PENDING
            version.error_message = ""
            version.save(update_fields=["status", "error_message", "updated_at"])
            if locked.current_version_id == version.pk:
                UploadBatchItem.objects.filter(material=locked).update(
                    status=MaterialVersion.Status.PENDING,
                    error_message="",
                )
            call_audit_fn(audit_fn, request, "material.processing.retry", locked, version=version.version_number)
            transaction.on_commit(lambda vid=version.pk, fn=enqueue_proc_fn: fn(vid))
            messages.success(request, "已重新提交文件处理任务。")
    return _safe_retry_redirect(request, material.pk)


@login_required
@require_POST
def reextract_material(request, material_id):
    is_json = _is_json_request(request)
    material = get_object_or_404(
        accessible_materials(request.user)
        .select_related("folder", "folder__group", "current_version")
        .defer("current_version__extracted_text")
        .prefetch_related("groups"),
        pk=material_id,
    )
    if is_restricted_security_role(request.user) or not can_edit_material(request.user, material):
        if _material_is_locked(material):
            msg = "该资料或所在目录已锁定，仅项目负责人或管理员可重新提取正文。"
        else:
            msg = "只有上传者、分组编辑者或管理员可重新提取正文与 OCR。"
        if is_json:
            return JsonResponse({"ok": False, "error": msg}, status=403)
        raise PermissionDenied(msg)

    cur_ver_ref = material.current_version
    if cur_ver_ref is None or (cur_ver_ref.extension or "").lower() != ".pdf":
        msg = "仅 PDF 资料支持单文件重新提取与强制 OCR。"
        if is_json:
            return JsonResponse({"ok": False, "error": msg}, status=400)
        messages.error(request, msg)
        return redirect("material_detail", material_id=material.pk)

    if not settings.DEV_SYNC_FILE_PROCESSING:
        max_depth = getattr(settings, "RQ_MAX_QUEUE_DEPTH", 500)
        depth = _compat(
            "_rq_queue_depth", _rq_queue_depth, _ORIG_RQ_QUEUE_DEPTH, "library.views", "library.views._helpers"
        )()
        if max_depth > 0 and depth is not None and depth >= max_depth:
            msg = "后台处理队列繁忙，请稍后重试。"
            if is_json:
                return JsonResponse({"ok": False, "error": msg, "queue_depth": depth}, status=503)
            messages.error(request, msg)
            latest_material = get_object_or_404(
                accessible_materials(request.user)
                .select_related(
                    "folder", "folder__group", "folder__parent", "category", "publication", "publication__journal"
                )
                .prefetch_related("collections", "groups"),
                pk=material.pk,
            )
            return render(
                request,
                "library/detail.html",
                _build_material_detail_context(request, latest_material),
                status=503,
            )

    call_audit_fn = _pkg_attr("_call_audit", _call_audit)
    audit_fn = _pkg_attr("_audit", _audit)
    enqueue_proc_fn = _pkg_attr("_call_enqueue_processing", _call_enqueue_processing)
    expected_token = (request.POST.get("expected_updated_at") or "").strip()
    try:
        with transaction.atomic():
            if material.folder_id:
                Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
            locked = (
                Material.objects.select_for_update(of=("self",))
                .select_related("folder", "folder__group")
                .prefetch_related("groups")
                .filter(pk=material.pk, deleted_at__isnull=True)
                .first()
            )
            if (
                not locked
                or (locked.folder_id and locked.folder.deleted_at is not None)
                or not accessible_materials(request.user).filter(pk=locked.pk).exists()
            ):
                raise Http404
            if is_restricted_security_role(request.user) or not can_edit_material(request.user, locked):
                raise PermissionDenied("无权限对该资料执行重新提取与 OCR。")
            if expected_token:
                token_matched, _ = matches_version_token(expected_token, locked.updated_at)
                if not token_matched:
                    raise _ConcurrencyConflict(locked)
            if not locked.current_version_id:
                raise Http404
            cur_ver = get_object_or_404(
                MaterialVersion.objects.select_for_update().defer("extracted_text"),
                pk=locked.current_version_id,
                material=locked,
            )
            if (cur_ver.extension or "").lower() != ".pdf":
                msg = "仅 PDF 资料支持单文件重新提取与强制 OCR。"
                if is_json:
                    return JsonResponse({"ok": False, "error": msg}, status=400)
                messages.error(request, msg)
                return redirect("material_detail", material_id=locked.pk)

            cur_ver.status = MaterialVersion.Status.PENDING
            cur_ver.error_message = ""
            cur_ver.save(update_fields=["status", "error_message", "updated_at"])
            UploadBatchItem.objects.filter(
                material=locked,
                material__current_version_id=cur_ver.pk,
            ).update(status=MaterialVersion.Status.PENDING, error_message="")
            call_audit_fn(
                audit_fn,
                request,
                "material.processing.reextract",
                locked,
                version=cur_ver.version_number,
                force_ocr=True,
            )
            transaction.on_commit(lambda vid=cur_ver.pk, fn=enqueue_proc_fn: fn(vid, force=True, force_ocr=True))
    except _ConcurrencyConflict as exc:
        latest_material = get_object_or_404(
            accessible_materials(request.user)
            .select_related(
                "folder", "folder__group", "folder__parent", "category", "publication", "publication__journal"
            )
            .prefetch_related("collections", "groups"),
            pk=exc.latest.pk,
        )
        conflict_msg = "资料在你提交期间已被更新，请刷新页面后重试。"
        if is_json:
            return JsonResponse(
                {
                    "ok": False,
                    "conflict": True,
                    "error": conflict_msg,
                    "expected_updated_at": _version_token(latest_material.updated_at),
                },
                status=409,
            )
        messages.error(request, conflict_msg)
        return render(
            request,
            "library/detail.html",
            _build_material_detail_context(
                request,
                latest_material,
                expected_updated_at=_version_token(latest_material.updated_at),
            ),
            status=409,
        )

    if is_json:
        return JsonResponse(
            {
                "ok": True,
                "material_id": locked.pk,
                "version_id": cur_ver.pk,
                "status": cur_ver.status,
                "queued": True,
                "force_ocr": True,
            }
        )
    messages.success(request, "已提交单文件重新提取与强制 OCR 任务，请稍后刷新查看提取结果。")
    return _safe_retry_redirect(request, locked.pk)


@login_required
def material_processing_status(request, material_id):
    material = get_object_or_404(
        accessible_materials(request.user).select_related("current_version"),
        pk=material_id,
    )
    ver = material.current_version
    call_can_retry_fn = _pkg_attr("_call_can_retry_version", _call_can_retry_version)
    can_retry = bool(ver is not None and call_can_retry_fn(request.user, material, ver))
    can_preview = bool(ver is not None and ver.status != MaterialVersion.Status.FAILED and can_preview_version(ver))
    status_val = material.processing_status
    status_label = ver.get_status_display() if ver is not None else "待处理"
    response = JsonResponse(
        {
            "ok": True,
            "material_id": material.pk,
            "processing_status": status_val,
            "status": status_val,
            "status_label": status_label,
            "version_id": ver.pk if ver is not None else None,
            "version_number": ver.version_number if ver is not None else None,
            "error_message": ver.error_message if ver is not None else "",
            "can_preview": can_preview,
            "can_retry": can_retry,
            "is_terminal": bool(
                ver is not None and ver.status in {MaterialVersion.Status.READY, MaterialVersion.Status.FAILED}
            ),
            "detail_url": reverse("material_detail", args=[material.pk]),
            "preview_url": reverse("preview_material", args=[material.pk]) if can_preview else "",
            "retry_url": reverse("retry_processing", args=[material.pk, ver.pk])
            if can_retry and ver is not None
            else "",
        }
    )
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def edit_material(request, material_id):
    if is_restricted_security_role(request.user):
        raise Http404
    material = get_object_or_404(
        accessible_materials(request.user).select_related("folder", "publication", "publication__journal"),
        pk=material_id,
    )
    if not can_edit_material(request.user, material):
        if _material_is_locked(material):
            messages.error(request, "该资料或所在目录已锁定，仅项目负责人或管理员可编辑。")
        else:
            messages.error(request, "只有上传者、分组编辑者或管理员可以编辑该资料。")
        return redirect("material_detail", material_id=material.pk)
    include_groups = True
    restricted_role = is_restricted_security_role(request.user)
    call_group_qs_fn = _pkg_attr("_call_group_queryset", _call_group_queryset)
    group_qs_fn = _pkg_attr("_group_queryset", _group_queryset)
    allowed_groups = (
        ArchiveGroup.objects.filter(is_active=True)
        if is_unrestricted_staff(request.user)
        else call_group_qs_fn(group_qs_fn, request.user)
    )
    if restricted_role:
        allowed_groups = allowed_groups.exclude(sensitivity=ArchiveGroup.Sensitivity.SECRET)
    allowed_collections = accessible_collections(request.user).filter(groups__in=allowed_groups).distinct()
    current_journal_id = getattr(getattr(material, "publication", None), "journal_id", None)
    form = MaterialMetadataForm(
        request.POST or None,
        group_queryset=allowed_groups,
        collection_queryset=allowed_collections,
        include_groups=include_groups,
        category_id=material.category_id,
        journal_id=current_journal_id,
        initial={
            "title": material.title,
            "description": material.description,
            "category": material.category_id,
            "tags": material.tags,
            "groups": material.groups.filter(pk__in=allowed_groups),
            "collections": material.collections.filter(pk__in=allowed_collections),
            "record_type": material.record_type,
            "document_date": material.document_date,
            "bibtex_raw": getattr(getattr(material, "publication", None), "bibtex_raw", ""),
            "authors": getattr(getattr(material, "publication", None), "authors", ""),
            "author_role": getattr(getattr(material, "publication", None), "author_role", ""),
            "corresponding_authors": getattr(getattr(material, "publication", None), "corresponding_authors", ""),
            "publication_date": getattr(getattr(material, "publication", None), "publication_date", None),
            "publication_year": getattr(getattr(material, "publication", None), "publication_year", None),
            "publication_month": getattr(getattr(material, "publication", None), "publication_month", None),
            "journal": current_journal_id,
            "journal_name": getattr(getattr(material, "publication", None), "displayed_journal", ""),
            "volume": getattr(getattr(material, "publication", None), "volume", ""),
            "issue": getattr(getattr(material, "publication", None), "issue", ""),
            "pages": getattr(getattr(material, "publication", None), "pages", ""),
            "doi": getattr(getattr(material, "publication", None), "doi", ""),
            "url": getattr(getattr(material, "publication", None), "url", ""),
        },
    )
    expected_updated_at = (
        request.POST.get("expected_updated_at", "").strip() if request.method == "POST" else ""
    ) or _version_token(material.updated_at)
    concurrency_conflict = False
    latest_material = None
    public_confirm_required = False
    public_group_names = []
    extra_metadata_values = dict(material.extra_metadata or {})
    extra_metadata_errors = {}
    if request.method == "POST":
        form.is_valid()
        submitted_rt = (request.POST.get("record_type") or material.record_type).strip()
        extra_metadata_values, extra_metadata_errors = extract_extra_metadata_from_post(
            request.POST, record_type=submitted_rt, existing=material.extra_metadata
        )
        for err_msg in extra_metadata_errors.values():
            form.add_error(None, err_msg)
    if request.method == "POST" and form.is_valid() and not extra_metadata_errors:
        call_save_pub_fn = _pkg_attr("_call_save_publication", _call_save_publication)
        call_audit_fn = _pkg_attr("_call_audit", _call_audit)
        audit_fn = _pkg_attr("_audit", _audit)
        enqueue_idx_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
        try:
            with transaction.atomic():
                post_group_ids = {group.pk for group in form.cleaned_data["groups"]}
                group_ids_to_lock = sorted(
                    post_group_ids
                    | ({material.folder.group_id} if material.folder_id else set())
                    | set(material.groups.values_list("pk", flat=True))
                )
                if group_ids_to_lock:
                    list(ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk"))
                if material.folder_id:
                    Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
                locked = (
                    Material.objects.select_for_update(of=("self",))
                    .select_related("folder", "publication")
                    .prefetch_related("groups", "collections")
                    .filter(pk=material.pk, deleted_at__isnull=True)
                    .first()
                )
                if (
                    not locked
                    or (locked.folder_id and locked.folder.deleted_at is not None)
                    or not accessible_materials(request.user).filter(pk=locked.pk).exists()
                    or not can_edit_material(request.user, locked)
                ):
                    raise Http404
                submitted_token = request.POST.get("expected_updated_at", "").strip()
                if (
                    submitted_token
                    and request.POST.get("force_overwrite") != "1"
                    and not matches_version_token(submitted_token, locked.updated_at)[0]
                ):
                    raise _ConcurrencyConflict(locked)
                existing_groups = list(locked.groups.all())
                allowed_group_id_set = {g.pk for g in allowed_groups}
                preserved_groups = [g for g in existing_groups if g.pk not in allowed_group_id_set]
                preserved_collections = list(locked.collections.exclude(pk__in=allowed_collections))
                selected_groups = list(form.cleaned_data["groups"]) + preserved_groups
                selected_collections = list(form.cleaned_data["collections"]) + preserved_collections
                selected_group_ids = {group.pk for group in selected_groups}
                existing_group_ids = {g.pk for g in existing_groups}
                if not is_unrestricted_staff(request.user):
                    if any(
                        g.pk not in existing_group_ids and not can_publish_to_group(request.user, g)
                        for g in selected_groups
                    ):
                        form.add_error("groups", "包含无权限添加的项目分组。")
                        raise ValidationError("groups")
                selected_collection_ids = [collection.pk for collection in selected_collections]
                if selected_collection_ids:
                    group_linked_collection_ids = set(
                        MaterialCollection.groups.through.objects.filter(
                            materialcollection_id__in=selected_collection_ids,
                        ).values_list("materialcollection_id", flat=True)
                    )
                    valid_group_collection_ids = (
                        set(
                            MaterialCollection.groups.through.objects.filter(
                                materialcollection_id__in=group_linked_collection_ids,
                                archivegroup_id__in=selected_group_ids,
                            ).values_list("materialcollection_id", flat=True)
                        )
                        if group_linked_collection_ids
                        else set()
                    )
                    invalid_collection = any(
                        cid in group_linked_collection_ids and cid not in valid_group_collection_ids
                        for cid in selected_collection_ids
                    )
                else:
                    invalid_collection = False
                if not selected_groups:
                    form.add_error("groups", "资料至少需要归属一个分组。")
                    raise ValidationError("groups")
                if locked.folder_id and locked.folder.group_id not in selected_group_ids:
                    form.add_error("groups", "所属目录的项目授权不可在此移除；请使用跨项目移动调整归档与授权。")
                    raise ValidationError("groups")
                if invalid_collection:
                    form.add_error("collections", "所选专题合集不属于资料的任一授权分组。")
                    raise ValidationError("collections")
                if (
                    requires_public_exposure_confirmation(existing_groups, selected_groups)
                    and request.POST.get("confirm_public") != "yes"
                ):
                    public_confirm_required = True
                    public_group_names = [group.name for group in selected_groups if group.is_public]
                    form.add_error(
                        None,
                        "该资料将从私有状态加入公共资料组并向全站成员公开，请勾选下方确认框后再保存。",
                    )
                    raise ValidationError("confirm_public")

                before_material_map = _material_audit_snapshot(locked)
                locked.title = form.cleaned_data["title"]
                locked.description = form.cleaned_data["description"]
                locked.category = form.cleaned_data["category"]
                locked.tags = form.cleaned_data["tags"]
                locked.record_type = form.cleaned_data["record_type"]
                locked.document_date = (
                    form.cleaned_data["document_date"]
                    if locked.record_type != Material.RecordType.PUBLICATION
                    else None
                )
                locked.extra_metadata = extra_metadata_values
                locked.save(
                    update_fields=[
                        "title",
                        "description",
                        "category",
                        "tags",
                        "record_type",
                        "document_date",
                        "extra_metadata",
                        "updated_at",
                    ]
                )
                locked.groups.set(selected_groups)
                locked.collections.set(selected_collections)
                if locked.record_type == Material.RecordType.PUBLICATION:
                    call_save_pub_fn(locked, form.cleaned_data)
                locked_for_audit = (
                    Material.objects.select_related("publication")
                    .prefetch_related("groups", "collections")
                    .get(pk=locked.pk)
                )
                after_material_map = _material_audit_snapshot(locked_for_audit)
                call_audit_fn(
                    audit_fn,
                    request,
                    "material.update",
                    locked,
                    title=locked.title[:120],
                    **build_audit_diff(before_material_map, after_material_map),
                )
                vids = [locked.current_version_id] if locked.current_version_id else []
                transaction.on_commit(
                    lambda mid=locked.pk, version_ids=vids, fn=enqueue_idx_fn: fn([mid], version_ids=version_ids)
                )
            messages.success(request, "资料信息已更新。")
            return redirect("material_detail", material_id=material.pk)
        except _ConcurrencyConflict as exc:
            concurrency_conflict = True
            latest_material = exc.latest
            expected_updated_at = _version_token(exc.latest.updated_at)
        except ValidationError:
            pass
    journals_qs = (
        Journal.objects.filter(Q(is_active=True) | Q(pk=current_journal_id))
        if current_journal_id
        else Journal.objects.filter(is_active=True)
    )
    active_record_type = (
        request.POST.get("record_type", material.record_type) if request.method == "POST" else material.record_type
    )
    return render(
        request,
        "library/edit.html",
        {
            "form": form,
            "material": material,
            "include_groups": include_groups,
            "journals": journals_qs,
            "expected_updated_at": expected_updated_at,
            "concurrency_conflict": concurrency_conflict,
            "latest_material": latest_material,
            "public_confirm_required": public_confirm_required,
            "public_group_names": public_group_names,
            "extra_metadata_form": build_extra_metadata_form_groups(
                active_record_type, extra_metadata_values, extra_metadata_errors
            ),
        },
        status=409 if concurrency_conflict else 200,
    )


@login_required
@require_POST
def replace_material(request, material_id):
    material = get_object_or_404(accessible_materials(request.user).select_related("folder"), pk=material_id)
    if not can_edit_material(request.user, material):
        if _material_is_locked(material):
            messages.error(request, "该资料或所在目录已锁定，仅项目负责人或管理员可替换文件。")
        else:
            messages.error(request, "只有上传者、分组编辑者或管理员可以替换文件。")
        return redirect("material_detail", material_id=material.pk)
    uploaded = request.FILES.get("file")
    notes_form = VersionNotesForm(request.POST)
    if not uploaded:
        messages.error(request, "请选择要替换的新文件。")
    elif uploaded.size > settings.MAX_UPLOAD_SIZE:
        messages.error(request, f"单个文件不能超过 {format_size_limit(settings.MAX_UPLOAD_SIZE)}。")
    elif not notes_form.is_valid():
        first_err = next((errs[0] for errs in notes_form.errors.values() if errs), "版本标签或说明无效。")
        messages.error(request, first_err)
    else:
        sec_flags = None
        scan_fn = _pkg_attr("scan_upload_content_security", scan_upload_content_security)
        record_sec_fn = _pkg_attr("record_security_flag_audit", record_security_flag_audit)
        rollback_fn = _pkg_attr("rollback_blob_cleanup", rollback_blob_cleanup)
        replace_ver_fn = _pkg_attr("replace_material_version", replace_material_version)
        call_audit_fn = _pkg_attr("_call_audit", _call_audit)
        audit_fn = _pkg_attr("_audit", _audit)
        enqueue_proc_fn = _pkg_attr("_call_enqueue_processing", _call_enqueue_processing)
        try:
            sec_flags = scan_fn(
                uploaded,
                filename=uploaded.name,
                content_type=getattr(uploaded, "content_type", "") or "application/octet-stream",
            )
        except ContentSecurityBlockedError as sec_exc:
            record_sec_fn(
                actor=request.user,
                obj=material,
                flags=sec_exc.flags,
                filename=uploaded.name,
                material_id=material.pk,
            )
            messages.error(request, sec_exc.detail_message)
        if sec_flags is not None:
            try:
                with rollback_fn(), transaction.atomic():
                    if material.folder_id:
                        Folder.objects.select_for_update().filter(
                            pk=material.folder_id, deleted_at__isnull=True
                        ).first()
                    locked = (
                        Material.objects.select_for_update(of=("self",))
                        .select_related("folder")
                        .filter(pk=material.pk, deleted_at__isnull=True)
                        .first()
                    )
                    if (
                        not locked
                        or (locked.folder_id and locked.folder.deleted_at is not None)
                        or not accessible_materials(request.user).filter(pk=locked.pk).exists()
                        or not can_edit_material(request.user, locked)
                    ):
                        raise Http404
                    submitted_token = request.POST.get("expected_updated_at", "").strip()
                    if (
                        submitted_token
                        and request.POST.get("force_overwrite") != "1"
                        and not matches_version_token(submitted_token, locked.updated_at)[0]
                    ):
                        raise _ConcurrencyConflict(locked)
                    version = replace_ver_fn(
                        locked,
                        uploaded_file=uploaded,
                        user=request.user,
                        change_note=notes_form.cleaned_data.get("change_note", ""),
                        version_label=notes_form.cleaned_data.get("version_label", ""),
                    )
                    if isinstance(sec_flags, dict) and sec_flags.get("risk_level") == "warning":
                        version.security_flags = dict(sec_flags)
                        version.save(update_fields=["security_flags", "updated_at"])
                        record_sec_fn(
                            actor=request.user,
                            obj=version,
                            flags=sec_flags,
                            filename=version.original_name,
                            material_id=locked.pk,
                            version_number=version.version_number,
                        )
                    audit_extra = {"version": version.version_number}
                    if version.version_label:
                        audit_extra["version_label"] = version.version_label
                    if version.change_note:
                        audit_extra["change_note"] = version.change_note
                    call_audit_fn(audit_fn, request, "material.replace", locked, **audit_extra)
                    transaction.on_commit(lambda version_id=version.pk, fn=enqueue_proc_fn: fn(version_id))
                messages.success(request, "已接收新版本，旧版本仍保留。")
            except ValidationError as exc:
                messages.error(request, "；".join(exc.messages))
            except _ConcurrencyConflict as exc:
                latest_material = get_object_or_404(
                    accessible_materials(request.user)
                    .select_related(
                        "folder", "folder__group", "folder__parent", "category", "publication", "publication__journal"
                    )
                    .prefetch_related("collections"),
                    pk=exc.latest.pk,
                )
                return render(
                    request,
                    "library/detail.html",
                    _build_material_detail_context(
                        request,
                        latest_material,
                        replace_conflict=True,
                        expected_updated_at=_version_token(latest_material.updated_at),
                    ),
                    status=409,
                )
    return redirect("material_detail", material_id=material.pk)


@login_required
@require_POST
def delete_material(request, material_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    if not can_manage_material(request.user, material):
        messages.error(request, "只有上传者或管理员可以移入回收站。")
        return redirect("home")
    call_audit_fn = _pkg_attr("_call_audit", _call_audit)
    audit_fn = _pkg_attr("_audit", _audit)
    enqueue_idx_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
    with transaction.atomic():
        if material.folder_id:
            Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder")
            .prefetch_related("groups")
            .filter(pk=material.pk, deleted_at__isnull=True)
            .first()
        )
        if (
            not locked
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials(request.user).filter(pk=locked.pk).exists()
        ):
            raise Http404
        if not can_manage_material(request.user, locked):
            messages.error(request, "只有上传者或管理员可以移入回收站。")
            return redirect("home")
        group_ids = sorted(g.pk for g in locked.groups.all())
        locked.deleted_at = timezone.now()
        locked.deleted_by = request.user
        locked.save(update_fields=["deleted_at", "deleted_by", "updated_at"])
        call_audit_fn(
            audit_fn,
            request,
            "material.delete",
            locked,
            title=locked.title[:120],
            folder_id=locked.folder_id,
            group_ids=group_ids,
            before={"deleted_at": None},
            after={"deleted_at": locked.deleted_at.isoformat()},
        )
        vids = [locked.current_version_id] if locked.current_version_id else []
        transaction.on_commit(
            lambda mid=locked.pk, version_ids=vids, fn=enqueue_idx_fn: fn([mid], version_ids=version_ids)
        )
    request.session["undo_deleted_material"] = {"id": locked.pk, "title": locked.title[:120]}
    messages.success(request, "资料已移入回收站，管理员可随时恢复。")
    return redirect("home")


@login_required
@require_POST
def material_lock_toggle(request, material_id):
    material = get_object_or_404(accessible_materials(request.user).select_related("folder"), pk=material_id)
    if not can_lock_object(request.user, material):
        raise Http404
    target_locked = request.POST.get("is_locked") in {"1", "true", "on", "yes"}
    set_lock_fn = _pkg_attr("set_object_lock", set_object_lock)
    try:
        updated = set_lock_fn(request.user, material, is_locked=target_locked)
        messages.success(request, "资料已锁定（仅管理员/负责人可修改）。" if updated.is_locked else "资料已解锁。")
    except BulkOrganizeError as exc:
        messages.error(request, str(exc))
    return redirect("material_detail", material_id=material.pk)


@login_required
@require_POST
def material_lifecycle_transition(request, material_id):
    is_json = _is_json_request(request)
    material = get_object_or_404(
        accessible_materials(request.user)
        .select_related(
            "folder",
            "folder__group",
            "folder__parent",
            "category",
            "uploaded_by",
            "current_version",
            "publication",
            "publication__journal",
        )
        .defer("current_version__extracted_text")
        .prefetch_related("collections", "groups"),
        pk=material_id,
    )
    previous_status = material.lifecycle_status
    new_status = (request.POST.get("lifecycle_status") or "").strip()
    force_overwrite = request.POST.get("force_overwrite") == "1"
    expected_token = None if force_overwrite else ((request.POST.get("expected_updated_at") or "").strip() or None)
    transition_fn = _pkg_attr("transition_material_lifecycle", transition_material_lifecycle)
    enqueue_idx_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
    try:
        updated = transition_fn(
            request.user,
            material,
            new_status,
            expected_updated_at=expected_token,
            enqueue_index_fn=enqueue_idx_fn,
        )
        from .. import search as search_views

        search_views.bump_facet_catalog_version()
        if is_json:
            return JsonResponse(
                {
                    "ok": True,
                    "lifecycle_status": updated.lifecycle_status,
                    "lifecycle_label": updated.get_lifecycle_status_display(),
                    "previous_status": previous_status,
                    "expected_updated_at": _version_token(updated.updated_at),
                }
            )
        messages.success(request, f"资料生命周期状态已更新为「{updated.get_lifecycle_status_display()}」。")
        return redirect("material_detail", material_id=material.pk)
    except BulkOrganizeConflictError:
        latest_material = get_object_or_404(
            accessible_materials(request.user)
            .select_related(
                "folder", "folder__group", "folder__parent", "category", "publication", "publication__journal"
            )
            .prefetch_related("collections", "groups"),
            pk=material.pk,
        )
        if is_json:
            return JsonResponse(
                {
                    "ok": False,
                    "conflict": True,
                    "error": "资料状态在你提交期间已被更新，请刷新页面后重试。",
                    "expected_updated_at": _version_token(latest_material.updated_at),
                },
                status=409,
            )
        return render(
            request,
            "library/detail.html",
            _build_material_detail_context(
                request,
                latest_material,
                lifecycle_conflict=True,
                expected_updated_at=_version_token(latest_material.updated_at),
            ),
            status=409,
        )
    except BulkOrganizeNotFoundError as exc:
        raise Http404 from exc
    except BulkOrganizeError as exc:
        if is_json:
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)
        messages.error(request, str(exc))
        return redirect("material_detail", material_id=material.pk)


@login_required
@require_POST
def extract_material_zip(request, material_id):
    material = get_object_or_404(
        accessible_materials(request.user)
        .select_related("folder", "folder__group", "current_version", "category")
        .prefetch_related("groups"),
        pk=material_id,
    )
    version = material.current_version
    if (
        not version
        or not version.original_file
        or not is_extractable_archive(version.original_name or "", version.extension or "")
    ):
        raise Http404

    folder_raw = (request.POST.get("target_folder_id") or "").strip()
    target_folder = None
    target_group = None
    group_qs_fn = _pkg_attr("_group_queryset", _group_queryset)
    if folder_raw:
        folder_pk = _parse_ascii_int(folder_raw, min_value=1)
        if folder_pk is None:
            raise Http404
        target_folder = get_object_or_404(visible_folders(request.user), pk=folder_pk)
        target_group = target_folder.group
    else:
        group_raw = (request.POST.get("target_group_id") or "").strip()
        if group_raw:
            group_pk = _parse_ascii_int(group_raw, min_value=1)
            if group_pk is None:
                raise Http404
            target_group = get_object_or_404(group_qs_fn(request.user), pk=group_pk)
        elif material.folder_id and material.folder:
            target_folder = material.folder
            target_group = material.folder.group
        else:
            target_group = next((g for g in material.groups.all() if g.is_active), None)

    if target_group is None:
        messages.error(request, "请选择可写入的目标项目/课题组。")
        return redirect("material_detail", material_id=material.pk)

    extract_fn = _pkg_attr("extract_archive_to_folder", extract_archive_to_folder)
    enqueue_idx_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
    enqueue_proc_fn = _pkg_attr("_call_enqueue_processing", _call_enqueue_processing)
    try:
        result = extract_fn(
            request.user,
            version.original_file,
            filename=version.original_name or "",
            extension=version.extension or "",
            group=target_group,
            target_folder=target_folder,
            tags=material.tags,
            category=material.category,
            record_type=material.record_type,
            enqueue_index_fn=enqueue_idx_fn,
        )
        for vid in result["version_ids"]:
            enqueue_proc_fn(vid)
        from .. import search as search_views

        search_views.bump_facet_catalog_version()
        messages.success(
            request,
            f"已解压归档文件并导入 {result['file_count']} 份资料（新建 {len(result['created_folders'])} 个目录）。",
        )
        if target_folder:
            return redirect("folder_browse", group_id=target_group.pk, folder_id=target_folder.pk)
        if result["created_folders"]:
            return redirect("folder_browse", group_id=target_group.pk, folder_id=result["created_folders"][0].pk)
        return redirect("folder_root", group_id=target_group.pk)
    except (ValidationError, PermissionDenied, ValueError, OSError) as exc:
        err_msg = "；".join(exc.messages) if isinstance(exc, ValidationError) else (str(exc) or "ZIP 压缩包解压失败。")
        messages.error(request, err_msg)
        return redirect("material_detail", material_id=material.pk)


@login_required
@require_POST
def material_add_to_collection(request, material_id):
    material = get_object_or_404(
        accessible_materials(request.user).prefetch_related("groups"),
        pk=material_id,
    )
    collection_id = _parse_ascii_int(request.POST.get("collection_id"), min_value=1)
    if collection_id is None:
        messages.error(request, "请选择有效的专题合集或阅读清单。")
        return redirect("material_detail", material_id=material.pk)

    collection = get_object_or_404(
        accessible_collections(request.user).prefetch_related("groups"),
        pk=collection_id,
    )
    if not can_manage_collection(request.user, collection):
        raise Http404

    col_gids = {g.pk for g in collection.groups.all()}
    mat_gids = {g.pk for g in material.groups.all()}
    if col_gids and not (col_gids & mat_gids):
        messages.error(request, "该资料不属于此专题合集关联的项目组，无法加入。")
        return redirect("material_detail", material_id=material.pk)

    raw_pos = (request.POST.get("position") or "").strip()
    pos = None
    if raw_pos:
        pos = _parse_ascii_int(raw_pos, min_value=0)
        if pos is None:
            messages.error(request, "排序序号须为非负整数。")
            return redirect("material_detail", material_id=material.pk)
    note = strip_nul(request.POST.get("curator_note") or "").strip()[:COLLECTION_CURATOR_NOTE_MAX_LENGTH]
    upsert_fn = _pkg_attr("upsert_collection_item", upsert_collection_item)
    call_audit_fn = _pkg_attr("_call_audit", _call_audit)
    audit_fn = _pkg_attr("_audit", _audit)
    try:
        with transaction.atomic():
            item = upsert_fn(
                collection,
                material,
                added_by=request.user,
                position=pos,
                curator_note=note if note or "curator_note" in request.POST else None,
            )
            call_audit_fn(
                audit_fn,
                request,
                "collection.item.upsert",
                collection,
                collection_name=collection.name,
                material_id=material.pk,
                position=item.position,
            )
        messages.success(request, f"已将资料加入「{collection.name}」。")
    except BulkOrganizeError as exc:
        messages.error(request, str(exc))
    return redirect("material_detail", material_id=material.pk)


__all__ = [
    "delete_material",
    "edit_material",
    "extract_material_zip",
    "material_add_to_collection",
    "material_lifecycle_transition",
    "material_lock_toggle",
    "material_processing_status",
    "reextract_material",
    "replace_material",
    "retry_processing",
]
