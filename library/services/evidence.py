"""Local extractive answering: rank verbatim sentences, retaining source coordinates."""

from collections import Counter
import re

from django.db.models import F

from library.models import MaterialVersion
from library.permissions import accessible_materials

from .search.passages import search_passages_page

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


def collect(user, question, topic, selected, scope):
    terms = query_terms(question)
    if not terms:
        return [], ""
    query = " ".join(terms)
    if not selected:
        hits = search_passages_page(query, user, material_queryset=scope, limit=60)["items"]
    else:
        hits = []
        for obj in selected:
            hits.extend(
                search_passages_page(query, user, material_queryset=scope, material_id=obj.pk, limit=12)["items"]
            )
    versions = (
        MaterialVersion.objects.filter(
            pk__in={h["version_id"] for h in hits},
            material__in=scope.filter(pk__in=accessible_materials(user).values("pk")),
            pk=F("material__current_version_id"),
        )
        .only("version_number", "material_id")
        .in_bulk()
    )
    candidates = []
    for hit in hits:
        version = versions.get(hit["version_id"])
        if not version or version.material_id != hit["material_id"]:
            continue
        sentences = re.split(r"(?<=[。！？!?])|(?<=\.)\s+", hit["snippet"])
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
            candidates.append((score, {**hit, "sentence": sentence, "version_number": version.version_number}))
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
