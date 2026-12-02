import logging
import re
import sys

from django.conf import settings
from django.db.models import Case, F, IntegerField, Q, Value, When
from django.db.models.functions import Greatest, Lower, StrIndex, Substr
from django.utils.html import escape
from django.utils.safestring import mark_safe
import requests

from ..models import Material, MaterialVersion
from ..permissions import accessible_groups, accessible_materials
from .metadata_schemas import (
    COMMON_FIELD_SPECS,
    RECORD_TYPE_FIELD_SPECS,
    extra_metadata_search_text,
    extract_effective_year,
    extract_effective_years,
)
from .validation import parse_ascii_int

logger = logging.getLogger(__name__)

_HL_START = "\ue000TI_HL_S\ue001"
_HL_END = "\ue000TI_HL_E\ue001"
_MEILI_HL_PAIR_RE = re.compile(re.escape(_HL_START) + r"(.*?)" + re.escape(_HL_END), re.DOTALL)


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
                ("期刊", pub.displayed_journal or ""),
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
    pattern = _highlight_pattern(query)
    if pattern is None:
        return False
    for raw_value in (material.description or "", extra_metadata_search_text(material)):
        compact = re.sub(r"\s+", " ", raw_value).strip()
        if compact and pattern.search(compact):
            return False
    return bool(material.current_version_id)


def fetch_extracted_text_windows(version_ids, query, *, window_len=800, lead=180):
    terms = _query_terms(query)[:4]
    if not version_ids or not terms:
        return {}
    annotations = {}
    whens = []
    for idx, term in enumerate(terms):
        ann_name = f"_pos_{idx}"
        annotations[ann_name] = StrIndex(Lower("extracted_text"), Value(term.lower()))
        whens.append(When(**{f"{ann_name}__gt": 0}, then=F(ann_name)))
    first_pos = Case(*whens, default=Value(1), output_field=IntegerField())
    rows = (
        MaterialVersion.objects.filter(pk__in=version_ids)
        .annotate(**annotations)
        .annotate(_win=Substr("extracted_text", Greatest(Value(1), first_pos - lead), window_len))
        .values_list("pk", "_win")
    )
    return {pk: (win or "") for pk, win in rows}


def _render_meili_formatted(raw_formatted):
    if not raw_formatted:
        return ""
    text = str(raw_formatted)
    pieces = []
    cursor = 0
    for match in _MEILI_HL_PAIR_RE.finditer(text):
        start, end = match.span()
        if start > cursor:
            pieces.append(escape(text[cursor:start].replace(_HL_START, "").replace(_HL_END, "")))
        inner = match.group(1).replace(_HL_START, "").replace(_HL_END, "")
        pieces.append(f'<mark class="search-hl">{escape(inner)}</mark>')
        cursor = end
    if cursor == 0:
        return escape(text.replace(_HL_START, "").replace(_HL_END, ""))
    if cursor < len(text):
        pieces.append(escape(text[cursor:].replace(_HL_START, "").replace(_HL_END, "")))
    return mark_safe("".join(pieces))


def _trim_sentinel_window(compact, max_len=200):
    if len(compact) <= max_len + 40:
        return compact
    first_start = compact.find(_HL_START)
    if first_start < 0:
        return compact[:max_len] + "…"
    start_idx = max(0, first_start - max_len // 3)
    if start_idx > 0:
        prev_start = compact.rfind(_HL_START, 0, start_idx + 1)
        prev_end = compact.rfind(_HL_END, 0, start_idx + 1)
        if prev_start > prev_end:
            start_idx = prev_start
    end_idx = min(len(compact), start_idx + max_len)
    open_after = compact.rfind(_HL_START, start_idx, end_idx)
    close_after = compact.rfind(_HL_END, start_idx, end_idx)
    if open_after > close_after:
        next_close = compact.find(_HL_END, end_idx)
        if next_close != -1:
            end_idx = next_close + len(_HL_END)
    prefix = "…" if start_idx > 0 else ""
    suffix = "…" if end_idx < len(compact) else ""
    return f"{prefix}{compact[start_idx:end_idx]}{suffix}"


def _extract_meili_hit_formatting(material, formatted, query):
    if not isinstance(formatted, dict):
        return highlight_text(material.title, query), None, None
    raw_title = formatted.get("title")
    if isinstance(raw_title, str) and _HL_START in raw_title and _HL_END in raw_title:
        highlighted_title = _render_meili_formatted(raw_title)
    else:
        highlighted_title = highlight_text(material.title, query)

    candidates = [
        ("摘要", "description", False),
        ("扩展属性", "extra_metadata_text", False),
        ("正文", "extracted_text", False),
        ("文件名", "original_name", True),
        ("标签", "tags", True),
    ]
    if material.record_type == Material.RecordType.PUBLICATION:
        candidates.extend(
            [
                ("作者", "authors", True),
                ("期刊", "journal_name", True),
                ("DOI", "doi", True),
            ]
        )
    candidates.append(("标题", "title", True))

    for source_label, field_name, trim_long in candidates:
        raw_val = formatted.get(field_name)
        if not isinstance(raw_val, str) or _HL_START not in raw_val or _HL_END not in raw_val:
            continue
        compact = re.sub(r"\s+", " ", raw_val).strip()
        if not compact:
            continue
        if trim_long:
            compact = _trim_sentinel_window(compact)
        return highlighted_title, _render_meili_formatted(compact), source_label
    return highlighted_title, None, None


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


def index_version(version):
    if not settings.MEILI_ENABLED:
        return
    material = version.material
    if not Material.objects.filter(pk=material.pk, current_version_id=version.pk).exists():
        return
    document = _compat("search_document", search_document, _ORIG_SEARCH_DOCUMENT)(version)
    url = f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/documents?primaryKey=id"
    try:
        _compat("ensure_index", ensure_index, _ORIG_ENSURE_INDEX)()
        response = _compat("requests", requests, _ORIG_REQUESTS).put(
            url, json=[document], headers=_compat("_headers", _headers, _ORIG_HEADERS)(), timeout=8
        )
        response.raise_for_status()
    except requests.RequestException:
        logger.exception("Could not update search index for material %s", material.pk)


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
        _compat("ensure_index", ensure_index, _ORIG_ENSURE_INDEX)()
    except requests.RequestException:
        logger.exception("Could not initialize search index for batch indexing")
        return
    doc_fn = _compat("search_document", search_document, _ORIG_SEARCH_DOCUMENT)
    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    for i in range(0, len(versions), chunk_size):
        chunk = versions[i : i + chunk_size]
        documents = [doc_fn(version) for version in chunk]
        try:
            response = req_mod.put(
                url, json=documents, headers=_compat("_headers", _headers, _ORIG_HEADERS)(), timeout=30
            )
            response.raise_for_status()
        except requests.RequestException:
            logger.exception("Could not batch update search index for %s documents", len(documents))


def enqueue_index_versions(version_ids):
    ids = list(dict.fromkeys(int(vid) for vid in version_ids if vid))
    if not ids or not settings.MEILI_ENABLED:
        return
    if settings.DEV_SYNC_FILE_PROCESSING:
        _compat("index_versions", index_versions, _ORIG_INDEX_VERSIONS)(ids)
        return
    from django_rq import enqueue

    for i in range(0, len(ids), 200):
        chunk = ids[i : i + 200]
        try:
            enqueue("library.tasks.index_versions_task", chunk, job_timeout=300)
        except Exception:
            logger.warning("Could not enqueue batch search indexing; falling back to sync", exc_info=True)
            _compat("index_versions", index_versions, _ORIG_INDEX_VERSIONS)(chunk)


def search_document(version):
    material = version.material
    effective_date = None
    if material.record_type == Material.RecordType.PUBLICATION:
        publication = getattr(material, "publication", None)
        if publication and publication.publication_date:
            effective_date = publication.publication_date.isoformat()
    elif material.document_date:
        effective_date = material.document_date.isoformat()

    document = {
        "id": material.pk,
        "title": material.title,
        "description": material.description,
        "tags": material.tags,
        "extra_metadata_text": extra_metadata_search_text(material),
        "category_id": material.category_id,
        "category": material.category.name if material.category_id else "",
        "folder_id": material.folder_id,
        "uploaded_by_id": material.uploaded_by_id,
        "original_name": version.original_name,
        "extracted_text": version.extracted_text[:1_000_000],
        "group_ids": [group.pk for group in material.groups.all()],
        "collection_ids": [collection.pk for collection in material.collections.all()],
        "record_type": material.record_type,
        "document_date": effective_date,
        "effective_year": extract_effective_year(material),
        "effective_years": extract_effective_years(material),
        "is_deleted": material.deleted_at is not None,
        "uploaded_at": int(material.created_at.timestamp()),
        "extension": version.extension,
    }
    if material.record_type == Material.RecordType.PUBLICATION:
        publication = getattr(material, "publication", None)
        if publication:
            document.update(
                {
                    "authors": publication.authors,
                    "journal_name": publication.displayed_journal,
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


def update_index_settings():
    url = f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/settings"
    try:
        response = _compat("requests", requests, _ORIG_REQUESTS).patch(
            url,
            json={
                "searchableAttributes": [
                    "title",
                    "original_name",
                    "description",
                    "extra_metadata_text",
                    "tags",
                    "category",
                    "extracted_text",
                    "authors",
                    "journal_name",
                    "volume",
                    "issue",
                    "pages",
                    "doi",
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
                    "document_date",
                    "effective_year",
                    "effective_years",
                    "publication_year",
                    "folder_id",
                    "uploaded_by_id",
                    "uploaded_at",
                ],
                "sortableAttributes": ["uploaded_at", "document_date", "publication_year", "title"],
                "localizedAttributes": [
                    {
                        "locales": ["cmn"],
                        "attributePatterns": [
                            "title",
                            "description",
                            "extra_metadata_text",
                            "tags",
                            "category",
                            "extracted_text",
                            "authors",
                            "journal_name",
                        ],
                    }
                ],
                "pagination": {"maxTotalHits": max(1, int(getattr(settings, "MEILI_MAX_TOTAL_HITS", 50000)))},
            },
            headers=_compat("_headers", _headers, _ORIG_HEADERS)(),
            timeout=8,
        )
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


def ensure_index():
    url = f"{settings.MEILI_URL}/indexes"
    try:
        response = _compat("requests", requests, _ORIG_REQUESTS).post(
            url,
            json={"uid": settings.MEILI_INDEX, "primaryKey": "id"},
            headers=_compat("_headers", _headers, _ORIG_HEADERS)(),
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
    import time

    deadline = time.monotonic() + timeout
    url = f"{settings.MEILI_URL}/tasks/{task_uid}"
    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    while time.monotonic() < deadline:
        response = req_mod.get(url, headers=_compat("_headers", _headers, _ORIG_HEADERS)(), timeout=5)
        response.raise_for_status()
        task = response.json()
        if task.get("status") == "succeeded":
            return
        if task.get("status") == "failed":
            raise _MeilisearchTaskError(task.get("error"))
        time.sleep(0.25)
    raise requests.Timeout("Timed out waiting for Meilisearch task")


def search_materials(user, query, limit=None, *, meili_filters=None, meili_sort=None, token=None):
    if limit is None:
        limit = max(1, int(getattr(settings, "MEILI_MAX_TOTAL_HITS", 50000)))
    is_unrestricted = bool((user.is_staff or user.is_superuser) and not (token is not None and token.is_group_scoped))
    allowed_ids = None if is_unrestricted else list(accessible_groups(user, token=token).values_list("id", flat=True))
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
            response = _compat("requests", requests, _ORIG_REQUESTS).post(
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
            base_qs = queryset.select_related(
                "folder", "folder__group", "category", "publication", "publication__journal"
            ).prefetch_related("collections")
            for idx in range(0, len(ids), 900):
                batch_ids = ids[idx : idx + 900]
                for item in base_qs.filter(pk__in=batch_ids):
                    permitted[item.pk] = item
            return [permitted[item_id] for item_id in ids if item_id in permitted]
        except requests.RequestException:
            logger.warning("Search engine unavailable; using database fallback", exc_info=True)

    year_query = parse_ascii_int(query, max_value=32767)
    extra_q = Q()
    for common_spec in COMMON_FIELD_SPECS:
        extra_q |= Q(**{f"extra_metadata__{common_spec.key}__icontains": query})
    for rt, specs in RECORD_TYPE_FIELD_SPECS.items():
        rt_q = Q()
        for spec in specs:
            rt_q |= Q(**{f"extra_metadata__{spec.key}__icontains": query})
        extra_q |= Q(record_type=rt) & rt_q
    pub_q = (
        Q(publication__authors__icontains=query)
        | Q(publication__journal__name__icontains=query)
        | Q(publication__journal_name__icontains=query)
        | Q(publication__volume__icontains=query)
        | Q(publication__issue__icontains=query)
        | Q(publication__pages__icontains=query)
        | Q(publication__doi__icontains=query)
        | Q(publication__bibtex_raw__icontains=query)
        | (Q(publication__publication_year=year_query) if year_query is not None else Q(pk__in=[]))
    )
    return queryset.filter(
        Q(title__icontains=query)
        | Q(description__icontains=query)
        | Q(tags__icontains=query)
        | Q(category__name__icontains=query)
        | Q(current_version__original_name__icontains=query)
        | Q(current_version__extracted_text__icontains=query)
        | extra_q
        | (Q(record_type=Material.RecordType.PUBLICATION) & pub_q)
    )


def search_materials_page(
    user,
    query,
    *,
    page=1,
    page_size=20,
    meili_filters=None,
    meili_sort=None,
    token=None,
):
    if not query or not settings.MEILI_ENABLED:
        return None
    page = max(1, int(page or 1))
    page_size = max(1, int(page_size or 20))
    is_unrestricted = bool((user.is_staff or user.is_superuser) and not (token is not None and token.is_group_scoped))
    allowed_ids = None if is_unrestricted else list(accessible_groups(user, token=token).values_list("id", flat=True))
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
        "attributesToCrop": ["description:80", "extra_metadata_text:80", "extracted_text:80"],
        "cropMarker": "…",
        "attributesToHighlight": [
            "title",
            "description",
            "extra_metadata_text",
            "extracted_text",
            "original_name",
            "tags",
            "authors",
            "journal_name",
            "doi",
        ],
        "highlightPreTag": _HL_START,
        "highlightPostTag": _HL_END,
    }
    if meili_sort:
        payload["sort"] = meili_sort

    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    headers_fn = _compat("_headers", _headers, _ORIG_HEADERS)
    try:
        response = req_mod.post(url, json=payload, headers=headers_fn(), timeout=3)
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
                page = last_page
                payload["page"] = page
                response = req_mod.post(url, json=payload, headers=headers_fn(), timeout=3)
                response.raise_for_status()
                data = response.json()
                raw_total = data.get("totalHits", raw_total)
                hits = data.get("hits", [])

        ids = []
        formatted_by_id = {}
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            parsed_id = parse_ascii_int(hit.get("id"))
            if parsed_id is not None:
                ids.append(parsed_id)
                if isinstance(hit.get("_formatted"), dict):
                    formatted_by_id[parsed_id] = hit["_formatted"]

        base_qs = queryset.select_related(
            "folder", "folder__group", "category", "publication", "publication__journal"
        ).prefetch_related("collections")
        permitted = {}
        for idx in range(0, len(ids), 900):
            batch_ids = ids[idx : idx + 900]
            for item in base_qs.filter(pk__in=batch_ids):
                permitted[item.pk] = item
        items = [permitted[item_id] for item_id in ids if item_id in permitted]

        if not has_paged_total:
            return {"mode": "list", "items": items}

        snippets = {item.pk: _extract_meili_hit_formatting(item, formatted_by_id.get(item.pk), query) for item in items}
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
        response = req_mod.get(stats_url, headers=headers, timeout=2)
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
        search_resp = req_mod.post(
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


def rebuild_search_index_all(chunk_size=50):
    if not settings.MEILI_ENABLED:
        return 0
    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
    headers_fn = _compat("_headers", _headers, _ORIG_HEADERS)
    wait_fn = _compat("_wait_for_task", _wait_for_task, _ORIG_WAIT_FOR_TASK)
    doc_fn = _compat("search_document", search_document, _ORIG_SEARCH_DOCUMENT)

    _compat("ensure_index", ensure_index, _ORIG_ENSURE_INDEX)()
    settings_task = _compat("update_index_settings", update_index_settings, _ORIG_UPDATE_INDEX_SETTINGS)()
    if settings_task is not None:
        wait_fn(settings_task)

    del_resp = req_mod.delete(
        f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/documents",
        headers=headers_fn(),
        timeout=10,
    )
    del_resp.raise_for_status()
    del_json = del_resp.json()
    if isinstance(del_json, dict) and del_json.get("taskUid") is not None:
        wait_fn(del_json["taskUid"])

    materials = (
        Material.objects.filter(deleted_at__isnull=True)
        .filter(Q(folder__isnull=True) | Q(folder__deleted_at__isnull=True))
        .exclude(current_version__isnull=True)
        .select_related("current_version", "category", "publication", "publication__journal")
        .prefetch_related("groups", "collections")
        .order_by("id")
    )
    put_url = f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/documents?primaryKey=id"
    batch = []
    count = 0
    for material in materials.iterator(chunk_size=chunk_size):
        batch.append(doc_fn(material.current_version))
        if len(batch) >= chunk_size:
            put_resp = req_mod.put(put_url, json=batch, headers=headers_fn(), timeout=60)
            put_resp.raise_for_status()
            put_json = put_resp.json()
            if isinstance(put_json, dict) and put_json.get("taskUid") is not None:
                wait_fn(put_json["taskUid"])
            count += len(batch)
            batch = []
    if batch:
        put_resp = req_mod.put(put_url, json=batch, headers=headers_fn(), timeout=60)
        put_resp.raise_for_status()
        put_json = put_resp.json()
        if isinstance(put_json, dict) and put_json.get("taskUid") is not None:
            wait_fn(put_json["taskUid"])
        count += len(batch)
    return count


_ORIG_REQUESTS = requests
_ORIG_HEADERS = _headers
_ORIG_ENSURE_INDEX = ensure_index
_ORIG_UPDATE_INDEX_SETTINGS = update_index_settings
_ORIG_WAIT_FOR_TASK = _wait_for_task
_ORIG_SEARCH_DOCUMENT = search_document
_ORIG_INDEX_VERSION = index_version
_ORIG_INDEX_VERSIONS = index_versions
_ORIG_ENQUEUE_INDEX_VERSIONS = enqueue_index_versions
_ORIG_SEARCH_MATERIALS = search_materials
_ORIG_GET_INDEX_STATS = get_index_stats
_ORIG_REBUILD_SEARCH_INDEX_ALL = rebuild_search_index_all
