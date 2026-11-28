import logging
import shutil

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db.models import Q, Sum
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
import requests

import library.views as views_pkg

from ..models import ArchiveGroup, Material, MaterialVersion, StoredFile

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
    if not settings.DEV_SYNC_FILE_PROCESSING:
        try:
            import redis
            from rq import Worker

            redis_url = settings.RQ_QUEUES["default"]["URL"]
            conn = redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
            redis_available = bool(conn.ping())
            rq_worker_count = len(Worker.all(connection=conn))
        except Exception:
            logger.warning("Redis/RQ status check failed", exc_info=True)
            redis_available = False
            rq_worker_count = 0

    failed_count = (
        MaterialVersion.objects.filter(
            status=MaterialVersion.Status.FAILED,
            material__deleted_at__isnull=True,
        )
        .filter(Q(material__folder__isnull=True) | Q(material__folder__deleted_at__isnull=True))
        .count()
    )

    pending_count = (
        MaterialVersion.objects.filter(
            status__in=[MaterialVersion.Status.PENDING, MaterialVersion.Status.PROCESSING],
            material__deleted_at__isnull=True,
        )
        .filter(Q(material__folder__isnull=True) | Q(material__folder__deleted_at__isnull=True))
        .count()
    )

    context = {
        "disk_total": usage.total,
        "disk_used": usage.used,
        "disk_free": usage.free,
        "disk_percent": round((usage.used / usage.total) * 100) if usage.total else 0,
        "stored_bytes": storage_bytes,
        "material_count": Material.objects.filter(deleted_at__isnull=True).count(),
        "version_count": MaterialVersion.objects.count(),
        "pending_count": pending_count,
        "failed_count": failed_count,
        "user_count": get_user_model().objects.filter(is_active=True).count(),
        "group_count": ArchiveGroup.objects.filter(is_active=True).count(),
        "search_enabled": search_enabled,
        "search_available": search_available,
        "queue_mode": queue_mode,
        "redis_available": redis_available,
        "rq_worker_count": rq_worker_count,
        "low_disk": usage.free < 2 * 1024 * 1024 * 1024,
    }
    return render(request, "library/system_status.html", context)
