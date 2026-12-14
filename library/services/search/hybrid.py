from collections.abc import Sequence
import hashlib
import json
import logging
import math
import sys
import time
import urllib.error
import urllib.request

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

HYBRID_EMBED_BATCH_SIZE = 32
HYBRID_EMBED_CACHE_TTL = 604800
HYBRID_QUERY_EMBED_CACHE_TTL = 60
EMBEDDING_TIMEOUT_SECONDS = 10
EMBEDDING_QUERY_TIMEOUT_SECONDS = 2
EMBEDDING_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
EMBEDDING_SINGLE_MAX_RESPONSE_BYTES = 512 * 1024

_EMB_CB_OPEN_KEY = "teaminfo:emb_circuit:open:v1"
_EMB_CB_FAIL_KEY = "teaminfo:emb_circuit:fail:v1"
EMBEDDING_CB_FAILURE_THRESHOLD = 5
EMBEDDING_CB_OPEN_SECONDS = 30
EMBEDDING_CB_FAILURE_WINDOW_SECONDS = 60


def _compat_hybrid(name: str, local_obj, orig_obj):
    if local_obj is not orig_obj:
        return local_obj
    for mod_name in ("library.services.search", "library.search"):
        shim = sys.modules.get(mod_name)
        if shim is not None:
            shim_obj = getattr(shim, name, orig_obj)
            if shim_obj is not orig_obj:
                return shim_obj
    return local_obj


def is_semantic_search_enabled() -> bool:
    return bool(
        getattr(settings, "SEMANTIC_SEARCH_ENABLED", False)
        and str(getattr(settings, "EMBEDDING_API_URL", "") or "").strip()
    )


def _emb_cb_settings() -> tuple[int, int, int]:
    threshold = max(1, int(getattr(settings, "EMBEDDING_CB_FAILURE_THRESHOLD", EMBEDDING_CB_FAILURE_THRESHOLD)))
    open_seconds = max(1, int(getattr(settings, "EMBEDDING_CB_OPEN_SECONDS", EMBEDDING_CB_OPEN_SECONDS)))
    window_seconds = max(
        1,
        int(getattr(settings, "EMBEDDING_CB_FAILURE_WINDOW_SECONDS", EMBEDDING_CB_FAILURE_WINDOW_SECONDS)),
    )
    return threshold, open_seconds, window_seconds


def get_embedding_circuit_state() -> dict:
    threshold, open_seconds, _ = _emb_cb_settings()
    open_payload = None
    fail_count = 0
    try:
        open_payload = cache.get(_EMB_CB_OPEN_KEY)
        raw_fail = cache.get(_EMB_CB_FAIL_KEY)
        if isinstance(raw_fail, int):
            fail_count = max(0, raw_fail)
    except Exception:
        open_payload = None
        fail_count = 0

    now_ts = time.time()
    is_open = False
    opened_at = None
    retry_after = 0
    last_error = ""
    if isinstance(open_payload, dict):
        opened_at = open_payload.get("opened_at")
        expires_at = open_payload.get("expires_at")
        last_error = str(open_payload.get("last_error") or "")
        if isinstance(expires_at, (int, float)) and expires_at > now_ts:
            is_open = True
            retry_after = max(1, int(expires_at - now_ts))
            fail_count = max(fail_count, int(open_payload.get("failure_count") or threshold))
        elif open_payload.get("open"):
            is_open = True
            retry_after = open_seconds

    return {
        "enabled": is_semantic_search_enabled(),
        "state": "open" if is_open else "closed",
        "is_open": is_open,
        "failure_count": fail_count,
        "threshold": threshold,
        "open_seconds": open_seconds,
        "opened_at": opened_at,
        "retry_after_seconds": retry_after,
        "last_error": last_error,
    }


def is_embedding_circuit_open() -> bool:
    if not is_semantic_search_enabled():
        return False
    return bool(get_embedding_circuit_state()["is_open"])


def record_embedding_failure(reason: str = "") -> dict:
    threshold, open_seconds, window_seconds = _emb_cb_settings()
    clean_reason = str(reason or "request_error")[:80]
    now_ts = time.time()
    fail_count = 1
    try:
        if not cache.add(_EMB_CB_FAIL_KEY, 1, timeout=window_seconds):
            try:
                fail_count = int(cache.incr(_EMB_CB_FAIL_KEY))
            except Exception:
                prev = cache.get(_EMB_CB_FAIL_KEY)
                fail_count = (int(prev) if isinstance(prev, int) else 0) + 1
                cache.set(_EMB_CB_FAIL_KEY, fail_count, timeout=window_seconds)
        if fail_count >= threshold:
            payload = {
                "open": True,
                "opened_at": now_ts,
                "expires_at": now_ts + open_seconds,
                "failure_count": fail_count,
                "last_error": clean_reason,
            }
            cache.set(_EMB_CB_OPEN_KEY, payload, timeout=open_seconds)
            logger.warning(
                "search.embedding_circuit_opened failures=%s open_seconds=%s reason=%s",
                fail_count,
                open_seconds,
                clean_reason,
            )
    except Exception:
        logger.debug("Could not update embedding circuit breaker state", exc_info=True)
    return get_embedding_circuit_state()


def record_embedding_success() -> None:
    try:
        cache.delete_many([_EMB_CB_OPEN_KEY, _EMB_CB_FAIL_KEY])
    except Exception:
        try:
            cache.delete(_EMB_CB_OPEN_KEY)
            cache.delete(_EMB_CB_FAIL_KEY)
        except Exception:
            pass


def reset_embedding_circuit() -> None:
    record_embedding_success()


def build_meili_embedders_config() -> dict | None:
    if not is_semantic_search_enabled():
        return None
    dimensions = max(1, int(getattr(settings, "EMBEDDING_DIMENSIONS", 1024)))
    return {
        "default": {
            "source": "userProvided",
            "dimensions": dimensions,
        }
    }


EMBEDDING_MAX_TEXT_CHARS = 6000
EMBEDDING_BODY_HEAD_RATIO = 0.45
EMBEDDING_BODY_MID_RATIO = 0.25


def _sample_embedding_body(raw_text: str, budget: int) -> str:
    if budget <= 0 or not raw_text:
        return ""
    total_len = len(raw_text)
    if total_len <= budget:
        return raw_text.strip()
    if budget < 120:
        return raw_text[:budget].strip()
    sep = "\n...\n"
    avail = budget - len(sep) * 2
    if avail < 60:
        return raw_text[:budget].strip()
    head_len = max(20, int(avail * EMBEDDING_BODY_HEAD_RATIO))
    mid_len = max(20, int(avail * EMBEDDING_BODY_MID_RATIO))
    tail_len = max(20, avail - head_len - mid_len)
    head = raw_text[:head_len].strip()
    mid_start = max(head_len, (total_len - mid_len) // 2)
    mid = raw_text[mid_start : mid_start + mid_len].strip()
    tail_start = max(mid_start + mid_len, total_len - tail_len)
    tail = raw_text[tail_start:].strip()
    segments = [seg for seg in (head, mid, tail) if seg]
    if not segments:
        return ""
    return sep.join(segments)[:budget]


def build_embedding_text_for_material(material, version=None) -> str:
    if material is None:
        return ""
    ver = version if version is not None else getattr(material, "current_version", None)
    parts: list[str] = []
    if getattr(material, "title", ""):
        parts.append(str(material.title).strip())
    if getattr(material, "tags", ""):
        parts.append(str(material.tags).strip())
    if getattr(material, "description", ""):
        parts.append(str(material.description).strip()[:1000])
    pub = getattr(material, "publication", None) if getattr(material, "record_type", "") == "publication" else None
    if pub is not None:
        if getattr(pub, "authors", ""):
            parts.append(str(pub.authors).strip()[:400])
        if getattr(pub, "displayed_journal", ""):
            parts.append(str(pub.displayed_journal).strip()[:200])
    header = "\n".join(part for part in parts if part)[:EMBEDDING_MAX_TEXT_CHARS]
    raw_body = getattr(ver, "extracted_text", "") if ver is not None else ""
    if raw_body:
        sep_cost = 1 if header else 0
        body_budget = max(0, EMBEDDING_MAX_TEXT_CHARS - len(header) - sep_cost)
        body_sample = _sample_embedding_body(str(raw_body), body_budget)
        if body_sample:
            return (
                f"{header}\n{body_sample}"[:EMBEDDING_MAX_TEXT_CHARS]
                if header
                else body_sample[:EMBEDDING_MAX_TEXT_CHARS]
            )
    return header


def _validate_vector(candidate, expected_dim: int = 0) -> list[float] | None:
    if not isinstance(candidate, list) or not candidate:
        return None
    vector: list[float] = []
    for item in candidate:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        val = float(item)
        if not math.isfinite(val):
            return None
        vector.append(val)
    if expected_dim > 0 and len(vector) != expected_dim:
        return None
    return vector


def _extract_vector_from_response(payload) -> list[float] | None:
    candidate = None
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            candidate = data[0].get("embedding")
        elif isinstance(payload.get("embedding"), list):
            candidate = payload.get("embedding")
        elif isinstance(payload.get("embeddings"), list) and payload["embeddings"]:
            first = payload["embeddings"][0]
            if isinstance(first, list):
                candidate = first
    elif isinstance(payload, list):
        if payload and isinstance(payload[0], list):
            candidate = payload[0]
        else:
            candidate = payload

    return _validate_vector(candidate)


def _extract_vectors_from_batch_response(payload, count: int, expected_dim: int = 0) -> list[list[float] | None] | None:
    if count <= 0:
        return []
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            results: list[list[float] | None] = [None] * count
            for fallback_idx, item in enumerate(data):
                if not isinstance(item, dict):
                    continue
                raw_idx = item.get("index", fallback_idx)
                if isinstance(raw_idx, bool) or not isinstance(raw_idx, int) or not (0 <= raw_idx < count):
                    continue
                results[raw_idx] = _validate_vector(item.get("embedding"), expected_dim)
            return results
        embeddings = payload.get("embeddings")
        if isinstance(embeddings, list):
            results = [None] * count
            for idx, raw_vec in enumerate(embeddings[:count]):
                results[idx] = _validate_vector(raw_vec, expected_dim)
            return results
        if count == 1 and isinstance(payload.get("embedding"), list):
            return [_validate_vector(payload.get("embedding"), expected_dim)]
    elif isinstance(payload, list) and payload and isinstance(payload[0], list):
        results = [None] * count
        for idx, raw_vec in enumerate(payload[:count]):
            results[idx] = _validate_vector(raw_vec, expected_dim)
        return results
    return None


def _embedding_cache_enabled(use_cache: bool | None) -> bool:
    if use_cache is not None:
        return bool(use_cache)
    return not bool(getattr(settings, "TESTING", False))


def _embedding_model_and_dim() -> tuple[str, str, int]:
    model = str(getattr(settings, "EMBEDDING_MODEL", "") or "").strip()
    model_hash = hashlib.sha256(model.encode("utf-8")).hexdigest()[:16]
    dim = int(getattr(settings, "EMBEDDING_DIMENSIONS", 0) or 0)
    return model, model_hash, dim


def _embed_cache_key(normalized_text: str, *, model_hash: str, dim: int) -> str:
    digest = hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()
    return f"teaminfo:emb:v1:{model_hash}:{dim}:{digest}"


def _query_embed_cache_key(cleaned_query: str, *, model_hash: str, dim: int) -> str:
    digest = hashlib.sha256(cleaned_query.encode("utf-8")).hexdigest()
    return f"teaminfo:qemb:v1:{model_hash}:{dim}:{digest}"


def _is_ollama_legacy_embeddings_url(url: str) -> bool:
    lowered_path = url.split("?", 1)[0].rstrip("/").lower()
    return lowered_path.endswith("/api/embeddings")


def _read_bounded_response(resp, max_bytes: int) -> bytes | None:
    try:
        raw = resp.read(max_bytes + 1)
    except TypeError:
        raw = resp.read()
    if not isinstance(raw, (bytes, bytearray)):
        return None
    if len(raw) > max_bytes:
        logger.warning("search.embedding_response_too_large bytes=%s max=%s", len(raw), max_bytes)
        return None
    return bytes(raw)


def fetch_embedding(text: str, *, timeout: float | None = None) -> list[float] | None:
    if not is_semantic_search_enabled():
        return None
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    url = str(getattr(settings, "EMBEDDING_API_URL", "") or "").strip()
    if not url.startswith(("http://", "https://")):
        return None
    if is_embedding_circuit_open():
        return None

    model = str(getattr(settings, "EMBEDDING_MODEL", "") or "").strip()
    api_key = str(getattr(settings, "EMBEDDING_API_KEY", "") or "").strip()
    expected_dim = int(getattr(settings, "EMBEDDING_DIMENSIONS", 0) or 0)
    eff_timeout = float(
        timeout if timeout is not None else getattr(settings, "EMBEDDING_TIMEOUT_SECONDS", EMBEDDING_TIMEOUT_SECONDS)
    )
    eff_timeout = max(0.2, eff_timeout)

    raw_max = getattr(settings, "EMBEDDING_MAX_RESPONSE_BYTES", None)
    if raw_max is not None:
        max_bytes = max(1, min(EMBEDDING_SINGLE_MAX_RESPONSE_BYTES, int(raw_max)))
    else:
        max_bytes = EMBEDDING_SINGLE_MAX_RESPONSE_BYTES

    if _is_ollama_legacy_embeddings_url(url):
        body_dict: dict = {"prompt": cleaned}
    else:
        body_dict = {"input": cleaned}
        if bool(getattr(settings, "EMBEDDING_SEND_DIMENSIONS", False)) and expected_dim > 0:
            body_dict["dimensions"] = expected_dim
    if model:
        body_dict["model"] = model

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(
        url,
        data=json.dumps(body_dict, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
            status = getattr(resp, "status", 200)
            if status >= 400:
                if status >= 500 or status == 429:
                    record_embedding_failure(f"http_{status}")
                return None
            raw = _read_bounded_response(resp, max_bytes)
            if raw is None:
                record_embedding_failure("response_too_large")
                return None
        payload = json.loads(raw.decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
        record_embedding_failure(type(exc).__name__)
        logger.warning("search.embedding_fallback err=%s", type(exc).__name__)
        return None

    vec = _extract_vector_from_response(payload)
    if vec is None:
        record_embedding_failure("invalid_payload")
        logger.warning("search.embedding_invalid_payload")
        return None
    if expected_dim > 0 and len(vec) != expected_dim:
        logger.warning("search.embedding_dim_mismatch got=%s expected=%s", len(vec), expected_dim)
        return None
    record_embedding_success()
    return vec


def fetch_embeddings_batch(
    texts: Sequence[str],
    *,
    batch_size: int | None = None,
    timeout: float | None = None,
    use_cache: bool | None = None,
) -> list[list[float] | None]:
    text_list = list(texts or ())
    if not text_list:
        return []
    results: list[list[float] | None] = [None] * len(text_list)
    if not is_semantic_search_enabled():
        return results
    url = str(getattr(settings, "EMBEDDING_API_URL", "") or "").strip()
    if not url.startswith(("http://", "https://")):
        return results

    eff_batch_size = max(
        1, min(int(batch_size or getattr(settings, "HYBRID_EMBED_BATCH_SIZE", HYBRID_EMBED_BATCH_SIZE)), 128)
    )
    eff_timeout = max(
        0.2,
        float(
            timeout
            if timeout is not None
            else getattr(settings, "EMBEDDING_TIMEOUT_SECONDS", EMBEDDING_TIMEOUT_SECONDS)
        ),
    )
    model, model_hash, expected_dim = _embedding_model_and_dim()
    cache_enabled = _embedding_cache_enabled(use_cache)
    cache_ttl = max(1, int(getattr(settings, "HYBRID_EMBED_CACHE_TTL", HYBRID_EMBED_CACHE_TTL)))

    item_meta: list[tuple[int, str, str] | None] = [None] * len(text_list)
    unique_keys: list[str] = []
    seen_keys: set[str] = set()
    for idx, raw_text in enumerate(text_list):
        cleaned = (raw_text or "").strip()
        if not cleaned:
            continue
        norm = " ".join(cleaned.split())
        ckey = _embed_cache_key(norm, model_hash=model_hash, dim=expected_dim)
        item_meta[idx] = (idx, cleaned, ckey)
        if ckey not in seen_keys:
            seen_keys.add(ckey)
            unique_keys.append(ckey)

    if cache_enabled and unique_keys:
        try:
            cached_map = cache.get_many(unique_keys)
        except Exception:
            cached_map = {}
        if isinstance(cached_map, dict):
            for entry in item_meta:
                if entry is None:
                    continue
                idx, _, ckey = entry
                if ckey in cached_map:
                    vec = _validate_vector(cached_map[ckey], expected_dim)
                    if vec is not None:
                        results[idx] = vec

    uncached_by_key: dict[str, tuple[str, list[int]]] = {}
    for entry in item_meta:
        if entry is None:
            continue
        idx, cleaned, ckey = entry
        if results[idx] is not None:
            continue
        if ckey not in uncached_by_key:
            uncached_by_key[ckey] = (cleaned, [idx])
        else:
            uncached_by_key[ckey][1].append(idx)

    if not uncached_by_key:
        return results
    if is_embedding_circuit_open():
        return results

    uncached_items = [(ckey, cleaned, idxs) for ckey, (cleaned, idxs) in uncached_by_key.items()]
    to_cache: dict[str, list[float]] = {}

    if _is_ollama_legacy_embeddings_url(url):
        fetch_fn = _compat_hybrid("fetch_embedding", fetch_embedding, _ORIG_FETCH_EMBEDDING)
        for ckey, cleaned, idxs in uncached_items:
            if is_embedding_circuit_open():
                break
            vec = fetch_fn(cleaned, timeout=eff_timeout)
            valid_vec = _validate_vector(vec, expected_dim)
            if valid_vec is not None:
                for idx in idxs:
                    results[idx] = valid_vec
                to_cache[ckey] = valid_vec
    else:
        api_key = str(getattr(settings, "EMBEDDING_API_KEY", "") or "").strip()
        max_bytes = max(1, int(getattr(settings, "EMBEDDING_MAX_RESPONSE_BYTES", EMBEDDING_MAX_RESPONSE_BYTES)))
        send_dimensions = bool(getattr(settings, "EMBEDDING_SEND_DIMENSIONS", False))
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        for start in range(0, len(uncached_items), eff_batch_size):
            if is_embedding_circuit_open():
                break
            chunk = uncached_items[start : start + eff_batch_size]
            chunk_texts = [cleaned for _, cleaned, _ in chunk]
            body_dict: dict = {"input": chunk_texts}
            if model:
                body_dict["model"] = model
            if send_dimensions and expected_dim > 0:
                body_dict["dimensions"] = expected_dim

            req = urllib.request.Request(
                url,
                data=json.dumps(body_dict, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
                    status = getattr(resp, "status", 200)
                    if status >= 400:
                        if status >= 500 or status == 429:
                            record_embedding_failure(f"http_{status}")
                        continue
                    raw = _read_bounded_response(resp, max_bytes)
                    if raw is None:
                        record_embedding_failure("response_too_large")
                        continue
                payload = json.loads(raw.decode("utf-8"))
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
                record_embedding_failure(type(exc).__name__)
                logger.warning("search.embedding_batch_fallback err=%s", type(exc).__name__)
                continue

            vectors = _extract_vectors_from_batch_response(payload, len(chunk_texts), expected_dim)
            if vectors is None:
                record_embedding_failure("invalid_payload")
                logger.warning("search.embedding_batch_invalid_payload")
                continue

            record_embedding_success()
            for (ckey, _, idxs), vec in zip(chunk, vectors, strict=True):
                if vec is None:
                    continue
                for idx in idxs:
                    results[idx] = vec
                to_cache[ckey] = vec

    if cache_enabled and to_cache:
        try:
            cache.set_many(to_cache, timeout=cache_ttl)
        except Exception:
            logger.debug("Could not store batch embedding cache entries", exc_info=True)

    return results


def fetch_query_embedding(
    query: str, *, timeout: float | None = None, use_cache: bool | None = None
) -> list[float] | None:
    if not is_semantic_search_enabled():
        return None
    cleaned = (query or "").strip()
    if not cleaned:
        return None

    eff_timeout = max(
        0.2,
        float(
            timeout
            if timeout is not None
            else getattr(settings, "EMBEDDING_QUERY_TIMEOUT_SECONDS", EMBEDDING_QUERY_TIMEOUT_SECONDS)
        ),
    )
    _, model_hash, expected_dim = _embedding_model_and_dim()
    cache_enabled = _embedding_cache_enabled(use_cache)
    cache_key = _query_embed_cache_key(cleaned, model_hash=model_hash, dim=expected_dim)

    if cache_enabled:
        try:
            cached = cache.get(cache_key)
        except Exception:
            cached = None
        if cached is not None:
            vec = _validate_vector(cached, expected_dim)
            if vec is not None:
                return vec

    fetch_fn = _compat_hybrid("fetch_embedding", fetch_embedding, _ORIG_FETCH_EMBEDDING)
    vec = fetch_fn(cleaned, timeout=eff_timeout)
    if not vec:
        return None
    if cache_enabled:
        cache_ttl = max(1, int(getattr(settings, "HYBRID_QUERY_EMBED_CACHE_TTL", HYBRID_QUERY_EMBED_CACHE_TTL)))
        try:
            cache.set(cache_key, vec, timeout=cache_ttl)
        except Exception:
            logger.debug("Could not store query embedding cache entry", exc_info=True)
    return vec


def build_hybrid_search_params(query: str, *, semantic_ratio: float = 0.5) -> dict:
    if not is_semantic_search_enabled():
        return {}
    fetch_query_fn = _compat_hybrid("fetch_query_embedding", fetch_query_embedding, _ORIG_FETCH_QUERY_EMBEDDING)
    vector = fetch_query_fn(query)
    if not vector:
        return {}
    ratio = max(0.0, min(1.0, float(semantic_ratio)))
    return {
        "vector": vector,
        "hybrid": {"embedder": "default", "semanticRatio": ratio},
    }


def get_hybrid_search_telemetry(*, include_index_stats: bool = False) -> dict:
    from .meili import get_index_stats, get_meili_circuit_state

    model_name, _, expected_dim = _embedding_model_and_dim()
    return {
        "semantic_enabled": bool(is_semantic_search_enabled()),
        "model": model_name,
        "dimensions": expected_dim,
        "embedding_circuit": get_embedding_circuit_state(),
        "meili_circuit": get_meili_circuit_state(),
        "index_stats": get_index_stats() if include_index_stats else None,
    }


_ORIG_FETCH_EMBEDDING = fetch_embedding
_ORIG_FETCH_EMBEDDINGS_BATCH = fetch_embeddings_batch
_ORIG_FETCH_QUERY_EMBEDDING = fetch_query_embedding
