from datetime import timedelta
import logging
import shutil

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q, Sum
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
import requests

import library.views as views_pkg

from ..models import ArchiveGroup, Material, MaterialVersion, StoredFile
from ._helpers import _audit, _call_audit, _compat

logger = logging.getLogger(__name__)


def health(request):
    try:
        with views_pkg.connections["default"].cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:
        logger.exception("Database health check failed")
        return JsonResponse({"status": "error", "database": "unavailable"}, status=503)
    return JsonResponse({"status": "ok", "database": "ok"})


@login_required
@never_cache
def system_status(request):
    if not (request.user.is_staff or request.user.is_superuser):
        raise Http404

    root = settings.DATA_ROOT
    root.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(root)

    storage_bytes = StoredFile.objects.aggregate(total=Sum("file_size"))["total"] or 0
    search_enabled = settings.MEILI_ENABLED
    if search_enabled:
        try:
            response = requests.get(f"{settings.MEILI_URL}/health", timeout=2)
            search_available = response.ok
        except requests.RequestException:
            search_available = False
    else:
        search_available = False

    queue_mode = "sync" if settings.DEV_SYNC_FILE_PROCESSING else "async"
    redis_available = False
    rq_worker_count = 0
    rq_queue_depth = 0
    if not settings.DEV_SYNC_FILE_PROCESSING:
        try:
            import redis
            from rq import Queue, Worker

            redis_url = settings.RQ_QUEUES["default"]["URL"]
            conn = redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
            redis_available = bool(conn.ping())
            rq_worker_count = len(Worker.all(connection=conn))
            try:
                depth = Queue("default", connection=conn).count
                rq_queue_depth = depth if isinstance(depth, int) else 0
            except Exception:
                rq_queue_depth = 0
        except Exception:
            logger.warning("Redis/RQ status check failed", exc_info=True)
            redis_available = False
            rq_worker_count = 0

    visible_version_q = Q(material__deleted_at__isnull=True) & (
        Q(material__folder__isnull=True) | Q(material__folder__deleted_at__isnull=True)
    )
    stale_cutoff = timezone.now() - timedelta(minutes=getattr(settings, "STALE_PROCESSING_MINUTES", 15))
    version_stats = MaterialVersion.objects.aggregate(
        version_count=Count("pk"),
        failed_count=Count("pk", filter=visible_version_q & Q(status=MaterialVersion.Status.FAILED)),
        pending_count=Count(
            "pk",
            filter=visible_version_q
            & Q(status__in=[MaterialVersion.Status.PENDING, MaterialVersion.Status.PROCESSING]),
        ),
        stale_processing_count=Count(
            "pk",
            filter=visible_version_q & Q(status=MaterialVersion.Status.PROCESSING, updated_at__lte=stale_cutoff),
        ),
    )
    failed_count = version_stats["failed_count"] or 0
    pending_count = version_stats["pending_count"] or 0
    stale_processing_count = version_stats["stale_processing_count"] or 0
    failed_versions = (
        list(
            MaterialVersion.objects.filter(visible_version_q, status=MaterialVersion.Status.FAILED)
            .select_related("material")
            .defer("extracted_text")
            .order_by("-created_at")[:15]
        )
        if failed_count > 0
        else []
    )

    context = {
        "disk_total": usage.total,
        "disk_used": usage.used,
        "disk_free": usage.free,
        "disk_percent": round((usage.used / usage.total) * 100) if usage.total else 0,
        "stored_bytes": storage_bytes,
        "material_count": Material.objects.filter(deleted_at__isnull=True).count(),
        "version_count": version_stats["version_count"] or 0,
        "pending_count": pending_count,
        "failed_count": failed_count,
        "stale_processing_count": stale_processing_count,
        "failed_versions": failed_versions,
        "user_count": get_user_model().objects.filter(is_active=True).count(),
        "group_count": ArchiveGroup.objects.filter(is_active=True).count(),
        "search_enabled": search_enabled,
        "search_available": search_available,
        "queue_mode": queue_mode,
        "redis_available": redis_available,
        "rq_worker_count": rq_worker_count,
        "rq_queue_depth": rq_queue_depth,
        "low_disk": usage.free < 2 * 1024 * 1024 * 1024,
    }
    return render(request, "library/system_status.html", context)


@login_required
@require_POST
def recover_stale_tasks(request):
    if not (request.user.is_staff or request.user.is_superuser):
        raise Http404
    from ..services import tasks as tasks_service

    recover_fn = _compat(
        "recover_stale_processing_versions",
        tasks_service.recover_stale_processing_versions,
        tasks_service._ORIG_RECOVER_STALE_PROCESSING_VERSIONS,
        "library.tasks",
    )
    recovered = recover_fn()
    _call_audit(_audit, request, "system.tasks.recover_stale", recovered=recovered)
    if recovered:
        messages.success(request, f"已自动释放 {recovered} 个超时僵尸任务，可在下方或资料详情页重试。")
    else:
        messages.info(request, "当前没有超时的僵尸处理任务。")
    return redirect("system_status")
