from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count, Prefetch, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.cache import never_cache

from ...models import MaterialVersion, UploadBatch, UploadBatchItem
from ...permissions import can_manage_material, is_restricted_security_role, managed_group_id_set
from ...services.validation import strip_nul
from ._helpers import _ensure_batch_items_accessible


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


__all__ = [
    "my_upload_batches",
    "upload_batch_detail",
    "upload_batch_status",
]
