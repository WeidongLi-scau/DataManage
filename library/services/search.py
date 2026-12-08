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
from django.db import connection, transaction
from django.db.models import (
    BooleanField,
    Case,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
    Value,
    When,
)
from django.db.models.expressions import RawSQL
from django.db.models.functions import Greatest, Lower, StrIndex, Substr
from django.utils import timezone
from django.utils.html import escape
from django.utils.safestring import mark_safe
import requests

from ..models import Folder, Material, MaterialAnnotation, MaterialTextChunk, MaterialVersion
from ..permissions import _UNSET, accessible_groups, accessible_materials
from ..templatetags.library_extras import split_tags
from .bibliography import (
    build_author_filter_q,
    build_authors_search_text,
    build_journal_filter_q,
    match_author_roles_from_query,
)
from .metadata_schemas import (
    COMMON_FIELD_SPECS,
    RECORD_TYPE_FIELD_SPECS,
    extra_metadata_search_text,
    extract_contextual_search_fields,
    extract_effective_year,
    extract_effective_years,
)
from .validation import parse_ascii_int

logger = logging.getLogger(__name__)
_MEILI_SESSION = requests.Session()
_ENSURED_INDEX_KEYS: set[tuple[str, str]] = set()
_ENSURED_INDEX_LOCK = threading.Lock()
MEILI_MAX_BATCH_BYTES = 20 * 1024 * 1024
TEXT_CHUNK_SIZE = 1600
TEXT_CHUNK_STEP = 1400
_ASCII_WORD_RE = re.compile(r"[a-z0-9]{2,}")
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_HL_TOKEN_RE = re.compile(r"(__TI_HL_OPEN__|__TI_HL_CLOSE__)")
_REBUILD_LOCK_KEY = "teaminfo:search:rebuild_lock"
_REBUILD_LOCK_TIMEOUT = 1800


def iter_text_chunks(text, *, chunk_size=TEXT_CHUNK_SIZE, step=TEXT_CHUNK_STEP):
    raw = text or ""
    if not raw.strip():
        return
    total = len(raw)
    if total <= chunk_size:
        yield 0, raw
        return
    pos = 0
    seq = 0
    while pos < total:
        yield seq, raw[pos : pos + chunk_size]
        if pos + chunk_size >= total:
            break
        pos += step
        seq += 1


def chunk_search_tokens(text):
    lowered = (text or "").lower()
    if not lowered:
        return ""
    tokens = []
    for word in _ASCII_WORD_RE.findall(lowered):
        tokens.append(word)
    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
        else:
            for idx in range(len(run) - 1):
                tokens.append(run[idx : idx + 2])
    return " ".join(dict.fromkeys(tokens))


def sync_version_text_chunks(version):
    if version is None or not version.pk:
        return
    text = version.extracted_text or ""
    rows = []
    if text.strip():
        rows = [
            MaterialTextChunk(
                version_id=version.pk,
                seq=seq,
                content=piece,
                search_tokens=chunk_search_tokens(piece),
            )
            for seq, piece in iter_text_chunks(text)
        ]
    with transaction.atomic():
        MaterialTextChunk.objects.filter(version_id=version.pk).delete()
        if rows:
            MaterialTextChunk.objects.bulk_create(rows, batch_size=500)


def _build_chunk_tsquery(terms):
    term_exprs = []
    for term in terms:
        lowered = (term or "").lower()
        tokens = []
        for word in _ASCII_WORD_RE.findall(lowered):
            tokens.append(f"'{word}':*" if len(word) >= 3 else f"'{word}'")
        for run in _CJK_RUN_RE.findall(lowered):
            if len(run) >= 2:
                for idx in range(len(run) - 1):
                    tokens.append(f"'{run[idx : idx + 2]}'")
        unique_tokens = list(dict.fromkeys(tokens))
        if not unique_tokens:
            return None
        expr = " & ".join(unique_tokens)
        if len(unique_tokens) > 1:
            expr = f"({expr})"
        term_exprs.append(expr)
    if not term_exprs:
        return None
    return " | ".join(term_exprs)


def _query_terms(query):
    cleaned = (query or "").strip()
    if not cleaned:
        return []
    tokens = [part for part in re.split(r"\s+", cleaned) if part]
    ordered = [cleaned, *tokens] if len(tokens) > 1 else tokens
    unique = []
    seen = set()
    for token in sorted(ordered, key=len, reverse=True):
        key = token.casefold()
        if key not in seen:
            seen.add(key)
            unique.append(token)
    return unique[:8]


def _highlight_pattern(query):
    terms = _query_terms(query)
    if not terms:
        return None
    return re.compile("|".join(re.escape(term) for term in terms), re.IGNORECASE)


def highlight_text(text, query):
    raw = str(text or "")
    if not raw:
        return ""
    pattern = _highlight_pattern(query)
    if pattern is None:
        return escape(raw)
    pieces = []
    cursor = 0
    for match in pattern.finditer(raw):
        start, end = match.span()
        if start > cursor:
            pieces.append(escape(raw[cursor:start]))
        pieces.append(f'<mark class="search-hl">{escape(raw[start:end])}</mark>')
        cursor = end
    if cursor == 0:
        return escape(raw)
    if cursor < len(raw):
        pieces.append(escape(raw[cursor:]))
    return mark_safe("".join(pieces))


def highlight_meili_formatted(raw_formatted: str) -> str:
    if not raw_formatted:
        return ""
    escaped = str(escape(str(raw_formatted)))
    pieces = []
    open_depth = 0
    for token in _HL_TOKEN_RE.split(escaped):
        if token == "__TI_HL_OPEN__":
            pieces.append('<mark class="search-hl">')
            open_depth += 1
        elif token == "__TI_HL_CLOSE__":
            if open_depth > 0:
                pieces.append("</mark>")
                open_depth -= 1
        elif token:
            pieces.append(token)
    while open_depth > 0:
        pieces.append("</mark>")
        open_depth -= 1
    return mark_safe("".join(pieces))


def build_search_snippet(material, query, *, extracted_text="", max_len=180):
    """Build an XSS-safe highlighted snippet consistent across Meilisearch & DB fallback."""
    pattern = _highlight_pattern(query)
    if pattern is None:
        return "", ""

    pub = getattr(material, "publication", None) if material.record_type == Material.RecordType.PUBLICATION else None
    extra_text = extra_metadata_search_text(material)
    candidates = [
        ("摘要", material.description or ""),
        ("扩展属性", extra_text),
        ("正文", extracted_text or ""),
        ("文件名", material.original_name or ""),
        ("标签", material.tags or ""),
    ]
    if pub:
        candidates.extend(
            [
                ("作者", pub.authors or ""),
                ("通讯作者", pub.corresponding_authors or ""),
                ("署名角色", pub.author_role_label or ""),
                ("期刊", pub.displayed_journal_with_abbr or ""),
                ("DOI", pub.doi or ""),
            ]
        )
    candidates.append(("标题", material.title or ""))

    for source_label, raw_value in candidates:
        compact = re.sub(r"\s+", " ", raw_value).strip()
        if not compact:
            continue
        match = pattern.search(compact)
        if not match:
            continue
        start_idx = max(0, match.start() - max_len // 3)
        end_idx = min(len(compact), start_idx + max_len)
        if end_idx - start_idx < max_len and start_idx > 0:
            start_idx = max(0, end_idx - max_len)
        window = compact[start_idx:end_idx]
        prefix = "…" if start_idx > 0 else ""
        suffix = "…" if end_idx < len(compact) else ""
        return mark_safe(f"{prefix}{highlight_text(window, query)}{suffix}"), source_label
    return "", ""


def needs_extracted_text_for_snippet(material, query):
    if not material.current_version_id:
        return False
    pattern = _highlight_pattern(query)
    if pattern is None:
        return False
    pub = getattr(material, "publication", None) if material.record_type == Material.RecordType.PUBLICATION else None
    metadata_values = [
        material.description or "",
        extra_metadata_search_text(material),
        material.title or "",
        material.tags or "",
        material.original_name or "",
        material.category.name if material.category_id and material.category else "",
    ]
    if pub is not None:
        metadata_values.extend(
            [
                pub.authors or "",
                pub.corresponding_authors or "",
                pub.author_role_label or "",
                pub.displayed_journal_with_abbr or "",
                pub.doi or "",
            ]
        )
    for raw_value in metadata_values:
        compact = re.sub(r"\s+", " ", raw_value).strip()
        if compact and pattern.search(compact):
            return False
    return True


def _fetch_extracted_text_windows_substr(version_ids, terms, *, window_len=800, lead=180):
    term_q = Q()
    for term in terms:
        term_q |= Q(extracted_text__icontains=term)
    qs = MaterialVersion.objects.filter(pk__in=version_ids).exclude(extracted_text="").filter(term_q)
    if len(terms) == 1:
        first_pos = StrIndex(Lower("extracted_text"), Value(terms[0].lower()))
        rows = qs.annotate(_win=Substr("extracted_text", Greatest(Value(1), first_pos - lead), window_len)).values_list(
            "pk", "_win"
        )
    else:
        annotations = {}
        whens = []
        for idx, term in enumerate(terms):
            ann_name = f"_pos_{idx}"
            annotations[ann_name] = StrIndex(Lower("extracted_text"), Value(term.lower()))
            whens.append(When(**{f"{ann_name}__gt": 0}, then=F(ann_name)))
        first_pos = Case(*whens, default=Value(1), output_field=IntegerField())
        rows = (
            qs.annotate(**annotations)
            .annotate(_win=Substr("extracted_text", Greatest(Value(1), first_pos - lead), window_len))
            .values_list("pk", "_win")
        )
    return {pk: (win or "") for pk, win in rows}


def fetch_extracted_text_windows(version_ids, query, *, window_len=800, lead=180):
    terms = _query_terms(query)[:4]
    if not version_ids or not terms:
        return {}
    if connection.vendor == "postgresql":
        tsquery_expr = _build_chunk_tsquery(terms)
        if tsquery_expr is not None:
            sql = (
                "SELECT DISTINCT ON (version_id) version_id, SUBSTRING(content, 1, %s) "
                "FROM library_materialtextchunk "
                "WHERE version_id = ANY(%s) "
                "AND to_tsvector('simple', search_tokens) @@ to_tsquery('simple', %s) "
                "ORDER BY version_id, seq"
            )
            with connection.cursor() as cursor:
                cursor.execute(sql, [TEXT_CHUNK_SIZE, list(version_ids), tsquery_expr])
                rows = cursor.fetchall()
            pattern = _highlight_pattern(query)
            result = {}
            for pk, chunk in rows:
                text = chunk or ""
                if len(text) > window_len:
                    match = pattern.search(text) if pattern is not None else None
                    start = max(0, match.start() - lead) if match is not None else 0
                    text = text[start : start + window_len]
                result[pk] = text
            missing_ids = [vid for vid in version_ids if vid not in result]
            if missing_ids:
                chunked_ids = set(
                    MaterialTextChunk.objects.filter(version_id__in=missing_ids)
                    .values_list("version_id", flat=True)
                    .distinct()
                )
                unchunked_ids = [vid for vid in missing_ids if vid not in chunked_ids]
                if unchunked_ids:
                    result.update(
                        _fetch_extracted_text_windows_substr(unchunked_ids, terms, window_len=window_len, lead=lead)
                    )
            return result
    return _fetch_extracted_text_windows_substr(version_ids, terms, window_len=window_len, lead=lead)


def _compat(name, local_obj, orig_obj):
    if local_obj is not orig_obj:
        return local_obj
    shim = sys.modules.get("library.search")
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
    response = _meili_request(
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
    kwargs = {"headers": headers_fn(), "timeout": timeout}
    if data is not None:
        kwargs["data"] = data
    else:
        kwargs["json"] = json_payload
    response = _meili_request("put", req_mod, url, **kwargs)
    if _is_index_not_found_response(response):
        _invalidate_ensured_index_key()
        _ensure_index_cached(force_check=True)
        kwargs["headers"] = headers_fn()
        response = _meili_request("put", req_mod, url, **kwargs)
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
    try:
        _ensure_index_cached()
        _put_documents_with_retry(req_mod, headers_fn, url, json_payload=[document], timeout=8)
    except requests.RequestException:
        logger.exception("Could not update search index for material %s", material.pk)


def _iter_json_batches(items, doc_fn, *, max_count=50, max_bytes=None, return_bytes=False):
    if max_bytes is None:
        max_bytes = MEILI_MAX_BATCH_BYTES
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
    try:
        _ensure_index_cached()
    except requests.RequestException:
        logger.exception("Could not initialize search index for batch indexing")
        return
    doc_fn = _compat("search_document", search_document, _ORIG_SEARCH_DOCUMENT)
    if doc_fn is _ORIG_SEARCH_DOCUMENT:
        folder_path_map = _build_ancestor_folder_path_map(
            [v.material.folder_id for v in versions if v.material.folder_id]
        )
        annotations_map = _build_annotations_text_map([v.material_id for v in versions])

        def _version_doc_builder(ver):
            return search_document_for_material(
                ver.material,
                version=ver,
                folder_path_map=folder_path_map,
                annotations_map=annotations_map,
            )
    else:
        _version_doc_builder = doc_fn

    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    headers_fn = _compat("_headers", _headers, _ORIG_HEADERS)
    for documents in _iter_json_batches(versions, _version_doc_builder, max_count=chunk_size):
        try:
            _put_documents_with_retry(req_mod, headers_fn, url, json_payload=documents, timeout=30)
        except requests.RequestException:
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
    try:
        _ensure_index_cached()
        _put_documents_with_retry(req_mod, headers_fn, url, data=payload_bytes, timeout=8)
    except requests.RequestException:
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
    try:
        _ensure_index_cached()
    except requests.RequestException:
        logger.exception("Could not initialize search index for batch indexing")
        return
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

    def _doc_builder(mat):
        if sd_fn is not _ORIG_SEARCH_DOCUMENT and mat.current_version_id:
            return sd_fn(mat.current_version)
        if use_batched_maps:
            return mat_doc_fn(mat, folder_path_map=folder_path_map, annotations_map=annotations_map)
        return mat_doc_fn(mat)

    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    headers_fn = _compat("_headers", _headers, _ORIG_HEADERS)
    for payload_bytes in _iter_json_batches(materials, _doc_builder, max_count=chunk_size, return_bytes=True):
        try:
            _put_documents_with_retry(req_mod, headers_fn, url, data=payload_bytes, timeout=30)
        except requests.RequestException:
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
    try:
        response = _meili_request("post", req_mod, url, json=ids, headers=headers_fn(), timeout=15)
        if getattr(response, "status_code", None) == 404:
            return
        response.raise_for_status()
    except requests.RequestException:
        logger.exception("Could not delete %s materials from search index", len(ids))


def enqueue_index_materials(material_ids):
    ids = list(dict.fromkeys(int(mid) for mid in material_ids if mid and int(mid) > 0))
    if not ids or not settings.MEILI_ENABLED:
        return
    if settings.DEV_SYNC_FILE_PROCESSING:
        _compat("index_materials", index_materials, _ORIG_INDEX_MATERIALS)(ids)
        return
    import django_rq

    use_search_queue = "search" in getattr(settings, "RQ_QUEUES", {})
    for i in range(0, len(ids), 200):
        chunk = ids[i : i + 200]
        try:
            if use_search_queue:
                django_rq.get_queue("search").enqueue("library.tasks.index_materials_task", chunk, job_timeout=300)
            else:
                django_rq.enqueue("library.tasks.index_materials_task", chunk, job_timeout=300)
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

    use_search_queue = "search" in getattr(settings, "RQ_QUEUES", {})
    for i in range(0, len(ids), 200):
        chunk = ids[i : i + 200]
        try:
            if use_search_queue:
                django_rq.get_queue("search").enqueue("library.tasks.index_versions_task", chunk, job_timeout=300)
            else:
                django_rq.enqueue("library.tasks.index_versions_task", chunk, job_timeout=300)
        except Exception:
            logger.warning("Could not enqueue batch search indexing; falling back to sync", exc_info=True)
            _compat("index_versions", index_versions, _ORIG_INDEX_VERSIONS)(chunk)


def search_document_for_material(
    material,
    version=None,
    *,
    folder_path_map: dict[int, str] | None = None,
    annotations_map: dict[int, str] | None = None,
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
        "group_ids": [group.pk for group in material.groups.all()],
        "collection_ids": [collection.pk for collection in material.collections.all()],
        "record_type": material.record_type,
        "document_date": effective_date,
        "effective_year": extract_effective_year(material),
        "effective_years": extract_effective_years(material),
        "is_deleted": (material.deleted_at is not None) or folder_deleted,
        "uploaded_at": int(material.created_at.timestamp()),
        "updated_at": int(updated_ts.timestamp()) if updated_ts is not None else 0,
        "extension": (ver.extension or "") if ver is not None else "",
    }
    if material.record_type == Material.RecordType.PUBLICATION:
        publication = getattr(material, "publication", None)
        if publication:
            document.update(
                {
                    "authors": publication.authors,
                    "authors_search": publication.authors_search or build_authors_search_text(publication.authors),
                    "author_role": publication.author_role,
                    "author_role_label": publication.author_role_search_text,
                    "corresponding_authors": publication.corresponding_authors,
                    "journal_name": publication.displayed_journal,
                    "journal_abbreviation": publication.journal_abbreviation,
                    "publication_year": publication.publication_year
                    or (publication.publication_date.year if publication.publication_date else None),
                    "volume": publication.volume,
                    "issue": publication.issue,
                    "pages": publication.pages,
                    "doi": publication.doi,
                    "bibtex_raw": publication.bibtex_raw,
                }
            )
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
        "localizedAttributes": [
            {
                "locales": ["cmn"],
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
    try:
        response = _meili_request("patch", req_mod, url, json=settings_payload, headers=headers_fn(), timeout=8)
        if index_uid is None and _is_index_not_found_response(response):
            _invalidate_ensured_index_key()
            _ensure_index_cached(force_check=True)
            response = _meili_request("patch", req_mod, url, json=settings_payload, headers=headers_fn(), timeout=8)
        response.raise_for_status()
        return response.json().get("taskUid")
    except requests.RequestException:
        logger.exception("Could not update search settings")
        raise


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
    try:
        response = _meili_request(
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
    while time.monotonic() < deadline:
        response = _meili_request("get", req_mod, url, headers=headers_fn(), timeout=5)
        response.raise_for_status()
        task = response.json()
        if task.get("status") == "succeeded":
            return
        if task.get("status") == "failed":
            raise _MeilisearchTaskError(task.get("error"))
        time.sleep(0.25)
    raise requests.Timeout("Timed out waiting for Meilisearch task")


def _meili_request(method: str, req_mod, url: str, **kwargs):
    orig_fn = _ORIG_REQUESTS_METHODS[method]
    if req_mod is _ORIG_REQUESTS and getattr(req_mod, method, None) is orig_fn:
        return getattr(_MEILI_SESSION, method)(url, **kwargs)
    return getattr(req_mod, method)(url, **kwargs)


def _meili_post(req_mod, url, *, json, headers, timeout):
    return _meili_request("post", req_mod, url, json=json, headers=headers, timeout=timeout)


def check_search_health() -> bool:
    if not settings.MEILI_ENABLED:
        return False
    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    try:
        response = _meili_request("get", req_mod, f"{settings.MEILI_URL}/health", timeout=2)
        return bool(getattr(response, "ok", False))
    except requests.RequestException:
        return False


def _resolve_allowed_group_ids(user, *, token=None, allowed_group_ids=_UNSET):
    is_unrestricted = bool((user.is_staff or user.is_superuser) and not (token is not None and token.is_group_scoped))
    if is_unrestricted:
        return True, None
    if token is not None and token.is_group_scoped:
        return False, list(accessible_groups(user, token=token).values_list("id", flat=True))
    if allowed_group_ids is not _UNSET:
        return False, list(allowed_group_ids or [])
    return False, list(accessible_groups(user, token=token).values_list("id", flat=True))


def search_materials(
    user,
    query,
    limit=None,
    *,
    meili_filters=None,
    meili_sort=None,
    token=None,
    allowed_group_ids=_UNSET,
):
    if limit is None:
        limit = max(1, int(getattr(settings, "MEILI_MAX_TOTAL_HITS", 50000)))
    is_unrestricted, allowed_ids = _resolve_allowed_group_ids(user, token=token, allowed_group_ids=allowed_group_ids)
    queryset = accessible_materials(user, allowed_group_ids=allowed_ids, token=token)
    if not query:
        return queryset

    if not is_unrestricted and not allowed_ids:
        return queryset.none()

    if settings.MEILI_ENABLED:
        url = f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/search"
        clauses = ["is_deleted = false"]
        if not is_unrestricted:
            clauses.append(f"group_ids IN [{','.join(str(value) for value in allowed_ids)}]")
        if meili_filters:
            clauses.extend(meili_filters)
        payload = {
            "q": query,
            "limit": limit,
            "filter": " AND ".join(clauses),
            "attributesToRetrieve": ["id"],
        }
        if meili_sort:
            payload["sort"] = meili_sort
        try:
            req_mod = _compat("requests", requests, _ORIG_REQUESTS)
            response = _meili_post(
                req_mod,
                url,
                json=payload,
                headers=_compat("_headers", _headers, _ORIG_HEADERS)(),
                timeout=3,
            )
            response.raise_for_status()
            ids = [
                parsed_id
                for hit in response.json().get("hits", [])
                if (parsed_id := parse_ascii_int(hit.get("id"))) is not None
            ]
            if not ids:
                return []
            permitted = {}
            base_qs = (
                queryset.select_related("folder", "folder__group", "category", "publication", "publication__journal")
                .prefetch_related("collections")
                .order_by()
            )
            for idx in range(0, len(ids), 900):
                batch_ids = ids[idx : idx + 900]
                for item in base_qs.filter(pk__in=batch_ids):
                    permitted[item.pk] = item
            return [permitted[item_id] for item_id in ids if item_id in permitted]
        except requests.RequestException:
            logger.warning("Search engine unavailable; using database fallback", exc_info=True)

    tokens = [part for part in re.split(r"\s+", query.strip()) if part][:6]
    if not tokens:
        return queryset

    combined_q = Q()
    use_pg_chunks = connection.vendor == "postgresql"
    for term in tokens:
        year_query = parse_ascii_int(term, max_value=32767)
        extra_q = Q()
        for common_spec in COMMON_FIELD_SPECS:
            extra_q |= Q(**{f"extra_metadata__{common_spec.key}__icontains": term})
        for rt, specs in RECORD_TYPE_FIELD_SPECS.items():
            rt_q = Q()
            for spec in specs:
                rt_q |= Q(**{f"extra_metadata__{spec.key}__icontains": term})
            extra_q |= Q(record_type=rt) & rt_q
        matched_roles = match_author_roles_from_query(term)
        pub_q = (
            build_author_filter_q(term)
            | build_journal_filter_q(term)
            | Q(publication__corresponding_authors__icontains=term)
            | Q(publication__volume__icontains=term)
            | Q(publication__issue__icontains=term)
            | Q(publication__pages__icontains=term)
            | Q(publication__doi__icontains=term)
            | Q(publication__bibtex_raw__icontains=term)
            | (Q(publication__author_role__in=matched_roles) if matched_roles else Q(pk__in=[]))
            | (Q(publication__publication_year=year_query) if year_query is not None else Q(pk__in=[]))
        )
        tsquery_expr = _build_chunk_tsquery([term]) if use_pg_chunks else None
        if tsquery_expr is not None:
            chunk_match = Exists(
                MaterialTextChunk.objects.filter(version_id=OuterRef("current_version_id")).filter(
                    RawSQL(
                        "to_tsvector('simple', search_tokens) @@ to_tsquery('simple', %s)",
                        [tsquery_expr],
                        output_field=BooleanField(),
                    )
                )
            )
            has_chunks = Exists(MaterialTextChunk.objects.filter(version_id=OuterRef("current_version_id")))
            body_q = chunk_match | (~has_chunks & Q(current_version__extracted_text__icontains=term))
        else:
            body_q = Q(current_version__extracted_text__icontains=term)

        matching_folder_ids: set[int] = set()
        folder_qs = Folder.objects.filter(deleted_at__isnull=True, name__icontains=term)
        if not is_unrestricted and allowed_ids:
            folder_qs = folder_qs.filter(group_id__in=allowed_ids)
        matched_roots = list(folder_qs.values_list("pk", "group_id"))
        if matched_roots:
            group_ids_needed = {gid for _, gid in matched_roots}
            children_by_parent: dict[int, list[int]] = {}
            for fid, pid in Folder.objects.filter(deleted_at__isnull=True, group_id__in=group_ids_needed).values_list(
                "pk", "parent_id"
            ):
                if pid is not None:
                    children_by_parent.setdefault(pid, []).append(fid)
            stack = [fid for fid, _ in matched_roots]
            while stack:
                curr = stack.pop()
                if curr in matching_folder_ids:
                    continue
                matching_folder_ids.add(curr)
                stack.extend(children_by_parent.get(curr, []))
        folder_q = Q(folder_id__in=matching_folder_ids) if matching_folder_ids else Q(pk__in=[])
        annot_q = Exists(
            MaterialAnnotation.objects.filter(material_id=OuterRef("pk")).filter(
                Q(body__icontains=term) | Q(location_hint__icontains=term)
            )
        )

        term_q = (
            Q(title__icontains=term)
            | Q(description__icontains=term)
            | Q(tags__icontains=term)
            | Q(category__name__icontains=term)
            | Q(current_version__original_name__icontains=term)
            | folder_q
            | annot_q
            | body_q
            | extra_q
            | (Q(record_type=Material.RecordType.PUBLICATION) & pub_q)
        )
        combined_q &= term_q

    return queryset.filter(combined_q)


def search_materials_page(
    user,
    query,
    *,
    page=1,
    page_size=20,
    meili_filters=None,
    meili_sort=None,
    token=None,
    allowed_group_ids=_UNSET,
    folder_map=None,
    include_snippets: bool = True,
    clamp_page: bool = True,
    prefetch_collections: bool = False,
):
    if not query or not settings.MEILI_ENABLED:
        return None
    page = max(1, int(page or 1))
    page_size = max(1, int(page_size or 20))
    is_unrestricted, allowed_ids = _resolve_allowed_group_ids(user, token=token, allowed_group_ids=allowed_group_ids)
    queryset = accessible_materials(user, allowed_group_ids=allowed_ids, token=token)
    if not is_unrestricted and not allowed_ids:
        return {"mode": "paged", "items": [], "total_hits": 0, "page": 1, "snippets": {}}

    url = f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/search"
    clauses = ["is_deleted = false"]
    if not is_unrestricted:
        clauses.append(f"group_ids IN [{','.join(str(value) for value in allowed_ids)}]")
    if meili_filters:
        clauses.extend(meili_filters)

    payload = {
        "q": query,
        "page": page,
        "hitsPerPage": page_size,
        "filter": " AND ".join(clauses),
        "attributesToRetrieve": ["id"],
    }
    if include_snippets:
        payload.update(
            {
                "attributesToCrop": ["extracted_text", "description"],
                "cropLength": 35,
                "cropMarker": "…",
                "attributesToHighlight": [
                    "title",
                    "extracted_text",
                    "description",
                    "authors",
                    "corresponding_authors",
                    "author_role_label",
                    "journal_name",
                    "journal_abbreviation",
                    "doi",
                    "tags",
                    "original_name",
                    "extra_metadata_text",
                    "folder_path",
                    "annotations_text",
                ],
                "highlightPreTag": "__TI_HL_OPEN__",
                "highlightPostTag": "__TI_HL_CLOSE__",
            }
        )
    if meili_sort:
        payload["sort"] = meili_sort

    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    headers_fn = _compat("_headers", _headers, _ORIG_HEADERS)
    try:
        response = _meili_post(req_mod, url, json=payload, headers=headers_fn(), timeout=3)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            return None

        raw_total = data.get("totalHits")
        has_paged_total = isinstance(raw_total, int) and not isinstance(raw_total, bool)
        hits = data.get("hits", [])

        if has_paged_total and raw_total > 0 and not hits and page > 1:
            last_page = max(1, (raw_total + page_size - 1) // page_size)
            if page > last_page:
                if clamp_page:
                    page = last_page
                    payload["page"] = page
                    response = _meili_post(req_mod, url, json=payload, headers=headers_fn(), timeout=3)
                    response.raise_for_status()
                    data = response.json()
                    raw_total = data.get("totalHits", raw_total)
                    hits = data.get("hits", [])
                else:
                    return {
                        "mode": "paged",
                        "items": [],
                        "total_hits": max(0, raw_total),
                        "page": page,
                        "snippets": {},
                    }

        ids = []
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            parsed_id = parse_ascii_int(hit.get("id"))
            if parsed_id is not None:
                ids.append(parsed_id)

        permitted_types = {}
        acl_qs = queryset.select_related(None).defer(None)
        for idx in range(0, len(ids), 900):
            batch_ids = ids[idx : idx + 900]
            for pk, rtype in acl_qs.filter(pk__in=batch_ids).values_list("pk", "record_type"):
                permitted_types[pk] = rtype
        permitted_ids = [item_id for item_id in ids if item_id in permitted_types]

        items = []
        if permitted_ids:
            sr_fields = ["current_version", "current_version__created_by", "uploaded_by", "category"]
            if folder_map is None:
                sr_fields.extend(["folder", "folder__group"])
            if any(permitted_types[pk] == Material.RecordType.PUBLICATION for pk in permitted_ids):
                sr_fields.extend(["publication", "publication__journal"])
            permitted = {}
            for idx in range(0, len(permitted_ids), 900):
                batch_ids = permitted_ids[idx : idx + 900]
                hyd_qs = (
                    Material.objects.filter(pk__in=batch_ids)
                    .select_related(*sr_fields)
                    .defer("current_version__extracted_text")
                    .prefetch_related("groups")
                )
                for item in hyd_qs:
                    if folder_map is not None and item.folder_id and item.folder_id in folder_map:
                        Material.folder.field.set_cached_value(item, folder_map[item.folder_id])
                    permitted[item.pk] = item
            items = [permitted[item_id] for item_id in permitted_ids if item_id in permitted]

        if not has_paged_total:
            if items:
                from django.db.models import prefetch_related_objects

                for idx in range(0, len(items), 900):
                    prefetch_related_objects(items[idx : idx + 900], "collections")
            return {"mode": "list", "items": items}

        if prefetch_collections and items:
            from django.db.models import prefetch_related_objects

            for idx in range(0, len(items), 900):
                prefetch_related_objects(items[idx : idx + 900], "collections")

        snippets = {}
        if include_snippets and permitted_ids:
            snippet_fields = (
                ("摘要", "description"),
                ("扩展属性", "extra_metadata_text"),
                ("文件名", "original_name"),
                ("标签", "tags"),
                ("目录", "folder_path"),
                ("批注", "annotations_text"),
                ("作者", "authors"),
                ("通讯作者", "corresponding_authors"),
                ("署名角色", "author_role_label"),
                ("期刊", "journal_name"),
                ("期刊", "journal_abbreviation"),
                ("DOI", "doi"),
                ("正文", "extracted_text"),
            )
            permitted_set = set(permitted_ids)
            for hit in hits:
                if not isinstance(hit, dict):
                    continue
                pk = parse_ascii_int(hit.get("id"))
                if pk is None or pk not in permitted_set:
                    continue
                fmt = hit.get("_formatted")
                if not isinstance(fmt, dict):
                    continue
                raw_title = fmt.get("title")
                hl_title = (
                    highlight_meili_formatted(raw_title)
                    if isinstance(raw_title, str) and "__TI_HL_OPEN__" in raw_title
                    else None
                )
                snippet_html = None
                source_label = None
                for label, field_name in snippet_fields:
                    val = fmt.get(field_name)
                    if isinstance(val, list):
                        val = ", ".join(
                            str(part) for part in val if isinstance(part, str) and "__TI_HL_OPEN__" in part
                        ) or ", ".join(str(part) for part in val if isinstance(part, str))
                    if isinstance(val, str) and "__TI_HL_OPEN__" in val:
                        snippet_html = highlight_meili_formatted(val)
                        source_label = label
                        break
                if hl_title is not None or snippet_html is not None:
                    snippets[pk] = (hl_title, snippet_html, source_label)

        return {
            "mode": "paged",
            "items": items,
            "total_hits": max(0, raw_total),
            "page": page,
            "snippets": snippets,
        }
    except requests.RequestException:
        logger.warning("Search engine unavailable; using database fallback", exc_info=True)
        return None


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
    stats_url = f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/stats"
    try:
        response = _meili_request("get", req_mod, stats_url, headers=headers, timeout=2)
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
    except requests.RequestException:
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
        search_resp = _meili_request(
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
    except requests.RequestException:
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

    def _doc_builder(mat, *, folder_path_map=None, annotations_map=None):
        if sd_fn is not _ORIG_SEARCH_DOCUMENT and mat.current_version_id:
            return sd_fn(mat.current_version)
        if sd_fn is _ORIG_SEARCH_DOCUMENT and mat_doc_fn is _ORIG_SEARCH_DOCUMENT_FOR_MATERIAL:
            return mat_doc_fn(mat, folder_path_map=folder_path_map, annotations_map=annotations_map)
        return mat_doc_fn(mat)

    temp_uid = f"{settings.MEILI_INDEX}__rebuild_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    temp_created = False
    try:
        _ensure_index_cached(force_check=True)
        create_resp = _meili_request(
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
            for payload_bytes in _iter_json_batches(
                chunk_materials,
                lambda m, fpm=chunk_folder_paths, am=chunk_annotations: _doc_builder(
                    m, folder_path_map=fpm, annotations_map=am
                ),
                max_count=chunk_size,
                return_bytes=True,
            ):
                put_resp = _meili_request(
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
                for docs_batch in _iter_json_batches(
                    active_replay,
                    lambda m, fpm=replay_folder_paths, am=replay_annotations: _doc_builder(
                        m, folder_path_map=fpm, annotations_map=am
                    ),
                    max_count=chunk_size,
                    return_bytes=False,
                ):
                    replay_bytes = json.dumps(docs_batch, ensure_ascii=False).encode("utf-8")
                    put_resp = _meili_request(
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
                del_batch_resp = _meili_request(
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

        swap_resp = _meili_request(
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
                del_resp = _meili_request(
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
_ORIG_HEADERS = _headers
_ORIG_ENSURE_INDEX = ensure_index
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
_ORIG_SEARCH_MATERIALS = search_materials
_ORIG_SEARCH_MATERIALS_PAGE = search_materials_page
_ORIG_GET_INDEX_STATS = get_index_stats
_ORIG_REBUILD_SEARCH_INDEX_ALL = rebuild_search_index_all
_ORIG_CHECK_SEARCH_HEALTH = check_search_health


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
