from datetime import timedelta
import logging
from pathlib import Path
import shutil
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user, get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.db import connection
from django.db.models import Count, Q, Sum
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.template import loader
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST
import requests

import library.views as views_pkg

from ..models import ArchiveGroup, Material, MaterialVersion, StoredFile
from ..services.storage_governance import estimate_orphan_storage, orphan_storage_cache_key
from ._helpers import _audit, _call_audit, _compat, staff_view

logger = logging.getLogger(__name__)

_FAVICON_PATH = Path(__file__).resolve().parents[1] / "static" / "library" / "icons" / "favicon.ico"
_FAVICON_BYTES = None


@require_GET
def favicon_ico(request):
    """Serve self-hosted favicon.ico directly without hitting the database or auth redirects."""
    global _FAVICON_BYTES
    if _FAVICON_BYTES is None:
        try:
            _FAVICON_BYTES = _FAVICON_PATH.read_bytes()
        except OSError as exc:
            raise Http404 from exc
    response = HttpResponse(_FAVICON_BYTES, content_type="image/x-icon")
    response["Cache-Control"] = "public, max-age=604800"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def health(request):
    try:
        with views_pkg.connections["default"].cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:
        logger.exception("Database health check failed")
        return JsonResponse({"status": "error", "database": "unavailable"}, status=503)
    return JsonResponse({"status": "ok", "database": "ok"})


def server_error(request):
    """Zero-DB, zero-StaticFilesManifest 500 handler passing request CSP nonce."""
    template = loader.get_template("500.html")
    body = template.render({"csp_nonce": getattr(request, "csp_nonce", "")})
    return HttpResponse(body, status=500, content_type="text/html; charset=utf-8")


@never_cache
def csrf_failure(request, reason=""):
    """Render CSP-compliant 403 page without inline styles or internal reason leakage."""
    if not hasattr(request, "user"):
        try:
            request.user = get_user(request)
        except Exception:
            request.user = AnonymousUser()
    return render(request, "403.html", {"is_csrf_failure": True}, status=403)


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def system_status(request):
    if not (request.user.is_staff or request.user.is_superuser):
        raise Http404

    orphan_cache_key = orphan_storage_cache_key()
    use_orphan_cache = not getattr(settings, "TESTING", False)

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action == "refresh_storage":
            orphan_stats = estimate_orphan_storage(grace_hours=None)
            if use_orphan_cache:
                try:
                    cache.set(orphan_cache_key, orphan_stats, timeout=300)
                except Exception:
                    pass
            _call_audit(_audit, request, "system.storage.refresh")
            messages.success(request, "已重新扫描并刷新孤儿存储统计。")
        return redirect("system_status")

    from ..services import search as search_service

    root = settings.DATA_ROOT
    root.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(root)

    storage_bytes = StoredFile.objects.aggregate(total=Sum("file_size"))["total"] or 0
    search_enabled = settings.MEILI_ENABLED
    if search_enabled:
        try:
            response = search_service._meili_request("get", requests, f"{settings.MEILI_URL}/health", timeout=2)
            search_available = bool(getattr(response, "ok", False))
        except requests.RequestException:
            search_available = False
    else:
        search_available = False

    queue_mode = "sync" if settings.DEV_SYNC_FILE_PROCESSING else "async"
    redis_available = False
    rq_worker_count = 0
    rq_queue_depth = 0
    rq_search_queue_depth = 0
    rq_failed_job_count = 0
    if not settings.DEV_SYNC_FILE_PROCESSING:
        conn = None
        try:
            import redis
            from rq import Queue, Worker

            redis_url = (settings.RQ_QUEUES["default"]["URL"] or "").strip()
            parsed_redis = urlsplit(redis_url) if redis_url else None
            if parsed_redis is None or not parsed_redis.hostname or parsed_redis.port == 0:
                redis_url = ""
            if redis_url:
                conn = redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
                redis_available = bool(conn.ping())
                rq_worker_count = len(Worker.all(connection=conn))
                try:
                    depth = Queue("default", connection=conn).count
                    rq_queue_depth = depth if isinstance(depth, int) else 0
                except Exception:
                    rq_queue_depth = 0
                try:
                    search_depth = Queue("search", connection=conn).count
                    rq_search_queue_depth = search_depth if isinstance(search_depth, int) else 0
                except Exception:
                    rq_search_queue_depth = 0
                try:
                    from rq.registry import FailedJobRegistry

                    default_failed = FailedJobRegistry("default", connection=conn).count
                    search_failed = FailedJobRegistry("search", connection=conn).count
                    rq_failed_job_count = (default_failed if isinstance(default_failed, int) else 0) + (
                        search_failed if isinstance(search_failed, int) else 0
                    )
                except Exception:
                    rq_failed_job_count = 0
        except Exception:
            logger.warning("Redis/RQ status check failed", exc_info=True)
            redis_available = False
            rq_worker_count = 0
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    visible_version_q = Q(material__deleted_at__isnull=True) & (
        Q(material__folder__isnull=True) | Q(material__folder__deleted_at__isnull=True)
    )
    active_indexable_count = (
        Material.objects.filter(deleted_at__isnull=True)
        .filter(Q(folder__isnull=True) | Q(folder__deleted_at__isnull=True))
        .count()
    )

    meili_stats_available = False
    meili_index_exists = False
    meili_total_docs = None
    meili_doc_count = None
    meili_is_indexing = False
    index_drift = None
    index_drift_abs = None
    if search_available:
        get_stats_fn = _compat(
            "get_index_stats",
            search_service.get_index_stats,
            search_service._ORIG_GET_INDEX_STATS,
            "library.search",
            "library.services.search",
        )
        meili_stats = get_stats_fn()
        meili_stats_available = bool(meili_stats.get("stats_available"))
        meili_index_exists = bool(meili_stats.get("index_exists"))
        meili_total_docs = meili_stats.get("number_of_documents")
        active_docs = meili_stats.get("active_documents")
        meili_doc_count = active_docs if active_docs is not None else meili_total_docs
        meili_is_indexing = bool(meili_stats.get("is_indexing"))
        if meili_doc_count is not None:
            index_drift = meili_doc_count - active_indexable_count
            index_drift_abs = abs(index_drift)

    orphan_stats = None
    if use_orphan_cache:
        try:
            orphan_stats = cache.get(orphan_cache_key)
        except Exception:
            orphan_stats = None
    if orphan_stats is None:
        orphan_stats = estimate_orphan_storage(grace_hours=None)
        if use_orphan_cache:
            try:
                cache.set(orphan_cache_key, orphan_stats, timeout=300)
            except Exception:
                pass
    orphan_stored_file_count = orphan_stats.get("orphan_stored_file_count", 0)
    orphan_stored_file_bytes = orphan_stats.get("orphan_stored_file_bytes", 0)
    orphan_preview_count = orphan_stats.get("orphan_preview_count", 0)
    orphan_preview_bytes = orphan_stats.get("orphan_preview_bytes", 0)
    untracked_object_count = orphan_stats.get("untracked_object_count", 0)
    untracked_object_bytes = orphan_stats.get("untracked_object_bytes", 0)
    orphan_original_count = orphan_stats.get("orphan_original_count", 0)
    orphan_original_bytes = orphan_stats.get("orphan_original_bytes", 0)
    orphan_thumbnail_count = orphan_stats.get("orphan_thumbnail_count", 0)
    orphan_thumbnail_bytes = orphan_stats.get("orphan_thumbnail_bytes", 0)
    orphan_file_count = orphan_stats.get("orphan_file_count", 0)
    orphan_reclaimable_bytes = orphan_stats.get("orphan_reclaimable_bytes", 0)
    referenced_bytes = max(0, storage_bytes - orphan_stored_file_bytes)

    q = connection.ops.quote_name
    mv_table = q(MaterialVersion._meta.db_table)
    sf_table = q(StoredFile._meta.db_table)
    m2m_table = q(Material.groups.through._meta.db_table)
    group_bytes_sql = (
        f"SELECT sub.ag_id, COALESCE(SUM(sub.file_size), 0) "
        f"FROM ("
        f"SELECT DISTINCT m2m.{q('archivegroup_id')} AS ag_id, "
        f"mv.{q('stored_file_id')} AS stored_file_id, "
        f"sf.{q('file_size')} AS file_size "
        f"FROM {mv_table} mv "
        f"INNER JOIN {sf_table} sf ON sf.{q('id')} = mv.{q('stored_file_id')} "
        f"INNER JOIN {m2m_table} m2m ON m2m.{q('material_id')} = mv.{q('material_id')} "
        f"WHERE mv.{q('stored_file_id')} IS NOT NULL"
        f") sub "
        f"GROUP BY sub.ag_id"
    )
    group_bytes_map: dict[int, int] = {}
    with connection.cursor() as cursor:
        cursor.execute(group_bytes_sql)
        for group_id, total_bytes in cursor.fetchall():
            if group_id is not None:
                group_bytes_map[int(group_id)] = int(total_bytes or 0)

    group_storage_rows = []
    for group in ArchiveGroup.objects.annotate(
        material_count=Count("materials", filter=Q(materials__deleted_at__isnull=True), distinct=True)
    ).order_by("name"):
        group_bytes = group_bytes_map.get(group.pk, 0)
        if not group.is_active and group_bytes <= 0:
            continue
        share_percent = round((group_bytes * 100) / storage_bytes, 1) if storage_bytes > 0 else 0.0
        group_storage_rows.append(
            {
                "group": group,
                "name": group.name,
                "is_public": group.is_public,
                "is_active": group.is_active,
                "material_count": group.material_count,
                "bytes": group_bytes,
                "share_percent": share_percent,
            }
        )
    group_storage_rows.sort(key=lambda row: (-row["bytes"], row["name"]))
    storage_progress_max = max([storage_bytes, *(row["bytes"] for row in group_storage_rows), 1])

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
        "referenced_bytes": referenced_bytes,
        "orphan_file_count": orphan_file_count,
        "orphan_reclaimable_bytes": orphan_reclaimable_bytes,
        "orphan_stored_file_count": orphan_stored_file_count,
        "orphan_stored_file_bytes": orphan_stored_file_bytes,
        "orphan_preview_count": orphan_preview_count,
        "orphan_preview_bytes": orphan_preview_bytes,
        "untracked_object_count": untracked_object_count,
        "untracked_object_bytes": untracked_object_bytes,
        "orphan_original_count": orphan_original_count,
        "orphan_original_bytes": orphan_original_bytes,
        "orphan_thumbnail_count": orphan_thumbnail_count,
        "orphan_thumbnail_bytes": orphan_thumbnail_bytes,
        "group_storage_rows": group_storage_rows,
        "storage_progress_max": storage_progress_max,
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
        "active_indexable_count": active_indexable_count,
        "meili_stats_available": meili_stats_available,
        "meili_index_exists": meili_index_exists,
        "meili_total_docs": meili_total_docs,
        "meili_doc_count": meili_doc_count,
        "meili_is_indexing": meili_is_indexing,
        "index_drift": index_drift,
        "index_drift_abs": index_drift_abs,
        "queue_mode": queue_mode,
        "redis_available": redis_available,
        "rq_worker_count": rq_worker_count,
        "rq_queue_depth": rq_queue_depth,
        "rq_search_queue_depth": rq_search_queue_depth,
        "rq_failed_job_count": rq_failed_job_count,
        "low_disk": usage.free < 2 * 1024 * 1024 * 1024,
    }
    return render(request, "library/system_status.html", context)


@staff_view
@require_POST
def system_reindex_search(request):
    if not settings.MEILI_ENABLED:
        messages.info(request, "全文搜索引擎当前已关闭（MEILI_ENABLED=0），无需重建索引。")
        return redirect("system_status")

    from ..services import search as search_service

    rebuild_fn = _compat(
        "rebuild_search_index_all",
        search_service.rebuild_search_index_all,
        search_service._ORIG_REBUILD_SEARCH_INDEX_ALL,
        "library.search",
        "library.services.search",
    )

    if settings.DEV_SYNC_FILE_PROCESSING:
        try:
            count = rebuild_fn()
            _call_audit(_audit, request, "system.search.reindex", mode="sync", count=count, ok=True)
            messages.success(request, f"已同步重建全文检索索引，共同步 {count} 条有效资料。")
        except Exception:
            logger.exception("Synchronous search index rebuild failed")
            _call_audit(_audit, request, "system.search.reindex", mode="sync", count=0, ok=False)
            messages.error(request, "同步重建全文索引失败，请检查 Meilisearch 服务状态。")
        return redirect("system_status")

    try:
        import django_rq

        if "search" in getattr(settings, "RQ_QUEUES", {}):
            django_rq.get_queue("search").enqueue(
                "library.tasks.rebuild_search_index_task",
                job_timeout=getattr(settings, "RQ_PROCESS_TIMEOUT", 600),
            )
        else:
            django_rq.enqueue(
                "library.tasks.rebuild_search_index_task",
                job_timeout=getattr(settings, "RQ_PROCESS_TIMEOUT", 600),
            )
        _call_audit(_audit, request, "system.search.reindex", mode="async", ok=True)
        messages.success(request, "已提交后台全文索引重建任务，请稍后刷新查看同步状态。")
    except Exception:
        logger.warning("Could not enqueue search index rebuild; falling back to sync", exc_info=True)
        try:
            count = rebuild_fn()
            _call_audit(_audit, request, "system.search.reindex", mode="sync_fallback", count=count, ok=True)
            messages.success(request, f"后台队列暂不可用，已同步重建 {count} 条资料的全文索引。")
        except Exception:
            logger.exception("Fallback search index rebuild failed")
            _call_audit(_audit, request, "system.search.reindex", mode="sync_fallback", count=0, ok=False)
            messages.error(request, "重建全文索引失败，请检查 Meilisearch 与 Redis 服务状态。")
    return redirect("system_status")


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
