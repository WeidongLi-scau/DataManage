"""Local extractive answering: rank verbatim sentences, retaining source coordinates."""

from collections import Counter
import re

from .search.passages import evidence_chunks

TOPICS = {
    "general": ("研究问题", ()),
    "methods": (
        "方法与实验设置",
        ("实验", "设置", "参数", "样本", "训练", "dataset", "training", "parameter", "method", "sample"),
    ),
    "metrics": (
        "评价指标与结果",
        ("准确", "指标", "提升", "结果", "误差", "accuracy", "precision", "recall", "score", "error", "result", "%"),
    ),
    "limitations": ("局限与后续研究", ("限制", "局限", "不足", "未来", "limitations", "future", "however")),
}


def query_terms(question):
    text = re.sub(
        r"(请问|请帮我|有哪些|是什么|如何|为什么|是多少|多少|请告诉我|文中|采用了什么|研究表明|的|了|吗|呢|？|\?)",
        " ",
        question,
        flags=re.I,
    )
    return [
        w
        for w in re.findall(r"[\w.+-]+", text.lower())
        if w
        not in {
            "what",
            "how",
            "is",
            "the",
            "of",
            "are",
            "does",
            "in",
            "a",
            "an",
            "and",
            "to",
            "do",
            "did",
            "were",
            "was",
        }
    ][:10]


def collect(user, question, topic, selected, scope, *, matched_materials=None):
    terms = query_terms(question)
    if not terms:
        return [], ""
    query = " ".join(terms)
    candidates = []
    hits = evidence_chunks(query, user, scope, selected)
    if selected:
        order = {obj.pk: index for index, obj in enumerate(selected)}
        hits.sort(key=lambda hit: order[hit["version__material_id"]])
    for chunk in hits:
        mid = chunk["version__material_id"]
        if matched_materials is not None:
            matched_materials.add(mid)
        hit = {
            "material_id": mid,
            "title": chunk["version__material__title"],
            "version_number": chunk["version__version_number"],
            "version_id": chunk["version_id"],
            "chunk_index": chunk["seq"],
            "page_number": chunk["page_number"],
            "char_start": chunk["char_start"],
            "char_end": chunk["char_end"],
        }
        sentences = re.split(r"(?<=[。！？!?])|(?<=\.)\s+", chunk["content"])
        for sentence in sentences:
            sentence = sentence.strip()
            text = sentence.casefold()
            matches = sum(term in text for term in terms)
            if not matches or (len(terms) > 1 and matches < 2):
                continue
            signals = sum(t in text for t in TOPICS[topic][1])
            if topic != "general" and not signals:
                continue
            score = matches * 4 + signals * 2 + min(1, len(sentence) / 80)
            candidates.append((score, {**hit, "sentence": sentence}))
    rows = []
    seen = set()
    counts = Counter()
    for _, hit in sorted(candidates, key=lambda pair: -pair[0]):
        mid = hit["material_id"]
        key = (mid, hit["sentence"])
        if key in seen or counts[mid] >= 2:
            continue
        seen.add(key)
        counts[mid] += 1
        rows.append(hit)
        if len(rows) >= 12:
            break
    return rows, query


def coverage(scope):
    from django.db.models import Count, Exists, OuterRef, Q

    from library.models import MaterialTextChunk

    indexed = MaterialTextChunk.objects.filter(version_id=OuterRef("current_version_id"))
    return scope.aggregate(
        total=Count("pk"),
        ready=Count("pk", filter=Exists(indexed)),
        pending=Count("pk", filter=Q(current_version__status__in=["pending", "processing"])),
        failed=Count("pk", filter=Q(current_version__status="failed")),
    )


def attach_context(rows):
    from django.db.models import Q

    from library.models import MaterialTextChunk

    if not rows:
        return
    ranges = Q()
    for r in rows:
        seq = r["chunk_index"]
        ranges |= Q(version_id=r["version_id"], seq__range=(max(0, seq - 1), seq + 1))
    chunks = {
        (v, s): text
        for v, s, text in MaterialTextChunk.objects.filter(ranges).values_list("version_id", "seq", "content")
    }
    for r in rows:
        v, s = r["version_id"], r["chunk_index"]
        r["before"] = chunks.get((v, s - 1), "")[-800:]
        r["original"] = chunks.get((v, s), "")
        r["after"] = chunks.get((v, s + 1), "")[:800]
