from functools import wraps
import logging

from django.conf import settings
from django.http import Http404
from django.shortcuts import redirect

from ..models import AuditLog, Material, MaterialVersion, UploadBatchItem
from ..permissions import accessible_groups, accessible_materials
from ..services.validation import parse_ascii_int as _parse_ascii_int

logger = logging.getLogger(__name__)


def _audit(request, action, obj=None, **details):
    AuditLog.objects.create(
        actor=request.user if request.user.is_authenticated else None,
        action=action,
        object_type=obj.__class__.__name__ if obj else "",
        object_id=str(obj.pk) if obj else "",
        details=details,
    )


def audit(user, action, obj, **details):
    AuditLog.objects.create(
        actor=user,
        action=action,
        object_type=obj.__class__.__name__,
        object_id=str(obj.pk),
        details=details,
    )


def _group_queryset(user):
    return accessible_groups(user).order_by("name")


def _enqueue_processing(version_id):
    if settings.DEV_SYNC_FILE_PROCESSING:
        from ..services.tasks import process_version

        try:
            process_version(version_id)
        except Exception:
            logger.exception("Could not process material version %s synchronously", version_id)
            version = MaterialVersion.objects.get(pk=version_id)
            version.status = MaterialVersion.Status.FAILED
            version.error_message = "本地文件处理失败；原件已保存，可重试。"
            version.save(update_fields=["status", "error_message"])
            UploadBatchItem.objects.filter(material=version.material).update(
                status=version.status, error_message=version.error_message
            )
        return
    from django_rq import enqueue

    try:
        enqueue("library.tasks.process_version", version_id, job_timeout=600)
    except Exception:
        logger.exception("Could not enqueue material processing job %s", version_id)
        version = MaterialVersion.objects.get(pk=version_id)
        version.status = MaterialVersion.Status.FAILED
        version.error_message = "后台处理服务暂不可用；原文件已保存，可稍后重试。"
        version.save(update_fields=["status", "error_message"])
        if hasattr(version.material, "batch_item"):
            UploadBatchItem.objects.filter(material=version.material).update(
                status=version.status, error_message=version.error_message
            )
        from ..services.search import index_version

        index_version(version)


def staff_view(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("login")
        if not (request.user.is_staff or request.user.is_superuser):
            raise Http404
        return view(request, *args, **kwargs)

    return wrapped


def collection_manager_view(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("login")
        return view(request, *args, **kwargs)

    return wrapped


def selected_materials(request):
    raw_ids = request.POST.getlist("materials")
    parsed_ids = [_parse_ascii_int(value) for value in raw_ids]
    if not raw_ids or len(raw_ids) > 200 or any(value is None for value in parsed_ids):
        return None
    ids = set(parsed_ids)
    materials = list(
        accessible_materials(request.user)
        .filter(pk__in=ids)
        .select_related("category", "publication")
        .prefetch_related("collections")
    )
    if len(materials) != len(ids):
        raise Http404
    return materials


__all__ = [
    "Material",
    "_audit",
    "_enqueue_processing",
    "_group_queryset",
    "audit",
    "collection_manager_view",
    "selected_materials",
    "staff_view",
]
