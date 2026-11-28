from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from ..forms import MaterialMetadataForm
from ..models import ArchiveGroup, Folder, Journal, Material, MaterialVersion, UploadBatchItem
from ..permissions import accessible_collections, accessible_materials, can_manage_material
from ..services import uploads as uploads_service
from ..services.uploads import rollback_blob_cleanup
from ..templatetags.library_extras import can_preview_version
from ._helpers import (
    _audit,
    _call_audit,
    _call_enqueue_index_versions,
    _call_enqueue_processing,
    _call_group_queryset,
    _compat,
    _group_queryset,
)
from .uploads import _ORIG_SAVE_PUBLICATION, _save_publication


def _can_retry_version(user, material, version, *, now=None):
    if not can_manage_material(user, material):
        return False
    if version.status == MaterialVersion.Status.FAILED:
        return True
    if version.status in {MaterialVersion.Status.PENDING, MaterialVersion.Status.PROCESSING}:
        if user.is_staff or user.is_superuser:
            return True
        now = now or timezone.now()
        return version.created_at <= now - timedelta(minutes=10)
    return False


_ORIG_CAN_RETRY_VERSION = _can_retry_version


@login_required
@require_POST
def retry_processing(request, material_id, version_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    if not can_manage_material(request.user, material):
        raise Http404
    with transaction.atomic():
        if material.folder_id:
            Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update()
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
        version = get_object_or_404(MaterialVersion.objects.select_for_update(), pk=version_id, material=locked)
        if not _compat("_can_retry_version", _can_retry_version, _ORIG_CAN_RETRY_VERSION, "library.views")(
            request.user, locked, version
        ):
            messages.info(request, "该版本不需要重新处理。")
        else:
            version.status = MaterialVersion.Status.PENDING
            version.error_message = ""
            version.save(update_fields=["status", "error_message"])
            if locked.current_version_id == version.pk:
                UploadBatchItem.objects.filter(material=locked).update(
                    status=MaterialVersion.Status.PENDING,
                    error_message="",
                )
            _call_audit(_audit, request, "material.processing.retry", locked, version=version.version_number)
            transaction.on_commit(lambda vid=version.pk: _call_enqueue_processing(vid))
            messages.success(request, "已重新提交文件处理任务。")
    return redirect("material_detail", material_id=material.pk)


@login_required
@never_cache
def material_detail(request, material_id):
    material = get_object_or_404(
        accessible_materials(request.user)
        .select_related("folder", "folder__group", "folder__parent", "category", "publication", "publication__journal")
        .prefetch_related("collections"),
        pk=material_id,
    )
    can_manage = can_manage_material(request.user, material)
    now = timezone.now()
    versions = list(material.versions.select_related("created_by").all())
    for version in versions:
        version.can_preview = can_preview_version(version)
        version.can_retry = _compat("_can_retry_version", _can_retry_version, _ORIG_CAN_RETRY_VERSION, "library.views")(
            request.user, material, version, now=now
        )
    return render(
        request,
        "library/detail.html",
        {
            "material": material,
            "versions": versions,
            "can_manage": can_manage,
            "can_preview": can_preview_version(material.current_version),
        },
    )


@login_required
def edit_material(request, material_id):
    material = get_object_or_404(
        accessible_materials(request.user).select_related("folder", "publication", "publication__journal"),
        pk=material_id,
    )
    if not can_manage_material(request.user, material):
        messages.error(request, "只有上传者或管理员可以编辑该资料。")
        return redirect("material_detail", material_id=material.pk)
    include_groups = True
    allowed_groups = (
        ArchiveGroup.objects.filter(is_active=True)
        if request.user.is_staff or request.user.is_superuser
        else _call_group_queryset(_group_queryset, request.user)
    )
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
    if request.method == "POST" and form.is_valid():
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
                    Material.objects.select_for_update()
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
                preserved_groups = list(locked.groups.exclude(pk__in=allowed_groups))
                preserved_collections = list(locked.collections.exclude(pk__in=allowed_collections))
                selected_groups = list(form.cleaned_data["groups"]) + preserved_groups
                selected_collections = list(form.cleaned_data["collections"]) + preserved_collections
                selected_group_ids = {group.pk for group in selected_groups}
                invalid_collection = any(
                    not collection.groups.filter(pk__in=selected_group_ids).exists()
                    for collection in selected_collections
                )
                if not selected_groups:
                    form.add_error("groups", "资料至少需要归属一个分组。")
                    raise ValidationError("groups")
                if locked.folder_id and locked.folder.group_id not in selected_group_ids:
                    form.add_error("groups", "所属目录的项目授权不可在此移除；请使用跨项目移动调整归档与授权。")
                    raise ValidationError("groups")
                if invalid_collection:
                    form.add_error("collections", "所选资料集合不属于资料的任一授权分组。")
                    raise ValidationError("collections")

                locked.title = form.cleaned_data["title"]
                locked.description = form.cleaned_data["description"]
                locked.category = form.cleaned_data["category"]
                locked.tags = form.cleaned_data["tags"]
                locked.record_type = form.cleaned_data["record_type"]
                locked.document_date = (
                    form.cleaned_data["document_date"] if locked.record_type == Material.RecordType.MATERIAL else None
                )
                locked.save(
                    update_fields=[
                        "title",
                        "description",
                        "category",
                        "tags",
                        "record_type",
                        "document_date",
                        "updated_at",
                    ]
                )
                locked.groups.set(selected_groups)
                locked.collections.set(selected_collections)
                if locked.record_type == Material.RecordType.PUBLICATION:
                    _compat(
                        "_save_publication",
                        _save_publication,
                        _ORIG_SAVE_PUBLICATION,
                        "library.views",
                        "library.views.uploads",
                    )(locked, form.cleaned_data)
                _call_audit(_audit, request, "material.update", locked)
                if locked.current_version_id:
                    transaction.on_commit(lambda vid=locked.current_version_id: _call_enqueue_index_versions([vid]))
            messages.success(request, "资料信息已更新。")
            return redirect("material_detail", material_id=material.pk)
        except ValidationError:
            pass
    journals_qs = (
        Journal.objects.filter(Q(is_active=True) | Q(pk=current_journal_id))
        if current_journal_id
        else Journal.objects.filter(is_active=True)
    )
    return render(
        request,
        "library/edit.html",
        {"form": form, "material": material, "include_groups": include_groups, "journals": journals_qs},
    )


@login_required
@require_POST
def replace_material(request, material_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    if not can_manage_material(request.user, material):
        messages.error(request, "只有上传者或管理员可以替换文件。")
        return redirect("material_detail", material_id=material.pk)
    uploaded = request.FILES.get("file")
    if not uploaded:
        messages.error(request, "请选择要替换的新文件。")
    elif uploaded.size > settings.MAX_UPLOAD_SIZE:
        messages.error(request, "单个文件不能超过 100 MB。")
    else:
        with rollback_blob_cleanup(), transaction.atomic():
            if material.folder_id:
                Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
            locked = (
                Material.objects.select_for_update()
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
            version = uploads_service.create_version(
                material=locked,
                uploaded_file=uploaded,
                user=request.user,
                version_number=(
                    locked.versions.order_by("-version_number").values_list("version_number", flat=True).first() or 0
                )
                + 1,
            )
            locked.current_version = version
            locked.save(update_fields=["current_version", "updated_at"])
            _call_audit(_audit, request, "material.replace", locked, version=version.version_number)
            transaction.on_commit(lambda version_id=version.pk: _call_enqueue_processing(version_id))
        messages.success(request, "已接收新版本，旧版本仍保留。")
    return redirect("material_detail", material_id=material.pk)


@login_required
@require_POST
def delete_material(request, material_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    if not can_manage_material(request.user, material):
        messages.error(request, "只有上传者或管理员可以移入回收站。")
        return redirect("home")
    with transaction.atomic():
        if material.folder_id:
            Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update()
            .select_related("folder")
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
        locked.deleted_at = timezone.now()
        locked.deleted_by = request.user
        locked.save(update_fields=["deleted_at", "deleted_by", "updated_at"])
        _call_audit(_audit, request, "material.delete", locked)
        if locked.current_version_id:
            transaction.on_commit(lambda vid=locked.current_version_id: _call_enqueue_index_versions([vid]))
    messages.success(request, "资料已移入回收站，管理员可随时恢复。")
    return redirect("home")


@login_required
@never_cache
def recycle_bin(request):
    if not (request.user.is_staff or request.user.is_superuser):
        raise Http404
    materials = accessible_materials(request.user, include_deleted=True).filter(deleted_at__isnull=False)
    folders = Folder.objects.filter(deleted_at__isnull=False).select_related("group", "parent")
    folders = [
        folder for folder in folders if not folder.parent or folder.parent.deletion_batch != folder.deletion_batch
    ]
    return render(request, "library/recycle_bin.html", {"materials": materials, "folders": folders})


@login_required
@require_POST
def restore_material(request, material_id):
    material = get_object_or_404(
        accessible_materials(request.user, include_deleted=True), pk=material_id, deleted_at__isnull=False
    )
    if not (request.user.is_staff or request.user.is_superuser or material.uploaded_by_id == request.user.id):
        raise Http404
    with transaction.atomic():
        if material.folder_id:
            Folder.objects.select_for_update().filter(pk=material.folder_id).first()
        locked = (
            Material.objects.select_for_update()
            .select_related("folder")
            .filter(pk=material.pk, deleted_at__isnull=False)
            .first()
        )
        if not locked or not accessible_materials(request.user, include_deleted=True).filter(pk=locked.pk).exists():
            raise Http404
        if not (request.user.is_staff or request.user.is_superuser or locked.uploaded_by_id == request.user.id):
            raise Http404
        if locked.folder and locked.folder.deleted_at:
            messages.error(request, "请先从回收站恢复所属文件夹。")
            return redirect("recycle_bin" if request.user.is_staff or request.user.is_superuser else "home")
        locked.deleted_at = None
        locked.deleted_by = None
        locked.save(update_fields=["deleted_at", "deleted_by", "updated_at"])
        _call_audit(_audit, request, "material.restore", locked)
        if locked.current_version_id:
            transaction.on_commit(lambda vid=locked.current_version_id: _call_enqueue_index_versions([vid]))
    messages.success(request, "资料已恢复。")
    return redirect("recycle_bin" if request.user.is_staff or request.user.is_superuser else "home")
