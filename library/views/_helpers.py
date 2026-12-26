from functools import wraps
import logging
import sys

from django.conf import settings
from django.http import Http404
from django.shortcuts import redirect

from ..models import AuditLog, Material, MaterialVersion, UploadBatchItem
from ..permissions import accessible_groups, accessible_materials, is_auditor
from ..services.audit import scrub_sensitive_audit_value
from ..services.validation import parse_ascii_int as _parse_ascii_int

logger = logging.getLogger(__name__)


def _audit(request, action, obj=None, **details):
    AuditLog.objects.create(
        actor=request.user if request.user.is_authenticated else None,
        action=action,
        object_type=obj.__class__.__name__ if obj else "",
        object_id=str(obj.pk) if obj else "",
        details=scrub_sensitive_audit_value(details),
    )


def audit(user, action, obj, **details):
    AuditLog.objects.create(
        actor=user,
        action=action,
        object_type=obj.__class__.__name__,
        object_id=str(obj.pk),
        details=scrub_sensitive_audit_value(details),
    )


def _group_queryset(user):
    return accessible_groups(user).order_by("name")


def _compat(name, local_obj, orig_obj, *mod_names):
    if local_obj is not orig_obj:
        return local_obj
    for mod_name in mod_names:
        mod = sys.modules.get(mod_name)
        if mod is not None:
            mod_obj = getattr(mod, name, orig_obj)
            if mod_obj is not orig_obj:
                return mod_obj
    return orig_obj


def _rq_queue_depth(*, max_depth: int | None = None):
    effective_max = getattr(settings, "RQ_MAX_QUEUE_DEPTH", 500) if max_depth is None else max_depth
    if effective_max <= 0:
        return None
    try:
        from django_rq import get_queue

        rq_queues = getattr(settings, "RQ_QUEUES", {}) or {}
        queue_names = ("default", "ocr") if isinstance(rq_queues, dict) and "ocr" in rq_queues else ("default",)
        total = 0
        for qname in queue_names:
            depth = get_queue(qname).count
            if not isinstance(depth, int):
                return None
            total += depth
        return total
    except Exception:
        return None


def _version_token(dt):
    return str(int(dt.timestamp() * 1_000_000)) if dt else ""


def _enqueue_processing(version_id, *, force=False, force_ocr=False):
    if settings.DEV_SYNC_FILE_PROCESSING:
        from ..services import tasks as tasks_service

        process_fn = _compat(
            "process_version",
            tasks_service.process_version,
            tasks_service._ORIG_PROCESS_VERSION,
            "library.tasks",
        )
        try:
            if force or force_ocr:
                process_fn(version_id, force=bool(force), force_ocr=bool(force_ocr))
            else:
                process_fn(version_id)
        except Exception:
            logger.exception("Could not process material version %s synchronously", version_id)
            version = MaterialVersion.objects.defer("extracted_text").get(pk=version_id)
            version.status = MaterialVersion.Status.FAILED
            version.error_message = "本地文件处理失败；原件已保存，可重试。"
            version.save(update_fields=["status", "error_message", "updated_at"])
            UploadBatchItem.objects.filter(
                material_id=version.material_id,
                material__current_version_id=version.pk,
            ).update(status=version.status, error_message=version.error_message)
        return
    import django_rq

    max_depth = getattr(settings, "RQ_MAX_QUEUE_DEPTH", 500)
    depth = _compat(
        "_rq_queue_depth", _rq_queue_depth, _ORIG_RQ_QUEUE_DEPTH, "library.views", "library.views._helpers"
    )()
    if max_depth > 0 and depth is not None and depth >= max_depth:
        logger.warning(
            "rq.backpressure.rejected version_id=%s queue_depth=%s max_depth=%s",
            version_id,
            depth,
            max_depth,
        )
        version = MaterialVersion.objects.defer("extracted_text").get(pk=version_id)
        version.status = MaterialVersion.Status.FAILED
        version.error_message = "后台处理队列繁忙；原文件已保存，请稍后点击重试。"
        version.save(update_fields=["status", "error_message", "updated_at"])
        if hasattr(version.material, "batch_item"):
            UploadBatchItem.objects.filter(
                material_id=version.material_id,
                material__current_version_id=version.pk,
            ).update(status=version.status, error_message=version.error_message)
        from ..services import search as search_service

        index_fn = _compat(
            "index_version",
            search_service.index_version,
            search_service._ORIG_INDEX_VERSION,
            "library.search",
            "library.tasks",
            "library.services.tasks",
        )
        index_fn(version)
        return

    try:
        from ..services.ocr import OCR_IMAGE_EXTENSIONS
        from ..services.tasks import build_rq_retry

        rq_queues = getattr(settings, "RQ_QUEUES", {}) or {}
        target_queue = "default"
        if isinstance(rq_queues, dict) and "ocr" in rq_queues:
            if force_ocr:
                target_queue = "ocr"
            else:
                ext = (
                    MaterialVersion.objects.filter(pk=version_id).values_list("extension", flat=True).first() or ""
                ).lower()
                if ext == ".pdf" or ext in OCR_IMAGE_EXTENSIONS:
                    target_queue = "ocr"

        retry_cfg = build_rq_retry()
        job_timeout = getattr(settings, "RQ_PROCESS_TIMEOUT", 600)
        enqueue_kwargs = {"job_timeout": job_timeout, "retry": retry_cfg}
        if force or force_ocr:
            enqueue_kwargs["force"] = bool(force)
            enqueue_kwargs["force_ocr"] = bool(force_ocr)
        if target_queue == "ocr":
            django_rq.get_queue("ocr").enqueue(
                "library.tasks.process_version",
                version_id,
                **enqueue_kwargs,
            )
        else:
            django_rq.enqueue(
                "library.tasks.process_version",
                version_id,
                **enqueue_kwargs,
            )
    except Exception:
        logger.exception("Could not enqueue material processing job %s", version_id)
        version = MaterialVersion.objects.defer("extracted_text").get(pk=version_id)
        version.status = MaterialVersion.Status.FAILED
        version.error_message = "后台处理服务暂不可用；原文件已保存，可稍后重试。"
        version.save(update_fields=["status", "error_message", "updated_at"])
        if hasattr(version.material, "batch_item"):
            UploadBatchItem.objects.filter(
                material_id=version.material_id,
                material__current_version_id=version.pk,
            ).update(status=version.status, error_message=version.error_message)
        from ..services import search as search_service

        index_fn = _compat(
            "index_version",
            search_service.index_version,
            search_service._ORIG_INDEX_VERSION,
            "library.search",
            "library.tasks",
            "library.services.tasks",
        )
        index_fn(version)


def staff_view(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("login")
        if not (request.user.is_staff or request.user.is_superuser):
            raise Http404
        if is_auditor(request.user):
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
        .select_related("category", "publication", "folder__group")
        .prefetch_related("collections", "groups")
    )
    if len(materials) != len(ids):
        raise Http404
    return materials


_ORIG_AUDIT = _audit
_ORIG_PUBLIC_AUDIT = audit
_ORIG_GROUP_QUERYSET = _group_queryset
_ORIG_ENQUEUE_PROCESSING = _enqueue_processing
_ORIG_SELECTED_MATERIALS = selected_materials
_ORIG_RQ_QUEUE_DEPTH = _rq_queue_depth


def _call_audit(local_fn, request, action, obj=None, **details):
    return _compat("_audit", local_fn, _ORIG_AUDIT, "library.views", "library.views._helpers")(
        request, action, obj, **details
    )


def _call_public_audit(local_fn, user, action, obj, **details):
    return _compat("audit", local_fn, _ORIG_PUBLIC_AUDIT, "library.views", "library.views._helpers")(
        user, action, obj, **details
    )


def _call_group_queryset(local_fn, user):
    return _compat("_group_queryset", local_fn, _ORIG_GROUP_QUERYSET, "library.views", "library.views._helpers")(user)


def _call_selected_materials(local_fn, request):
    return _compat("selected_materials", local_fn, _ORIG_SELECTED_MATERIALS, "library.views", "library.views._helpers")(
        request
    )


def _call_enqueue_processing(version_id, *, force=False, force_ocr=False):
    fn = _compat(
        "_enqueue_processing",
        _enqueue_processing,
        _ORIG_ENQUEUE_PROCESSING,
        "library.views",
        "library.views._helpers",
    )
    if force or force_ocr:
        return fn(version_id, force=bool(force), force_ocr=bool(force_ocr))
    return fn(version_id)


def _call_save_publication(material, values):
    from . import uploads as upload_views

    return _compat(
        "_save_publication",
        upload_views._save_publication,
        upload_views._ORIG_SAVE_PUBLICATION,
        "library.views",
        "library.views.uploads",
        "library.api.views_write",
    )(material, values)


def _call_enqueue_index_versions(version_ids):
    from ..services import search as search_service

    return _compat(
        "enqueue_index_versions",
        search_service.enqueue_index_versions,
        search_service._ORIG_ENQUEUE_INDEX_VERSIONS,
        "library.views",
        "library.search",
        "library.services.search",
    )(version_ids)


def _call_enqueue_index_materials(material_ids, *, version_ids=None):
    from ..services import search as search_service

    mids = list(dict.fromkeys(int(mid) for mid in material_ids if mid and int(mid) > 0))
    if not mids:
        return None
    resolved_mat = _compat(
        "enqueue_index_materials",
        search_service._ORIG_ENQUEUE_INDEX_MATERIALS,
        search_service._ORIG_ENQUEUE_INDEX_MATERIALS,
        "library.views",
        "library.search",
        "library.services.search",
    )
    if resolved_mat is not search_service._ORIG_ENQUEUE_INDEX_MATERIALS:
        return resolved_mat(mids)

    resolved_ver = _compat(
        "enqueue_index_versions",
        search_service._ORIG_ENQUEUE_INDEX_VERSIONS,
        search_service._ORIG_ENQUEUE_INDEX_VERSIONS,
        "library.views",
        "library.search",
        "library.services.search",
    )
    if resolved_ver is not search_service._ORIG_ENQUEUE_INDEX_VERSIONS:
        if version_ids is not None:
            vids = list(dict.fromkeys(int(vid) for vid in version_ids if vid))
        else:
            vids = list(
                Material.objects.filter(pk__in=mids, current_version_id__isnull=False).values_list(
                    "current_version_id", flat=True
                )
            )
        if vids:
            return resolved_ver(vids)
        return None

    return search_service._ORIG_ENQUEUE_INDEX_MATERIALS(mids)


def _call_delete_index_materials(material_ids):
    from ..services import search as search_service

    mids = list(dict.fromkeys(int(mid) for mid in material_ids if mid and int(mid) > 0))
    if not mids or not settings.MEILI_ENABLED:
        return None
    resolved_del = _compat(
        "delete_materials_from_index",
        search_service._ORIG_DELETE_MATERIALS_FROM_INDEX,
        search_service._ORIG_DELETE_MATERIALS_FROM_INDEX,
        "library.views",
        "library.search",
        "library.services.search",
    )
    if settings.DEV_SYNC_FILE_PROCESSING or resolved_del is not search_service._ORIG_DELETE_MATERIALS_FROM_INDEX:
        return resolved_del(mids)
    import django_rq

    from ..services.tasks import build_rq_retry

    use_search_queue = "search" in getattr(settings, "RQ_QUEUES", {})
    for i in range(0, len(mids), 200):
        chunk = mids[i : i + 200]
        try:
            retry_cfg = build_rq_retry()
            if use_search_queue:
                django_rq.get_queue("search").enqueue(
                    "library.tasks.delete_materials_from_index_task", chunk, job_timeout=300, retry=retry_cfg
                )
            else:
                django_rq.enqueue(
                    "library.tasks.delete_materials_from_index_task", chunk, job_timeout=300, retry=retry_cfg
                )
        except Exception:
            logger.warning("Could not enqueue batch search deletion; falling back to sync", exc_info=True)
            resolved_del(chunk)
    return None


def _call_search_materials(*args, **kwargs):
    from ..services import search as search_service

    return _compat(
        "search_materials",
        search_service._ORIG_SEARCH_MATERIALS,
        search_service._ORIG_SEARCH_MATERIALS,
        "library.views",
        "library.search",
        "library.services.search",
    )(*args, **kwargs)


def _is_search_materials_patched():
    from ..services import search as search_service

    resolved = _compat(
        "search_materials",
        search_service._ORIG_SEARCH_MATERIALS,
        search_service._ORIG_SEARCH_MATERIALS,
        "library.views",
        "library.search",
        "library.services.search",
    )
    return resolved is not search_service._ORIG_SEARCH_MATERIALS


__all__ = [
    "Material",
    "_audit",
    "_enqueue_processing",
    "_group_queryset",
    "_rq_queue_depth",
    "_version_token",
    "audit",
    "collection_manager_view",
    "selected_materials",
    "staff_view",
]
