from __future__ import annotations

import logging
import math
import threading
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

HTTP_METHODS: tuple[str, ...] = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "OTHER")
HTTP_LATENCY_BUCKETS: tuple[float, ...] = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
RQ_QUEUES_TELEMETRY: tuple[str, ...] = ("default", "search", "notifications", "ocr")

HTTP_STATUS_CLASSES: tuple[str, ...] = ("2xx", "3xx", "4xx", "5xx", "other")
RQ_JOB_STATUSES: tuple[str, ...] = ("ok", "failed", "retried")
OCR_OUTCOMES: tuple[str, ...] = ("ok", "partial", "unavailable", "failed")
LIBREOFFICE_OUTCOMES: tuple[str, ...] = ("ok", "failed", "timeout")

_HTTP_METHOD_SET = frozenset(HTTP_METHODS)
_RQ_QUEUE_SET = frozenset(RQ_QUEUES_TELEMETRY)
_RQ_STATUS_SET = frozenset(RQ_JOB_STATUSES)
_OCR_OUTCOME_SET = frozenset(OCR_OUTCOMES)
_LIBREOFFICE_OUTCOME_SET = frozenset(LIBREOFFICE_OUTCOMES)
_LATENCY_BUCKET_LABELS: tuple[tuple[float, str], ...] = tuple((b, str(b)) for b in HTTP_LATENCY_BUCKETS)

DEFAULT_TELEMETRY_REDIS_KEY = "teaminfo:telemetry:v1"
DEFAULT_TELEMETRY_TTL_SECONDS = 7 * 24 * 3600

_INPROC_LOCK = threading.Lock()
_INPROC_COUNTERS: dict[str, int] = {}
_INPROC_FLOATS: dict[str, float] = {}
_REDIS_CLIENTS: dict[str, Any] = {}


def _telemetry_enabled() -> bool:
    return bool(getattr(settings, "TELEMETRY_ENABLED", True))


def _telemetry_redis_key() -> str:
    raw = str(getattr(settings, "TELEMETRY_REDIS_KEY", DEFAULT_TELEMETRY_REDIS_KEY) or "").strip()
    return raw or DEFAULT_TELEMETRY_REDIS_KEY


def _telemetry_ttl_seconds() -> int:
    try:
        ttl = int(getattr(settings, "TELEMETRY_TTL_SECONDS", DEFAULT_TELEMETRY_TTL_SECONDS))
    except (TypeError, ValueError):
        ttl = DEFAULT_TELEMETRY_TTL_SECONDS
    return max(60, ttl)


def _normalize_http_method(method: str | None) -> str:
    if not isinstance(method, str):
        return "OTHER"
    normalized = method.strip().upper()
    return normalized if normalized in _HTTP_METHOD_SET else "OTHER"


def _normalize_status_class(status_code: int | str | None) -> str:
    if isinstance(status_code, bool) or status_code is None:
        return "other"
    try:
        code = int(status_code)
    except (TypeError, ValueError):
        return "other"
    if 200 <= code < 300:
        return "2xx"
    if 300 <= code < 400:
        return "3xx"
    if 400 <= code < 500:
        return "4xx"
    if 500 <= code < 600:
        return "5xx"
    return "other"


def _normalize_non_negative_float(value: float | int | None) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(num) or num < 0.0:
        return 0.0
    return num


def _normalize_rq_queue(queue: str | None) -> str:
    if not isinstance(queue, str):
        return "default"
    q = queue.strip().lower()
    return q if q in _RQ_QUEUE_SET else "default"


def _normalize_rq_status(status: str | None) -> str:
    if not isinstance(status, str):
        return "failed"
    s = status.strip().lower()
    if s in _RQ_STATUS_SET:
        return s
    if s in {"success", "succeeded"}:
        return "ok"
    if s in {"retry", "retrying"}:
        return "retried"
    return "failed"


def _normalize_ocr_outcome(outcome: str | None) -> str:
    if not isinstance(outcome, str):
        return "failed"
    o = outcome.strip().lower()
    return o if o in _OCR_OUTCOME_SET else "failed"


def _normalize_libreoffice_outcome(outcome: str | None) -> str:
    if not isinstance(outcome, str):
        return "failed"
    o = outcome.strip().lower()
    return o if o in _LIBREOFFICE_OUTCOME_SET else "failed"


def _is_valid_redis_url(url: str) -> bool:
    if not url:
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme not in {"redis", "rediss", "unix"}:
        return False
    if parsed.scheme != "unix" and (not parsed.hostname or parsed.port == 0):
        return False
    return True


def _get_redis_client() -> Any | None:
    try:
        cache_backend = getattr(cache, "_cache", None)
        if cache_backend is not None and callable(getattr(cache_backend, "get_client", None)):
            return cache_backend.get_client(write=True)
        django_redis_client = getattr(cache, "client", None)
        if django_redis_client is not None and callable(getattr(django_redis_client, "get_client", None)):
            return django_redis_client.get_client(write=True)
    except Exception:
        logger.debug("Telemetry Django cache Redis client lookup failed", exc_info=True)

    if getattr(settings, "TESTING", False):
        return None

    redis_url = str(getattr(settings, "REDIS_CACHE_URL", "") or getattr(settings, "REDIS_URL", "") or "").strip()
    if not redis_url and not getattr(settings, "DEV_SYNC_FILE_PROCESSING", False):
        rq_queues = getattr(settings, "RQ_QUEUES", {}) or {}
        if isinstance(rq_queues, dict):
            redis_url = str((rq_queues.get("default") or {}).get("URL", "") or "").strip()

    if not _is_valid_redis_url(redis_url):
        return None

    try:
        import redis

        from_url_fn = getattr(redis, "from_url", None)
        if not callable(from_url_fn):
            return None

        is_mock = hasattr(from_url_fn, "assert_called") or hasattr(from_url_fn, "return_value")
        cache_key = f"{redis_url}:{id(from_url_fn)}"
        if not is_mock:
            with _INPROC_LOCK:
                cached = _REDIS_CLIENTS.get(cache_key)
                if cached is not None:
                    return cached

        timeout = float(getattr(settings, "TELEMETRY_REDIS_TIMEOUT_SECONDS", 0.5))
        timeout = max(0.1, min(timeout, 5.0))
        client = from_url_fn(redis_url, socket_connect_timeout=timeout, socket_timeout=timeout)
        if client is not None and not is_mock:
            with _INPROC_LOCK:
                _REDIS_CLIENTS.setdefault(cache_key, client)
                return _REDIS_CLIENTS[cache_key]
        return client
    except Exception:
        logger.debug("Telemetry direct Redis client creation failed", exc_info=True)
        return None


def _record_inproc(int_increments: list[tuple[str, int]], float_increments: list[tuple[str, float]]) -> None:
    with _INPROC_LOCK:
        for field, inc in int_increments:
            _INPROC_COUNTERS[field] = _INPROC_COUNTERS.get(field, 0) + inc
        for field, inc in float_increments:
            _INPROC_FLOATS[field] = _INPROC_FLOATS.get(field, 0.0) + inc


def _record_increments(int_increments: list[tuple[str, int]], float_increments: list[tuple[str, float]]) -> None:
    if not int_increments and not float_increments:
        return
    client = _get_redis_client()
    if client is not None:
        try:
            redis_key = _telemetry_redis_key()
            ttl = _telemetry_ttl_seconds()
            pipe = client.pipeline(transaction=False)
            for field, inc in int_increments:
                pipe.hincrby(redis_key, field, inc)
            for field, inc in float_increments:
                pipe.hincrbyfloat(redis_key, field, inc)
            pipe.expire(redis_key, ttl)
            pipe.execute()
            return
        except Exception:
            logger.debug("Telemetry Redis pipeline failed; falling back to in-process counters", exc_info=True)

    _record_inproc(int_increments, float_increments)


def record_http_metric(method: str, status_code: int, duration_seconds: float) -> None:
    try:
        if not _telemetry_enabled():
            return
        norm_method = _normalize_http_method(method)
        status_class = _normalize_status_class(status_code)
        dur = _normalize_non_negative_float(duration_seconds)

        int_increments: list[tuple[str, int]] = [
            (f"http:req:{norm_method}|{status_class}", 1),
            ("http:count", 1),
        ]
        for threshold, label in _LATENCY_BUCKET_LABELS:
            if dur <= threshold:
                int_increments.append((f"http:le:{label}", 1))
        int_increments.append(("http:le:+Inf", 1))

        float_increments: list[tuple[str, float]] = [("http:sum", dur)]
        _record_increments(int_increments, float_increments)
    except Exception:
        logger.debug("record_http_metric failed unexpectedly", exc_info=True)


def record_rq_job_metric(queue: str, status: str, duration_seconds: float | None = None) -> None:
    try:
        if not _telemetry_enabled():
            return
        norm_queue = _normalize_rq_queue(queue)
        norm_status = _normalize_rq_status(status)

        int_increments: list[tuple[str, int]] = [(f"rq:job:{norm_queue}|{norm_status}", 1)]
        float_increments: list[tuple[str, float]] = []
        if duration_seconds is not None and not isinstance(duration_seconds, bool):
            dur = _normalize_non_negative_float(duration_seconds)
            int_increments.append((f"rq:dcnt:{norm_queue}", 1))
            float_increments.append((f"rq:dsum:{norm_queue}", dur))

        _record_increments(int_increments, float_increments)
    except Exception:
        logger.debug("record_rq_job_metric failed unexpectedly", exc_info=True)


def record_ocr_metric(outcome: str) -> None:
    try:
        if not _telemetry_enabled():
            return
        norm_outcome = _normalize_ocr_outcome(outcome)
        _record_increments([(f"ocr:{norm_outcome}", 1)], [])
    except Exception:
        logger.debug("record_ocr_metric failed unexpectedly", exc_info=True)


def record_libreoffice_metric(outcome: str) -> None:
    try:
        if not _telemetry_enabled():
            return
        norm_outcome = _normalize_libreoffice_outcome(outcome)
        _record_increments([(f"lo:{norm_outcome}", 1)], [])
    except Exception:
        logger.debug("record_libreoffice_metric failed unexpectedly", exc_info=True)


def _empty_snapshot() -> dict[str, Any]:
    return {
        "http_requests": {},
        "http_latency_buckets": {**{label: 0 for _, label in _LATENCY_BUCKET_LABELS}, "+Inf": 0},
        "http_latency_sum": 0.0,
        "http_latency_count": 0,
        "rq_jobs": {f"{q}|{s}": 0 for q in RQ_QUEUES_TELEMETRY for s in RQ_JOB_STATUSES},
        "rq_duration_sum": {q: 0.0 for q in RQ_QUEUES_TELEMETRY},
        "rq_duration_count": {q: 0 for q in RQ_QUEUES_TELEMETRY},
        "ocr_runs": {o: 0 for o in OCR_OUTCOMES},
        "libreoffice_runs": {o: 0 for o in LIBREOFFICE_OUTCOMES},
    }


def _parse_int(value: Any) -> int:
    try:
        if isinstance(value, (bytes, bytearray)):
            value = value.decode("utf-8", errors="replace")
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return 0


def _parse_float(value: Any) -> float:
    try:
        if isinstance(value, (bytes, bytearray)):
            value = value.decode("utf-8", errors="replace")
        num = float(value)
        return num if math.isfinite(num) and num >= 0.0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def _apply_field_to_snapshot(snapshot: dict[str, Any], field: str, raw_value: Any) -> None:
    if field.startswith("http:req:"):
        key = field[len("http:req:") :]
        if "|" in key:
            method_part, status_part = key.split("|", 1)
            if status_part in HTTP_STATUS_CLASSES:
                norm_key = f"{_normalize_http_method(method_part)}|{status_part}"
                snapshot["http_requests"][norm_key] = snapshot["http_requests"].get(norm_key, 0) + _parse_int(raw_value)
    elif field.startswith("http:le:"):
        label = field[len("http:le:") :]
        if label in snapshot["http_latency_buckets"]:
            snapshot["http_latency_buckets"][label] = _parse_int(raw_value)
    elif field == "http:sum":
        snapshot["http_latency_sum"] = _parse_float(raw_value)
    elif field == "http:count":
        snapshot["http_latency_count"] = _parse_int(raw_value)
    elif field.startswith("rq:job:"):
        key = field[len("rq:job:") :]
        if key in snapshot["rq_jobs"]:
            snapshot["rq_jobs"][key] = _parse_int(raw_value)
    elif field.startswith("rq:dsum:"):
        queue = field[len("rq:dsum:") :]
        if queue in snapshot["rq_duration_sum"]:
            snapshot["rq_duration_sum"][queue] = _parse_float(raw_value)
    elif field.startswith("rq:dcnt:"):
        queue = field[len("rq:dcnt:") :]
        if queue in snapshot["rq_duration_count"]:
            snapshot["rq_duration_count"][queue] = _parse_int(raw_value)
    elif field.startswith("ocr:"):
        outcome = field[len("ocr:") :]
        if outcome in snapshot["ocr_runs"]:
            snapshot["ocr_runs"][outcome] = _parse_int(raw_value)
    elif field.startswith("lo:"):
        outcome = field[len("lo:") :]
        if outcome in snapshot["libreoffice_runs"]:
            snapshot["libreoffice_runs"][outcome] = _parse_int(raw_value)


def read_prometheus_telemetry() -> dict[str, Any]:
    snapshot = _empty_snapshot()
    try:
        if not _telemetry_enabled():
            return snapshot

        client = _get_redis_client()
        if client is not None:
            try:
                raw_map = client.hgetall(_telemetry_redis_key())
                if isinstance(raw_map, dict):
                    for raw_k, raw_v in raw_map.items():
                        field = (
                            raw_k.decode("utf-8", errors="replace")
                            if isinstance(raw_k, (bytes, bytearray))
                            else str(raw_k)
                        )
                        _apply_field_to_snapshot(snapshot, field, raw_v)
                    return snapshot
            except Exception:
                logger.debug("Telemetry Redis read failed; falling back to in-process counters", exc_info=True)

        with _INPROC_LOCK:
            int_copy = dict(_INPROC_COUNTERS)
            float_copy = dict(_INPROC_FLOATS)

        for field, val in int_copy.items():
            _apply_field_to_snapshot(snapshot, field, val)
        for field, val in float_copy.items():
            _apply_field_to_snapshot(snapshot, field, val)
        return snapshot
    except Exception:
        logger.debug("read_prometheus_telemetry failed unexpectedly", exc_info=True)
        return _empty_snapshot()


def reset_telemetry_for_tests() -> None:
    with _INPROC_LOCK:
        _INPROC_COUNTERS.clear()
        _INPROC_FLOATS.clear()
        _REDIS_CLIENTS.clear()
    try:
        client = _get_redis_client()
        if client is not None:
            client.delete(_telemetry_redis_key())
    except Exception:
        logger.debug("Telemetry Redis reset failed", exc_info=True)
