"""Explain the current results using matched text, never the query expansion alone."""

from django.db.models import F, Q, Window
from django.db.models.functions import RowNumber

from library.models import MaterialAnnotation, MaterialTextChunk
from library.services.search.lexical import build_search_snippet, highlight_text
from library.services.search.passages import expand_query_clauses_with_synonyms


def synonym_terms(query):
    return tuple(dict.fromkeys(term for clause in expand_query_clauses_with_synonyms(query) for term in clause[1:]))


def passage_match(snippet, query, synonyms):
    if not any(term.casefold() in snippet.casefold() for term in query.split()):
        for term in synonyms:
            if term.casefold() in snippet.casefold():
                return highlight_text(snippet, term), term
    return highlight_text(snippet, query), ""


def label_page_matches(items, query):
    """Batch missing evidence for the authorized page only. Never load an entire annotation."""
    missing = [item for item in items if not item.search_snippet]
    if not missing:
        return
    synonyms = synonym_terms(query)
    for item in missing:
        for term in synonyms:
            snippet, source = build_search_snippet(item, term)
            if snippet:
                item.search_snippet_source = f"{source} · 同义词"
                item.search_snippet = snippet
                if source == "标题":
                    item.highlighted_title = highlight_text(item.title, term)
                break

    missing = [item for item in missing if not item.search_snippet]
    by_version = {item.current_version_id: item for item in missing if item.current_version_id}
    if by_version and synonyms:
        condition = Q()
        for term in synonyms:
            condition |= Q(content__icontains=term)
        matches = (
            MaterialTextChunk.objects.filter(condition, version_id__in=by_version)
            .annotate(first=Window(RowNumber(), partition_by=[F("version_id")], order_by="seq"))
            .filter(first=1)
            .values_list("version_id", "seq", "content")
        )
        for version_id, seq, content in matches:
            item = by_version[version_id]
            for term in synonyms:
                if term.casefold() in content.casefold():
                    snippet, source = build_search_snippet(item, term, extracted_text=content)
                    if source == "正文":
                        item.search_snippet_source = f"正文片段 #{seq + 1} · 同义词"
                        item.search_snippet = snippet
                    break

    unresolved = {item.pk: item for item in missing if not item.search_snippet}
    if unresolved:
        condition = Q()
        for variants in expand_query_clauses_with_synonyms(query):
            for term in variants:
                condition |= Q(body__icontains=term) | Q(location_hint__icontains=term)
        if condition:
            hits = MaterialAnnotation.objects.filter(condition, material_id__in=unresolved)
            for pk in hits.order_by().values_list("material_id", flat=True).distinct():
                unresolved[pk].search_snippet_source = "批注命中"
                unresolved[pk].search_snippet = "打开详情，核对批注和对应版本。"
