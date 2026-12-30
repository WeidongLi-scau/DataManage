import logging
import re

from django.conf import settings
from django.db import connection
from django.db.models import BooleanField, Exists, OuterRef, Q
from django.db.models.expressions import RawSQL
from django.utils.html import escape
from django.utils.safestring import mark_safe
import requests

from ...models import Folder, Journal, Material, MaterialAnnotation, MaterialTextChunk
from ...permissions import _UNSET, accessible_groups, accessible_materials, is_restricted_security_role
from ...templatetags.library_extras import split_tags
from ..bibliography import (
    build_author_filter_q,
    match_author_roles_from_query,
)
from ..metadata_schemas import (
    COMMON_FIELD_SPECS,
    RECORD_TYPE_FIELD_SPECS,
    extra_metadata_search_text,
)
from ..validation import parse_ascii_int
from .hybrid import build_hybrid_search_params
from .meili import (
    _ORIG_HEADERS,
    _ORIG_MEILI_POST,
    _ORIG_REQUESTS,
    _compat,
    _headers,
    _meili_post,
    is_meili_circuit_open,
)
from .passages import (
    _ASCII_WORD_RE,
    _CJK_RUN_RE,
    _build_chunk_tsquery,
    _highlight_pattern,
    expand_query_clauses_with_synonyms,
)

logger = logging.getLogger(__name__)
_HL_TOKEN_RE = re.compile(r"(__TI_HL_OPEN__|__TI_HL_CLOSE__)")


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


def _resolve_allowed_group_ids(user, *, token=None, allowed_group_ids=_UNSET):
    is_unrestricted = bool(
        (user.is_staff or user.is_superuser)
        and not is_restricted_security_role(user)
        and not (token is not None and token.is_group_scoped)
    )
    if is_unrestricted:
        return True, None
    if token is not None and token.is_group_scoped:
        return False, list(accessible_groups(user, token=token).values_list("id", flat=True))
    if allowed_group_ids is not _UNSET:
        return False, list(allowed_group_ids or [])
    return False, list(accessible_groups(user, token=token).values_list("id", flat=True))


def _post_meili_with_hybrid_fallback(
    req_mod, url: str, payload: dict, headers: dict, *, timeout: int = 3, return_meta: bool = False
):
    post_fn = _compat("_meili_post", _meili_post, _ORIG_MEILI_POST)
    hybrid_params = build_hybrid_search_params(payload.get("q", ""))
    if hybrid_params:
        hybrid_payload = {**payload, **hybrid_params}
        response = post_fn(req_mod, url, json=hybrid_payload, headers=headers, timeout=timeout)
        if getattr(response, "status_code", 200) < 400:
            if return_meta:
                return response, {"hybrid_reranked": True}
            return response
        logger.warning(
            "Hybrid search returned status %s; falling back to pure lexical search",
            getattr(response, "status_code", None),
        )
    response = post_fn(req_mod, url, json=payload, headers=headers, timeout=timeout)
    if return_meta:
        return response, {"hybrid_reranked": False}
    return response


def _build_unit_sql_q(variants: list[str], *, is_unrestricted: bool, allowed_ids, use_pg_chunks: bool) -> Q:
    terms = [t for t in variants if t]
    if not terms:
        return Q()

    # Batch Folder match across all variants in this unit (1 query instead of N)
    folder_name_q = Q()
    for term in terms:
        folder_name_q |= Q(name__icontains=term)
    folder_qs = Folder.objects.filter(deleted_at__isnull=True).filter(folder_name_q)
    if not is_unrestricted and allowed_ids:
        folder_qs = folder_qs.filter(group_id__in=allowed_ids)
    matched_roots = list(folder_qs.values_list("pk", "group_id"))
    matching_folder_ids: set[int] = set()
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
            if children_map_vals := children_by_parent.get(curr):
                stack.extend(children_map_vals)
    folder_q = Q(folder_id__in=matching_folder_ids) if matching_folder_ids else Q(pk__in=[])

    # Batch Journal match across all variants in this unit (1 query instead of N)
    journal_name_q = Q()
    for term in terms:
        journal_name_q |= Q(name__icontains=term) | Q(abbreviation__icontains=term)
    journal_rows = list(Journal.objects.filter(Q(is_active=True) & journal_name_q).values_list("pk", "name"))
    matched_journal_ids = {pk for pk, _ in journal_rows}
    matched_journal_names = {name.casefold() for _, name in journal_rows if name}

    # Batch Annotation Exists across all variants in this unit
    annot_inner_q = Q()
    for term in terms:
        annot_inner_q |= Q(body__icontains=term) | Q(location_hint__icontains=term)
    annot_q = Exists(MaterialAnnotation.objects.filter(material_id=OuterRef("pk")).filter(annot_inner_q))

    # Batch Body chunk Exists / extracted_text across all variants in this unit
    tsquery_expr = _build_chunk_tsquery(terms) if use_pg_chunks else None
    text_fallback_q = Q()
    for term in terms:
        text_fallback_q |= Q(current_version__extracted_text__icontains=term)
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
        body_q = chunk_match | (~has_chunks & text_fallback_q)
    else:
        body_q = text_fallback_q

    pub_q = Q(publication__journal_id__in=matched_journal_ids) if matched_journal_ids else Q(pk__in=[])
    for jname in matched_journal_names:
        pub_q |= Q(publication__journal_name__iexact=jname)

    scalar_q = Q()
    for term in terms:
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
        term_pub_q = (
            build_author_filter_q(term)
            | Q(publication__journal_name__icontains=term)
            | Q(publication__journal__name__icontains=term)
            | Q(publication__journal__abbreviation__icontains=term)
            | Q(publication__corresponding_authors__icontains=term)
            | Q(publication__volume__icontains=term)
            | Q(publication__issue__icontains=term)
            | Q(publication__pages__icontains=term)
            | Q(publication__doi__icontains=term)
            | Q(publication__bibtex_raw__icontains=term)
            | (Q(publication__author_role__in=matched_roles) if matched_roles else Q(pk__in=[]))
            | (Q(publication__publication_year=year_query) if year_query is not None else Q(pk__in=[]))
        )
        scalar_q |= (
            Q(title__icontains=term)
            | Q(description__icontains=term)
            | Q(tags__icontains=term)
            | Q(category__name__icontains=term)
            | Q(current_version__original_name__icontains=term)
            | (~Q(extra_metadata={}) & extra_q)
            | (Q(record_type=Material.RecordType.PUBLICATION) & term_pub_q)
        )

    return scalar_q | folder_q | annot_q | body_q | (Q(record_type=Material.RecordType.PUBLICATION) & pub_q)


def search_materials(
    user,
    query,
    limit=None,
    *,
    meili_filters=None,
    meili_sort=None,
    token=None,
    allowed_group_ids=_UNSET,
    telemetry_out=None,
    database_only=False,
):
    if limit is None:
        limit = max(1, int(getattr(settings, "MEILI_MAX_TOTAL_HITS", 50000)))
    is_unrestricted, allowed_ids = _resolve_allowed_group_ids(user, token=token, allowed_group_ids=allowed_group_ids)
    queryset = accessible_materials(user, allowed_group_ids=allowed_ids, token=token)
    if not query:
        if isinstance(telemetry_out, dict):
            telemetry_out.update({"backend": "none", "circuit_open": False, "hybrid_reranked": False})
        return queryset

    if not is_unrestricted and not allowed_ids:
        if isinstance(telemetry_out, dict):
            telemetry_out.update({"backend": "none", "circuit_open": False, "hybrid_reranked": False})
        return queryset.none()

    meili_failed = False
    if settings.MEILI_ENABLED and not database_only:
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
            headers = _compat("_headers", _headers, _ORIG_HEADERS)()
            response, post_meta = _post_meili_with_hybrid_fallback(
                req_mod, url, payload, headers, timeout=3, return_meta=True
            )
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("Invalid Meilisearch response payload")
            raw_hits = data.get("hits", [])
            if not isinstance(raw_hits, list):
                raise ValueError("Invalid Meilisearch hits payload")
            if isinstance(telemetry_out, dict):
                telemetry_out.update(
                    {
                        "backend": "meilisearch",
                        "circuit_open": False,
                        "hybrid_reranked": bool(post_meta.get("hybrid_reranked")),
                    }
                )
            ids = [
                parsed_id
                for hit in raw_hits
                if isinstance(hit, dict) and (parsed_id := parse_ascii_int(hit.get("id"))) is not None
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
        except (requests.RequestException, ValueError):
            meili_failed = True
            logger.warning("Search engine unavailable; using database fallback", exc_info=True)

    if isinstance(telemetry_out, dict):
        telemetry_out.update(
            {
                "backend": "postgres_fallback" if (settings.MEILI_ENABLED and meili_failed) else "postgres",
                "circuit_open": bool(is_meili_circuit_open()) if settings.MEILI_ENABLED else False,
                "hybrid_reranked": False,
            }
        )

    clauses = expand_query_clauses_with_synonyms(query)
    if not clauses:
        return queryset

    combined_q = Q()
    use_pg_chunks = connection.vendor == "postgresql"
    for variants in clauses:
        combined_q &= _build_unit_sql_q(
            variants,
            is_unrestricted=is_unrestricted,
            allowed_ids=allowed_ids,
            use_pg_chunks=use_pg_chunks,
        )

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
        headers = headers_fn()
        response, post_meta = _post_meili_with_hybrid_fallback(
            req_mod, url, payload, headers, timeout=3, return_meta=True
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            return None

        raw_total = data.get("totalHits")
        has_paged_total = isinstance(raw_total, int) and not isinstance(raw_total, bool)
        hits = data.get("hits", [])
        if not isinstance(hits, list):
            return None

        if has_paged_total and raw_total > 0 and not hits and page > 1:
            last_page = max(1, (raw_total + page_size - 1) // page_size)
            if page > last_page:
                if clamp_page:
                    page = last_page
                    payload["page"] = page
                    response, post_meta = _post_meili_with_hybrid_fallback(
                        req_mod, url, payload, headers_fn(), timeout=3, return_meta=True
                    )
                    response.raise_for_status()
                    data = response.json()
                    if not isinstance(data, dict):
                        return None
                    clamped_total = data.get("totalHits", raw_total)
                    if isinstance(clamped_total, int) and not isinstance(clamped_total, bool):
                        raw_total = clamped_total
                    hits = data.get("hits", [])
                    if not isinstance(hits, list):
                        return None
                else:
                    return {
                        "mode": "paged",
                        "items": [],
                        "total_hits": max(0, raw_total),
                        "page": page,
                        "snippets": {},
                        "search_meta": {
                            "backend": "meilisearch",
                            "circuit_open": False,
                            "hybrid_reranked": bool(post_meta.get("hybrid_reranked")),
                        },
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
            return {
                "mode": "list",
                "items": items,
                "search_meta": {
                    "backend": "meilisearch",
                    "circuit_open": False,
                    "hybrid_reranked": bool(post_meta.get("hybrid_reranked")),
                },
            }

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
            "search_meta": {
                "backend": "meilisearch",
                "circuit_open": False,
                "hybrid_reranked": bool(post_meta.get("hybrid_reranked")),
            },
        }
    except (requests.RequestException, ValueError):
        logger.warning("Search engine unavailable; using database fallback", exc_info=True)
        return None


def _extract_similarity_terms(material) -> list[str]:
    raw_sources = [material.title or "", material.tags or ""]
    terms: list[str] = []
    seen: set[str] = set()
    for src in raw_sources:
        lowered = src.lower()
        for word in _ASCII_WORD_RE.findall(lowered):
            if len(word) >= 3 and word not in seen:
                seen.add(word)
                terms.append(word)
        for run in _CJK_RUN_RE.findall(lowered):
            if len(run) >= 2 and run not in seen:
                seen.add(run)
                terms.append(run)
            if len(run) > 2:
                for idx in range(len(run) - 1):
                    bigram = run[idx : idx + 2]
                    if bigram not in seen:
                        seen.add(bigram)
                        terms.append(bigram)
    return terms[:10]


def find_similar_materials(material, user, token=None, limit=5) -> list[Material]:
    if material is None or not getattr(material, "pk", None):
        return []
    eff_limit = max(1, min(int(limit or 5), 20))
    base_qs = accessible_materials(user, token=token)
    if not base_qs.filter(pk=material.pk).exists():
        return []

    candidates_qs = base_qs.exclude(pk=material.pk)
    source_tag_ids = set(material.tag_items.values_list("pk", flat=True))
    source_tag_names = {t.casefold() for t in split_tags(material.tags)}
    source_group_ids = set(material.groups.filter(is_active=True).values_list("pk", flat=True))
    terms = _extract_similarity_terms(material)

    meili_ranks: dict[int, int] = {}
    if settings.MEILI_ENABLED and (material.title or material.tags):
        is_unrestricted, allowed_ids = _resolve_allowed_group_ids(user, token=token)
        if is_unrestricted or allowed_ids:
            clauses = ["is_deleted = false", f"id != {material.pk}"]
            if not is_unrestricted:
                clauses.append(f"group_ids IN [{','.join(str(g) for g in allowed_ids)}]")
            meili_query = " ".join(part for part in (material.title, material.tags) if part).strip()[:200]
            if meili_query:
                try:
                    req_mod = _compat("requests", requests, _ORIG_REQUESTS)
                    headers = _compat("_headers", _headers, _ORIG_HEADERS)()
                    url = f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/search"
                    resp = _meili_post(
                        req_mod,
                        url,
                        json={
                            "q": meili_query,
                            "limit": eff_limit * 3,
                            "filter": " AND ".join(clauses),
                            "attributesToRetrieve": ["id"],
                        },
                        headers=headers,
                        timeout=2,
                    )
                    if getattr(resp, "ok", False):
                        similar_data = resp.json()
                        similar_hits = similar_data.get("hits", []) if isinstance(similar_data, dict) else []
                        if isinstance(similar_hits, list):
                            for rank_idx, hit in enumerate(similar_hits):
                                if not isinstance(hit, dict):
                                    continue
                                parsed_id = parse_ascii_int(hit.get("id"))
                                if parsed_id is not None and parsed_id != material.pk and parsed_id not in meili_ranks:
                                    meili_ranks[parsed_id] = rank_idx
                except (requests.RequestException, ValueError):
                    pass

    signal_q = Q()
    has_signal = False
    if source_tag_ids:
        signal_q |= Q(tag_items__in=source_tag_ids)
        has_signal = True
    if material.category_id:
        signal_q |= Q(category_id=material.category_id)
        has_signal = True
    if material.record_type:
        signal_q |= Q(record_type=material.record_type)
        has_signal = True
    for term in terms[:6]:
        signal_q |= Q(title__icontains=term) | Q(tags__icontains=term) | Q(description__icontains=term)
        has_signal = True
    if meili_ranks:
        signal_q |= Q(pk__in=list(meili_ranks.keys()))
        has_signal = True

    if not has_signal:
        return []

    pool = list(
        candidates_qs.filter(signal_q)
        .select_related("current_version", "category", "folder", "folder__group", "publication", "publication__journal")
        .defer("current_version__extracted_text")
        .prefetch_related("groups", "tag_items")
        .distinct()[:80]
    )
    if not pool:
        return []

    scored: list[tuple[float, float, int, Material]] = []
    for cand in pool:
        score = 0.0
        cand_tag_ids = {t.pk for t in cand.tag_items.all()}
        cand_tag_names = {t.casefold() for t in split_tags(cand.tags)}
        shared_tags = (
            len(source_tag_ids & cand_tag_ids)
            if (source_tag_ids and cand_tag_ids)
            else len(source_tag_names & cand_tag_names)
        )
        score += shared_tags * 5.0
        if material.category_id and cand.category_id == material.category_id:
            score += 3.0
        if cand.record_type == material.record_type:
            score += 2.0
        if material.folder_id and cand.folder_id == material.folder_id:
            score += 1.5
        cand_group_ids = {g.pk for g in cand.groups.all() if g.is_active}
        if source_group_ids & cand_group_ids:
            score += 1.0
        haystack = f"{cand.title} {cand.tags} {cand.description}".lower()
        for term in terms:
            if term in haystack:
                score += 2.0
        if cand.pk in meili_ranks:
            score += max(1.0, 4.0 - meili_ranks[cand.pk] * 0.25)

        if score <= 0:
            continue
        ts = (cand.updated_at or cand.created_at).timestamp() if (cand.updated_at or cand.created_at) else 0.0
        scored.append((score, ts, cand.pk, cand))

    scored.sort(key=lambda row: (-row[0], -row[1], -row[2]))
    return [row[3] for row in scored[:eff_limit]]


def search_collection_candidate_materials(collection, user, query="", *, token=None, limit=20) -> list[Material]:
    if collection is None or not getattr(collection, "pk", None):
        return []
    eff_limit = max(1, min(int(limit or 20), 50))
    cleaned_query = (query or "").replace("\x00", "").strip()[:200]
    base_qs = accessible_materials(user, token=token).exclude(collections=collection)

    if cleaned_query:
        raw_results = search_materials(user, cleaned_query, limit=eff_limit * 2, token=token)
        if isinstance(raw_results, list):
            existing_ids = set(collection.materials.values_list("pk", flat=True))
            return [item for item in raw_results if item.pk not in existing_ids][:eff_limit]
        return list(
            raw_results.exclude(collections=collection)
            .select_related("current_version", "category", "folder", "folder__group")
            .defer("current_version__extracted_text")
            .prefetch_related("groups")[:eff_limit]
        )

    return list(
        base_qs.select_related("current_version", "category", "folder", "folder__group")
        .defer("current_version__extracted_text")
        .prefetch_related("groups")
        .order_by("-updated_at", "-pk")[:eff_limit]
    )


_ORIG_SEARCH_MATERIALS = search_materials
_ORIG_SEARCH_MATERIALS_PAGE = search_materials_page
