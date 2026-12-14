from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from ...models import MaterialAnnotation, MaterialRelation
from ...permissions import (
    accessible_materials,
    can_annotate_material,
    can_edit_material,
    can_manage_material,
    is_restricted_security_role,
    is_unrestricted_staff,
)
from ...services.material_ops import notify_annotation_activity
from ...services.validation import parse_ascii_int as _parse_ascii_int
from ...services.validation import strip_nul
from .._helpers import _audit, _call_audit
from ._helpers import _is_json_request, _pkg_attr


@login_required
@require_POST
def material_annotation_create(request, material_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    is_json = _is_json_request(request)
    if not can_annotate_material(request.user, material):
        if is_json:
            return JsonResponse({"ok": False, "error": "当前账户无权对该资料添加批注。"}, status=403)
        raise PermissionDenied("当前账户无权对该资料添加批注。")

    body = strip_nul(request.POST.get("body") or "").strip()[:5000]
    if not body:
        if is_json:
            return JsonResponse({"ok": False, "error": "批注内容不能为空。"}, status=400)
        messages.error(request, "批注内容不能为空。")
        return redirect(f"{reverse('material_detail', args=[material.pk])}#annotations-section")

    parent = None
    raw_parent_id = (request.POST.get("parent_id") or "").strip()
    if raw_parent_id:
        parent_pk = _parse_ascii_int(raw_parent_id, min_value=1)
        if parent_pk is None:
            raise Http404
        parent = get_object_or_404(MaterialAnnotation.objects.filter(material=material), pk=parent_pk)
        if parent.parent_id is not None:
            if is_json:
                return JsonResponse({"ok": False, "error": "仅支持一级回复，无法嵌套回复。"}, status=400)
            messages.error(request, "仅支持一级回复，无法对已有回复再次嵌套回复。")
            return redirect(f"{reverse('material_detail', args=[material.pk])}#annotations-section")

    location_hint = strip_nul(request.POST.get("location_hint") or "").strip()[:120]

    raw_version_id = (request.POST.get("version_id") or "").strip()
    if raw_version_id:
        version_id = _parse_ascii_int(raw_version_id)
        if version_id is None:
            raise Http404
        version = get_object_or_404(material.versions.defer("extracted_text"), pk=version_id)
    elif parent is not None and parent.version_id:
        version = parent.version
    else:
        version = material.current_version
    version_number = version.version_number if version else (parent.version_number if parent is not None else 1)

    annotation = MaterialAnnotation(
        material=material,
        version=version,
        version_number=version_number,
        author=request.user,
        parent=parent,
        location_hint=location_hint,
        body=body,
    )
    annotation.full_clean()
    annotation.save()
    _pkg_attr("notify_annotation_activity", notify_annotation_activity)(annotation, actor=request.user)
    call_audit_fn = _pkg_attr("_call_audit", _call_audit)
    audit_fn = _pkg_attr("_audit", _audit)
    call_audit_fn(
        audit_fn,
        request,
        "material.annotation.create",
        material,
        annotation_id=annotation.pk,
        version_number=annotation.version_number,
        parent_id=annotation.parent_id,
        location_hint=annotation.location_hint,
    )
    if is_json:
        return JsonResponse(
            {
                "ok": True,
                "annotation": {
                    "id": annotation.pk,
                    "version_id": annotation.version_id,
                    "version_number": annotation.version_number,
                    "parent_id": annotation.parent_id,
                    "location_hint": annotation.location_hint,
                    "is_resolved": annotation.is_resolved,
                    "body": annotation.body,
                },
            },
            status=201,
        )
    messages.success(request, "已添加回复。" if parent else "已添加版本批注。")
    return redirect(f"{reverse('material_detail', args=[material.pk])}#annotations-section")


@login_required
@require_POST
def material_annotation_edit(request, annotation_id):
    annotation = get_object_or_404(
        MaterialAnnotation.objects.select_related("material", "version").defer("version__extracted_text"),
        pk=annotation_id,
    )
    if not accessible_materials(request.user).filter(pk=annotation.material_id).exists():
        raise Http404
    is_json = _is_json_request(request)
    if not can_annotate_material(request.user, annotation.material) or not (
        is_unrestricted_staff(request.user) or annotation.author_id == request.user.id
    ):
        if is_json:
            return JsonResponse({"ok": False, "error": "只有批注作者或管理员可以编辑该批注。"}, status=403)
        raise PermissionDenied("只有批注作者或管理员可以编辑该批注。")

    body = strip_nul(request.POST.get("body") or "").strip()[:5000]
    if not body:
        if is_json:
            return JsonResponse({"ok": False, "error": "批注内容不能为空。"}, status=400)
        messages.error(request, "批注内容不能为空。")
        return redirect(f"{reverse('material_detail', args=[annotation.material_id])}#annotations-section")

    raw_version_id = (request.POST.get("version_id") or "").strip()
    if raw_version_id:
        version_id = _parse_ascii_int(raw_version_id)
        if version_id is None:
            raise Http404
        version = get_object_or_404(annotation.material.versions.defer("extracted_text"), pk=version_id)
        annotation.version = version
        annotation.version_number = version.version_number

    if "location_hint" in request.POST:
        annotation.location_hint = strip_nul(request.POST.get("location_hint") or "").strip()[:120]

    annotation.body = body
    annotation.edited_by = request.user
    annotation.full_clean()
    annotation.save()
    _pkg_attr("notify_annotation_activity", notify_annotation_activity)(annotation, actor=request.user)
    call_audit_fn = _pkg_attr("_call_audit", _call_audit)
    audit_fn = _pkg_attr("_audit", _audit)
    call_audit_fn(
        audit_fn,
        request,
        "material.annotation.edit",
        annotation.material,
        annotation_id=annotation.pk,
        version_number=annotation.version_number,
        location_hint=annotation.location_hint,
    )
    if is_json:
        return JsonResponse(
            {
                "ok": True,
                "annotation": {
                    "id": annotation.pk,
                    "version_id": annotation.version_id,
                    "version_number": annotation.version_number,
                    "parent_id": annotation.parent_id,
                    "location_hint": annotation.location_hint,
                    "is_resolved": annotation.is_resolved,
                    "body": annotation.body,
                },
            }
        )
    messages.success(request, "批注已更新。")
    return redirect(f"{reverse('material_detail', args=[annotation.material_id])}#annotations-section")


@login_required
@require_POST
def material_annotation_resolve(request, annotation_id):
    annotation = get_object_or_404(
        MaterialAnnotation.objects.select_related("material", "material__folder"),
        pk=annotation_id,
    )
    if not accessible_materials(request.user).filter(pk=annotation.material_id).exists():
        raise Http404
    is_json = _is_json_request(request)
    is_admin = is_unrestricted_staff(request.user)
    can_resolve = can_annotate_material(request.user, annotation.material) and (
        is_admin or annotation.author_id == request.user.id or can_edit_material(request.user, annotation.material)
    )
    if not can_resolve:
        if is_json:
            return JsonResponse({"ok": False, "error": "无权切换该批注的解决状态。"}, status=403)
        raise PermissionDenied("无权切换该批注的解决状态。")

    if "is_resolved" in request.POST:
        target_resolved = request.POST.get("is_resolved") in {"1", "true", "on", "yes"}
    else:
        target_resolved = not annotation.is_resolved

    annotation.is_resolved = target_resolved
    if target_resolved:
        annotation.resolved_by = request.user
        annotation.resolved_at = timezone.now()
    else:
        annotation.resolved_by = None
        annotation.resolved_at = None
    annotation.save(update_fields=["is_resolved", "resolved_by", "resolved_at", "updated_at"])
    call_audit_fn = _pkg_attr("_call_audit", _call_audit)
    audit_fn = _pkg_attr("_audit", _audit)
    call_audit_fn(
        audit_fn,
        request,
        "material.annotation.resolve",
        annotation.material,
        annotation_id=annotation.pk,
        is_resolved=annotation.is_resolved,
    )
    if is_json:
        return JsonResponse(
            {
                "ok": True,
                "annotation_id": annotation.pk,
                "is_resolved": annotation.is_resolved,
                "resolved_at": annotation.resolved_at.isoformat() if annotation.resolved_at else None,
            }
        )
    messages.success(request, "批注已标记为已解决。" if annotation.is_resolved else "批注已重新打开。")
    return redirect(f"{reverse('material_detail', args=[annotation.material_id])}#annotations-section")


@login_required
@require_POST
def material_annotation_delete(request, annotation_id):
    annotation = get_object_or_404(
        MaterialAnnotation.objects.select_related("material", "version").defer("version__extracted_text"),
        pk=annotation_id,
    )
    if not accessible_materials(request.user).filter(pk=annotation.material_id).exists():
        raise Http404
    is_json = _is_json_request(request)
    if not can_annotate_material(request.user, annotation.material) or not (
        is_unrestricted_staff(request.user) or annotation.author_id == request.user.id
    ):
        if is_json:
            return JsonResponse({"ok": False, "error": "只有批注作者或管理员可以删除该批注。"}, status=403)
        raise PermissionDenied("只有批注作者或管理员可以删除该批注。")

    ann_pk = annotation.pk
    ver_num = annotation.version_number
    material = annotation.material
    annotation.delete()
    call_audit_fn = _pkg_attr("_call_audit", _call_audit)
    audit_fn = _pkg_attr("_audit", _audit)
    call_audit_fn(
        audit_fn,
        request,
        "material.annotation.delete",
        material,
        annotation_id=ann_pk,
        version_number=ver_num,
    )
    if is_json:
        return JsonResponse({"ok": True, "deleted_id": ann_pk})
    messages.success(request, "批注已删除。")
    return redirect(f"{reverse('material_detail', args=[material.pk])}#annotations-section")


@login_required
@never_cache
def material_relation_search(request, material_id):
    accessible_qs = accessible_materials(request.user)
    material = get_object_or_404(accessible_qs.prefetch_related(None), pk=material_id)
    q = strip_nul(request.GET.get("q") or "").strip()[:120]
    if not (_is_json_request(request) or request.GET.get("format") == "json"):
        base_url = reverse("material_detail", args=[material.pk])
        return redirect(
            f"{base_url}?{urlencode({'rel_q': q})}#relations-section" if q else f"{base_url}#relations-section"
        )

    existing_ids = MaterialRelation.related_materials_for(material, accessible_qs).values("pk")
    candidates = (
        accessible_qs.exclude(pk=material.pk)
        .exclude(pk__in=existing_ids)
        .select_related(None)
        .select_related("current_version")
        .prefetch_related(None)
        .only("id", "title", "record_type", "current_version__extension", "current_version__original_name")
    )
    if q:
        candidates = candidates.filter(
            Q(title__icontains=q) | Q(current_version__original_name__icontains=q) | Q(tags__icontains=q)
        )
    results = [
        {
            "id": item.pk,
            "title": item.title,
            "record_type": item.get_record_type_display(),
            "extension": item.extension,
            "original_name": item.original_name,
        }
        for item in candidates.order_by("-updated_at", "-pk")[:20]
    ]
    return JsonResponse({"ok": True, "results": results})


@login_required
@require_POST
def material_relation_add(request, material_id):
    accessible_qs = accessible_materials(request.user)
    material = get_object_or_404(accessible_qs.prefetch_related(None), pk=material_id)
    is_json = _is_json_request(request)
    if is_restricted_security_role(request.user):
        if is_json:
            return JsonResponse({"ok": False, "error": "当前安全角色无权建立资料关联。"}, status=403)
        raise PermissionDenied("当前安全角色无权建立资料关联。")
    target_id = _parse_ascii_int(request.POST.get("target_material_id", ""))
    if target_id is None:
        if is_json:
            return JsonResponse({"ok": False, "error": "请选择有效的关联资料。"}, status=400)
        messages.error(request, "请选择有效的关联资料。")
        return redirect(f"{reverse('material_detail', args=[material.pk])}#relations-section")

    target = get_object_or_404(accessible_qs, pk=target_id)
    relation_type = strip_nul(request.POST.get("relation_type") or MaterialRelation.RelationType.RELATED).strip()
    if relation_type not in MaterialRelation.RelationType.values:
        relation_type = MaterialRelation.RelationType.RELATED

    try:
        relation, created = MaterialRelation.link(
            material,
            target,
            relation_type=relation_type,
            created_by=request.user,
        )
    except ValidationError as exc:
        err = "；".join(exc.messages)
        if is_json:
            return JsonResponse({"ok": False, "error": err}, status=400)
        messages.error(request, err)
        return redirect(f"{reverse('material_detail', args=[material.pk])}#relations-section")

    if created:
        call_audit_fn = _pkg_attr("_call_audit", _call_audit)
        audit_fn = _pkg_attr("_audit", _audit)
        call_audit_fn(
            audit_fn,
            request,
            "material.relation.create",
            material,
            relation_id=relation.pk,
            target_id=target.pk,
            relation_type=relation.relation_type,
        )
    if is_json:
        return JsonResponse(
            {
                "ok": True,
                "created": created,
                "relation": {
                    "id": relation.pk,
                    "relation_type": relation.relation_type,
                    "relation_label": relation.get_relation_type_display(),
                    "target_id": target.pk,
                    "target_title": target.title,
                    "target_url": reverse("material_detail", args=[target.pk]),
                    "target_extension": target.extension,
                },
            },
            status=201 if created else 200,
        )
    if created:
        messages.success(request, f"已建立与“{target.title}”的关联。")
    else:
        messages.info(request, f"与“{target.title}”的关联已存在。")
    return redirect(f"{reverse('material_detail', args=[material.pk])}#relations-section")


@login_required
@require_POST
def material_relation_delete(request, material_id, relation_id):
    accessible_qs = accessible_materials(request.user)
    material = get_object_or_404(accessible_qs.prefetch_related(None), pk=material_id)
    relation = get_object_or_404(MaterialRelation.objects.for_material(material), pk=relation_id)
    other_id = relation.to_material_id if relation.from_material_id == material.pk else relation.from_material_id
    if not accessible_qs.filter(pk=other_id).exists():
        raise Http404

    is_json = _is_json_request(request)
    if is_restricted_security_role(request.user) or not (
        is_unrestricted_staff(request.user)
        or relation.created_by_id == request.user.id
        or can_manage_material(request.user, material)
    ):
        if is_json:
            return JsonResponse({"ok": False, "error": "无权移除此资料关联。"}, status=403)
        raise PermissionDenied("无权移除此资料关联。")

    rel_pk = relation.pk
    relation.delete()
    call_audit_fn = _pkg_attr("_call_audit", _call_audit)
    audit_fn = _pkg_attr("_audit", _audit)
    call_audit_fn(
        audit_fn,
        request,
        "material.relation.delete",
        material,
        relation_id=rel_pk,
        target_id=other_id,
    )
    if is_json:
        return JsonResponse({"ok": True, "deleted_id": rel_pk})
    messages.success(request, "已移除资料关联。")
    return redirect(f"{reverse('material_detail', args=[material.pk])}#relations-section")


__all__ = [
    "material_annotation_create",
    "material_annotation_delete",
    "material_annotation_edit",
    "material_annotation_resolve",
    "material_relation_add",
    "material_relation_delete",
    "material_relation_search",
]
