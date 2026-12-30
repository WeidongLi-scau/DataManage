from datetime import datetime, timedelta
import hmac
import ipaddress
import json
import logging
from pathlib import Path
import re
import shutil
import tempfile
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user, get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.db import connection
from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.db.models.functions import Coalesce, Length
from django.db.models.lookups import Exact
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.template import loader
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST
import requests

import library.views as views_pkg

from ..models import (
    ArchiveGroup,
    AuditLog,
    ChunkedUploadSession,
    ExternalShareLink,
    Material,
    MaterialTextChunk,
    MaterialVersion,
    StoredFile,
    UserAccountState,
)
from ..permissions import accessible_groups, accessible_materials, get_security_role, is_restricted_security_role
from ..services.search.hybrid import get_hybrid_search_telemetry, is_semantic_search_enabled
from ..services.search.meili import get_meili_circuit_state, reset_meili_circuit
from ..services.storage_governance import (
    ORPHAN_STORAGE_CACHE_TTL,
    StorageGCLockError,
    estimate_orphan_storage,
    get_cached_orphan_storage,
    get_cached_orphan_storage_readonly,
    refresh_orphan_storage_cache,
    run_storage_gc,
)
from ..services.telemetry import (
    HTTP_LATENCY_BUCKETS,
    LIBREOFFICE_OUTCOMES,
    OCR_OUTCOMES,
    RQ_JOB_STATUSES,
    RQ_QUEUES_TELEMETRY,
    read_prometheus_telemetry,
)
from ..services.watermark import is_watermark_disk_cache_enabled, resolve_watermark_cache_dir
from ._helpers import _ORIG_RQ_QUEUE_DEPTH, _audit, _call_audit, _compat, _rq_queue_depth
from .auth import _get_client_ip
from .management import _has_sensitivity_name_mismatch

logger = logging.getLogger(__name__)

_FAVICON_PATH = Path(__file__).resolve().parents[1] / "static" / "library" / "icons" / "favicon.ico"
_FAVICON_BYTES = None

_SECRET_URL_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:\s/@]+:)([^@\s]+)(@)")
_SECRET_KV_RE = re.compile(
    r"(?i)\b(password|passwd|secret|token|authorization|bearer|api_key)\b(\s*[:=]\s*)([^\s,;'\"]+)"
)
_PAT_RE = re.compile(r"ti_pat_[0-9a-fA-F]+_[A-Za-z0-9_-]+")
_ALLOWED_DLQ_QUEUES = ("default", "search", "notifications", "ocr")
_METRICS_DB_AGGREGATES_CACHE_KEY = "teaminfo:metrics:db_aggregates:v1"
_ORIG_GET_HYBRID_TELEMETRY = get_hybrid_search_telemetry


def _scrub_traceback(raw_exc: str | None, max_len: int = 1200) -> str:
    text = str(raw_exc or "").replace("\x00", "").strip()
    if not text:
        return ""
    text = _SECRET_URL_RE.sub(r"\1***\3", text)
    text = _SECRET_KV_RE.sub(r"\1\2***", text)
    text = _PAT_RE.sub("ti_pat_***", text)
    if len(text) > max_len:
        text = text[-max_len:]
        if "\n" in text:
            text = "...\n" + text.split("\n", 1)[1]
    return text


def _system_access_flags(user) -> tuple[bool, bool, bool]:
    """Return (can_view_system, can_manage_system, is_auditor) enforcing Separation of Duties."""
    if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return False, False, False
    role = get_security_role(user)
    is_auditor = role == UserAccountState.SecurityRole.AUDITOR
    can_view = bool(
        user.is_superuser
        or user.is_staff
        or role in {UserAccountState.SecurityRole.OPS_ADMIN, UserAccountState.SecurityRole.AUDITOR}
    )
    can_manage = bool(
        not is_auditor and (user.is_superuser or user.is_staff or role == UserAccountState.SecurityRole.OPS_ADMIN)
    )
    return can_view, can_manage, is_auditor


def _valid_redis_url() -> str:
    redis_url = (settings.RQ_QUEUES["default"]["URL"] or "").strip()
    parsed = urlsplit(redis_url) if redis_url else None
    if parsed is None or not parsed.hostname or parsed.port == 0:
        return ""
    return redis_url


def _safe_int_metric(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            num = int(value)
        except (ValueError, OverflowError):
            return None
        return num if num >= 0 else None
    if isinstance(value, (str, bytes, bytearray)):
        try:
            text = value.decode("utf-8") if isinstance(value, (bytes, bytearray)) else value
            num = int(float(text.strip()))
        except (ValueError, OverflowError):
            return None
        return num if num >= 0 else None
    return None


def _queue_head_minutes(queue, connection) -> int | None:
    """Read a single head per busy queue. Workers can take the job between reads."""
    from rq.job import Job

    try:
        head = queue.get_job_ids(offset=0, length=1)
        if not head:
            return None
        queued = Job.fetch(head[0], connection=connection).enqueued_at
        if not isinstance(queued, datetime) or timezone.is_naive(queued):
            return None
        return max(0, int((timezone.now() - queued).total_seconds() // 60))
    except Exception:
        return None


def _extract_redis_memory_stats(conn) -> tuple[int, int, float] | None:
    try:
        info = conn.info("memory")
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    used = _safe_int_metric(info.get("used_memory"))
    if used is None:
        return None
    max_mem = _safe_int_metric(info.get("maxmemory"))
    max_bytes = max_mem if max_mem is not None else 0
    ratio = round(used / max_bytes, 6) if max_bytes > 0 else 0.0
    return used, max_bytes, ratio


def _redis_host_port(url: str) -> tuple[str, int] | None:
    if not url:
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme == "unix":
        return (parsed.path or "", 0)
    if not parsed.hostname or parsed.port == 0:
        return None
    return (parsed.hostname.lower(), int(parsed.port or 6379))


def _collect_cache_redis_status(
    rq_redis_url: str = "",
    rq_memory: tuple[int, int, float] | None = None,
) -> dict:
    default_cache = (getattr(settings, "CACHES", {}) or {}).get("default", {})
    backend = str(default_cache.get("BACKEND", "") or "").lower()
    if "redis" not in backend:
        backend_label = "locmem" if "locmem" in backend else (backend.rsplit(".", 1)[-1] or "unknown")
        return {
            "configured": False,
            "backend": backend_label,
            "ok": True,
            "status": "locmem",
            "shared_with_rq": False,
            "used_bytes": None,
            "max_bytes": None,
            "usage_ratio": None,
        }

    location = default_cache.get("LOCATION", "")
    if isinstance(location, (list, tuple)):
        cache_url = str(location[0] or "").strip() if location else ""
    else:
        cache_url = str(location or "").strip()

    rq_hp = _redis_host_port(rq_redis_url)
    cache_hp = _redis_host_port(cache_url)
    shared_with_rq = bool(rq_hp is not None and cache_hp is not None and rq_hp == cache_hp)
    if rq_memory is not None and shared_with_rq:
        return {
            "configured": True,
            "backend": "redis",
            "ok": True,
            "status": "ok",
            "shared_with_rq": True,
            "used_bytes": rq_memory[0],
            "max_bytes": rq_memory[1],
            "usage_ratio": rq_memory[2],
        }

    try:
        cache_backend = getattr(cache, "_cache", None)
        if cache_backend is not None and callable(getattr(cache_backend, "get_client", None)):
            client = cache_backend.get_client(write=False)
            if client is not None and client.ping():
                stats = _extract_redis_memory_stats(client)
                return {
                    "configured": True,
                    "backend": "redis",
                    "ok": True,
                    "status": "ok",
                    "shared_with_rq": shared_with_rq,
                    "used_bytes": stats[0] if stats else None,
                    "max_bytes": stats[1] if stats else None,
                    "usage_ratio": stats[2] if stats else None,
                }
    except Exception:
        pass

    if not cache_url or cache_hp is None:
        return {
            "configured": True,
            "backend": "redis",
            "ok": False,
            "status": "degraded",
            "shared_with_rq": shared_with_rq,
            "used_bytes": None,
            "max_bytes": None,
            "usage_ratio": None,
        }
    conn = None
    try:
        import redis

        conn = redis.from_url(cache_url, socket_connect_timeout=1, socket_timeout=1)
        if conn.ping():
            stats = _extract_redis_memory_stats(conn)
            return {
                "configured": True,
                "backend": "redis",
                "ok": True,
                "status": "ok",
                "shared_with_rq": shared_with_rq,
                "used_bytes": stats[0] if stats else None,
                "max_bytes": stats[1] if stats else None,
                "usage_ratio": stats[2] if stats else None,
            }
    except Exception:
        logger.debug("Metrics cache Redis memory check failed", exc_info=True)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return {
        "configured": True,
        "backend": "redis",
        "ok": False,
        "status": "degraded",
        "shared_with_rq": shared_with_rq,
        "used_bytes": None,
        "max_bytes": None,
        "usage_ratio": None,
    }


def _collect_cache_redis_memory(
    rq_redis_url: str,
    rq_memory: tuple[int, int, float] | None,
) -> tuple[int, int, float] | None:
    status = _collect_cache_redis_status(rq_redis_url, rq_memory)
    used = status.get("used_bytes")
    if used is None:
        return None
    return (int(used), int(status.get("max_bytes") or 0), float(status.get("usage_ratio") or 0.0))


def _get_metrics_db_aggregates() -> dict:
    use_cache = not getattr(settings, "TESTING", False)
    ttl = max(0, int(getattr(settings, "METRICS_DB_CACHE_TTL_SECONDS", 15)))
    if use_cache and ttl > 0:
        try:
            cached = cache.get(_METRICS_DB_AGGREGATES_CACHE_KEY)
            if isinstance(cached, dict):
                return cached
        except Exception:
            logger.debug("Metrics DB aggregates cache read failed", exc_info=True)

    now = timezone.now()
    data = {
        "materials_total": Material.objects.filter(deleted_at__isnull=True).count(),
        "versions_total": MaterialVersion.objects.count(),
        "status_counts": dict(
            MaterialVersion.objects.values("status").annotate(c=Count("pk")).values_list("status", "c")
        ),
        "users_active": get_user_model().objects.filter(is_active=True).count(),
        "groups_active": ArchiveGroup.objects.filter(is_active=True).count(),
        "stored_bytes": int(StoredFile.objects.aggregate(total=Sum("file_size"))["total"] or 0),
        "active_shares": ExternalShareLink.objects.filter(is_revoked=False, expires_at__gt=now).count(),
        "active_chunk_uploads": ChunkedUploadSession.objects.filter(
            status=ChunkedUploadSession.Status.ACTIVE,
            expires_at__gt=now,
        ).count(),
    }
    if use_cache and ttl > 0:
        try:
            cache.set(_METRICS_DB_AGGREGATES_CACHE_KEY, data, timeout=ttl)
        except Exception:
            logger.debug("Metrics DB aggregates cache write failed", exc_info=True)
    return data


def _read_backup_status() -> dict | None:
    status_path = getattr(settings, "BACKUP_STATUS_FILE", None)
    if not status_path:
        return None
    path = Path(status_path)
    try:
        if not path.is_file():
            return None
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    sha_full = str(data.get("sha256") or "")
    raw_ts = str(data.get("timestamp") or data.get("finished_at") or data.get("created_at") or "").strip()
    stale_hours = max(1, int(getattr(settings, "BACKUP_STALE_HOURS", 36) or 36))
    age_hours: float | None = None
    is_stale = False
    if raw_ts:
        try:
            iso_ts = raw_ts[:-1] + "+00:00" if raw_ts.endswith("Z") else raw_ts
            parsed_ts = datetime.fromisoformat(iso_ts)
            if timezone.is_naive(parsed_ts):
                parsed_ts = timezone.make_aware(parsed_ts, timezone.get_current_timezone())
            age_hours = max(0.0, round((timezone.now() - parsed_ts).total_seconds() / 3600.0, 1))
            is_stale = age_hours > stale_hours
        except ValueError:
            age_hours = None
            is_stale = True
    else:
        is_stale = True
    ok_val = bool(data.get("ok", str(data.get("status", "")).lower() == "ok" if "status" in data else True))
    return {
        "ok": ok_val,
        "timestamp": raw_ts,
        "age_hours": age_hours,
        "stale_threshold_hours": stale_hours,
        "is_stale": is_stale,
        "mode": str(data.get("mode") or ""),
        "sha256": sha_full,
        "sha256_short": sha_full[:16] if sha_full else "",
        "bytes": int(data.get("bytes") or data.get("size_bytes") or 0),
        "archive_name": str(data.get("archive_name") or ""),
    }


def _build_maintenance_heartbeat(log_entry, *, stale_hours: int) -> dict:
    if log_entry is None or getattr(log_entry, "created_at", None) is None:
        return {
            "present": False,
            "is_stale": True,
            "timestamp": None,
            "age_hours": None,
            "stale_threshold_hours": stale_hours,
        }
    age_hours = max(0.0, round((timezone.now() - log_entry.created_at).total_seconds() / 3600.0, 1))
    return {
        "present": True,
        "is_stale": age_hours > stale_hours,
        "timestamp": log_entry.created_at,
        "age_hours": age_hours,
        "stale_threshold_hours": stale_hours,
    }


def _is_metrics_authorized(request) -> bool:
    configured_token = (getattr(settings, "METRICS_BEARER_TOKEN", "") or "").strip()
    allowlist = [entry.strip() for entry in getattr(settings, "METRICS_ALLOWLIST", ()) if entry and entry.strip()]
    if not configured_token and not allowlist:
        return False

    auth_header = (request.META.get("HTTP_AUTHORIZATION") or "").strip()
    if configured_token and auth_header.lower().startswith("bearer "):
        supplied = auth_header[7:].strip()
        if supplied and hmac.compare_digest(supplied, configured_token):
            return True

    if allowlist:
        raw_ip = (_get_client_ip(request) or "").strip()
        try:
            client_ip = ipaddress.ip_address(raw_ip)
            if isinstance(client_ip, ipaddress.IPv6Address) and client_ip.ipv4_mapped:
                client_ip = client_ip.ipv4_mapped
        except ValueError:
            client_ip = None
        if client_ip is not None:
            for entry in allowlist:
                try:
                    network = ipaddress.ip_network(entry, strict=False)
                except ValueError:
                    continue
                if client_ip in network:
                    return True
    return False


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


@require_GET
@never_cache
def health_live(request):
    """DB-free liveness probe."""
    return JsonResponse({"status": "ok"})


@require_GET
@never_cache
def health_ready(request):
    """Full readiness probe checking database, Redis, RQ workers, Meilisearch/circuit, and MEDIA_ROOT."""
    healthy = True
    checks: dict[str, dict] = {}

    # 1. Database (critical)
    try:
        with views_pkg.connections["default"].cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        checks["database"] = {"ok": True, "status": "ok"}
    except Exception:
        logger.exception("Readiness database check failed")
        healthy = False
        checks["database"] = {"ok": False, "status": "unavailable"}

    # 2. Redis & RQ workers (critical when async processing is active)
    rq_redis_url = ""
    rq_mem_stats: tuple[int, int, float] | None = None
    if settings.DEV_SYNC_FILE_PROCESSING:
        checks["redis"] = {"ok": True, "status": "skipped_sync_mode"}
        checks["rq_worker"] = {"ok": True, "status": "skipped_sync_mode", "workers": 0}
    else:
        rq_redis_url = _valid_redis_url()
        conn = None
        redis_ok = False
        worker_count = 0
        if rq_redis_url:
            try:
                import redis
                from rq import Worker

                conn = redis.from_url(rq_redis_url, socket_connect_timeout=2, socket_timeout=2)
                redis_ok = bool(conn.ping())
                if redis_ok:
                    worker_count = len(Worker.all(connection=conn))
                    rq_mem_stats = _extract_redis_memory_stats(conn)
            except Exception:
                logger.warning("Readiness Redis/RQ check failed", exc_info=True)
                redis_ok = False
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
        if not redis_ok:
            healthy = False
            checks["redis"] = {"ok": False, "status": "unavailable"}
            checks["rq_worker"] = {"ok": False, "status": "redis_unavailable", "workers": 0}
        else:
            checks["redis"] = {"ok": True, "status": "ok"}
            min_workers = max(0, int(getattr(settings, "RQ_MIN_WORKERS", 0)))
            workers_ok = worker_count >= min_workers
            if not workers_ok:
                healthy = False
            checks["rq_worker"] = {
                "ok": workers_ok,
                "status": "ok" if worker_count > 0 else ("insufficient" if min_workers > 0 else "idle"),
                "workers": worker_count,
            }

    # 2b. Standalone redis-cache (non-blocking observability check; cache degradation never fails readiness)
    cache_status = _collect_cache_redis_status(rq_redis_url, rq_mem_stats)
    if not cache_status["configured"]:
        checks["redis_cache"] = {
            "ok": True,
            "status": "skipped_non_redis",
            "backend": cache_status["backend"],
        }
    elif cache_status["ok"]:
        checks["redis_cache"] = {
            "ok": True,
            "status": "ok",
            "backend": "redis",
            "used_bytes": cache_status["used_bytes"],
            "max_bytes": cache_status["max_bytes"],
            "usage_ratio": cache_status["usage_ratio"],
        }
    else:
        checks["redis_cache"] = {
            "ok": False,
            "status": "degraded",
            "backend": "redis",
        }

    # 3. Meilisearch + Circuit Breaker (degraded is non-fatal unless MEILI_REQUIRED_FOR_READY=True)
    circuit_state = get_meili_circuit_state()
    if not settings.MEILI_ENABLED:
        checks["meilisearch"] = {"ok": True, "status": "disabled", "circuit": circuit_state["state"]}
    elif circuit_state["is_open"]:
        meili_required = bool(getattr(settings, "MEILI_REQUIRED_FOR_READY", False))
        if meili_required:
            healthy = False
        checks["meilisearch"] = {
            "ok": not meili_required,
            "status": "circuit_open",
            "circuit": "open",
            "retry_after_seconds": circuit_state["retry_after_seconds"],
        }
    else:
        from ..services import search as search_service

        meili_ok = False
        try:
            resp = search_service._meili_request("get", requests, f"{settings.MEILI_URL}/health", timeout=2)
            meili_ok = bool(getattr(resp, "ok", False))
        except requests.RequestException:
            meili_ok = False
        meili_required = bool(getattr(settings, "MEILI_REQUIRED_FOR_READY", False))
        if meili_required and not meili_ok:
            healthy = False
        checks["meilisearch"] = {
            "ok": meili_ok or not meili_required,
            "status": "ok" if meili_ok else "degraded",
            "circuit": get_meili_circuit_state()["state"],
        }

    # 4. MEDIA_ROOT writable & free disk threshold (critical)
    min_free = max(0, int(getattr(settings, "MEDIA_MIN_FREE_BYTES", 100 * 1024 * 1024)))
    media_root = Path(settings.MEDIA_ROOT)
    writable = False
    free_bytes = 0
    try:
        media_root.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=media_root, prefix=".ready-", delete=True):
            writable = True
        free_bytes = int(shutil.disk_usage(media_root).free)
    except OSError:
        writable = False
    media_ok = writable and free_bytes >= min_free
    if not media_ok:
        healthy = False
    checks["media_root"] = {
        "ok": media_ok,
        "status": "ok" if media_ok else ("low_disk" if writable else "not_writable"),
        "writable": writable,
        "free_bytes": free_bytes,
        "min_free_bytes": min_free,
    }

    return JsonResponse({"status": "ok" if healthy else "error", "checks": checks}, status=200 if healthy else 503)


@require_GET
@never_cache
def metrics_view(request):
    """Prometheus/OpenMetrics 0.0.4 text endpoint protected by Bearer token or IP allowlist (fail-closed)."""
    if not _is_metrics_authorized(request):
        resp = HttpResponse("Forbidden", status=403, content_type="text/plain; charset=utf-8")
        resp["Cache-Control"] = "no-store"
        resp["X-Content-Type-Options"] = "nosniff"
        return resp

    db_agg = _get_metrics_db_aggregates()
    materials_total = int(db_agg["materials_total"])
    versions_total = int(db_agg["versions_total"])
    status_counts_raw = db_agg["status_counts"]
    users_active = int(db_agg["users_active"])
    groups_active = int(db_agg["groups_active"])
    stored_bytes = int(db_agg["stored_bytes"])
    active_shares = int(db_agg["active_shares"])
    active_chunk_uploads = int(db_agg["active_chunk_uploads"])

    root = Path(settings.DATA_ROOT)
    try:
        root.mkdir(parents=True, exist_ok=True)
        disk_usage = shutil.disk_usage(root)
        disk_free = int(disk_usage.free)
        disk_total = int(disk_usage.total)
    except OSError:
        disk_free = 0
        disk_total = 0

    rq_queue_depths = {qname: 0 for qname in RQ_QUEUES_TELEMETRY}
    rq_failed_by_queue = {qname: 0 for qname in RQ_QUEUES_TELEMETRY}
    rq_workers_active = 0
    rq_failed_jobs = 0
    redis_memory: dict[str, tuple[int, int, float]] = {}
    rq_redis_url = ""
    rq_mem_stats: tuple[int, int, float] | None = None
    if not settings.DEV_SYNC_FILE_PROCESSING:
        rq_redis_url = _valid_redis_url()
        if rq_redis_url:
            conn = None
            try:
                import redis
                from rq import Queue, Worker
                from rq.registry import FailedJobRegistry

                conn = redis.from_url(rq_redis_url, socket_connect_timeout=2, socket_timeout=2)
                if conn.ping():
                    rq_workers_active = len(Worker.all(connection=conn))
                    for qname in RQ_QUEUES_TELEMETRY:
                        q_cnt = Queue(qname, connection=conn).count
                        rq_queue_depths[qname] = q_cnt if isinstance(q_cnt, int) else 0
                        f_cnt = FailedJobRegistry(qname, connection=conn).count
                        rq_failed_by_queue[qname] = f_cnt if isinstance(f_cnt, int) else 0
                    rq_failed_jobs = sum(rq_failed_by_queue.values())
                    rq_mem_stats = _extract_redis_memory_stats(conn)
                    if rq_mem_stats is not None:
                        redis_memory["rq"] = rq_mem_stats
            except Exception:
                logger.warning("Metrics Redis/RQ collection failed", exc_info=True)
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

    cache_mem_stats = _collect_cache_redis_memory(rq_redis_url, rq_mem_stats)
    if cache_mem_stats is not None:
        redis_memory["cache"] = cache_mem_stats

    circuit = get_meili_circuit_state()
    orphan_stats = get_cached_orphan_storage_readonly()
    if orphan_stats is not None:
        orphan_bytes = int(orphan_stats.get("orphan_reclaimable_bytes") or 0)
        orphan_cache_hit = 1
    else:
        orphan_bytes = -1
        orphan_cache_hit = 0

    telemetry_snap = read_prometheus_telemetry()

    lines = [
        "# HELP teaminfo_materials_total Active non-deleted materials.",
        "# TYPE teaminfo_materials_total gauge",
        f"teaminfo_materials_total {materials_total}",
        "# HELP teaminfo_versions_total Total material versions.",
        "# TYPE teaminfo_versions_total gauge",
        f"teaminfo_versions_total {versions_total}",
        "# HELP teaminfo_versions_by_status Material versions grouped by processing status.",
        "# TYPE teaminfo_versions_by_status gauge",
    ]
    for st_val, _ in MaterialVersion.Status.choices:
        lines.append(f'teaminfo_versions_by_status{{status="{st_val}"}} {int(status_counts_raw.get(st_val, 0))}')
    lines.extend(
        [
            "# HELP teaminfo_users_active_total Active user accounts.",
            "# TYPE teaminfo_users_active_total gauge",
            f"teaminfo_users_active_total {users_active}",
            "# HELP teaminfo_groups_active_total Active archive groups.",
            "# TYPE teaminfo_groups_active_total gauge",
            f"teaminfo_groups_active_total {groups_active}",
            "# HELP teaminfo_stored_bytes Total deduplicated stored file bytes.",
            "# TYPE teaminfo_stored_bytes gauge",
            f"teaminfo_stored_bytes {stored_bytes}",
            "# HELP teaminfo_disk_free_bytes Free bytes on DATA_ROOT filesystem.",
            "# TYPE teaminfo_disk_free_bytes gauge",
            f"teaminfo_disk_free_bytes {disk_free}",
            "# HELP teaminfo_disk_total_bytes Total bytes on DATA_ROOT filesystem.",
            "# TYPE teaminfo_disk_total_bytes gauge",
            f"teaminfo_disk_total_bytes {disk_total}",
            "# HELP teaminfo_rq_queue_depth Queued RQ jobs per queue.",
            "# TYPE teaminfo_rq_queue_depth gauge",
        ]
    )
    for qname in RQ_QUEUES_TELEMETRY:
        lines.append(f'teaminfo_rq_queue_depth{{queue="{qname}"}} {rq_queue_depths[qname]}')
    lines.extend(
        [
            "# HELP teaminfo_rq_workers_active Active RQ workers.",
            "# TYPE teaminfo_rq_workers_active gauge",
            f"teaminfo_rq_workers_active {rq_workers_active}",
            "# HELP teaminfo_rq_failed_jobs_by_queue Failed RQ jobs per queue in FailedJobRegistry.",
            "# TYPE teaminfo_rq_failed_jobs_by_queue gauge",
        ]
    )
    for qname in RQ_QUEUES_TELEMETRY:
        lines.append(f'teaminfo_rq_failed_jobs_by_queue{{queue="{qname}"}} {rq_failed_by_queue[qname]}')
    lines.extend(
        [
            "# HELP teaminfo_rq_failed_jobs Total jobs in RQ FailedJobRegistry across all queues.",
            "# TYPE teaminfo_rq_failed_jobs gauge",
            f"teaminfo_rq_failed_jobs {rq_failed_jobs}",
            "# HELP teaminfo_meili_circuit_open Whether Meilisearch circuit breaker is open (1) or closed (0).",
            "# TYPE teaminfo_meili_circuit_open gauge",
            f"teaminfo_meili_circuit_open {1 if circuit['is_open'] else 0}",
            "# HELP teaminfo_meili_circuit_failures Current Meilisearch consecutive failure count.",
            "# TYPE teaminfo_meili_circuit_failures gauge",
            f"teaminfo_meili_circuit_failures {int(circuit['failure_count'])}",
            "# HELP teaminfo_orphan_storage_bytes Cached reclaimable orphan storage bytes (-1 when cache cold).",
            "# TYPE teaminfo_orphan_storage_bytes gauge",
            f"teaminfo_orphan_storage_bytes {orphan_bytes}",
            "# HELP teaminfo_orphan_storage_cache_hit Whether orphan storage cache was populated (1) or cold (0).",
            "# TYPE teaminfo_orphan_storage_cache_hit gauge",
            f"teaminfo_orphan_storage_cache_hit {orphan_cache_hit}",
            "# HELP teaminfo_external_shares_active Active non-revoked external share links.",
            "# TYPE teaminfo_external_shares_active gauge",
            f"teaminfo_external_shares_active {active_shares}",
            "# HELP teaminfo_chunked_uploads_active Active resumable chunked upload sessions.",
            "# TYPE teaminfo_chunked_uploads_active gauge",
            f"teaminfo_chunked_uploads_active {active_chunk_uploads}",
            "# HELP teaminfo_http_requests_total Total HTTP requests grouped by method and status class.",
            "# TYPE teaminfo_http_requests_total counter",
        ]
    )
    for key in sorted(telemetry_snap["http_requests"]):
        method_part, status_part = key.split("|", 1)
        lines.append(
            f'teaminfo_http_requests_total{{method="{method_part}",status_class="{status_part}"}} '
            f"{int(telemetry_snap['http_requests'][key])}"
        )
    lines.extend(
        [
            "# HELP teaminfo_http_request_duration_seconds HTTP request duration in seconds.",
            "# TYPE teaminfo_http_request_duration_seconds histogram",
        ]
    )
    for bound in HTTP_LATENCY_BUCKETS:
        label = str(bound)
        lines.append(
            f'teaminfo_http_request_duration_seconds_bucket{{le="{label}"}} '
            f"{int(telemetry_snap['http_latency_buckets'].get(label, 0))}"
        )
    lines.append(
        f'teaminfo_http_request_duration_seconds_bucket{{le="+Inf"}} '
        f"{int(telemetry_snap['http_latency_buckets'].get('+Inf', 0))}"
    )
    lines.append(f"teaminfo_http_request_duration_seconds_sum {float(telemetry_snap['http_latency_sum']):.6f}")
    lines.append(f"teaminfo_http_request_duration_seconds_count {int(telemetry_snap['http_latency_count'])}")

    lines.extend(
        [
            "# HELP teaminfo_rq_jobs_total Total RQ jobs processed grouped by queue and status.",
            "# TYPE teaminfo_rq_jobs_total counter",
        ]
    )
    for qname in RQ_QUEUES_TELEMETRY:
        for st in RQ_JOB_STATUSES:
            lines.append(
                f'teaminfo_rq_jobs_total{{queue="{qname}",status="{st}"}} '
                f"{int(telemetry_snap['rq_jobs'].get(f'{qname}|{st}', 0))}"
            )
    lines.extend(
        [
            "# HELP teaminfo_rq_job_duration_seconds Total RQ job execution duration and count per queue.",
            "# TYPE teaminfo_rq_job_duration_seconds summary",
        ]
    )
    for qname in RQ_QUEUES_TELEMETRY:
        lines.append(
            f'teaminfo_rq_job_duration_seconds_sum{{queue="{qname}"}} '
            f"{float(telemetry_snap['rq_duration_sum'].get(qname, 0.0)):.6f}"
        )
        lines.append(
            f'teaminfo_rq_job_duration_seconds_count{{queue="{qname}"}} '
            f"{int(telemetry_snap['rq_duration_count'].get(qname, 0))}"
        )

    lines.extend(
        [
            "# HELP teaminfo_ocr_runs_total Total OCR runs grouped by outcome.",
            "# TYPE teaminfo_ocr_runs_total counter",
        ]
    )
    for outcome in OCR_OUTCOMES:
        lines.append(
            f'teaminfo_ocr_runs_total{{outcome="{outcome}"}} {int(telemetry_snap["ocr_runs"].get(outcome, 0))}'
        )

    lines.extend(
        [
            "# HELP teaminfo_libreoffice_runs_total Total LibreOffice preview conversions grouped by outcome.",
            "# TYPE teaminfo_libreoffice_runs_total counter",
        ]
    )
    for outcome in LIBREOFFICE_OUTCOMES:
        lines.append(
            f'teaminfo_libreoffice_runs_total{{outcome="{outcome}"}} '
            f"{int(telemetry_snap['libreoffice_runs'].get(outcome, 0))}"
        )

    if redis_memory:
        lines.extend(
            [
                "# HELP teaminfo_redis_memory_used_bytes Redis used_memory in bytes.",
                "# TYPE teaminfo_redis_memory_used_bytes gauge",
            ]
        )
        for role, (used_b, _, _) in sorted(redis_memory.items()):
            lines.append(f'teaminfo_redis_memory_used_bytes{{role="{role}"}} {used_b}')
        lines.extend(
            [
                "# HELP teaminfo_redis_memory_max_bytes Redis maxmemory in bytes (0 if unlimited).",
                "# TYPE teaminfo_redis_memory_max_bytes gauge",
            ]
        )
        for role, (_, max_b, _) in sorted(redis_memory.items()):
            lines.append(f'teaminfo_redis_memory_max_bytes{{role="{role}"}} {max_b}')
        lines.extend(
            [
                "# HELP teaminfo_redis_memory_usage_ratio Redis used_memory / maxmemory ratio.",
                "# TYPE teaminfo_redis_memory_usage_ratio gauge",
            ]
        )
        for role, (_, _, ratio) in sorted(redis_memory.items()):
            lines.append(f'teaminfo_redis_memory_usage_ratio{{role="{role}"}} {ratio:.6f}')
    response = HttpResponse("\n".join(lines) + "\n", content_type="text/plain; version=0.0.4; charset=utf-8")
    response["Cache-Control"] = "no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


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


def _build_config_overview_matrix() -> list[dict]:
    """Build strictly secret-free read-only feature & security configuration matrix."""
    ocr_enabled = bool(getattr(settings, "OCR_ENABLED", True))
    ocr_backend = (getattr(settings, "OCR_BACKEND", "auto") or "auto").strip().lower()
    ocr_active = ocr_enabled and ocr_backend != "none"

    clamav_host = str(getattr(settings, "CLAMAV_HOST", "") or "").strip()
    clamav_fail_closed = bool(getattr(settings, "CLAMAV_FAIL_CLOSED", True))
    block_malware = bool(getattr(settings, "UPLOAD_BLOCK_MALWARE", True))

    webhook_enabled = bool(getattr(settings, "NOTIFICATION_WEBHOOK_ENABLED", False))
    webhook_strict_dns = bool(getattr(settings, "NOTIFICATION_WEBHOOK_STRICT_DNS", True))

    email_enabled = bool(getattr(settings, "NOTIFICATION_EMAIL_ENABLED", False))
    email_backend = str(getattr(settings, "EMAIL_BACKEND", "") or "").rsplit(".", 1)[-1] or "smtp"
    email_tls = bool(getattr(settings, "EMAIL_USE_TLS", False))
    email_ssl = bool(getattr(settings, "EMAIL_USE_SSL", False))
    if email_ssl:
        email_transport = "SSL 加密"
    elif email_tls:
        email_transport = "STARTTLS 加密"
    else:
        email_transport = "明文/本地后端"

    oidc_enabled = bool(getattr(settings, "AUTH_OIDC_ENABLED", False))
    ldap_enabled = bool(getattr(settings, "AUTH_LDAP_ENABLED", False))

    enricher_enabled = bool(getattr(settings, "ENABLE_EXTERNAL_METADATA_ENRICHER", False))
    enricher_timeout = int(getattr(settings, "EXTERNAL_METADATA_ENRICHER_TIMEOUT", 5) or 5)
    enricher_hosts_count = len(getattr(settings, "EXTERNAL_METADATA_ENRICHER_ALLOWED_HOSTS", ()) or ())

    meili_enabled = bool(getattr(settings, "MEILI_ENABLED", False))
    semantic_enabled = bool(is_semantic_search_enabled())
    emb_dims = int(getattr(settings, "EMBEDDING_DIMENSIONS", 1024) or 1024)

    wm_dir = resolve_watermark_cache_dir()
    wm_dir_configured = bool(str(getattr(settings, "WATERMARK_DISK_CACHE_DIR", "") or "").strip())
    wm_ttl = max(0, int(getattr(settings, "WATERMARK_DISK_CACHE_TTL_SECONDS", 0) or 0))
    wm_max_mb = round(max(0, int(getattr(settings, "WATERMARK_DISK_CACHE_MAX_BYTES", 0) or 0)) / (1024 * 1024))
    wm_enabled = bool(wm_dir and is_watermark_disk_cache_enabled())

    return [
        {
            "key": "ocr",
            "label": "OCR 文字识别引擎",
            "setting_name": "OCR_ENABLED / OCR_BACKEND",
            "enabled": ocr_active,
            "status_label": "已启用" if ocr_active else "已关闭",
            "mode_detail": (
                f"后端：{ocr_backend} · 单次最长 {int(getattr(settings, 'OCR_TIMEOUT_SECONDS', 120) or 120)}s"
                if ocr_active
                else f"后端：{ocr_backend}"
            ),
        },
        {
            "key": "clamav",
            "label": "ClamAV 病毒扫描与上传防护",
            "setting_name": "CLAMAV_HOST / CLAMAV_FAIL_CLOSED",
            "enabled": bool(clamav_host),
            "status_label": "已连接守护进程" if clamav_host else "未配置主机",
            "mode_detail": (
                f"{'Fail-Closed（异常阻断）' if clamav_fail_closed else 'Fail-Open（异常放行）'}"
                f" · {'拦截恶意文件' if block_malware else '仅告警'}"
            ),
        },
        {
            "key": "webhook",
            "label": "Webhook 外发通知派发",
            "setting_name": "NOTIFICATION_WEBHOOK_ENABLED",
            "enabled": webhook_enabled,
            "status_label": "已启用" if webhook_enabled else "已关闭",
            "mode_detail": "严格 DNS 与 SSRF 固定连接校验"
            if webhook_strict_dns
            else "宽松 DNS 模式（SSRF 校验仍生效）",
        },
        {
            "key": "smtp",
            "label": "SMTP 邮件通知",
            "setting_name": "NOTIFICATION_EMAIL_ENABLED",
            "enabled": email_enabled,
            "status_label": "已启用" if email_enabled else "已关闭",
            "mode_detail": f"{email_transport} · {email_backend}",
        },
        {
            "key": "oidc_ldap",
            "label": "OIDC / LDAP 统一认证",
            "setting_name": "AUTH_OIDC_ENABLED / AUTH_LDAP_ENABLED",
            "enabled": oidc_enabled or ldap_enabled,
            "status_label": "已启用" if (oidc_enabled or ldap_enabled) else "仅本地账户",
            "mode_detail": f"OIDC：{'启用' if oidc_enabled else '关闭'} · LDAP：{'启用' if ldap_enabled else '关闭'}",
        },
        {
            "key": "external_enricher",
            "label": "外部 DOI / arXiv 元数据补全",
            "setting_name": "ENABLE_EXTERNAL_METADATA_ENRICHER",
            "enabled": enricher_enabled,
            "status_label": "已启用" if enricher_enabled else "已关闭（离线安全默认）",
            "mode_detail": f"超时 {enricher_timeout}s · 允许域名 {enricher_hosts_count} 个",
        },
        {
            "key": "hybrid_search",
            "label": "混合语义向量检索",
            "setting_name": "SEMANTIC_SEARCH_ENABLED / MEILI_ENABLED",
            "enabled": semantic_enabled,
            "status_label": "已启用" if semantic_enabled else ("仅关键词索引" if meili_enabled else "数据库检索"),
            "mode_detail": (
                f"{emb_dims} 维向量混合重排"
                if semantic_enabled
                else ("Meilisearch 关键词模式" if meili_enabled else "Meilisearch 未启用")
            ),
        },
        {
            "key": "watermark_cache",
            "label": "动态水印磁盘缓存",
            "setting_name": "WATERMARK_DISK_CACHE_DIR",
            "enabled": wm_enabled,
            "status_label": "已启用" if wm_enabled else "未启用",
            "mode_detail": (
                f"{'自定义目录' if wm_dir_configured else '默认缓存目录'} · TTL {wm_ttl}s · 上限 {wm_max_mb} MB"
                if wm_enabled
                else "按需实时渲染（无磁盘缓存）"
            ),
        },
    ]


def _check_ops_queue_and_cooldown(request, action: str) -> str | None:
    """Enforce RQ queue depth guard and 60s per-action cooldown before controlled ops dispatch."""
    max_ops_depth = max(0, int(getattr(settings, "SYSTEM_OPS_MAX_QUEUE_DEPTH", 500) or 0))
    depth_fn = _compat(
        "_rq_queue_depth",
        _rq_queue_depth,
        _ORIG_RQ_QUEUE_DEPTH,
        "library.views",
        "library.views._helpers",
        "library.views.system",
    )
    if max_ops_depth > 0 and (not settings.DEV_SYNC_FILE_PROCESSING or depth_fn is not _ORIG_RQ_QUEUE_DEPTH):
        depth = depth_fn(max_depth=max_ops_depth) if depth_fn is _ORIG_RQ_QUEUE_DEPTH else depth_fn()
        if depth is not None and depth >= max_ops_depth:
            messages.warning(
                request,
                f"后台处理队列当前积压 {depth} 个任务（上限 {max_ops_depth}），请待队列消化后再触发。",
            )
            return None
    cooldown_key = f"system_ops_cooldown:{action}"
    try:
        acquired = cache.add(cooldown_key, 1, timeout=60)
    except Exception:
        acquired = True
    if not acquired:
        messages.warning(request, "操作过于频繁，请 60 秒后再试。")
        return None
    return cooldown_key


def _dispatch_ops_version_tasks(
    version_ids: list[int],
    *,
    force: bool = True,
    force_ocr: bool = False,
) -> tuple[int, int, str]:
    """Dispatch process_version jobs via RQ ocr queue (or sync when DEV_SYNC_FILE_PROCESSING=1)."""
    if not version_ids:
        mode = "sync" if settings.DEV_SYNC_FILE_PROCESSING else "async"
        return 0, 0, mode

    from ..services import tasks as tasks_service

    if settings.DEV_SYNC_FILE_PROCESSING:
        process_fn = _compat(
            "process_version",
            tasks_service.process_version,
            tasks_service._ORIG_PROCESS_VERSION,
            "library.tasks",
        )
        ok_count = 0
        fail_count = 0
        for vid in version_ids:
            try:
                process_fn(vid, force=bool(force), force_ocr=bool(force_ocr))
                ok_count += 1
            except Exception:
                fail_count += 1
                logger.warning("Controlled ops sync task failed for version_id=%s", vid, exc_info=True)
        return ok_count, fail_count, "sync"

    import django_rq

    rq_queues = getattr(settings, "RQ_QUEUES", {}) or {}
    enqueue_fn = (
        django_rq.get_queue("ocr").enqueue if isinstance(rq_queues, dict) and "ocr" in rq_queues else django_rq.enqueue
    )
    job_timeout = getattr(settings, "RQ_PROCESS_TIMEOUT", 600)
    retry_cfg = tasks_service.build_rq_retry()
    ok_count = 0
    fail_count = 0
    for vid in version_ids:
        try:
            enqueue_fn(
                "library.tasks.process_version",
                vid,
                force=bool(force),
                force_ocr=bool(force_ocr),
                job_timeout=job_timeout,
                retry=retry_cfg,
            )
            ok_count += 1
        except Exception:
            fail_count += 1
            logger.warning("Controlled ops enqueue failed for version_id=%s", vid, exc_info=True)
    return ok_count, fail_count, "async"


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def system_status(request):
    can_view, can_manage, is_auditor = _system_access_flags(request.user)
    if not can_view:
        raise Http404

    use_orphan_cache = not getattr(settings, "TESTING", False)
    visible_version_q = Q(material__deleted_at__isnull=True) & (
        Q(material__folder__isnull=True) | Q(material__folder__deleted_at__isnull=True)
    )
    active_current_pdf_q = (
        visible_version_q
        & Q(current_for__isnull=False)
        & Q(extension=".pdf")
        & Q(status__in=[MaterialVersion.Status.READY, MaterialVersion.Status.FAILED])
    )
    has_page_chunk_q = Exists(MaterialTextChunk.objects.filter(version_id=OuterRef("pk"), page_number__isnull=False))
    has_null_page_chunk_q = Exists(
        MaterialTextChunk.objects.filter(version_id=OuterRef("pk"), page_number__isnull=True)
    )

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if not can_manage:
            if is_auditor and action in {"gc_storage", "reindex_pdf_pages", "ocr_backfill"}:
                return render(request, "403.html", status=403)
            raise Http404
        if action == "refresh_storage":
            refresh_orphan_storage_cache(
                grace_hours=None,
                ttl_seconds=ORPHAN_STORAGE_CACHE_TTL,
                use_cache=use_orphan_cache,
                estimator=estimate_orphan_storage,
            )
            _call_audit(_audit, request, "system.storage.refresh")
            messages.success(request, "已重新扫描并刷新冗余存储统计。")
        elif action == "gc_storage":
            gc_mode = (request.POST.get("gc_mode") or "preview").strip().lower()
            dry_run = gc_mode != "execute"
            if not dry_run and request.POST.get("confirm_ops") != "1":
                messages.warning(request, "请先勾选二次确认后再执行存储垃圾回收。")
                return redirect("system_status")
            try:
                gc_stats = run_storage_gc(dry_run=dry_run)
            except StorageGCLockError:
                messages.warning(request, "存储垃圾回收任务正在运行中，请稍后再试。")
                return redirect("system_status")
            request.session["system_gc_result"] = {
                "dry_run": bool(gc_stats.get("dry_run", dry_run)),
                "reclaimed_bytes": int(gc_stats.get("reclaimed_bytes", 0) or 0),
                "orphan_stored_files_deleted": int(gc_stats.get("orphan_stored_files_deleted", 0) or 0),
                "orphan_objects_deleted": int(gc_stats.get("orphan_objects_deleted", 0) or 0),
                "orphan_originals_deleted": int(gc_stats.get("orphan_originals_deleted", 0) or 0),
                "orphan_previews_deleted": int(gc_stats.get("orphan_previews_deleted", 0) or 0),
                "orphan_thumbnails_deleted": int(gc_stats.get("orphan_thumbnails_deleted", 0) or 0),
                "orphan_tiff_pages_deleted": int(gc_stats.get("orphan_tiff_pages_deleted", 0) or 0),
                "orphan_pending_uploads_deleted": int(gc_stats.get("orphan_pending_uploads_deleted", 0) or 0),
                "skipped_grace": int(gc_stats.get("skipped_grace", 0) or 0),
            }
            _call_audit(
                _audit,
                request,
                "system.maintenance",
                ops_action="gc_storage",
                dry_run=dry_run,
                reclaimed_bytes=int(gc_stats.get("reclaimed_bytes", 0) or 0),
                orphan_stored_files_deleted=int(gc_stats.get("orphan_stored_files_deleted", 0) or 0),
                orphan_objects_deleted=int(gc_stats.get("orphan_objects_deleted", 0) or 0),
                orphan_previews_deleted=int(gc_stats.get("orphan_previews_deleted", 0) or 0),
                orphan_tiff_pages_deleted=int(gc_stats.get("orphan_tiff_pages_deleted", 0) or 0),
            )
            if dry_run:
                messages.info(
                    request,
                    f"存储回收预览完成（Dry-Run）：预计可释放 {int(gc_stats.get('reclaimed_bytes', 0) or 0)} 字节"
                    f"（另有 {int(gc_stats.get('skipped_grace', 0) or 0)} 项尚在保护期内）。",
                )
            else:
                messages.success(
                    request,
                    f"已完成存储垃圾回收：释放 {int(gc_stats.get('reclaimed_bytes', 0) or 0)} 字节。",
                )
        elif action == "reindex_pdf_pages":
            if request.POST.get("confirm_ops") != "1":
                messages.warning(request, "请先勾选二次确认后再触发 PDF 页码索引重建。")
                return redirect("system_status")
            candidate_ids = list(
                MaterialVersion.objects.filter(active_current_pdf_q)
                .filter(~has_page_chunk_q | has_null_page_chunk_q)
                .order_by("pk")
                .values_list("pk", flat=True)[:200]
            )
            if not candidate_ids:
                messages.info(request, "当前没有缺页码分块的活跃 PDF 文件。")
                return redirect("system_status")
            cooldown_key = _check_ops_queue_and_cooldown(request, action)
            if cooldown_key is None:
                return redirect("system_status")
            dispatched, failed, dispatch_mode = _dispatch_ops_version_tasks(candidate_ids, force=True, force_ocr=False)
            if dispatched == 0 and failed > 0:
                try:
                    cache.delete(cooldown_key)
                except Exception:
                    pass
            _call_audit(
                _audit,
                request,
                "system.maintenance",
                ops_action="reindex_pdf_pages",
                candidate_count=len(candidate_ids),
                dispatched=dispatched,
                failed=failed,
                mode=dispatch_mode,
            )
            if failed and not dispatched:
                messages.error(request, f"入队 PDF 页码重建任务失败（{failed} 个失败），请检查后台队列。")
            else:
                messages.success(
                    request,
                    f"已提交 {dispatched} 个缺页码 PDF 的页码索引重建任务（模式：{dispatch_mode}）。",
                )
        elif action == "ocr_backfill":
            if request.POST.get("confirm_ops") != "1":
                messages.warning(request, "请先勾选二次确认后再触发空文本 PDF OCR 回填。")
                return redirect("system_status")
            candidate_ids = list(
                MaterialVersion.objects.filter(active_current_pdf_q)
                .filter(Exact(Coalesce(Length("extracted_text"), 0), 0))
                .order_by("pk")
                .values_list("pk", flat=True)[:200]
            )
            if not candidate_ids:
                messages.info(request, "当前没有空文本的活跃 PDF 文件。")
                return redirect("system_status")
            cooldown_key = _check_ops_queue_and_cooldown(request, action)
            if cooldown_key is None:
                return redirect("system_status")
            dispatched, failed, dispatch_mode = _dispatch_ops_version_tasks(candidate_ids, force=True, force_ocr=True)
            if dispatched == 0 and failed > 0:
                try:
                    cache.delete(cooldown_key)
                except Exception:
                    pass
            _call_audit(
                _audit,
                request,
                "system.maintenance",
                ops_action="ocr_backfill",
                candidate_count=len(candidate_ids),
                dispatched=dispatched,
                failed=failed,
                mode=dispatch_mode,
            )
            if failed and not dispatched:
                messages.error(request, f"入队 OCR 回填任务失败（{failed} 个失败），请检查后台队列。")
            else:
                messages.success(
                    request,
                    f"已提交 {dispatched} 个空文本 PDF 的 OCR 回填任务（模式：{dispatch_mode}）。",
                )
        elif action in {"dlq_retry", "dlq_discard"}:
            job_id = (request.POST.get("job_id") or "").strip()[:128]
            queue_name = (request.POST.get("queue_name") or "").strip()
            if queue_name not in _ALLOWED_DLQ_QUEUES or not job_id or settings.DEV_SYNC_FILE_PROCESSING:
                messages.warning(request, "后台任务参数无效，或当前未启用异步队列。")
                return redirect("system_status")
            redis_url = _valid_redis_url()
            if not redis_url:
                messages.error(request, "Redis 连接不可用，暂无法处理失败任务。")
                return redirect("system_status")
            conn = None
            try:
                import redis
                from rq.registry import FailedJobRegistry

                conn = redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
                reg = FailedJobRegistry(queue_name, connection=conn)
                if action == "dlq_retry":
                    reg.requeue(job_id)
                    _call_audit(_audit, request, "system.dlq.retry", queue=queue_name, job_id=job_id)
                    messages.success(request, f"已将失败任务 {job_id[:16]} 重新加入队列（{queue_name}）。")
                else:
                    try:
                        reg.remove(job_id, delete_job=True)
                    except TypeError:
                        reg.remove(job_id)
                    _call_audit(_audit, request, "system.dlq.discard", queue=queue_name, job_id=job_id)
                    messages.success(request, f"已清理失败任务 {job_id[:16]}（{queue_name}）。")
            except Exception:
                logger.warning("DLQ action %s failed for job %s", action, job_id, exc_info=True)
                messages.error(request, "操作失败，该任务可能已过期或已被处理。")
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
        return redirect("system_status")

    from ..services import search as search_service

    root = settings.DATA_ROOT
    root.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(root)

    storage_bytes = StoredFile.objects.aggregate(total=Sum("file_size"))["total"] or 0
    search_enabled = settings.MEILI_ENABLED
    meili_circuit = get_meili_circuit_state()
    if search_enabled:
        try:
            response = search_service._meili_request("get", requests, f"{settings.MEILI_URL}/health", timeout=2)
            search_available = bool(getattr(response, "ok", False))
        except requests.RequestException:
            search_available = False
        meili_circuit = get_meili_circuit_state()
    else:
        search_available = False

    queue_mode = "sync" if settings.DEV_SYNC_FILE_PROCESSING else "async"
    redis_available = False
    rq_redis_url = ""
    rq_mem_stats: tuple[int, int, float] | None = None
    rq_worker_count = 0
    queue_depths = dict.fromkeys(_ALLOWED_DLQ_QUEUES)
    queue_waits = {}
    rq_failed_job_count = None
    rq_dlq_jobs: list[dict] = []
    if not settings.DEV_SYNC_FILE_PROCESSING:
        conn = None
        try:
            import redis
            from rq import Queue, Worker
            from rq.job import Job
            from rq.registry import FailedJobRegistry

            rq_redis_url = _valid_redis_url()
            if rq_redis_url:
                conn = redis.from_url(rq_redis_url, socket_connect_timeout=2, socket_timeout=2)
                redis_available = bool(conn.ping())
                rq_worker_count = len(Worker.all(connection=conn))
                if redis_available:
                    rq_mem_stats = _extract_redis_memory_stats(conn)
                for qname in _ALLOWED_DLQ_QUEUES:
                    try:
                        queue = Queue(qname, connection=conn)
                        queue_depths[qname] = _safe_int_metric(queue.count)
                        if queue_depths[qname]:
                            queue_waits[qname] = _queue_head_minutes(queue, conn)
                    except Exception:
                        queue_depths[qname] = None
                try:
                    failed_registries = [
                        (qname, FailedJobRegistry(qname, connection=conn)) for qname in _ALLOWED_DLQ_QUEUES
                    ]
                    counts = [_safe_int_metric(reg.count) for _, reg in failed_registries]
                    if None not in counts:
                        rq_failed_job_count = sum(counts)
                    for qname, reg in failed_registries:
                        if len(rq_dlq_jobs) >= 20:
                            break
                        try:
                            job_ids = list(reg.get_job_ids(0, 19 - len(rq_dlq_jobs)) or [])
                        except Exception:
                            job_ids = []
                        if not job_ids:
                            continue
                        try:
                            jobs = Job.fetch_many(job_ids, connection=conn)
                        except Exception:
                            jobs = []
                        for jid, job in zip(job_ids, jobs, strict=False):
                            if job is None:
                                rq_dlq_jobs.append(
                                    {
                                        "job_id": str(jid),
                                        "queue_name": qname,
                                        "func_name": "—",
                                        "ended_at": None,
                                        "exc_summary": "",
                                    }
                                )
                                continue
                            rq_dlq_jobs.append(
                                {
                                    "job_id": str(getattr(job, "id", jid)),
                                    "queue_name": qname,
                                    "func_name": str(getattr(job, "func_name", "") or "—"),
                                    "ended_at": getattr(job, "ended_at", None) or getattr(job, "created_at", None),
                                    "exc_summary": _scrub_traceback(getattr(job, "exc_info", "")),
                                }
                            )
                except Exception:
                    rq_failed_job_count = None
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

    redis_cache_status = _collect_cache_redis_status(rq_redis_url, rq_mem_stats)

    restricted_role = is_restricted_security_role(request.user)
    authorized = accessible_materials(request.user).select_related(None).prefetch_related(None).order_by()
    visible_ids = authorized.values("pk")
    active_materials = authorized if restricted_role else Material.objects.filter(deleted_at__isnull=True)
    mat_agg = active_materials.aggregate(
        material_count=Count("pk"),
        active_indexable_count=Count("pk", filter=Q(folder__isnull=True) | Q(folder__deleted_at__isnull=True)),
    )
    material_count = int(mat_agg["material_count"] or 0)
    active_indexable_count = int(mat_agg["active_indexable_count"] or 0)

    get_stats_fn = _compat(
        "get_index_stats",
        search_service.get_index_stats,
        search_service._ORIG_GET_INDEX_STATS,
        "library.search",
        "library.services.search",
    )
    telemetry_patched = get_hybrid_search_telemetry is not _ORIG_GET_HYBRID_TELEMETRY
    include_stats_in_tele = (
        telemetry_patched
        or (not search_enabled)
        or (search_available and get_stats_fn is search_service._ORIG_GET_INDEX_STATS)
    )
    hybrid_telemetry = get_hybrid_search_telemetry(include_index_stats=include_stats_in_tele)
    semantic_search_enabled = bool(hybrid_telemetry.get("semantic_enabled"))
    semantic_model = str(hybrid_telemetry.get("model") or "")
    semantic_dimensions = int(hybrid_telemetry.get("dimensions") or 0)
    embedding_circuit = hybrid_telemetry.get("embedding_circuit") or {
        "enabled": semantic_search_enabled,
        "state": "closed",
        "is_open": False,
        "failure_count": 0,
        "threshold": 5,
        "retry_after_seconds": 0,
    }

    meili_stats_available = False
    meili_index_exists = False
    meili_total_docs = None
    meili_doc_count = None
    meili_vector_count = None
    meili_vector_coverage_percent = None
    meili_is_indexing = False
    index_drift = None
    index_drift_abs = None
    tele_stats = hybrid_telemetry.get("index_stats") if isinstance(hybrid_telemetry, dict) else None
    if not restricted_role and (
        search_available or (isinstance(tele_stats, dict) and tele_stats.get("stats_available"))
    ):
        meili_stats = (
            tele_stats
            if (isinstance(tele_stats, dict) and get_stats_fn is search_service._ORIG_GET_INDEX_STATS)
            else get_stats_fn()
        )
        if not isinstance(meili_stats, dict):
            meili_stats = {}
        meili_stats_available = bool(meili_stats.get("stats_available"))
        meili_index_exists = bool(meili_stats.get("index_exists"))
        meili_total_docs = meili_stats.get("number_of_documents")
        active_docs = meili_stats.get("active_documents")
        meili_doc_count = active_docs if active_docs is not None else meili_total_docs
        meili_is_indexing = bool(meili_stats.get("is_indexing"))
        raw_emb = meili_stats.get("number_of_embeddings")
        if raw_emb is None:
            raw_emb = meili_stats.get("numberOfEmbeddings")
        if raw_emb is None and search_available and meili_stats_available and meili_index_exists:
            try:
                from ..services.search import meili as meili_mod

                stats_resp = search_service._meili_request(
                    "get",
                    requests,
                    f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/stats",
                    headers=meili_mod._headers(),
                    timeout=2,
                )
                if getattr(stats_resp, "ok", False):
                    stats_json = stats_resp.json()
                    if isinstance(stats_json, dict):
                        raw_emb = stats_json.get("numberOfEmbeddings")
            except Exception:
                raw_emb = None
        if isinstance(raw_emb, int) and not isinstance(raw_emb, bool) and raw_emb >= 0:
            meili_vector_count = raw_emb
            if active_indexable_count > 0:
                meili_vector_coverage_percent = round(
                    min(100.0, (meili_vector_count * 100.0) / active_indexable_count), 1
                )
            else:
                meili_vector_coverage_percent = 100.0 if meili_vector_count == 0 else 100.0
        if meili_doc_count is not None:
            index_drift = meili_doc_count - active_indexable_count
            index_drift_abs = abs(index_drift)

    orphan_stats = get_cached_orphan_storage(
        grace_hours=None,
        ttl_seconds=ORPHAN_STORAGE_CACHE_TTL,
        use_cache=use_orphan_cache,
        estimator=estimate_orphan_storage,
    )
    orphan_stored_file_count = int(orphan_stats.get("orphan_stored_file_count", 0) or 0)
    orphan_stored_file_bytes = int(orphan_stats.get("orphan_stored_file_bytes", 0) or 0)
    orphan_preview_count = int(orphan_stats.get("orphan_preview_count", 0) or 0)
    orphan_preview_bytes = int(orphan_stats.get("orphan_preview_bytes", 0) or 0)
    untracked_object_count = int(orphan_stats.get("untracked_object_count", 0) or 0)
    untracked_object_bytes = int(orphan_stats.get("untracked_object_bytes", 0) or 0)
    orphan_original_count = int(orphan_stats.get("orphan_original_count", 0) or 0)
    orphan_original_bytes = int(orphan_stats.get("orphan_original_bytes", 0) or 0)
    orphan_thumbnail_count = int(orphan_stats.get("orphan_thumbnail_count", 0) or 0)
    orphan_thumbnail_bytes = int(orphan_stats.get("orphan_thumbnail_bytes", 0) or 0)
    orphan_tiff_page_count = int(orphan_stats.get("orphan_tiff_page_count", 0) or 0)
    orphan_tiff_page_bytes = int(orphan_stats.get("orphan_tiff_page_bytes", 0) or 0)
    orphan_pending_upload_count = int(orphan_stats.get("orphan_pending_upload_count", 0) or 0)
    orphan_pending_upload_bytes = int(orphan_stats.get("orphan_pending_upload_bytes", 0) or 0)
    orphan_file_count = int(orphan_stats.get("orphan_file_count", 0) or 0)
    orphan_reclaimable_bytes = int(orphan_stats.get("orphan_reclaimable_bytes", 0) or 0)
    orphan_cached_at = orphan_stats.get("cached_at", "")
    orphan_cached_at_display = ""
    if orphan_cached_at:
        try:
            parsed_cached_at = datetime.fromisoformat(str(orphan_cached_at))
            if timezone.is_aware(parsed_cached_at):
                parsed_cached_at = timezone.localtime(parsed_cached_at)
            orphan_cached_at_display = parsed_cached_at.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            orphan_cached_at_display = str(orphan_cached_at)
    referenced_bytes = max(0, storage_bytes - orphan_stored_file_bytes)

    q = connection.ops.quote_name
    mv_table = q(MaterialVersion._meta.db_table)
    sf_table = q(StoredFile._meta.db_table)
    m2m_table = q(Material.groups.through._meta.db_table)
    storage_filter = ""
    storage_params = ()
    if restricted_role:
        ids_sql, storage_params = visible_ids.query.sql_with_params()
        storage_filter = f" AND mv.material_id IN ({ids_sql})"
    group_bytes_sql = (
        f"SELECT sub.ag_id, COALESCE(SUM(sub.file_size), 0) "
        f"FROM ("
        f"SELECT DISTINCT m2m.{q('archivegroup_id')} AS ag_id, "
        f"mv.{q('stored_file_id')} AS stored_file_id, "
        f"sf.{q('file_size')} AS file_size "
        f"FROM {mv_table} mv "
        f"INNER JOIN {sf_table} sf ON sf.{q('id')} = mv.{q('stored_file_id')} "
        f"INNER JOIN {m2m_table} m2m ON m2m.{q('material_id')} = mv.{q('material_id')} "
        f"WHERE mv.{q('stored_file_id')} IS NOT NULL{storage_filter}"
        f") sub "
        f"GROUP BY sub.ag_id"
    )
    group_bytes_map: dict[int, int] = {}
    with connection.cursor() as cursor:
        cursor.execute(group_bytes_sql, storage_params)
        for group_id, total_bytes in cursor.fetchall():
            if group_id is not None:
                group_bytes_map[int(group_id)] = int(total_bytes or 0)

    group_storage_rows = []
    storage_groups = ArchiveGroup.objects.all()
    material_filter = Q(materials__deleted_at__isnull=True)
    if restricted_role:
        storage_groups = accessible_groups(request.user)
        material_filter = Q(materials__in=visible_ids)
    groups_storage_qs = storage_groups.annotate(
        material_count=Count("materials", filter=material_filter, distinct=True)
    ).order_by("name")
    groups_list = list(groups_storage_qs)
    for group in groups_list:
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
    group_count = sum(1 for grp in groups_list if grp.is_active)

    stale_cutoff = timezone.now() - timedelta(minutes=getattr(settings, "STALE_PROCESSING_MINUTES", 15))
    # Byte length distinguishes empty text without decoding every long UTF-8 PDF.
    empty_pdf = Q(Exact(Coalesce(Length("extracted_text"), 0), 0))
    if connection.vendor == "postgresql":
        from django.db.models import Func, IntegerField

        empty_pdf = Q(Exact(Func("extracted_text", function="OCTET_LENGTH", output_field=IntegerField()), 0))
    versions = MaterialVersion.objects.all()
    if restricted_role:
        versions = versions.filter(material_id__in=visible_ids)
    version_stats = versions.aggregate(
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
        empty_text_pdf_count=Count(
            "pk",
            filter=active_current_pdf_q & empty_pdf,
        ),
        missing_chunk_pdf_count=Count(
            "pk",
            filter=active_current_pdf_q & (~has_page_chunk_q | has_null_page_chunk_q),
        ),
        unscanned_active_version_count=Count(
            "pk",
            filter=visible_version_q & Q(current_for__isnull=False) & Q(security_flags={}),
        ),
        unscanned_version_count=Count(
            "pk",
            filter=Q(security_flags={}),
        ),
    )
    failed_count = version_stats["failed_count"] or 0
    pending_count = version_stats["pending_count"] or 0
    stale_processing_count = version_stats["stale_processing_count"] or 0
    empty_text_pdf_count = int(version_stats["empty_text_pdf_count"] or 0)
    missing_chunk_pdf_count = int(version_stats["missing_chunk_pdf_count"] or 0)
    unscanned_active_version_count = int(version_stats["unscanned_active_version_count"] or 0)
    unscanned_version_count = int(version_stats["unscanned_version_count"] or 0)
    failed_versions = (
        list(
            MaterialVersion.objects.filter(
                visible_version_q,
                material_id__in=visible_ids,
                status=MaterialVersion.Status.FAILED,
            )
            .select_related("material")
            .defer("extracted_text")
            .order_by("-created_at")[:15]
        )
        if failed_count > 0
        else []
    )
    gc_last_result = request.session.pop("system_gc_result", None) if hasattr(request, "session") else None
    maintenance_stale_hours = max(1, int(getattr(settings, "MAINTENANCE_STALE_HOURS", 24) or 24))
    latest_maintenance_log = (
        AuditLog.objects.filter(action="system.maintenance")
        .only("id", "created_at")
        .order_by("-created_at", "-pk")
        .first()
    )
    maintenance_heartbeat = _build_maintenance_heartbeat(
        latest_maintenance_log,
        stale_hours=maintenance_stale_hours,
    )
    sensitivity_mismatch_groups = [grp for grp in groups_list if _has_sensitivity_name_mismatch(grp)]

    context = {
        "can_manage_system": can_manage,
        "can_manage_groups": not restricted_role,
        "restricted_role": restricted_role,
        "is_auditor": is_auditor,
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
        "orphan_tiff_page_count": orphan_tiff_page_count,
        "orphan_tiff_page_bytes": orphan_tiff_page_bytes,
        "orphan_pending_upload_count": orphan_pending_upload_count,
        "orphan_pending_upload_bytes": orphan_pending_upload_bytes,
        "orphan_cached_at": orphan_cached_at,
        "orphan_cached_at_display": orphan_cached_at_display,
        "group_storage_rows": group_storage_rows,
        "storage_progress_max": storage_progress_max,
        "material_count": material_count,
        "version_count": version_stats["version_count"] or 0,
        "pending_count": pending_count,
        "failed_count": failed_count,
        "stale_processing_count": stale_processing_count,
        "empty_text_pdf_count": empty_text_pdf_count,
        "missing_chunk_pdf_count": missing_chunk_pdf_count,
        "unscanned_active_version_count": unscanned_active_version_count,
        "unscanned_version_count": unscanned_version_count,
        "failed_versions": failed_versions,
        "user_count": get_user_model().objects.filter(is_active=True).count(),
        "group_count": group_count,
        "search_enabled": search_enabled,
        "search_available": search_available,
        "meili_circuit": meili_circuit,
        "active_indexable_count": active_indexable_count,
        "meili_stats_available": meili_stats_available,
        "meili_index_exists": meili_index_exists,
        "meili_total_docs": meili_total_docs,
        "meili_doc_count": meili_doc_count,
        "meili_vector_count": meili_vector_count,
        "meili_vector_coverage_percent": meili_vector_coverage_percent,
        "meili_is_indexing": meili_is_indexing,
        "index_drift": index_drift,
        "index_drift_abs": index_drift_abs,
        "semantic_search_enabled": semantic_search_enabled,
        "semantic_model": semantic_model,
        "semantic_dimensions": semantic_dimensions,
        "embedding_circuit": embedding_circuit,
        "queue_mode": queue_mode,
        "redis_available": redis_available,
        "redis_cache_status": redis_cache_status,
        "rq_worker_count": rq_worker_count,
        "rq_queue_depth": queue_depths["default"],
        "rq_search_queue_depth": queue_depths["search"],
        "rq_notifications_queue_depth": queue_depths["notifications"],
        "rq_ocr_queue_depth": queue_depths["ocr"],
        "rq_wait_minutes": queue_waits,
        "rq_failed_job_count": rq_failed_job_count,
        "rq_dlq_jobs": rq_dlq_jobs,
        "config_matrix": _build_config_overview_matrix(),
        "gc_last_result": gc_last_result,
        "backup_status": _read_backup_status(),
        "maintenance_heartbeat": maintenance_heartbeat,
        "sensitivity_mismatch_groups": sensitivity_mismatch_groups,
        "low_disk": usage.free < 2 * 1024 * 1024 * 1024,
    }
    return render(request, "library/system_status.html", context)


@login_required
@require_POST
def system_reindex_search(request):
    _, can_manage, _ = _system_access_flags(request.user)
    if not can_manage:
        raise Http404
    if not settings.MEILI_ENABLED:
        messages.info(request, "全文搜索引擎当前已关闭（MEILI_ENABLED=0），无需重建索引。")
        return redirect("system_status")

    reset_meili_circuit()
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
    _, can_manage, _ = _system_access_flags(request.user)
    if not can_manage:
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
        messages.success(request, f"已自动重置 {recovered} 个超时任务，可在下方或资料详情页重试。")
    else:
        messages.info(request, "当前没有超时停滞的处理任务。")
    return redirect("system_status")
