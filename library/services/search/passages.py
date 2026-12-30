import heapq
import re

from django.conf import settings
from django.db import connection, transaction
from django.db.models import BooleanField, Case, F, FloatField, IntegerField, Q, Value, When, Window
from django.db.models.expressions import RawSQL
from django.db.models.functions import Greatest, Lower, RowNumber, StrIndex, Substr

from ...models import Material, MaterialTextChunk, MaterialVersion
from ...permissions import accessible_groups, accessible_materials, visible_group_id_set
from ..ocr import OCR_IMAGE_EXTENSIONS
from ..validation import parse_ascii_int
from .meili import _compat, build_effective_synonym_map

TEXT_CHUNK_SIZE = 1600
TEXT_CHUNK_STEP = 1400
_ASCII_WORD_RE = re.compile(r"[a-z0-9]{2,}")
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_HYPHEN_COMPOUND_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)+")
_ALGO_SYMBOL_SUFFIX_MAP = {
    "*": "symstar",
    "++": "symplusplus",
    "#": "symsharp",
}
_CHUNK_TOKEN_SCAN_RE = re.compile(
    r"(?P<sym>(?<![a-z0-9])[a-z][a-z0-9]{0,3}(?:\+\+|#|\*)(?![+#*]))"
    r"|(?P<hyphen>[a-z0-9]+(?:-[a-z0-9]+)+)"
    r"|(?P<cjk_num>(?<![a-z0-9])[0-9]+(?=[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])"
    r"|(?<=[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])[0-9]+(?![a-z0-9]))"
    r"|(?P<word>[a-z0-9]{2,})"
    r"|(?P<cjk>[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+)"
)
_PDF_PREVIEWED_OFFICE_EXTENSIONS = frozenset({".docx", ".docm", ".doc", ".pptx", ".ppt", ".xls"})


def iter_text_chunk_spans(
    text,
    *,
    chunk_size=TEXT_CHUNK_SIZE,
    step=TEXT_CHUNK_STEP,
    default_page_number: int | None = None,
):
    raw = text or ""
    if not raw.strip():
        return
    fallback_page = (
        int(default_page_number) if default_page_number is not None and int(default_page_number) >= 1 else None
    )
    total = len(raw)
    if "\f" not in raw:
        if total <= chunk_size:
            yield 0, raw, fallback_page, 0, total
            return
        pos = 0
        seq = 0
        while pos < total:
            end = min(total, pos + chunk_size)
            yield seq, raw[pos:end], fallback_page, pos, end
            if end >= total:
                break
            pos += step
            seq += 1
        return

    page_num = 1
    cursor = 0
    seq = 0
    while cursor <= total:
        ff_pos = raw.find("\f", cursor)
        page_end = total if ff_pos == -1 else ff_pos
        page_slice = raw[cursor:page_end]
        if page_slice.strip():
            slice_len = len(page_slice)
            if slice_len <= chunk_size:
                yield seq, page_slice, page_num, cursor, page_end
                seq += 1
            else:
                rel = 0
                while rel < slice_len:
                    rel_end = min(slice_len, rel + chunk_size)
                    yield seq, page_slice[rel:rel_end], page_num, cursor + rel, cursor + rel_end
                    seq += 1
                    if rel_end >= slice_len:
                        break
                    rel += step
        if ff_pos == -1:
            break
        cursor = ff_pos + 1
        page_num += 1


def iter_text_chunks(text, *, chunk_size=TEXT_CHUNK_SIZE, step=TEXT_CHUNK_STEP):
    for seq, piece, _, _, _ in iter_text_chunk_spans(text, chunk_size=chunk_size, step=step):
        yield seq, piece


def _encode_algo_symbol_token(raw_token: str) -> str:
    for suffix, tag in _ALGO_SYMBOL_SUFFIX_MAP.items():
        if raw_token.endswith(suffix):
            stem = raw_token[: -len(suffix)]
            return f"{stem}{tag}"
    return raw_token


def _tokenize_chunk_text(text: str, *, for_query: bool = False) -> list[tuple[str, bool]]:
    """Extract normalized (token, allow_prefix) pairs shared by indexing and query paths."""
    lowered = (text or "").lower()
    if not lowered:
        return []
    tokens: list[tuple[str, bool]] = []
    for match in _CHUNK_TOKEN_SCAN_RE.finditer(lowered):
        kind = match.lastgroup
        val = match.group(0)
        if kind == "sym":
            encoded = _encode_algo_symbol_token(val)
            if not for_query:
                tokens.append((val, False))
            tokens.append((encoded, False))
        elif kind == "hyphen":
            tokens.append((val, False))
            if not for_query:
                for part in val.split("-"):
                    if len(part) >= 2:
                        tokens.append((part, False))
        elif kind == "cjk_num":
            tokens.append((val, False))
        elif kind == "word":
            tokens.append((val, for_query and len(val) >= 3))
        elif kind == "cjk":
            if len(val) == 1:
                tokens.append((val, False))
            else:
                for idx in range(len(val) - 1):
                    tokens.append((val[idx : idx + 2], False))
                if not for_query:
                    for ch in val:
                        tokens.append((ch, False))
    return list(dict.fromkeys(tokens))


def chunk_search_tokens(text):
    tokens = [tok for tok, _ in _tokenize_chunk_text(text, for_query=False)]
    return " ".join(dict.fromkeys(tokens))


def _default_page_number_for_version(version, text: str) -> int | None:
    if not text or not text.strip() or "\f" in text:
        return None
    ext = (getattr(version, "extension", "") or "").lower()
    is_paginated_doc = (
        ext == ".pdf"
        or ext in OCR_IMAGE_EXTENSIONS
        or (ext in _PDF_PREVIEWED_OFFICE_EXTENSIONS and bool(getattr(version, "preview_file", None)))
    )
    if not is_paginated_doc:
        return None
    if ext in OCR_IMAGE_EXTENSIONS:
        return 1
    meta = version.extraction_meta if isinstance(getattr(version, "extraction_meta", None), dict) else {}
    if meta.get("page_count") == 1:
        return 1
    return None


def sync_version_text_chunks(version):
    if version is None or not version.pk:
        return
    text = version.extracted_text or ""
    default_page_number = _default_page_number_for_version(version, text)
    rows = []
    if text.strip():
        rows = [
            MaterialTextChunk(
                version_id=version.pk,
                seq=seq,
                page_number=page_number,
                char_start=char_start,
                char_end=char_end,
                content=piece,
                search_tokens=chunk_search_tokens(piece),
            )
            for seq, piece, page_number, char_start, char_end in iter_text_chunk_spans(
                text, default_page_number=default_page_number
            )
        ]
    with transaction.atomic():
        locked_version = MaterialVersion.objects.select_for_update().filter(pk=version.pk).only("pk").first()
        if locked_version is None:
            return
        MaterialTextChunk.objects.filter(version_id=version.pk).delete()
        if rows:
            MaterialTextChunk.objects.bulk_create(rows, batch_size=500)


def _build_chunk_tsquery(terms):
    term_exprs = []
    for term in terms:
        tokens = [
            f"'{tok}':*" if allow_prefix else f"'{tok}'"
            for tok, allow_prefix in _tokenize_chunk_text(term, for_query=True)
        ]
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


_ORIG_FETCH_EXTRACTED_TEXT_WINDOWS_SUBSTR = _fetch_extracted_text_windows_substr


def fetch_extracted_text_windows(version_ids, query, *, window_len=800, lead=180):
    terms = _query_terms(query)[:4]
    if not version_ids or not terms:
        return {}
    substr_fn = _compat(
        "_fetch_extracted_text_windows_substr",
        _fetch_extracted_text_windows_substr,
        _ORIG_FETCH_EXTRACTED_TEXT_WINDOWS_SUBSTR,
    )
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
                    result.update(substr_fn(unchunked_ids, terms, window_len=window_len, lead=lead))
            return result
    return substr_fn(version_ids, terms, window_len=window_len, lead=lead)


def expand_query_clauses_with_synonyms(query: str, synonym_map: dict[str, list[str]] | None = None) -> list[list[str]]:
    cleaned = " ".join((query or "").strip().split())
    if not cleaned:
        return []
    if synonym_map is None:
        synonym_map = build_effective_synonym_map()
    syn_lookup = {key.casefold(): [key, *peers] for key, peers in synonym_map.items()}
    multi_word_keys = sorted((k for k in syn_lookup if " " in k), key=len, reverse=True)

    clauses: list[list[str]] = []
    remaining = cleaned
    for phrase_cf in multi_word_keys:
        pattern = re.compile(rf"(?<!\w){re.escape(phrase_cf)}(?!\w)", re.IGNORECASE)
        match = pattern.search(remaining)
        if match:
            matched_text = match.group(0)
            variants = [matched_text]
            seen = {matched_text.casefold()}
            for cand in syn_lookup[phrase_cf]:
                if cand.casefold() not in seen:
                    seen.add(cand.casefold())
                    variants.append(cand)
            clauses.append(variants[:6])
            remaining = (remaining[: match.start()] + " " + remaining[match.end() :]).strip()
            if len(clauses) >= 6:
                break

    if len(clauses) < 6 and remaining:
        for token in re.split(r"\s+", remaining):
            if not token:
                continue
            token_cf = token.casefold()
            variants = [token]
            seen = {token_cf}
            for cand in syn_lookup.get(token_cf, ()):
                if cand.casefold() not in seen:
                    seen.add(cand.casefold())
                    variants.append(cand)
            clauses.append(variants[:6])
            if len(clauses) >= 6:
                break

    return clauses


def _build_passage_snippet(content: str, query: str, clauses: list[list[str]], *, max_len: int = 260) -> str:
    compact = re.sub(r"\s+", " ", (content or "").replace("\f", " ")).strip()
    if not compact:
        return ""
    search_terms: list[str] = []
    if query.strip():
        search_terms.append(query.strip())
    for variants in clauses:
        search_terms.extend(variants)
    seen: set[str] = set()
    ordered_terms: list[str] = []
    for term in search_terms:
        cf = term.casefold()
        if cf and cf not in seen:
            seen.add(cf)
            ordered_terms.append(term)
    pattern = re.compile("|".join(re.escape(t) for t in ordered_terms), re.IGNORECASE) if ordered_terms else None
    match = pattern.search(compact) if pattern is not None else None
    if match is None:
        return f"{compact[:max_len]}…" if len(compact) > max_len else compact
    start_idx = max(0, match.start() - max_len // 3)
    end_idx = min(len(compact), start_idx + max_len)
    if end_idx - start_idx < max_len and start_idx > 0:
        start_idx = max(0, end_idx - max_len)
    window = compact[start_idx:end_idx]
    prefix = "…" if start_idx > 0 else ""
    suffix = "…" if end_idx < len(compact) else ""
    return f"{prefix}{window}{suffix}"


def _score_chunk_match(content: str, query: str, clauses: list[list[str]]) -> float:
    lowered = (content or "").casefold()
    if not lowered:
        return 0.0
    score = 0.0
    q_cf = (query or "").strip().casefold()
    if q_cf and q_cf in lowered:
        score += 4.0 + min(3.0, lowered.count(q_cf) * 0.5)
    for variants in clauses:
        direct_cf = variants[0].casefold()
        if direct_cf and direct_cf in lowered:
            score += 2.0 + min(2.0, lowered.count(direct_cf) * 0.35)
        else:
            for syn in variants[1:]:
                syn_cf = syn.casefold()
                if syn_cf and syn_cf in lowered:
                    score += 1.2 + min(1.0, lowered.count(syn_cf) * 0.2)
                    break
    return round(score, 4)


def _pick_accessible_group(material, allowed_group_id_set: set[int] | None):
    active_groups = [
        g
        for g in material.groups.all()
        if g.is_active and (allowed_group_id_set is None or g.pk in allowed_group_id_set)
    ]
    if (
        material.folder_id
        and getattr(material, "folder", None) is not None
        and material.folder.group_id
        and material.folder.group.is_active
        and (allowed_group_id_set is None or material.folder.group_id in allowed_group_id_set)
    ):
        return material.folder.group
    if active_groups:
        active_groups.sort(key=lambda g: (g.name.casefold(), g.pk))
        return active_groups[0]
    return None


def _build_clause_tsquery_parts(variants: list[str]) -> tuple[str | None, list[str]]:
    indexable_exprs: list[str] = []
    seen_exprs: set[str] = set()
    unindexable_vars: list[str] = []
    seen_unindexable: set[str] = set()
    for var in variants:
        if not var:
            continue
        expr = _build_chunk_tsquery([var])
        if expr is not None:
            if expr not in seen_exprs:
                seen_exprs.add(expr)
                indexable_exprs.append(expr)
        elif var not in seen_unindexable:
            seen_unindexable.add(var)
            unindexable_vars.append(var)
    clause_tsquery = " | ".join(indexable_exprs) if indexable_exprs else None
    return clause_tsquery, unindexable_vars


def _build_clause_tsqueries(clauses: list[list[str]]) -> list[str]:
    clause_tsqueries: list[str] = []
    for variants in clauses:
        clause_tsquery, _ = _build_clause_tsquery_parts(variants)
        if clause_tsquery is not None:
            clause_tsqueries.append(clause_tsquery)
    return clause_tsqueries


def _apply_chunk_query_filters(chunk_qs, clauses: list[list[str]]):
    use_pg_chunks = connection.vendor == "postgresql"
    for variants in clauses:
        variant_q = Q()
        if use_pg_chunks:
            clause_tsquery, unindexable_vars = _build_clause_tsquery_parts(variants)
            if clause_tsquery is not None:
                variant_q |= RawSQL(
                    "to_tsvector('simple', search_tokens) @@ to_tsquery('simple', %s)",
                    [clause_tsquery],
                    output_field=BooleanField(),
                )
            for var in unindexable_vars:
                variant_q |= Q(content__icontains=var)
        else:
            for var in variants:
                variant_q |= Q(content__icontains=var)
        chunk_qs = chunk_qs.filter(variant_q)
    return chunk_qs


def get_version_matched_pages(version_id: int, query: str, *, limit: int = 200) -> list[dict]:
    cleaned_query = (query or "").replace("\x00", "").strip()[:200]
    if not version_id or not cleaned_query:
        return []
    clauses = expand_query_clauses_with_synonyms(cleaned_query)
    if not clauses:
        return []
    eff_limit = max(1, min(int(limit or 200), 500))
    row_cap = min(2000, max(200, eff_limit * 6))
    chunk_qs = MaterialTextChunk.objects.filter(version_id=version_id, page_number__isnull=False)
    chunk_qs = _apply_chunk_query_filters(chunk_qs, clauses)
    rows = chunk_qs.order_by("page_number", "seq").values_list(
        "page_number", "seq", "char_start", "char_end", "content"
    )[:row_cap]
    matches: list[dict] = []
    seen_pages: set[int] = set()
    for page_num, seq, char_start, char_end, content in rows:
        if page_num is None or page_num in seen_pages:
            continue
        seen_pages.add(page_num)
        matches.append(
            {
                "page_number": page_num,
                "chunk_index": seq,
                "char_start": char_start,
                "char_end": char_end,
                "snippet": _build_passage_snippet(content, cleaned_query, clauses),
            }
        )
        if len(matches) >= eff_limit:
            break
    return matches


def get_material_matched_pages_map(version_ids: list[int], query: str) -> dict[int, dict]:
    cleaned_query = (query or "").replace("\x00", "").strip()[:200]
    unique_vids = list(dict.fromkeys(int(vid) for vid in (version_ids or []) if vid))
    if not unique_vids or not cleaned_query:
        return {}
    clauses = expand_query_clauses_with_synonyms(cleaned_query)
    if not clauses:
        return {}
    chunk_qs = MaterialTextChunk.objects.filter(version_id__in=unique_vids, page_number__isnull=False)
    chunk_qs = _apply_chunk_query_filters(chunk_qs, clauses)
    rows = chunk_qs.order_by("version_id", "page_number", "seq").values_list("version_id", "page_number")
    pages_by_ver: dict[int, list[int]] = {}
    for vid, page_num in rows:
        if page_num is None:
            continue
        pages = pages_by_ver.setdefault(vid, [])
        if not pages or pages[-1] != page_num:
            pages.append(page_num)
    return {
        vid: {
            "matched_page": pages[0],
            "matched_page_count": len(pages),
            "matched_pages": pages[:3],
        }
        for vid, pages in pages_by_ver.items()
        if pages
    }


def fetch_extracted_text_windows_and_matched_pages(
    snippet_version_ids,
    matched_page_version_ids,
    query: str,
    *,
    window_len: int = 800,
    lead: int = 180,
) -> tuple[dict[int, str], dict[int, dict]]:
    """Fetch snippet windows and matched page summaries in one PG chunk query when both are needed."""
    unique_snippet_ids = list(dict.fromkeys(int(vid) for vid in (snippet_version_ids or []) if vid))
    unique_page_ids = list(dict.fromkeys(int(vid) for vid in (matched_page_version_ids or []) if vid))
    cleaned_query = (query or "").replace("\x00", "").strip()[:200]
    if not cleaned_query or (not unique_snippet_ids and not unique_page_ids):
        return {}, {}

    if connection.vendor != "postgresql" or not unique_snippet_ids or not unique_page_ids:
        extracted_map = (
            fetch_extracted_text_windows(unique_snippet_ids, cleaned_query, window_len=window_len, lead=lead)
            if unique_snippet_ids
            else {}
        )
        matched_pages_map = get_material_matched_pages_map(unique_page_ids, cleaned_query) if unique_page_ids else {}
        return extracted_map, matched_pages_map

    clauses = expand_query_clauses_with_synonyms(cleaned_query)
    snippet_terms = _query_terms(cleaned_query)[:4]
    if not clauses and not snippet_terms:
        return {}, {}

    all_vids = list(dict.fromkeys([*unique_snippet_ids, *unique_page_ids]))
    snippet_vid_set = set(unique_snippet_ids)
    page_vid_set = set(unique_page_ids)

    page_clause_sqls: list[str] = []
    page_params: list = []
    for variants in clauses:
        clause_tsquery, unindexable_vars = _build_clause_tsquery_parts(variants)
        or_parts: list[str] = []
        if clause_tsquery is not None:
            or_parts.append("to_tsvector('simple', search_tokens) @@ to_tsquery('simple', %s)")
            page_params.append(clause_tsquery)
        for var in unindexable_vars:
            or_parts.append("STRPOS(LOWER(content), LOWER(%s)) > 0")
            page_params.append(var)
        if or_parts:
            page_clause_sqls.append("(" + " OR ".join(or_parts) + ")")
    page_pred_sql = " AND ".join(page_clause_sqls) if page_clause_sqls else "FALSE"

    snippet_tsquery, unindexable_snippet_terms = _build_clause_tsquery_parts(snippet_terms)
    snippet_or_parts: list[str] = []
    snippet_params: list = []
    if snippet_tsquery is not None:
        snippet_or_parts.append("to_tsvector('simple', search_tokens) @@ to_tsquery('simple', %s)")
        snippet_params.append(snippet_tsquery)
    for var in unindexable_snippet_terms:
        snippet_or_parts.append("STRPOS(LOWER(content), LOWER(%s)) > 0")
        snippet_params.append(var)
    snippet_pred_sql = "(" + " OR ".join(snippet_or_parts) + ")" if snippet_or_parts else "FALSE"

    if snippet_tsquery is not None and unindexable_snippet_terms:
        snippet_idx_sql = "to_tsvector('simple', search_tokens) @@ to_tsquery('simple', %s)"
        snippet_idx_params: list = [snippet_tsquery]
    else:
        snippet_idx_sql = "TRUE"
        snippet_idx_params = []

    same_pred = page_pred_sql == snippet_pred_sql and page_params == snippet_params
    params: list = []
    if same_pred:
        # Single-clause query without synonyms: evaluate predicate once per row in WHERE.
        candidates_cte = (
            "WITH matched AS ("
            "  SELECT id, version_id, seq, page_number, "
            "         (version_id = ANY(%s)) AS is_page_match, "
            "         (version_id = ANY(%s)) AS is_snippet_match, "
            f"         ({snippet_idx_sql}) AS is_idx_match "
            "  FROM library_materialtextchunk "
            f"  WHERE version_id = ANY(%s) AND ({page_pred_sql})"
            "), "
        )
        params.extend([unique_page_ids, unique_snippet_ids, *snippet_idx_params, all_vids, *page_params])
    else:
        candidates_cte = (
            "WITH matched AS ("
            "  SELECT id, version_id, seq, page_number, "
            f"         (version_id = ANY(%s) AND ({page_pred_sql})) AS is_page_match, "
            f"         (version_id = ANY(%s) AND ({snippet_pred_sql})) AS is_snippet_match, "
            f"         ({snippet_idx_sql}) AS is_idx_match "
            "  FROM library_materialtextchunk "
            "  WHERE version_id = ANY(%s) "
            f"    AND ((version_id = ANY(%s) AND ({page_pred_sql})) "
            f"         OR (version_id = ANY(%s) AND ({snippet_pred_sql})))"
            "), "
        )
        params.extend(
            [
                unique_page_ids,
                *page_params,
                unique_snippet_ids,
                *snippet_params,
                *snippet_idx_params,
                all_vids,
                unique_page_ids,
                *page_params,
                unique_snippet_ids,
                *snippet_params,
            ]
        )

    sql = (
        candidates_cte + "first_chunk AS ("
        "  SELECT DISTINCT ON (version_id) version_id, id "
        "  FROM matched "
        "  WHERE is_snippet_match "
        "  ORDER BY version_id, is_page_match DESC, is_idx_match DESC, seq"
        "), "
        "pages AS ("
        "  SELECT version_id, "
        "         ARRAY_AGG(DISTINCT page_number ORDER BY page_number) "
        "           FILTER (WHERE page_number IS NOT NULL) AS matched_pages "
        "  FROM matched "
        "  WHERE is_page_match "
        "  GROUP BY version_id"
        "), "
        "chunked_snips AS ("
        "  SELECT DISTINCT version_id "
        "  FROM library_materialtextchunk "
        "  WHERE version_id = ANY(%s)"
        ") "
        "SELECT v.version_id, p.matched_pages, "
        "       CASE WHEN v.version_id = ANY(%s) THEN SUBSTRING(c.content, 1, %s) ELSE NULL END, "
        "       (cs.version_id IS NOT NULL) AS has_chunks "
        "FROM UNNEST(%s::bigint[]) AS v(version_id) "
        "LEFT JOIN pages p ON p.version_id = v.version_id "
        "LEFT JOIN first_chunk fc ON fc.version_id = v.version_id "
        "LEFT JOIN library_materialtextchunk c ON c.id = fc.id "
        "LEFT JOIN chunked_snips cs ON cs.version_id = v.version_id"
    )
    params.extend([unique_snippet_ids, unique_snippet_ids, TEXT_CHUNK_SIZE, all_vids])

    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()

    pattern = _highlight_pattern(cleaned_query)
    extracted_map: dict[int, str] = {}
    matched_pages_map: dict[int, dict] = {}
    unchunked_snippet_ids: list[int] = []
    for vid, pages_arr, chunk, has_chunks in rows:
        vid = int(vid)
        if vid in snippet_vid_set:
            if chunk is not None:
                text = chunk or ""
                if len(text) > window_len:
                    match = pattern.search(text) if pattern is not None else None
                    start = max(0, match.start() - lead) if match is not None else 0
                    text = text[start : start + window_len]
                extracted_map[vid] = text
            elif not has_chunks:
                unchunked_snippet_ids.append(vid)
        if vid in page_vid_set and pages_arr:
            pages = [int(p) for p in pages_arr if p is not None]
            if pages:
                matched_pages_map[vid] = {
                    "matched_page": pages[0],
                    "matched_page_count": len(pages),
                    "matched_pages": pages[:3],
                }

    if unchunked_snippet_ids:
        terms = _query_terms(cleaned_query)[:4]
        if terms:
            substr_fn = _compat(
                "_fetch_extracted_text_windows_substr",
                _fetch_extracted_text_windows_substr,
                _ORIG_FETCH_EXTRACTED_TEXT_WINDOWS_SUBSTR,
            )
            extracted_map.update(substr_fn(unchunked_snippet_ids, terms, window_len=window_len, lead=lead))

    return extracted_map, matched_pages_map


def _rank_expression(clauses):
    expressions = _build_clause_tsqueries(clauses) if connection.vendor == "postgresql" else []
    if not expressions:
        return None
    combined = " & ".join(f"({expr})" for expr in expressions)
    vector = "rank_vector" if settings.PASSAGE_RANK_VECTOR else "to_tsvector('simple', search_tokens)"
    return RawSQL(
        f"COALESCE(ts_rank_cd({vector}, to_tsquery('simple', %s)), 0.0)",
        [combined],
        output_field=FloatField(),
    )


def _fallback_matches(chunks, query, clauses, *, limit, offset=0, per_version=False):
    """Score every match exactly once. Keep only lightweight keys up to the page boundary.

    SQL LOWER/REPLACE cannot reproduce Unicode casefold and ordered synonym scoring.
    The weakest retained match is the root, so ties prefer smaller (version, seq).
    Evidence uses a separate heap per selected current version (at most six).
    """
    heaps = {}
    total = 0
    end = offset + limit
    rows = chunks.order_by().values_list("pk", "version_id", "seq", "content")
    for pk, vid, seq, content in rows.iterator(chunk_size=128):
        total += 1
        score = _score_chunk_match(content, query, clauses) or 0.5
        key = (score, -vid, -seq, pk)
        heap = heaps.setdefault(vid if per_version else None, [])
        if len(heap) < end:
            heapq.heappush(heap, key)
        elif key > heap[0]:
            heapq.heapreplace(heap, key)
    if offset >= total:
        return total, []
    return total, [(score, pk) for heap in heaps.values() for score, _, _, pk in sorted(heap, reverse=True)[offset:]]


def _matching_chunks(materials, clauses):
    versions = materials.select_related(None).prefetch_related(None).order_by().values("current_version_id")
    return _apply_chunk_query_filters(MaterialTextChunk.objects.filter(version_id__in=versions), clauses)


def evidence_chunks(query, user, scope, selected):
    """Return bounded original passages, without counting hits or fetching project relations."""
    clauses = expand_query_clauses_with_synonyms(query)
    if not clauses:
        return []
    materials = accessible_materials(user).filter(pk__in=scope.order_by().values("pk"))
    if selected:
        materials = materials.filter(pk__in=[obj.pk for obj in selected])
    chunks = _matching_chunks(materials, clauses)
    limit = 12 if selected else 60
    rank = _rank_expression(clauses)
    if rank is None:
        _, keys = _fallback_matches(chunks, query, clauses, limit=limit, per_version=bool(selected))
        ids = [pk for _, pk in keys]
    else:
        ranked = chunks.annotate(_score=rank).order_by("-_score", "version_id", "seq")
        if selected:
            ranked = ranked.annotate(
                _position=Window(RowNumber(), partition_by="version_id", order_by=[F("_score").desc(), "seq"])
            ).filter(_position__lte=limit)
        ids = list(ranked.values_list("pk", flat=True)[: limit * (len(selected) or 1)])

    # Recheck visibility and the current version, including after a concurrent replacement.
    fields = (
        "pk",
        "version_id",
        "seq",
        "page_number",
        "char_start",
        "char_end",
        "content",
        "version__material_id",
        "version__material__title",
        "version__version_number",
    )
    originals = {row["pk"]: row for row in chunks.filter(pk__in=ids).values(*fields)}
    return [originals[pk] for pk in ids if pk in originals]


def search_passages_page(
    query: str,
    user,
    token=None,
    *,
    group_id: int | None = None,
    group: int | None = None,
    record_type: str = "",
    material_id: int | None = None,
    material_queryset=None,
    limit: int = 20,
    offset: int = 0,
) -> dict:
    cleaned_query = (query or "").replace("\x00", "").strip()[:200]
    eff_limit = max(1, min(int(limit or 20), 100))
    eff_offset = max(0, int(offset or 0))
    if not cleaned_query:
        return {"items": [], "total_items": 0, "limit": eff_limit, "offset": eff_offset, "query": ""}

    eff_group_id = group_id if group_id is not None else group
    if eff_group_id is not None:
        parsed_gid = parse_ascii_int(str(eff_group_id), min_value=1)
        if parsed_gid is None:
            return {"items": [], "total_items": 0, "limit": eff_limit, "offset": eff_offset, "query": cleaned_query}
        eff_group_id = parsed_gid

    allowed_group_id_set = visible_group_id_set(user, token=token)
    if eff_group_id is not None:
        if allowed_group_id_set is not None and eff_group_id not in allowed_group_id_set:
            return {"items": [], "total_items": 0, "limit": eff_limit, "offset": eff_offset, "query": cleaned_query}
        if allowed_group_id_set is None and not accessible_groups(user, token=token).filter(pk=eff_group_id).exists():
            return {"items": [], "total_items": 0, "limit": eff_limit, "offset": eff_offset, "query": cleaned_query}

    mat_qs = accessible_materials(user, token=token).filter(current_version_id__isnull=False)
    if material_queryset is not None:
        mat_qs = mat_qs.filter(pk__in=material_queryset.order_by().values("pk"))
    if eff_group_id is not None:
        mat_qs = mat_qs.filter(groups__pk=eff_group_id)
    if record_type:
        if record_type not in dict(Material.RecordType.choices):
            return {"items": [], "total_items": 0, "limit": eff_limit, "offset": eff_offset, "query": cleaned_query}
        mat_qs = mat_qs.filter(record_type=record_type)
    if material_id is not None:
        parsed_mid = parse_ascii_int(str(material_id), min_value=1)
        if parsed_mid is None:
            return {"items": [], "total_items": 0, "limit": eff_limit, "offset": eff_offset, "query": cleaned_query}
        mat_qs = mat_qs.filter(pk=parsed_mid)

    clauses = expand_query_clauses_with_synonyms(cleaned_query)
    if not clauses:
        return {"items": [], "total_items": 0, "limit": eff_limit, "offset": eff_offset, "query": cleaned_query}

    chunk_qs = _matching_chunks(mat_qs, clauses)
    rank = _rank_expression(clauses)
    if rank is not None:
        total_items = chunk_qs.count()
        if total_items == 0 or eff_offset >= total_items:
            return {
                "items": [],
                "total_items": total_items,
                "limit": eff_limit,
                "offset": eff_offset,
                "query": cleaned_query,
            }
        page_chunks = list(
            chunk_qs.annotate(_ts_rank=rank)
            .select_related(
                "version",
                "version__material",
                "version__material__folder",
                "version__material__folder__group",
            )
            .defer("version__extracted_text")
            .prefetch_related("version__material__groups")
            .order_by("-_ts_rank", "version_id", "seq")[eff_offset : eff_offset + eff_limit]
        )
        page_slice = [
            (round(max(0.0001, float(getattr(chunk, "_ts_rank", 0.0) or 0.0)), 4), chunk) for chunk in page_chunks
        ]
    else:
        total_items, keys = _fallback_matches(chunk_qs, cleaned_query, clauses, limit=eff_limit, offset=eff_offset)
        # Recheck current version, scope and text at hydration. Never load other pages' relations.
        chunks = (
            chunk_qs.filter(pk__in=[pk for _, pk in keys])
            .select_related("version__material__folder__group")
            .defer("version__extracted_text", "search_tokens")
            .prefetch_related("version__material__groups")
            .in_bulk()
        )
        page_slice = [(score, chunks[pk]) for score, pk in keys if pk in chunks]

    items: list[dict] = []
    for score, chunk in page_slice:
        mat = chunk.version.material
        grp = _pick_accessible_group(mat, allowed_group_id_set)
        items.append(
            {
                "material_id": mat.pk,
                "title": mat.title,
                "group_id": grp.pk if grp is not None else None,
                "group_name": grp.name if grp is not None else "",
                "version_id": chunk.version_id,
                "chunk_index": chunk.seq,
                "page_number": chunk.page_number,
                "char_start": chunk.char_start,
                "char_end": chunk.char_end,
                "snippet": _build_passage_snippet(chunk.content, cleaned_query, clauses),
                "score": score,
            }
        )

    return {
        "items": items,
        "total_items": total_items,
        "limit": eff_limit,
        "offset": eff_offset,
        "query": cleaned_query,
    }


def search_passages(
    query: str,
    user,
    token=None,
    *,
    group_id: int | None = None,
    group: int | None = None,
    record_type: str = "",
    material_id: int | None = None,
    limit: int = 20,
    offset: int = 0,
) -> list[dict]:
    result = search_passages_page(
        query,
        user,
        token=token,
        group_id=group_id,
        group=group,
        record_type=record_type,
        material_id=material_id,
        limit=limit,
        offset=offset,
    )
    return result["items"]
