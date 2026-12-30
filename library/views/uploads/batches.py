from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count, Exists, OuterRef, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.cache import never_cache

from ...models import MaterialTextChunk, MaterialVersion, UploadBatch
from ...permissions import can_write_folder, is_unrestricted_staff, manageable_material_ids
from ...services.folders import build_folder_path_map
from ...services.validation import strip_nul
from ._helpers import _ensure_batch_items_accessible


def _batch_items(user, batch_id, *, show_index=False):
    """Resolve current versions and allowed actions identically on refresh and on initial load."""
    batch = get_object_or_404(UploadBatch, pk=batch_id)
    is_admin = is_unrestricted_staff(user)
    if not (is_admin or batch.created_by_id == user.pk):
        raise Http404
    query = (
        batch.items.select_related("material__folder__group", "material__current_version")
        .defer("material__current_version__extracted_text")
        .prefetch_related("material__groups")
    )
    if show_index:
        query = query.annotate(
            has_chunks=Exists(MaterialTextChunk.objects.filter(version_id=OuterRef("material__current_version_id")))
        )
    items = list(query)
    if not is_admin:
        _ensure_batch_items_accessible(user, items)
    failed = []
    for item in items:
        if item.material_id and item.material.current_version_id:
            version = item.material.current_version
            item.status = version.status
            item.error_message = version.error_message
            if version.status == MaterialVersion.Status.FAILED and not item.material.deleted_at:
                failed.append(item.material)
    retry_ids = manageable_material_ids(user, failed)
    for item in items:
        item.can_retry = item.material_id in retry_ids
        item.status_label = (
            "入库失败"
            if item.status == MaterialVersion.Status.FAILED and not item.material_id
            else item.get_status_display()
        )
    return batch, items


@login_required
@never_cache
def upload_batch_detail(request, batch_id):
    batch, all_items = _batch_items(request.user, batch_id, show_index=True)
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
    # A batch can span multiple directories. Never pick an arbitrary first item's folder.
    folders = {
        item.material.folder_id: item.material.folder
        for item in all_items
        if item.material_id and not item.material.deleted_at
    }
    target = next(iter(folders.values())) if len(folders) == 1 else None
    reupload_url = reverse("upload")
    if target and not target.deleted_at and target.group.is_active and can_write_folder(request.user, target):
        reupload_url += f"?folder={target.pk}"
    paths = build_folder_path_map(
        pk for pk, folder in folders.items() if folder and not folder.deleted_at and folder.group.is_active
    )
    for item in filtered_items:
        if item.material_id and not item.material.deleted_at:
            item.visible_path = paths.get(item.material.folder_id, "")
            item.public = any(group.is_active and group.is_public for group in item.material.groups.all())
    missing_count = sum(
        1 for item in all_items if item.status == MaterialVersion.Status.FAILED and not item.material_id
    )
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
            "missing_count": missing_count,
        },
    )


@login_required
def upload_batch_status(request, batch_id):
    batch, items = _batch_items(request.user, batch_id)
    ready_count = 0
    pending_count = 0
    failed_count = 0
    serialized_items = []
    for item in items:
        ver = item.material.current_version if item.material_id and item.material.current_version_id else None
        if item.status == MaterialVersion.Status.READY:
            ready_count += 1
        elif item.status == MaterialVersion.Status.FAILED:
            failed_count += 1
        else:
            pending_count += 1
        serialized_items.append(
            {
                "id": item.pk,
                "material_id": item.material_id,
                "original_name": item.original_name,
                "status": item.status,
                "status_label": item.status_label,
                "error_message": item.error_message or "",
                "can_retry": item.can_retry,
                "retry_url": reverse("retry_processing", args=[item.material_id, ver.pk]) if item.can_retry else "",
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
