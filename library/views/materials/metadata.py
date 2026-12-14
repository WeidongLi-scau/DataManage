from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.http import Http404, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from ...models import Folder, Material
from ...permissions import _material_is_locked, accessible_materials, can_modify_material_content
from ...services.archives import convert_archive_to_zip_bytes, detect_archive_format, is_supported_archive
from ...services.bibliography import find_publication_duplicates
from ...services.material_ops import matches_version_token, replace_material_version
from ...services.material_ops.suggested_metadata import adopt_material_suggested_metadata
from ...services.uploads import rollback_blob_cleanup
from ...services.validation import strip_nul
from .._helpers import (
    _audit,
    _call_audit,
    _call_enqueue_index_materials,
    _call_enqueue_processing,
    _version_token,
)
from ._helpers import (
    _ConcurrencyConflict,
    _extract_suggested_field_values,
    _is_json_request,
    _pkg_attr,
)
from .detail import _build_material_detail_context


@login_required
@require_POST
def adopt_metadata(request, material_id=None, pk=None):
    target_id = material_id if material_id is not None else pk
    if target_id is None:
        raise Http404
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
        pk=target_id,
    )
    if not can_modify_material_content(request.user, material):
        if material.lifecycle_status == Material.LifecycleStatus.ARCHIVED:
            msg = "资料已归档锁定，仅项目负责人或无限制管理员可采纳建议元数据。"
            if is_json:
                return JsonResponse({"ok": False, "error": msg}, status=403)
            return HttpResponseForbidden(msg)
        msg = (
            "该资料或所在目录已锁定，仅项目负责人或管理员可采纳建议元数据。"
            if _material_is_locked(material)
            else "只有上传者、分组编辑者或管理员可以采纳建议元数据。"
        )
        if is_json:
            return JsonResponse({"ok": False, "error": msg}, status=403)
        messages.error(request, msg)
        return redirect("material_detail", material_id=material.pk)

    version = material.current_version
    suggested_raw = getattr(version, "suggested_metadata", None) if version else None
    suggested_vals = _extract_suggested_field_values(suggested_raw or {})
    if not suggested_vals:
        if is_json:
            return JsonResponse({"ok": False, "error": "当前版本暂无可采纳的建议元数据。"}, status=400)
        messages.info(request, "当前版本暂无可采纳的建议元数据。")
        return redirect("material_detail", material_id=material.pk)

    requested_fields = [strip_nul(f).strip() for f in request.POST.getlist("fields") if strip_nul(f).strip()]
    mode = (request.POST.get("mode") or "").strip().lower()
    overwrite = request.POST.get("overwrite") == "1"
    submitted_token = (request.POST.get("expected_updated_at") or "").strip()
    force_overwrite = request.POST.get("force_overwrite") == "1"
    confirm_duplicate = request.POST.get("confirm_duplicate") == "1"

    find_dups_fn = _pkg_attr("find_publication_duplicates", find_publication_duplicates)
    call_audit_fn = _pkg_attr("_call_audit", _call_audit)
    audit_fn = _pkg_attr("_audit", _audit)
    enqueue_idx_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)

    def _audit_cb(locked_obj, fields, diff):
        call_audit_fn(
            audit_fn,
            request,
            "material.metadata.adopt",
            locked_obj,
            adopted_fields=fields,
            **diff,
        )

    res = adopt_material_suggested_metadata(
        request.user,
        material.pk,
        requested_fields=requested_fields,
        mode=mode,
        overwrite=overwrite,
        force_overwrite=force_overwrite,
        confirm_duplicate=confirm_duplicate,
        expected_updated_at=submitted_token,
        require_expected_token=False,
        blank_only=False,
        check_duplicates=True,
        mark_queue_accepted=False,
        accessible_materials_fn=accessible_materials,
        can_modify_fn=can_modify_material_content,
        find_dups_fn=find_dups_fn,
        audit_callback=_audit_cb,
        enqueue_index_fn=enqueue_idx_fn,
    )

    status_code = res["status"]
    if status_code == "not_found":
        raise Http404
    if status_code == "forbidden":
        if res.get("reason") == "archived":
            msg = "资料已归档锁定，仅项目负责人或无限制管理员可采纳建议元数据。"
            if is_json:
                return JsonResponse({"ok": False, "error": msg}, status=403)
            return HttpResponseForbidden(msg)
        raise Http404
    if status_code == "no_suggestions":
        if is_json:
            return JsonResponse({"ok": False, "error": "当前版本暂无可采纳的建议元数据。"}, status=400)
        messages.info(request, "当前版本暂无可采纳的建议元数据。")
        return redirect("material_detail", material_id=material.pk)
    if status_code == "duplicate_conflict":
        msg = "检测到待采纳的标题、DOI 或 arXiv ID 与库内已有成果重复，请确认是否继续采纳。"
        dups = res["duplicates"]
        if is_json:
            return JsonResponse(
                {
                    "ok": False,
                    "duplicate_conflict": True,
                    "duplicates": dups,
                    "error": msg,
                },
                status=409,
            )
        return render(
            request,
            "library/detail.html",
            _build_material_detail_context(
                request,
                material,
                adopt_duplicate_matches=dups,
            ),
            status=409,
        )
    if status_code == "concurrency_conflict":
        latest = res["locked"]
        latest_token = res["current_version_token"]
        msg = "该资料在你采纳建议期间已被他人更新，请确认后再覆盖。"
        if is_json:
            return JsonResponse(
                {
                    "ok": False,
                    "conflict": True,
                    "error": msg,
                    "expected_updated_at": latest_token,
                },
                status=409,
            )
        return render(
            request,
            "library/detail.html",
            _build_material_detail_context(
                request,
                latest,
                adopt_metadata_conflict=True,
                expected_updated_at=latest_token,
            ),
            status=409,
        )

    adopted_fields = res.get("adopted_fields") or []
    locked = res["locked"]
    expected_tok = res.get("expected_updated_at") or _version_token(locked.updated_at)
    if adopted_fields:
        from .. import search as search_views

        search_views.bump_facet_catalog_version()
        if is_json:
            return JsonResponse(
                {
                    "ok": True,
                    "adopted_fields": adopted_fields,
                    "expected_updated_at": expected_tok,
                }
            )
        messages.success(request, f"已采纳 {len(adopted_fields)} 项建议元数据。")
    else:
        if is_json:
            return JsonResponse(
                {
                    "ok": True,
                    "adopted_fields": [],
                    "expected_updated_at": expected_tok,
                }
            )
        messages.info(request, "未选择需要更新的建议字段（已有用户填写内容保持不变）。")
    return redirect("material_detail", material_id=locked.pk)


@login_required
@require_POST
def convert_to_zip(request, material_id=None, pk=None):
    target_id = material_id if material_id is not None else pk
    if target_id is None:
        raise Http404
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
        pk=target_id,
    )
    if not can_modify_material_content(request.user, material):
        if material.lifecycle_status == Material.LifecycleStatus.ARCHIVED:
            msg = "资料已归档锁定，仅项目负责人或无限制管理员可转换归档格式。"
            if is_json:
                return JsonResponse({"ok": False, "error": msg}, status=403)
            return HttpResponseForbidden(msg)
        msg = (
            "该资料或所在目录已锁定，仅项目负责人或管理员可转换归档格式。"
            if _material_is_locked(material)
            else "只有上传者、分组编辑者或管理员可以转换归档格式。"
        )
        if is_json:
            return JsonResponse({"ok": False, "error": msg}, status=403)
        messages.error(request, msg)
        return redirect("material_detail", material_id=material.pk)

    version = material.current_version
    if not version or not version.original_file or not is_supported_archive(version):
        if is_json:
            return JsonResponse({"ok": False, "error": "当前版本不是支持的归档文件。"}, status=400)
        messages.error(request, "当前版本不是支持的归档文件。")
        return redirect("material_detail", material_id=material.pk)

    fmt = detect_archive_format(version.original_name or "", version.extension or "")
    if fmt == "zip":
        if is_json:
            return JsonResponse({"ok": False, "error": "当前版本已是标准 ZIP 压缩包。"}, status=400)
        messages.info(request, "当前版本已是标准 ZIP 压缩包。")
        return redirect("material_detail", material_id=material.pk)

    submitted_token = (request.POST.get("expected_updated_at") or "").strip()
    force_overwrite = request.POST.get("force_overwrite") == "1"

    rollback_fn = _pkg_attr("rollback_blob_cleanup", rollback_blob_cleanup)
    convert_fn = _pkg_attr("convert_archive_to_zip_bytes", convert_archive_to_zip_bytes)
    replace_ver_fn = _pkg_attr("replace_material_version", replace_material_version)
    call_audit_fn = _pkg_attr("_call_audit", _call_audit)
    audit_fn = _pkg_attr("_audit", _audit)
    enqueue_proc_fn = _pkg_attr("_call_enqueue_processing", _call_enqueue_processing)

    try:
        with rollback_fn(), transaction.atomic():
            if material.folder_id:
                Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
            locked = (
                Material.objects.select_for_update(of=("self",))
                .select_related("folder", "current_version")
                .defer("current_version__extracted_text")
                .filter(pk=material.pk, deleted_at__isnull=True)
                .first()
            )
            if (
                not locked
                or (locked.folder_id and locked.folder.deleted_at is not None)
                or not accessible_materials(request.user).filter(pk=locked.pk).exists()
            ):
                raise Http404
            if not can_modify_material_content(request.user, locked):
                if locked.lifecycle_status == Material.LifecycleStatus.ARCHIVED:
                    msg = "资料已归档锁定，仅项目负责人或无限制管理员可转换归档格式。"
                    if is_json:
                        return JsonResponse({"ok": False, "error": msg}, status=403)
                    return HttpResponseForbidden(msg)
                raise Http404
            if (
                submitted_token
                and not force_overwrite
                and not matches_version_token(submitted_token, locked.updated_at)[0]
            ):
                raise _ConcurrencyConflict(locked)

            locked_version = locked.current_version
            if not locked_version or not locked_version.original_file:
                raise ValidationError("当前版本文件不可用。")
            zip_filename, zip_bytes = convert_fn(
                locked_version.original_file,
                filename=locked_version.original_name or "",
                extension=locked_version.extension or "",
            )
            uploaded = SimpleUploadedFile(zip_filename, zip_bytes, content_type="application/zip")
            new_version = replace_ver_fn(
                locked,
                uploaded_file=uploaded,
                user=request.user,
                change_note=f"由 {locked_version.original_name} 转换为标准 ZIP",
                version_label="zip-converted",
            )
            call_audit_fn(
                audit_fn,
                request,
                "material.archive.convert_zip",
                locked,
                version=new_version.version_number,
                source_version=locked_version.version_number,
                source_name=locked_version.original_name,
                new_name=new_version.original_name,
            )
            transaction.on_commit(lambda vid=new_version.pk, fn=enqueue_proc_fn: fn(vid))

        if is_json:
            return JsonResponse(
                {
                    "ok": True,
                    "version_number": new_version.version_number,
                    "filename": new_version.original_name,
                    "expected_updated_at": _version_token(locked.updated_at),
                }
            )
        messages.success(request, f"已无损转换为标准 ZIP 新版本 v{new_version.version_number}。")
        return redirect("material_detail", material_id=locked.pk)
    except _ConcurrencyConflict as exc:
        latest = exc.latest
        latest_token = _version_token(latest.updated_at)
        msg = "该资料在你转换格式期间已被他人更新，请确认后再覆盖。"
        if is_json:
            return JsonResponse(
                {
                    "ok": False,
                    "conflict": True,
                    "error": msg,
                    "expected_updated_at": latest_token,
                },
                status=409,
            )
        return render(
            request,
            "library/detail.html",
            _build_material_detail_context(
                request,
                latest,
                convert_zip_conflict=True,
                expected_updated_at=latest_token,
            ),
            status=409,
        )
    except (ValidationError, PermissionDenied, ValueError, OSError) as exc:
        err_msg = "；".join(exc.messages) if isinstance(exc, ValidationError) else (str(exc) or "归档格式转换失败。")
        if is_json:
            return JsonResponse({"ok": False, "error": err_msg}, status=400)
        messages.error(request, err_msg)
        return redirect("material_detail", material_id=material.pk)


__all__ = [
    "adopt_metadata",
    "convert_to_zip",
]
