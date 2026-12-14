from collections import deque
from datetime import timedelta
import json
import logging
import re
import sys
import threading
import time
import uuid

from django.conf import settings
from django.core.cache import cache
from django.db.models import F, Q, signals
from django.utils import timezone
import requests

from ...models import Folder, Material, MaterialAnnotation, MaterialVersion, SearchSynonym
from ...templatetags.library_extras import split_tags
from ..bibliography import build_authors_search_text
from ..metadata_schemas import (
    extra_metadata_search_text,
    extract_contextual_search_fields,
    extract_effective_year,
    extract_effective_years,
)
from .hybrid import (
    _ORIG_FETCH_EMBEDDING,
    _ORIG_FETCH_EMBEDDINGS_BATCH,
    build_embedding_text_for_material,
    build_meili_embedders_config,
    fetch_embedding,
    fetch_embeddings_batch,
    is_semantic_search_enabled,
)

logger = logging.getLogger(__name__)
_UNSET = object()
_MEILI_SESSION = requests.Session()
_ENSURED_INDEX_KEYS: set[tuple[str, str]] = set()
_ENSURED_INDEX_LOCK = threading.Lock()
MEILI_MAX_BATCH_BYTES = 20 * 1024 * 1024
_REBUILD_LOCK_KEY = "teaminfo:search:rebuild_lock"
_REBUILD_LOCK_TIMEOUT = 1800
_SYNONYM_ROWS_CACHE_KEY = "teaminfo:search:synonym_rows_v1"
_SYNONYM_ROWS_CACHE_TTL = 300
_MEILI_CB_OPEN_KEY = "teaminfo:meili_circuit:open:v1"
_MEILI_CB_FAIL_KEY = "teaminfo:meili_circuit:fail:v1"
MEILI_CB_FAILURE_THRESHOLD = 5
MEILI_CIRCUIT_FAILURE_THRESHOLD = MEILI_CB_FAILURE_THRESHOLD
MEILI_CB_OPEN_SECONDS = 30
MEILI_CB_FAILURE_WINDOW_SECONDS = 60


class MeiliCircuitOpenError(requests.RequestException):
    """Raised when the Meilisearch circuit breaker is open to trigger immediate lexical fallback."""


def _is_in_rq_worker() -> bool:
    try:
        from rq import get_current_job

        return get_current_job() is not None
    except Exception:
        return False


def _meili_cb_settings() -> tuple[int, int, int]:
    raw_threshold = getattr(
        settings,
        "MEILI_CB_FAILURE_THRESHOLD",
        getattr(settings, "MEILI_CIRCUIT_FAILURE_THRESHOLD", MEILI_CB_FAILURE_THRESHOLD),
    )
    threshold = max(1, int(raw_threshold))
    open_seconds = max(1, int(getattr(settings, "MEILI_CB_OPEN_SECONDS", MEILI_CB_OPEN_SECONDS)))
    window_seconds = max(1, int(getattr(settings, "MEILI_CB_FAILURE_WINDOW_SECONDS", MEILI_CB_FAILURE_WINDOW_SECONDS)))
    return threshold, open_seconds, window_seconds


def get_meili_circuit_state() -> dict:
    threshold, open_seconds, _ = _meili_cb_settings()
    open_payload = None
    fail_count = 0
    try:
        open_payload = cache.get(_MEILI_CB_OPEN_KEY)
        raw_fail = cache.get(_MEILI_CB_FAIL_KEY)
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
        "enabled": bool(settings.MEILI_ENABLED),
        "state": "open" if is_open else "closed",
        "is_open": is_open,
        "failure_count": fail_count,
        "threshold": threshold,
        "open_seconds": open_seconds,
        "opened_at": opened_at,
        "retry_after_seconds": retry_after,
        "last_error": last_error,
    }


def is_meili_circuit_open() -> bool:
    if not settings.MEILI_ENABLED:
        return False
    return bool(get_meili_circuit_state()["is_open"])


def record_meili_failure(reason: str = "") -> dict:
    threshold, open_seconds, window_seconds = _meili_cb_settings()
    clean_reason = str(reason or "request_error")[:80]
    now_ts = time.time()
    fail_count = 1
    try:
        if not cache.add(_MEILI_CB_FAIL_KEY, 1, timeout=window_seconds):
            try:
                fail_count = int(cache.incr(_MEILI_CB_FAIL_KEY))
            except Exception:
                prev = cache.get(_MEILI_CB_FAIL_KEY)
                fail_count = (int(prev) if isinstance(prev, int) else 0) + 1
                cache.set(_MEILI_CB_FAIL_KEY, fail_count, timeout=window_seconds)
        if fail_count >= threshold:
            payload = {
                "open": True,
                "opened_at": now_ts,
                "expires_at": now_ts + open_seconds,
                "failure_count": fail_count,
                "last_error": clean_reason,
            }
            cache.set(_MEILI_CB_OPEN_KEY, payload, timeout=open_seconds)
            logger.warning(
                "meili.circuit_breaker.opened failures=%s open_seconds=%s reason=%s",
                fail_count,
                open_seconds,
                clean_reason,
            )
    except Exception:
        logger.debug("Could not update Meilisearch circuit breaker failure state", exc_info=True)
    return get_meili_circuit_state()


def record_meili_success() -> None:
    try:
        cache.delete_many([_MEILI_CB_OPEN_KEY, _MEILI_CB_FAIL_KEY])
    except Exception:
        try:
            cache.delete(_MEILI_CB_OPEN_KEY)
            cache.delete(_MEILI_CB_FAIL_KEY)
        except Exception:
            pass


def reset_meili_circuit() -> None:
    record_meili_success()


DEFAULT_ACADEMIC_SYNONYMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("论文", ("paper", "article", "manuscript")),
    ("实验", ("experiment", "trial", "ablation")),
    ("数据集", ("dataset", "benchmark", "corpus")),
    ("专利", ("patent", "invention")),
    ("深度学习", ("deep learning", "dl")),
    ("强化学习", ("reinforcement learning", "rl")),
    ("神经网络", ("neural network", "nn")),
    ("大模型", ("大语言模型", "llm", "large language model", "foundation model")),
    ("无人机", ("uav", "unmanned aerial vehicle", "drone")),
    ("路径规划", ("path planning", "route planning")),
    ("多目标优化", ("multi-objective optimization", "moea", "moo")),
    ("进化计算", ("evolutionary computation", "ec")),
    ("进化算法", ("evolutionary algorithm", "ea")),
    ("群智能", ("swarm intelligence", "swarm optimization")),
    ("遗传算法", ("genetic algorithm", "ga")),
    ("粒子群优化", ("particle swarm optimization", "pso")),
    ("约束优化", ("constrained optimization", "constraint handling")),
    ("知识蒸馏", ("knowledge distillation", "distillation")),
    ("对比学习", ("contrastive learning", "self-supervised learning")),
    ("迁移学习", ("transfer learning", "domain adaptation")),
    ("联邦学习", ("federated learning", "fl")),
    ("图神经网络", ("graph neural network", "gnn")),
    ("目标检测", ("object detection", "visual detection")),
    ("语义分割", ("semantic segmentation", "instance segmentation")),
    ("触觉感知", ("tactile sensing", "tactile perception", "tactile sensor")),
    ("机器人", ("robot", "robotics", "manipulator")),
    ("优化", ("optimization", "optimisation", "solver")),
    ("算法", ("algorithm", "method")),
    ("仿真", ("simulation", "sim", "simulator")),
    ("视觉", ("vision", "computer vision", "visual")),
    ("检测", ("detection", "detector")),
    ("分割", ("segmentation", "segment")),
    ("定位", ("localization", "localisation", "pose estimation")),
    ("控制", ("control", "controller")),
    ("轨迹规划", ("trajectory planning", "motion planning")),
    ("逆运动学", ("inverse kinematics", "ik")),
    ("多模态", ("multimodal", "vision-language", "vlm")),
    ("检索", ("retrieval", "search", "rag")),
    ("知识图谱", ("knowledge graph", "kg")),
    ("基准测试", ("benchmark", "evaluation")),
    ("综述", ("survey", "review")),
    ("微调", ("fine-tuning", "finetuning", "sft")),
    ("预训练", ("pretraining", "pre-training")),
    ("注意力机制", ("attention", "transformer")),
    ("嵌入式", ("embedded", "firmware")),
    ("传感器", ("sensor", "lidar", "tactile")),
    ("抓取", ("grasping", "grasp", "manipulation")),
    ("消融实验", ("ablation study", "ablation")),
    ("学位论文", ("thesis", "dissertation")),
    ("结题报告", ("final report", "closing report")),
    ("代码", ("code", "implementation", "repository")),
    ("幻灯片", ("slides", "presentation", "deck")),
)

_SYNONYM_SPLIT_RE = re.compile(r"[,，;；\r\n]+")


def normalize_synonym_list(raw_items, *, exclude_term: str = "") -> list[str]:
    if isinstance(raw_items, str):
        candidates = _SYNONYM_SPLIT_RE.split(raw_items)
    elif isinstance(raw_items, (list, tuple, set)):
        candidates = [str(item) for item in raw_items]
    else:
        candidates = []
    exclude_cf = (exclude_term or "").strip().casefold()
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        item = " ".join(str(raw or "").replace("\x00", "").split()).strip()[:120]
        if not item:
            continue
        cf = item.casefold()
        if exclude_cf and cf == exclude_cf:
            continue
        if cf not in seen:
            seen.add(cf)
            cleaned.append(item)
        if len(cleaned) >= 50:
            break
    return cleaned


def invalidate_synonym_cache(*args, **kwargs) -> None:
    try:
        cache.delete(_SYNONYM_ROWS_CACHE_KEY)
    except Exception:
        pass


def _get_cached_synonym_rows() -> list[tuple[str, list[str], bool]]:
    try:
        cached = cache.get(_SYNONYM_ROWS_CACHE_KEY)
        if cached is not None:
            return cached
    except Exception:
        pass
    try:
        rows = list(SearchSynonym.objects.order_by("term", "pk").values_list("term", "synonyms", "is_active"))
    except Exception:
        return []
    try:
        cache.set(_SYNONYM_ROWS_CACHE_KEY, rows, timeout=_SYNONYM_ROWS_CACHE_TTL)
    except Exception:
        pass
    return rows


signals.post_save.connect(invalidate_synonym_cache, sender=SearchSynonym, dispatch_uid="library_synonym_save_inv")
signals.post_delete.connect(invalidate_synonym_cache, sender=SearchSynonym, dispatch_uid="library_synonym_del_inv")


def seed_default_synonyms(*, actor=None) -> int:
    existing_terms = {term.casefold() for term in SearchSynonym.objects.values_list("term", flat=True)}
    to_create: list[SearchSynonym] = []
    for term, synonyms in DEFAULT_ACADEMIC_SYNONYMS:
        cleaned_term = term.strip()
        if not cleaned_term or cleaned_term.casefold() in existing_terms:
            continue
        existing_terms.add(cleaned_term.casefold())
        to_create.append(
            SearchSynonym(
                term=cleaned_term,
                synonyms=normalize_synonym_list(list(synonyms), exclude_term=cleaned_term),
                is_active=True,
                updated_by=actor if getattr(actor, "pk", None) else None,
            )
        )
    if not to_create:
        return 0
    SearchSynonym.objects.bulk_create(to_create, ignore_conflicts=True)
    invalidate_synonym_cache()
    return len(to_create)


def build_effective_synonym_map(*, include_defaults: bool = True) -> dict[str, list[str]]:
    disabled_terms: set[str] = set()
    db_terms: set[str] = set()
    groups: list[list[str]] = []

    rows = _get_cached_synonym_rows()

    for term, raw_syns, is_active in rows:
        cleaned_term = " ".join(str(term or "").split()).strip()
        if not cleaned_term:
            continue
        db_terms.add(cleaned_term.casefold())
        if not is_active:
            disabled_terms.add(cleaned_term.casefold())
            continue
        syns = normalize_synonym_list(raw_syns, exclude_term=cleaned_term)
        if syns:
            groups.append([cleaned_term, *syns])

    if include_defaults:
        for term, raw_syns in DEFAULT_ACADEMIC_SYNONYMS:
            cleaned_term = term.strip()
            if cleaned_term.casefold() in db_terms:
                continue
            syns = normalize_synonym_list(list(raw_syns), exclude_term=cleaned_term)
            if syns:
                groups.append([cleaned_term, *syns])

    buckets: dict[str, list[str]] = {}
    key_display: dict[str, str] = {}
    for group in groups:
        filtered = [item for item in group if item.casefold() not in disabled_terms]
        if len(filtered) < 2:
            continue
        for item in filtered:
            item_cf = item.casefold()
            key_display.setdefault(item_cf, item)
            target_list = buckets.setdefault(item_cf, [])
            existing_cf = {val.casefold() for val in target_list}
            for peer in filtered:
                peer_cf = peer.casefold()
                if peer_cf != item_cf and peer_cf not in existing_cf:
                    existing_cf.add(peer_cf)
                    target_list.append(peer)

    return {key_display[cf]: peers for cf, peers in buckets.items() if peers}


def _compat(name, local_obj, orig_obj):
    if local_obj is not orig_obj:
        return local_obj
    for mod_name in ("library.services.search", "library.search", "library.services.search.hybrid"):
        shim = sys.modules.get(mod_name)
        if shim is not None:
            shim_obj = getattr(shim, name, orig_obj)
            if shim_obj is not orig_obj:
                return shim_obj
    return local_obj


def _headers():
    headers = {"Content-Type": "application/json"}
    if settings.MEILI_MASTER_KEY:
        headers["Authorization"] = f"Bearer {settings.MEILI_MASTER_KEY}"
    return headers


def _invalidate_ensured_index_key(key=None):
    target = key or (settings.MEILI_URL, settings.MEILI_INDEX)
    with _ENSURED_INDEX_LOCK:
        _ENSURED_INDEX_KEYS.discard(target)


def _ensure_index_cached(*, force_check: bool = False):
    ensure_fn = _compat("ensure_index", ensure_index, _ORIG_ENSURE_INDEX)
    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    if (
        ensure_fn is not _ORIG_ENSURE_INDEX
        or req_mod is not _ORIG_REQUESTS
        or getattr(req_mod, "post", None) is not _ORIG_REQUESTS_POST
        or getattr(req_mod, "get", None) is not _ORIG_REQUESTS_GET
    ):
        ensure_fn()
        return
    key = (settings.MEILI_URL, settings.MEILI_INDEX)
    if not force_check:
        with _ENSURED_INDEX_LOCK:
            if key in _ENSURED_INDEX_KEYS:
                return
    headers_fn = _compat("_headers", _headers, _ORIG_HEADERS)
    req_fn = _compat("_meili_request", _meili_request, _ORIG_MEILI_REQUEST)
    response = req_fn(
        "get",
        req_mod,
        f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}",
        headers=headers_fn(),
        timeout=5,
    )
    if getattr(response, "status_code", None) == 200:
        with _ENSURED_INDEX_LOCK:
            _ENSURED_INDEX_KEYS.add(key)
        return
    if getattr(response, "status_code", None) == 404:
        ensure_fn()
        with _ENSURED_INDEX_LOCK:
            _ENSURED_INDEX_KEYS.add(key)
        return
    response.raise_for_status()


def _is_index_not_found_response(response) -> bool:
    if getattr(response, "status_code", None) != 404:
        return False
    try:
        body = response.json()
    except Exception:
        return True
    if isinstance(body, dict) and "code" in body:
        return body.get("code") == "index_not_found"
    return True


def _put_documents_with_retry(req_mod, headers_fn, url: str, *, data=None, json_payload=None, timeout: int = 30):
    req_fn = _compat("_meili_request", _meili_request, _ORIG_MEILI_REQUEST)
    ensure_cached_fn = _compat("_ensure_index_cached", _ensure_index_cached, _ORIG_ENSURE_INDEX_CACHED)
    kwargs = {"headers": headers_fn(), "timeout": timeout}
    if data is not None:
        kwargs["data"] = data
    else:
        kwargs["json"] = json_payload
    response = req_fn("put", req_mod, url, **kwargs)
    if _is_index_not_found_response(response):
        _invalidate_ensured_index_key()
        ensure_cached_fn(force_check=True)
        kwargs["headers"] = headers_fn()
        response = req_fn("put", req_mod, url, **kwargs)
    response.raise_for_status()
    return response


def index_version(version):
    if not settings.MEILI_ENABLED:
        return
    material = version.material
    if not Material.objects.filter(pk=material.pk, current_version_id=version.pk).exists():
        return
    document = _compat("search_document", search_document, _ORIG_SEARCH_DOCUMENT)(version)
    url = f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/documents?primaryKey=id"
    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    headers_fn = _compat("_headers", _headers, _ORIG_HEADERS)
    ensure_cached_fn = _compat("_ensure_index_cached", _ensure_index_cached, _ORIG_ENSURE_INDEX_CACHED)
    try:
        ensure_cached_fn()
        _put_documents_with_retry(req_mod, headers_fn, url, json_payload=[document], timeout=8)
    except requests.RequestException:
        if _is_in_rq_worker():
            raise
        logger.exception("Could not update search index for material %s", material.pk)


def _iter_json_batches(items, doc_fn, *, max_count=50, max_bytes=None, return_bytes=False):
    if max_bytes is None:
        max_bytes = _compat("MEILI_MAX_BATCH_BYTES", MEILI_MAX_BATCH_BYTES, _ORIG_MEILI_MAX_BATCH_BYTES)
    batch = []
    encoded_docs = []
    batch_bytes = 2
    for item in items:
        doc = doc_fn(item)
        encoded = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        doc_bytes = len(encoded)
        added_bytes = doc_bytes + (1 if encoded_docs else 0)
        if encoded_docs and (len(encoded_docs) >= max_count or batch_bytes + added_bytes > max_bytes):
            yield (b"[" + b",".join(encoded_docs) + b"]") if return_bytes else batch
            batch = []
            encoded_docs = []
            batch_bytes = 2
            added_bytes = doc_bytes
        batch.append(doc)
        encoded_docs.append(encoded)
        batch_bytes += added_bytes
    if encoded_docs:
        yield (b"[" + b",".join(encoded_docs) + b"]") if return_bytes else batch


def _build_ancestor_folder_path_map(folder_ids) -> dict[int, str]:
    requested = [int(fid) for fid in dict.fromkeys(folder_ids) if fid is not None]
    if not requested:
        return {}
    by_id: dict[int, tuple[str, int | None]] = {}
    pending = set(requested)
    for _ in range(32):
        missing = pending - set(by_id)
        if not missing:
            break
        loaded = list(Folder.objects.filter(pk__in=missing).values_list("pk", "name", "parent_id"))
        if not loaded:
            break
        next_pending: set[int] = set()
        for pk, name, parent_id in loaded:
            by_id[pk] = (name, parent_id)
            if parent_id is not None and parent_id not in by_id:
                next_pending.add(parent_id)
        pending = next_pending

    path_map: dict[int, str] = {}
    for fid in requested:
        if fid not in by_id:
            continue
        names: list[str] = []
        seen: set[int] = set()
        curr_id: int | None = fid
        while curr_id is not None and curr_id not in seen and curr_id in by_id:
            seen.add(curr_id)
            name, parent_id = by_id[curr_id]
            names.append(name)
            curr_id = parent_id
        names.reverse()
        path_map[fid] = " / ".join(names)
    return path_map


def _build_annotations_text_map(material_ids) -> dict[int, str]:
    mids = list(dict.fromkeys(int(mid) for mid in material_ids if mid))
    if not mids:
        return {}
    buckets: dict[int, list[str]] = {}
    for mat_id, loc_hint, body in (
        MaterialAnnotation.objects.filter(material_id__in=mids)
        .order_by("material_id", "created_at", "pk")
        .values_list("material_id", "location_hint", "body")
    ):
        parts = []
        if loc_hint and str(loc_hint).strip():
            parts.append(str(loc_hint).strip())
        if body and str(body).strip():
            parts.append(str(body).strip())
        if parts:
            buckets.setdefault(mat_id, []).append(" ".join(parts))
    return {mat_id: " ".join(entries)[:100_000] for mat_id, entries in buckets.items()}


def index_versions(versions_or_ids, chunk_size=50):
    if not settings.MEILI_ENABLED:
        return
    version_ids = list(dict.fromkeys(v.pk if hasattr(v, "pk") else int(v) for v in versions_or_ids if v is not None))
    if not version_ids:
        return
    versions = list(
        MaterialVersion.objects.filter(pk__in=version_ids, material__current_version_id=F("pk"))
        .select_related(
            "material",
            "material__folder",
            "material__category",
            "material__publication",
            "material__publication__journal",
        )
        .prefetch_related("material__groups", "material__collections")
    )
    if not versions:
        return
    url = f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/documents?primaryKey=id"
    ensure_cached_fn = _compat("_ensure_index_cached", _ensure_index_cached, _ORIG_ENSURE_INDEX_CACHED)
    try:
        ensure_cached_fn()
    except requests.RequestException:
        if _is_in_rq_worker():
            raise
        logger.exception("Could not initialize search index for batch indexing")
        return
    eff_chunk_size = max(1, int(chunk_size or 50))
    doc_fn = _compat("search_document", search_document, _ORIG_SEARCH_DOCUMENT)
    mat_doc_fn = _compat(
        "search_document_for_material",
        search_document_for_material,
        _ORIG_SEARCH_DOCUMENT_FOR_MATERIAL,
    )
    use_batched_helpers = doc_fn is _ORIG_SEARCH_DOCUMENT and mat_doc_fn is _ORIG_SEARCH_DOCUMENT_FOR_MATERIAL
    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    headers_fn = _compat("_headers", _headers, _ORIG_HEADERS)
    if use_batched_helpers:
        folder_path_map = _build_ancestor_folder_path_map(
            [v.material.folder_id for v in versions if v.material.folder_id]
        )
        annotations_map = _build_annotations_text_map([v.material_id for v in versions])
        semantic_enabled = is_semantic_search_enabled()
        batch_embed_fn = (
            _compat("fetch_embeddings_batch", fetch_embeddings_batch, _ORIG_FETCH_EMBEDDINGS_BATCH)
            if semantic_enabled
            else None
        )
        for idx in range(0, len(versions), eff_chunk_size):
            batch_versions = versions[idx : idx + eff_chunk_size]
            vector_map: dict[int, list[float] | None] = {}
            if semantic_enabled and batch_embed_fn is not None:
                texts = [build_embedding_text_for_material(ver.material, ver) for ver in batch_versions]
                vectors = batch_embed_fn(texts, batch_size=eff_chunk_size)
                vector_map = {ver.pk: vec for ver, vec in zip(batch_versions, vectors, strict=True)}

            def _version_doc_builder(ver, *, _vmap=vector_map):
                return mat_doc_fn(
                    ver.material,
                    version=ver,
                    folder_path_map=folder_path_map,
                    annotations_map=annotations_map,
                    vector=_vmap.get(ver.pk, _UNSET),
                )

            for documents in _iter_json_batches(batch_versions, _version_doc_builder, max_count=eff_chunk_size):
                try:
                    _put_documents_with_retry(req_mod, headers_fn, url, json_payload=documents, timeout=30)
                except requests.RequestException:
                    if _is_in_rq_worker():
                        raise
                    logger.exception("Could not batch update search index for %s documents", len(documents))
    else:
        if doc_fn is not _ORIG_SEARCH_DOCUMENT:
            _version_doc_builder = doc_fn
        else:

            def _version_doc_builder(ver):
                return mat_doc_fn(ver.material, version=ver)

        for documents in _iter_json_batches(versions, _version_doc_builder, max_count=eff_chunk_size):
            try:
                _put_documents_with_retry(req_mod, headers_fn, url, json_payload=documents, timeout=30)
            except requests.RequestException:
                if _is_in_rq_worker():
                    raise
                logger.exception("Could not batch update search index for %s documents", len(documents))


def index_material(material_or_id):
    if not settings.MEILI_ENABLED or material_or_id is None:
        return
    if hasattr(material_or_id, "pk"):
        material = material_or_id
    else:
        material = (
            Material.objects.filter(pk=int(material_or_id))
            .select_related("current_version", "folder", "category", "publication", "publication__journal")
            .prefetch_related("groups", "collections")
            .first()
        )
    if material is None:
        return
    sd_fn = _compat("search_document", search_document, _ORIG_SEARCH_DOCUMENT)
    if sd_fn is not _ORIG_SEARCH_DOCUMENT and material.current_version_id:
        document = sd_fn(material.current_version)
    else:
        document = _compat(
            "search_document_for_material",
            search_document_for_material,
            _ORIG_SEARCH_DOCUMENT_FOR_MATERIAL,
        )(material)
    payload_bytes = b"[" + json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"]"
    url = f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/documents?primaryKey=id"
    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    headers_fn = _compat("_headers", _headers, _ORIG_HEADERS)
    ensure_cached_fn = _compat("_ensure_index_cached", _ensure_index_cached, _ORIG_ENSURE_INDEX_CACHED)
    try:
        ensure_cached_fn()
        _put_documents_with_retry(req_mod, headers_fn, url, data=payload_bytes, timeout=8)
    except requests.RequestException:
        if _is_in_rq_worker():
            raise
        logger.exception("Could not update search index for material %s", material.pk)


def index_materials(materials_or_ids, chunk_size=50):
    if not settings.MEILI_ENABLED:
        return
    provided_objs: dict[int, Material] = {}
    ordered_ids: list[int] = []
    seen_ids: set[int] = set()
    for item in materials_or_ids:
        if item is None:
            continue
        if hasattr(item, "pk"):
            pk = int(item.pk)
            if pk not in seen_ids:
                seen_ids.add(pk)
                ordered_ids.append(pk)
                provided_objs[pk] = item
        else:
            pk = int(item)
            if pk > 0 and pk not in seen_ids:
                seen_ids.add(pk)
                ordered_ids.append(pk)
    if not ordered_ids:
        return
    missing_ids = [pk for pk in ordered_ids if pk not in provided_objs]
    if missing_ids:
        for mat in (
            Material.objects.filter(pk__in=missing_ids)
            .select_related("current_version", "folder", "category", "publication", "publication__journal")
            .prefetch_related("groups", "collections")
        ):
            provided_objs[mat.pk] = mat
    materials = [provided_objs[pk] for pk in ordered_ids if pk in provided_objs]
    if not materials:
        return
    url = f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/documents?primaryKey=id"
    ensure_cached_fn = _compat("_ensure_index_cached", _ensure_index_cached, _ORIG_ENSURE_INDEX_CACHED)
    try:
        ensure_cached_fn()
    except requests.RequestException:
        if _is_in_rq_worker():
            raise
        logger.exception("Could not initialize search index for batch indexing")
        return
    eff_chunk_size = max(1, int(chunk_size or 50))
    sd_fn = _compat("search_document", search_document, _ORIG_SEARCH_DOCUMENT)
    mat_doc_fn = _compat(
        "search_document_for_material",
        search_document_for_material,
        _ORIG_SEARCH_DOCUMENT_FOR_MATERIAL,
    )
    use_batched_maps = sd_fn is _ORIG_SEARCH_DOCUMENT and mat_doc_fn is _ORIG_SEARCH_DOCUMENT_FOR_MATERIAL
    folder_path_map = (
        _build_ancestor_folder_path_map([m.folder_id for m in materials if m.folder_id]) if use_batched_maps else None
    )
    annotations_map = _build_annotations_text_map([m.pk for m in materials]) if use_batched_maps else None
    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    headers_fn = _compat("_headers", _headers, _ORIG_HEADERS)

    if use_batched_maps:
        semantic_enabled = is_semantic_search_enabled()
        batch_embed_fn = (
            _compat("fetch_embeddings_batch", fetch_embeddings_batch, _ORIG_FETCH_EMBEDDINGS_BATCH)
            if semantic_enabled
            else None
        )
        for idx in range(0, len(materials), eff_chunk_size):
            batch_materials = materials[idx : idx + eff_chunk_size]
            vector_map: dict[int, list[float] | None] = {}
            if semantic_enabled and batch_embed_fn is not None:
                texts = [build_embedding_text_for_material(mat) for mat in batch_materials]
                vectors = batch_embed_fn(texts, batch_size=eff_chunk_size)
                vector_map = {mat.pk: vec for mat, vec in zip(batch_materials, vectors, strict=True)}

            def _doc_builder(mat, *, _vmap=vector_map):
                return mat_doc_fn(
                    mat,
                    folder_path_map=folder_path_map,
                    annotations_map=annotations_map,
                    vector=_vmap.get(mat.pk, _UNSET),
                )

            for payload_bytes in _iter_json_batches(
                batch_materials, _doc_builder, max_count=eff_chunk_size, return_bytes=True
            ):
                try:
                    _put_documents_with_retry(req_mod, headers_fn, url, data=payload_bytes, timeout=30)
                except requests.RequestException:
                    if _is_in_rq_worker():
                        raise
                    logger.exception("Could not batch update search index for materials")
    else:

        def _doc_builder(mat):
            if sd_fn is not _ORIG_SEARCH_DOCUMENT and mat.current_version_id:
                return sd_fn(mat.current_version)
            return mat_doc_fn(mat)

        for payload_bytes in _iter_json_batches(materials, _doc_builder, max_count=eff_chunk_size, return_bytes=True):
            try:
                _put_documents_with_retry(req_mod, headers_fn, url, data=payload_bytes, timeout=30)
            except requests.RequestException:
                if _is_in_rq_worker():
                    raise
                logger.exception("Could not batch update search index for materials")


def delete_materials_from_index(material_ids):
    if not settings.MEILI_ENABLED:
        return
    ids = list(dict.fromkeys(int(mid) for mid in material_ids if mid and int(mid) > 0))
    if not ids:
        return
    url = f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/documents/delete-batch"
    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    headers_fn = _compat("_headers", _headers, _ORIG_HEADERS)
    req_fn = _compat("_meili_request", _meili_request, _ORIG_MEILI_REQUEST)
    try:
        response = req_fn("post", req_mod, url, json=ids, headers=headers_fn(), timeout=15)
        if getattr(response, "status_code", None) == 404:
            return
        response.raise_for_status()
    except requests.RequestException:
        if _is_in_rq_worker():
            raise
        logger.exception("Could not delete %s materials from search index", len(ids))


def enqueue_index_materials(material_ids):
    ids = list(dict.fromkeys(int(mid) for mid in material_ids if mid and int(mid) > 0))
    if not ids or not settings.MEILI_ENABLED:
        return
    if settings.DEV_SYNC_FILE_PROCESSING:
        _compat("index_materials", index_materials, _ORIG_INDEX_MATERIALS)(ids)
        return
    import django_rq

    from ..tasks import build_rq_retry

    use_search_queue = "search" in getattr(settings, "RQ_QUEUES", {})
    for i in range(0, len(ids), 200):
        chunk = ids[i : i + 200]
        try:
            retry_cfg = build_rq_retry()
            if use_search_queue:
                django_rq.get_queue("search").enqueue(
                    "library.tasks.index_materials_task", chunk, job_timeout=300, retry=retry_cfg
                )
            else:
                django_rq.enqueue("library.tasks.index_materials_task", chunk, job_timeout=300, retry=retry_cfg)
        except Exception:
            logger.warning("Could not enqueue batch material search indexing; falling back to sync", exc_info=True)
            _compat("index_materials", index_materials, _ORIG_INDEX_MATERIALS)(chunk)


def enqueue_index_versions(version_ids):
    ids = list(dict.fromkeys(int(vid) for vid in version_ids if vid))
    if not ids or not settings.MEILI_ENABLED:
        return
    if settings.DEV_SYNC_FILE_PROCESSING:
        _compat("index_versions", index_versions, _ORIG_INDEX_VERSIONS)(ids)
        return
    import django_rq

    from ..tasks import build_rq_retry

    use_search_queue = "search" in getattr(settings, "RQ_QUEUES", {})
    for i in range(0, len(ids), 200):
        chunk = ids[i : i + 200]
        try:
            retry_cfg = build_rq_retry()
            if use_search_queue:
                django_rq.get_queue("search").enqueue(
                    "library.tasks.index_versions_task", chunk, job_timeout=300, retry=retry_cfg
                )
            else:
                django_rq.enqueue("library.tasks.index_versions_task", chunk, job_timeout=300, retry=retry_cfg)
        except Exception:
            logger.warning("Could not enqueue batch search indexing; falling back to sync", exc_info=True)
            _compat("index_versions", index_versions, _ORIG_INDEX_VERSIONS)(chunk)


def _merge_group_member_aliases_into_authors_search(
    base_authors_search: str,
    raw_authors: str,
    groups,
) -> str:
    if not raw_authors or not groups:
        return base_authors_search
    from ..bibliography import _single_author_variants, _split_rule_names, parse_author_list

    pub_authors = parse_author_list(raw_authors)
    if not pub_authors:
        return base_authors_search
    pub_author_variants: set[str] = set()
    for author in pub_authors:
        pub_author_variants.update(_single_author_variants(author, include_initials=False))
    if not pub_author_variants:
        return base_authors_search

    existing_cf = {
        part.strip().casefold()
        for block in (base_authors_search or "").split("|")
        for part in block.split("/")
        if part.strip()
    }
    extra_terms: list[str] = []
    for grp in groups:
        if not getattr(grp, "is_active", True):
            continue
        rules = getattr(grp, "publication_author_rules", None)
        if not isinstance(rules, dict):
            continue
        aliases = rules.get("member_aliases")
        if not isinstance(aliases, dict) or not aliases:
            continue
        for canonical, raw_vals in aliases.items():
            canonical_str = str(canonical or "").strip()
            member_names = ([canonical_str] if canonical_str else []) + _split_rule_names(raw_vals)
            if not member_names:
                continue
            member_vars: set[str] = set()
            for name in member_names:
                member_vars.update(_single_author_variants(name, include_initials=False))
            if not (pub_author_variants & member_vars):
                continue
            for candidate in [*member_names, *sorted(member_vars)]:
                cleaned = " ".join(str(candidate or "").split()).strip()
                if cleaned and cleaned.casefold() not in existing_cf:
                    existing_cf.add(cleaned.casefold())
                    extra_terms.append(cleaned)
    if not extra_terms:
        return base_authors_search
    joined_extra = " / ".join(extra_terms)
    return f"{base_authors_search} | {joined_extra}" if base_authors_search else joined_extra


def search_document_for_material(
    material,
    version=None,
    *,
    folder_path_map: dict[int, str] | None = None,
    annotations_map: dict[int, str] | None = None,
    vector=_UNSET,
) -> dict:
    ver = version if version is not None else material.current_version
    effective_date = None
    if material.record_type == Material.RecordType.PUBLICATION:
        publication = getattr(material, "publication", None)
        if publication and publication.publication_date:
            effective_date = publication.publication_date.isoformat()
    elif material.document_date:
        effective_date = material.document_date.isoformat()

    folder_deleted = bool(
        material.folder_id and getattr(material, "folder", None) is not None and material.folder.deleted_at is not None
    )
    if material.folder_id:
        if folder_path_map is not None and material.folder_id in folder_path_map:
            folder_path_str = folder_path_map[material.folder_id]
        else:
            folder_path_str = _build_ancestor_folder_path_map([material.folder_id]).get(material.folder_id, "")
    else:
        folder_path_str = ""

    if annotations_map is not None:
        annotations_text = annotations_map.get(material.pk, "")
    elif material.pk:
        annotations_text = _build_annotations_text_map([material.pk]).get(material.pk, "")
    else:
        annotations_text = ""

    contextual = extract_contextual_search_fields(material)
    material_groups = list(material.groups.all())
    updated_ts = material.updated_at or material.created_at
    document = {
        "id": material.pk,
        "title": material.title,
        "description": material.description,
        "tags": split_tags(material.tags),
        "extra_metadata_text": extra_metadata_search_text(material),
        "legal_status": contextual["legal_status"],
        "project_stage": contextual["project_stage"],
        "degree_level": contextual["degree_level"],
        "semester": contextual["semester"],
        "lifecycle_status": getattr(material, "lifecycle_status", Material.LifecycleStatus.APPROVED),
        "category_id": material.category_id,
        "category": material.category.name if material.category_id else "",
        "folder_id": material.folder_id,
        "folder_path": folder_path_str,
        "annotations_text": annotations_text,
        "uploaded_by_id": material.uploaded_by_id,
        "original_name": ver.original_name if ver is not None else "",
        "original_name_sort": ver.original_name.casefold() if (ver is not None and ver.original_name) else None,
        "file_size": int(ver.file_size) if ver is not None else None,
        "has_file": ver is not None,
        "status": ver.status if ver is not None else "none",
        "extracted_text": (ver.extracted_text or "")[:1_000_000] if ver is not None else "",
        "group_ids": [group.pk for group in material_groups],
        "collection_ids": [collection.pk for collection in material.collections.all()],
        "record_type": material.record_type,
        "document_date": effective_date,
        "effective_year": extract_effective_year(material),
        "effective_years": extract_effective_years(material),
        "is_deleted": (material.deleted_at is not None) or folder_deleted,
        "uploaded_at": int(material.created_at.timestamp()),
        "updated_at": int(updated_ts.timestamp()) if updated_ts is not None else 0,
        "extension": (ver.extension or "") if ver is not None else "",
        "author_role": "",
        "cas_partition": "",
        "ccf_rank": "",
    }
    if material.record_type == Material.RecordType.PUBLICATION:
        publication = getattr(material, "publication", None)
        if publication:
            journal = getattr(publication, "journal", None) if getattr(publication, "journal_id", None) else None
            cas_bucket = ""
            if journal:
                from ..material_query import cas_partition_bucket

                cas_bucket = cas_partition_bucket(getattr(journal, "cas_partition", ""))
            base_authors_search = publication.authors_search or build_authors_search_text(publication.authors)
            authors_search = _merge_group_member_aliases_into_authors_search(
                base_authors_search,
                publication.authors,
                material_groups,
            )
            document.update(
                {
                    "authors": publication.authors,
                    "authors_search": authors_search,
                    "author_role": publication.author_role or "",
                    "author_role_label": publication.author_role_search_text,
                    "corresponding_authors": publication.corresponding_authors,
                    "journal_name": publication.displayed_journal,
                    "journal_abbreviation": publication.journal_abbreviation,
                    "cas_partition": cas_bucket,
                    "ccf_rank": (getattr(journal, "ccf_rank", "") or "").strip().upper() if journal else "",
                    "publication_year": publication.publication_year
                    or (publication.publication_date.year if publication.publication_date else None),
                    "volume": publication.volume,
                    "issue": publication.issue,
                    "pages": publication.pages,
                    "doi": publication.doi,
                    "bibtex_raw": publication.bibtex_raw,
                }
            )
    if vector is not _UNSET:
        if vector:
            document["_vectors"] = {"default": vector}
    elif is_semantic_search_enabled():
        vec = _compat("fetch_embedding", fetch_embedding, _ORIG_FETCH_EMBEDDING)(
            build_embedding_text_for_material(material, ver)
        )
        if vec:
            document["_vectors"] = {"default": vec}
    return document


def search_document(version):
    return search_document_for_material(version.material, version=version)


def update_index_settings(index_uid=None):
    target_uid = index_uid or settings.MEILI_INDEX
    url = f"{settings.MEILI_URL}/indexes/{target_uid}/settings"
    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    headers_fn = _compat("_headers", _headers, _ORIG_HEADERS)
    settings_payload = {
        "searchableAttributes": [
            "title",
            "authors",
            "authors_search",
            "corresponding_authors",
            "author_role_label",
            "journal_name",
            "journal_abbreviation",
            "doi",
            "tags",
            "original_name",
            "extra_metadata_text",
            "description",
            "category",
            "folder_path",
            "extracted_text",
            "annotations_text",
            "volume",
            "issue",
            "pages",
            "bibtex_raw",
            "publication_year",
        ],
        "filterableAttributes": [
            "group_ids",
            "collection_ids",
            "is_deleted",
            "extension",
            "category_id",
            "record_type",
            "lifecycle_status",
            "legal_status",
            "project_stage",
            "degree_level",
            "semester",
            "document_date",
            "effective_year",
            "effective_years",
            "publication_year",
            "author_role",
            "cas_partition",
            "ccf_rank",
            "folder_id",
            "folder_path",
            "uploaded_by_id",
            "uploaded_at",
            "tags",
            "has_file",
            "status",
        ],
        "sortableAttributes": [
            "uploaded_at",
            "updated_at",
            "document_date",
            "publication_year",
            "title",
            "original_name",
            "original_name_sort",
            "file_size",
        ],
        "typoTolerance": {"disableOnNumbers": True},
        "nonSeparatorTokens": ["*", "+", "#", "-"],
        "localizedAttributes": [
            {
                "locales": ["cmn", "eng"],
                "attributePatterns": [
                    "title",
                    "description",
                    "extra_metadata_text",
                    "tags",
                    "category",
                    "folder_path",
                    "extracted_text",
                    "annotations_text",
                    "authors",
                    "authors_search",
                    "corresponding_authors",
                    "author_role_label",
                    "journal_name",
                ],
            }
        ],
        "pagination": {"maxTotalHits": max(1, int(getattr(settings, "MEILI_MAX_TOTAL_HITS", 50000)))},
    }
    synonyms_map = build_effective_synonym_map()
    if synonyms_map:
        settings_payload["synonyms"] = synonyms_map
    embedders_cfg = build_meili_embedders_config()
    if embedders_cfg:
        settings_payload["embedders"] = embedders_cfg
    req_fn = _compat("_meili_request", _meili_request, _ORIG_MEILI_REQUEST)
    ensure_cached_fn = _compat("_ensure_index_cached", _ensure_index_cached, _ORIG_ENSURE_INDEX_CACHED)
    try:
        response = req_fn("patch", req_mod, url, json=settings_payload, headers=headers_fn(), timeout=8)
        if index_uid is None and _is_index_not_found_response(response):
            _invalidate_ensured_index_key()
            ensure_cached_fn(force_check=True)
            response = req_fn("patch", req_mod, url, json=settings_payload, headers=headers_fn(), timeout=8)
        response.raise_for_status()
        return response.json().get("taskUid")
    except requests.RequestException:
        logger.exception("Could not update search settings")
        raise


def sync_search_settings_safe(*, wait: bool = False) -> bool:
    if not settings.MEILI_ENABLED:
        return False
    _invalidate_ensured_index_key()
    try:
        _compat("ensure_index", ensure_index, _ORIG_ENSURE_INDEX)()
        task_uid = _compat("update_index_settings", update_index_settings, _ORIG_UPDATE_INDEX_SETTINGS)()
        if wait and task_uid is not None:
            _compat("_wait_for_task", _wait_for_task, _ORIG_WAIT_FOR_TASK)(task_uid)
        with _ENSURED_INDEX_LOCK:
            _ENSURED_INDEX_KEYS.add((settings.MEILI_URL, settings.MEILI_INDEX))
        return True
    except Exception:
        _invalidate_ensured_index_key()
        logger.warning("Could not sync search settings to Meilisearch", exc_info=True)
        return False


class _MeilisearchTaskError(requests.HTTPError):
    def __init__(self, error_payload):
        self.error_payload = error_payload if isinstance(error_payload, dict) else {}
        self.error_code = self.error_payload.get("code")
        super().__init__(f"Meilisearch task failed: {error_payload}")


def ensure_index(index_uid=None):
    target_uid = index_uid or settings.MEILI_INDEX
    url = f"{settings.MEILI_URL}/indexes"
    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    headers_fn = _compat("_headers", _headers, _ORIG_HEADERS)
    req_fn = _compat("_meili_request", _meili_request, _ORIG_MEILI_REQUEST)
    try:
        response = req_fn(
            "post",
            req_mod,
            url,
            json={"uid": target_uid, "primaryKey": "id"},
            headers=headers_fn(),
            timeout=8,
        )
        if response.status_code == 409:
            return
        response.raise_for_status()
        task_uid = response.json().get("taskUid")
        if task_uid is not None:
            try:
                _compat("_wait_for_task", _wait_for_task, _ORIG_WAIT_FOR_TASK)(task_uid)
            except _MeilisearchTaskError as exc:
                if exc.error_code == "index_already_exists":
                    return
                raise
    except requests.RequestException:
        logger.exception("Could not initialize search index")
        raise


def _wait_for_task(task_uid, timeout=60):
    deadline = time.monotonic() + timeout
    url = f"{settings.MEILI_URL}/tasks/{task_uid}"
    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    headers_fn = _compat("_headers", _headers, _ORIG_HEADERS)
    req_fn = _compat("_meili_request", _meili_request, _ORIG_MEILI_REQUEST)
    while time.monotonic() < deadline:
        response = req_fn("get", req_mod, url, headers=headers_fn(), timeout=5)
        response.raise_for_status()
        task = response.json()
        if task.get("status") == "succeeded":
            return
        if task.get("status") == "failed":
            raise _MeilisearchTaskError(task.get("error"))
        time.sleep(0.25)
    raise requests.Timeout("Timed out waiting for Meilisearch task")


def _meili_request(method: str, req_mod, url: str, **kwargs):
    if is_meili_circuit_open():
        raise MeiliCircuitOpenError("Meilisearch circuit breaker is open")
    orig_fn = _ORIG_REQUESTS_METHODS[method]
    try:
        if req_mod is _ORIG_REQUESTS and getattr(req_mod, method, None) is orig_fn:
            response = getattr(_MEILI_SESSION, method)(url, **kwargs)
        else:
            response = getattr(req_mod, method)(url, **kwargs)
    except requests.RequestException as exc:
        record_meili_failure(type(exc).__name__)
        raise
    status_code = getattr(response, "status_code", None)
    if isinstance(status_code, int) and status_code >= 500:
        record_meili_failure(f"http_{status_code}")
    elif isinstance(status_code, int) and status_code < 500:
        record_meili_success()
    return response


def _meili_post(req_mod, url, *, json, headers, timeout):
    return _compat("_meili_request", _meili_request, _ORIG_MEILI_REQUEST)(
        "post", req_mod, url, json=json, headers=headers, timeout=timeout
    )


def check_search_health() -> bool:
    if not settings.MEILI_ENABLED:
        return False
    if is_meili_circuit_open():
        return False
    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    req_fn = _compat("_meili_request", _meili_request, _ORIG_MEILI_REQUEST)
    try:
        response = req_fn("get", req_mod, f"{settings.MEILI_URL}/health", timeout=2)
        return bool(getattr(response, "ok", False))
    except requests.RequestException:
        return False


def get_index_stats():
    if not settings.MEILI_ENABLED:
        return {
            "stats_available": False,
            "index_exists": False,
            "number_of_documents": None,
            "active_documents": None,
            "is_indexing": False,
        }
    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    headers = _compat("_headers", _headers, _ORIG_HEADERS)()
    req_fn = _compat("_meili_request", _meili_request, _ORIG_MEILI_REQUEST)
    stats_url = f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/stats"
    try:
        response = req_fn("get", req_mod, stats_url, headers=headers, timeout=2)
        if getattr(response, "status_code", None) == 404:
            return {
                "stats_available": True,
                "index_exists": False,
                "number_of_documents": 0,
                "active_documents": 0,
                "is_indexing": False,
            }
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            return {
                "stats_available": False,
                "index_exists": False,
                "number_of_documents": None,
                "active_documents": None,
                "is_indexing": False,
            }
        raw_docs = data.get("numberOfDocuments")
        if not (isinstance(raw_docs, int) and not isinstance(raw_docs, bool)):
            return {
                "stats_available": False,
                "index_exists": False,
                "number_of_documents": None,
                "active_documents": None,
                "is_indexing": False,
            }
        is_indexing = bool(data.get("isIndexing")) if isinstance(data.get("isIndexing"), bool) else False
    except (requests.RequestException, ValueError):
        return {
            "stats_available": False,
            "index_exists": False,
            "number_of_documents": None,
            "active_documents": None,
            "is_indexing": False,
        }

    active_documents = raw_docs
    search_url = f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/search"
    try:
        search_resp = req_fn(
            "post",
            req_mod,
            search_url,
            json={"q": "", "filter": "is_deleted = false", "limit": 0},
            headers=headers,
            timeout=2,
        )
        if getattr(search_resp, "ok", False):
            search_data = search_resp.json()
            if isinstance(search_data, dict):
                est = search_data.get("estimatedTotalHits")
                if isinstance(est, int) and not isinstance(est, bool):
                    active_documents = est
    except (requests.RequestException, ValueError):
        pass

    return {
        "stats_available": True,
        "index_exists": True,
        "number_of_documents": raw_docs,
        "active_documents": active_documents,
        "is_indexing": is_indexing,
    }


def rebuild_search_index_all(chunk_size=50, *, ignore_disabled=False):
    if not settings.MEILI_ENABLED and not ignore_disabled:
        return 0
    lock_token = uuid.uuid4().hex
    acquired = False
    try:
        acquired = bool(cache.add(_REBUILD_LOCK_KEY, lock_token, timeout=_REBUILD_LOCK_TIMEOUT))
    except Exception:
        acquired = True
    if not acquired:
        logger.info("Skipping search index rebuild because rebuild lock is already held")
        return 0

    chunk_size = max(1, int(chunk_size or 50))
    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    headers_fn = _compat("_headers", _headers, _ORIG_HEADERS)
    wait_fn = _compat("_wait_for_task", _wait_for_task, _ORIG_WAIT_FOR_TASK)
    sd_fn = _compat("search_document", search_document, _ORIG_SEARCH_DOCUMENT)
    mat_doc_fn = _compat(
        "search_document_for_material",
        search_document_for_material,
        _ORIG_SEARCH_DOCUMENT_FOR_MATERIAL,
    )

    use_batched_helpers = sd_fn is _ORIG_SEARCH_DOCUMENT and mat_doc_fn is _ORIG_SEARCH_DOCUMENT_FOR_MATERIAL
    semantic_enabled = use_batched_helpers and is_semantic_search_enabled()
    batch_embed_fn = (
        _compat("fetch_embeddings_batch", fetch_embeddings_batch, _ORIG_FETCH_EMBEDDINGS_BATCH)
        if semantic_enabled
        else None
    )

    def _doc_builder(mat, *, folder_path_map=None, annotations_map=None, vector=_UNSET):
        if sd_fn is not _ORIG_SEARCH_DOCUMENT and mat.current_version_id:
            return sd_fn(mat.current_version)
        if use_batched_helpers:
            return mat_doc_fn(
                mat,
                folder_path_map=folder_path_map,
                annotations_map=annotations_map,
                vector=vector,
            )
        return mat_doc_fn(mat)

    temp_uid = f"{settings.MEILI_INDEX}__rebuild_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    temp_created = False
    ensure_cached_fn = _compat("_ensure_index_cached", _ensure_index_cached, _ORIG_ENSURE_INDEX_CACHED)
    req_fn = _compat("_meili_request", _meili_request, _ORIG_MEILI_REQUEST)
    try:
        ensure_cached_fn(force_check=True)
        create_resp = req_fn(
            "post",
            req_mod,
            f"{settings.MEILI_URL}/indexes",
            json={"uid": temp_uid, "primaryKey": "id"},
            headers=headers_fn(),
            timeout=8,
        )
        if getattr(create_resp, "status_code", None) != 409:
            create_resp.raise_for_status()
            create_json = create_resp.json()
            if isinstance(create_json, dict) and create_json.get("taskUid") is not None:
                wait_fn(create_json["taskUid"])
        temp_created = True

        settings_fn = _compat("update_index_settings", update_index_settings, _ORIG_UPDATE_INDEX_SETTINGS)
        settings_task = settings_fn(index_uid=temp_uid)
        if settings_task is not None:
            wait_fn(settings_task)

        rebuild_started_at = timezone.now() - timedelta(seconds=5)
        base_qs = (
            Material.objects.filter(deleted_at__isnull=True)
            .filter(Q(folder__isnull=True) | Q(folder__deleted_at__isnull=True))
            .select_related("current_version", "folder", "category", "publication", "publication__journal")
            .prefetch_related("groups", "collections")
            .order_by("id")
        )
        snapshot_max_id = base_qs.order_by("-id").values_list("id", flat=True).first() or 0
        put_url = f"{settings.MEILI_URL}/indexes/{temp_uid}/documents?primaryKey=id"
        pending_tasks = deque()
        scanned_versions: dict[int, tuple] = {}
        count = 0
        last_id = 0
        page_limit = max(chunk_size, 200)
        while last_id < snapshot_max_id:
            chunk_materials = list(base_qs.filter(id__gt=last_id, id__lte=snapshot_max_id)[:page_limit])
            if not chunk_materials:
                break
            last_id = chunk_materials[-1].pk
            for mat in chunk_materials:
                scanned_versions[mat.pk] = (mat.updated_at, mat.current_version_id)
            chunk_folder_paths = _build_ancestor_folder_path_map([m.folder_id for m in chunk_materials if m.folder_id])
            chunk_annotations = _build_annotations_text_map([m.pk for m in chunk_materials])
            for idx in range(0, len(chunk_materials), chunk_size):
                sub_materials = chunk_materials[idx : idx + chunk_size]
                sub_vectors: dict[int, list[float] | None] = {}
                if semantic_enabled and batch_embed_fn is not None:
                    texts = [build_embedding_text_for_material(m) for m in sub_materials]
                    vecs = batch_embed_fn(texts, batch_size=chunk_size)
                    sub_vectors = {m.pk: vec for m, vec in zip(sub_materials, vecs, strict=True)}
                for payload_bytes in _iter_json_batches(
                    sub_materials,
                    lambda m, fpm=chunk_folder_paths, am=chunk_annotations, vm=sub_vectors: _doc_builder(
                        m,
                        folder_path_map=fpm,
                        annotations_map=am,
                        vector=vm.get(m.pk, _UNSET),
                    ),
                    max_count=chunk_size,
                    return_bytes=True,
                ):
                    put_resp = req_fn(
                        "put",
                        req_mod,
                        put_url,
                        data=payload_bytes,
                        headers=headers_fn(),
                        timeout=60,
                    )
                    put_resp.raise_for_status()
                    put_json = put_resp.json()
                    task_uid = put_json.get("taskUid") if isinstance(put_json, dict) else None
                    if task_uid is not None:
                        pending_tasks.append(task_uid)
                        while len(pending_tasks) >= 4:
                            wait_fn(pending_tasks.popleft())
            count += len(chunk_materials)
        while pending_tasks:
            wait_fn(pending_tasks.popleft())

        window_qs = (
            Material.objects.filter(
                Q(updated_at__gte=rebuild_started_at) | Q(folder__deleted_at__gte=rebuild_started_at)
            )
            .select_related("current_version", "folder", "category", "publication", "publication__journal")
            .prefetch_related("groups", "collections")
            .order_by("id")
        )
        window_last_id = 0
        deleted_replay_ids = []
        while True:
            window_chunk = list(window_qs.filter(id__gt=window_last_id)[:page_limit])
            if not window_chunk:
                break
            window_last_id = window_chunk[-1].pk
            active_replay = []
            for mat in window_chunk:
                folder_deleted = bool(mat.folder_id and mat.folder is not None and mat.folder.deleted_at is not None)
                if mat.deleted_at is not None or folder_deleted:
                    if mat.pk in scanned_versions:
                        deleted_replay_ids.append(mat.pk)
                elif mat.pk not in scanned_versions or scanned_versions[mat.pk] != (
                    mat.updated_at,
                    mat.current_version_id,
                ):
                    active_replay.append(mat)
            if active_replay:
                replay_folder_paths = _build_ancestor_folder_path_map(
                    [m.folder_id for m in active_replay if m.folder_id]
                )
                replay_annotations = _build_annotations_text_map([m.pk for m in active_replay])
                for idx in range(0, len(active_replay), chunk_size):
                    sub_replay = active_replay[idx : idx + chunk_size]
                    replay_vectors: dict[int, list[float] | None] = {}
                    if semantic_enabled and batch_embed_fn is not None:
                        texts = [build_embedding_text_for_material(m) for m in sub_replay]
                        vecs = batch_embed_fn(texts, batch_size=chunk_size)
                        replay_vectors = {m.pk: vec for m, vec in zip(sub_replay, vecs, strict=True)}
                    for docs_batch in _iter_json_batches(
                        sub_replay,
                        lambda m, fpm=replay_folder_paths, am=replay_annotations, vm=replay_vectors: _doc_builder(
                            m,
                            folder_path_map=fpm,
                            annotations_map=am,
                            vector=vm.get(m.pk, _UNSET),
                        ),
                        max_count=chunk_size,
                        return_bytes=False,
                    ):
                        replay_bytes = json.dumps(docs_batch, ensure_ascii=False).encode("utf-8")
                        put_resp = req_fn(
                            "put",
                            req_mod,
                            put_url,
                            data=replay_bytes,
                            headers=headers_fn(),
                            timeout=60,
                        )
                        put_resp.raise_for_status()
                        put_json = put_resp.json()
                        task_uid = put_json.get("taskUid") if isinstance(put_json, dict) else None
                        if task_uid is not None:
                            pending_tasks.append(task_uid)
                            while len(pending_tasks) >= 4:
                                wait_fn(pending_tasks.popleft())
        if deleted_replay_ids:
            del_batch_url = f"{settings.MEILI_URL}/indexes/{temp_uid}/documents/delete-batch"
            for idx in range(0, len(deleted_replay_ids), 1000):
                del_batch_resp = req_fn(
                    "post",
                    req_mod,
                    del_batch_url,
                    json=deleted_replay_ids[idx : idx + 1000],
                    headers=headers_fn(),
                    timeout=30,
                )
                del_batch_resp.raise_for_status()
                del_batch_json = del_batch_resp.json()
                task_uid = del_batch_json.get("taskUid") if isinstance(del_batch_json, dict) else None
                if task_uid is not None:
                    pending_tasks.append(task_uid)
                    while len(pending_tasks) >= 4:
                        wait_fn(pending_tasks.popleft())
        while pending_tasks:
            wait_fn(pending_tasks.popleft())

        swap_resp = req_fn(
            "post",
            req_mod,
            f"{settings.MEILI_URL}/swap-indexes",
            json=[{"indexes": [settings.MEILI_INDEX, temp_uid]}],
            headers=headers_fn(),
            timeout=30,
        )
        swap_resp.raise_for_status()
        swap_json = swap_resp.json()
        if isinstance(swap_json, dict) and swap_json.get("taskUid") is not None:
            wait_fn(swap_json["taskUid"])
        with _ENSURED_INDEX_LOCK:
            _ENSURED_INDEX_KEYS.add((settings.MEILI_URL, settings.MEILI_INDEX))
        return count
    finally:
        if temp_created:
            try:
                del_resp = req_fn(
                    "delete",
                    req_mod,
                    f"{settings.MEILI_URL}/indexes/{temp_uid}",
                    headers=headers_fn(),
                    timeout=10,
                )
                if getattr(del_resp, "status_code", None) not in (404,):
                    del_json = del_resp.json()
                    if isinstance(del_json, dict) and del_json.get("taskUid") is not None:
                        wait_fn(del_json["taskUid"])
            except Exception:
                logger.warning("Could not delete temporary Meilisearch index %s", temp_uid, exc_info=True)
        if acquired:
            try:
                if cache.get(_REBUILD_LOCK_KEY) == lock_token:
                    cache.delete(_REBUILD_LOCK_KEY)
            except Exception:
                pass


def reindex_material_after_annotation_change(material_or_id) -> None:
    if not settings.MEILI_ENABLED or material_or_id is None:
        return
    mid = material_or_id.pk if hasattr(material_or_id, "pk") else int(material_or_id)
    if mid > 0:
        _compat("enqueue_index_materials", enqueue_index_materials, _ORIG_ENQUEUE_INDEX_MATERIALS)([mid])


def reindex_folder_subtree_materials(folder_or_id) -> list[int]:
    if not settings.MEILI_ENABLED or folder_or_id is None:
        return []
    if hasattr(folder_or_id, "pk"):
        folder = folder_or_id
    else:
        folder = Folder.objects.filter(pk=int(folder_or_id), deleted_at__isnull=True).first()
    if folder is None or folder.deleted_at is not None:
        return []
    children_map: dict[int, list[int]] = {}
    for pk, parent_id in Folder.objects.filter(group_id=folder.group_id, deleted_at__isnull=True).values_list(
        "pk", "parent_id"
    ):
        if parent_id is not None:
            children_map.setdefault(parent_id, []).append(pk)
    subtree_ids: set[int] = set()
    stack = [folder.pk]
    while stack:
        curr = stack.pop()
        if curr in subtree_ids:
            continue
        subtree_ids.add(curr)
        stack.extend(children_map.get(curr, []))
    material_ids = list(
        Material.objects.filter(deleted_at__isnull=True, folder_id__in=subtree_ids).values_list("pk", flat=True)
    )
    if material_ids:
        _compat("enqueue_index_materials", enqueue_index_materials, _ORIG_ENQUEUE_INDEX_MATERIALS)(material_ids)
    return material_ids


_ORIG_REQUESTS = requests
_ORIG_REQUESTS_GET = requests.get
_ORIG_REQUESTS_POST = requests.post
_ORIG_REQUESTS_PUT = requests.put
_ORIG_REQUESTS_PATCH = requests.patch
_ORIG_REQUESTS_DELETE = requests.delete
_ORIG_REQUESTS_METHODS = {
    "get": _ORIG_REQUESTS_GET,
    "post": _ORIG_REQUESTS_POST,
    "put": _ORIG_REQUESTS_PUT,
    "patch": _ORIG_REQUESTS_PATCH,
    "delete": _ORIG_REQUESTS_DELETE,
}
_ORIG_MEILI_MAX_BATCH_BYTES = MEILI_MAX_BATCH_BYTES
_ORIG_HEADERS = _headers
_ORIG_ENSURE_INDEX = ensure_index
_ORIG_ENSURE_INDEX_CACHED = _ensure_index_cached
_ORIG_MEILI_REQUEST = _meili_request
_ORIG_MEILI_POST = _meili_post
_ORIG_UPDATE_INDEX_SETTINGS = update_index_settings
_ORIG_WAIT_FOR_TASK = _wait_for_task
_ORIG_SEARCH_DOCUMENT = search_document
_ORIG_SEARCH_DOCUMENT_FOR_MATERIAL = search_document_for_material
_ORIG_INDEX_VERSION = index_version
_ORIG_INDEX_VERSIONS = index_versions
_ORIG_INDEX_MATERIAL = index_material
_ORIG_INDEX_MATERIALS = index_materials
_ORIG_DELETE_MATERIALS_FROM_INDEX = delete_materials_from_index
_ORIG_ENQUEUE_INDEX_VERSIONS = enqueue_index_versions
_ORIG_ENQUEUE_INDEX_MATERIALS = enqueue_index_materials
_ORIG_REBUILD_SEARCH_INDEX_ALL = rebuild_search_index_all
_ORIG_CHECK_SEARCH_HEALTH = check_search_health
_ORIG_GET_INDEX_STATS = get_index_stats
