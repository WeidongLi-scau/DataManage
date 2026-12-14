import math

from django.db.models import Q
from django.urls import NoReverseMatch, reverse

from ..models import Material, MaterialRelation
from ..permissions import accessible_materials

SVG_WIDTH = 860
SVG_HEIGHT = 560
SVG_CENTER_X = 430.0
SVG_CENTER_Y = 280.0
MAX_HOP1_NODES = 20
MAX_HOP2_NODES = 36


def _safe_material_detail_url(material_id: int) -> str:
    try:
        return reverse("material_detail", args=[material_id])
    except NoReverseMatch:
        return f"/materials/{material_id}/"


def _truncate_graph_label(text: str, max_len: int = 16) -> str:
    cleaned = " ".join(str(text or "").split()).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return f"{cleaned[: max_len - 1]}…"


_truncate_label = _truncate_graph_label


def _empty_graph_payload(eff_hops: int = 1) -> dict:
    return {
        "center_id": None,
        "hops": eff_hops,
        "nodes": [],
        "edges": [],
        "has_relations": False,
        "node_count": 0,
        "edge_count": 0,
        "truncated": False,
        "svg": {
            "width": SVG_WIDTH,
            "height": SVG_HEIGHT,
            "view_box": f"0 0 {SVG_WIDTH} {SVG_HEIGHT}",
        },
    }


def build_1hop_relation_graph_from_pairs(material, raw_relation_pairs) -> dict:
    if material is None or not getattr(material, "pk", None):
        return _empty_graph_payload(1)

    root_id = int(material.pk)
    target_by_id = {}
    raw_rels = []
    for rel, target in raw_relation_pairs:
        target_by_id[target.pk] = target
        raw_rels.append((rel.pk, rel.from_material_id, rel.to_material_id, rel.relation_type))

    hop1_ids_ordered = sorted(target_by_id.keys())[:MAX_HOP1_NODES]
    truncated = len(target_by_id) > MAX_HOP1_NODES
    hop1_set = set(hop1_ids_ordered)
    positions: dict[int, tuple[float, float]] = {root_id: (SVG_CENTER_X, SVG_CENTER_Y)}
    n1 = len(hop1_ids_ordered)
    r1 = 168.0
    for idx, nid in enumerate(hop1_ids_ordered):
        angle = (-math.pi / 2.0) + (2.0 * math.pi * idx / max(1, n1))
        x = max(72.0, min(SVG_WIDTH - 72.0, SVG_CENTER_X + r1 * math.cos(angle)))
        y = max(56.0, min(SVG_HEIGHT - 64.0, SVG_CENTER_Y + r1 * math.sin(angle)))
        positions[nid] = (x, y)

    materials_by_id = {root_id: material, **{nid: target_by_id[nid] for nid in hop1_ids_ordered}}
    nodes: list[dict] = []
    nodes_by_id: dict[int, dict] = {}
    for nid in [root_id, *hop1_ids_ordered]:
        mat = materials_by_id[nid]
        hop = 0 if nid == root_id else 1
        radius = 26 if hop == 0 else 20
        x, y = positions[nid]
        node_dict = {
            "id": mat.pk,
            "title": mat.title,
            "short_title": _truncate_graph_label(mat.title, 16 if hop == 0 else 14),
            "record_type": mat.record_type,
            "record_type_label": mat.get_record_type_display(),
            "extension": (mat.extension or "").lstrip(".").upper(),
            "hop": hop,
            "is_center": hop == 0,
            "url": _safe_material_detail_url(mat.pk),
            "x": round(x, 1),
            "y": round(y, 1),
            "label_y": round(y + radius + 16.0, 1),
            "r": radius,
        }
        nodes.append(node_dict)
        nodes_by_id[mat.pk] = node_dict

    relation_labels = dict(MaterialRelation.RelationType.choices)
    edges: list[dict] = []
    allowed_set = hop1_set | {root_id}
    for rel_id, from_id, to_id, rel_type in sorted(raw_rels, key=lambda item: item[0]):
        if from_id not in allowed_set or to_id not in allowed_set:
            continue
        src = nodes_by_id.get(from_id)
        dst = nodes_by_id.get(to_id)
        if src is None or dst is None:
            continue
        dx = dst["x"] - src["x"]
        dy = dst["y"] - src["y"]
        dist = math.hypot(dx, dy) or 1.0
        ux, uy = dx / dist, dy / dist
        start_pad, end_pad = src["r"] + 3.0, dst["r"] + 6.0
        if dist <= start_pad + end_pad:
            x1, y1, x2, y2 = src["x"], src["y"], dst["x"], dst["y"]
        else:
            x1, y1 = src["x"] + ux * start_pad, src["y"] + uy * start_pad
            x2, y2 = dst["x"] - ux * end_pad, dst["y"] - uy * end_pad
        edges.append(
            {
                "id": rel_id,
                "source": from_id,
                "target": to_id,
                "from_id": from_id,
                "to_id": to_id,
                "source_title": src["title"],
                "target_title": dst["title"],
                "source_url": src["url"],
                "target_url": dst["url"],
                "relation_type": rel_type,
                "relation_label": relation_labels.get(rel_type, rel_type),
                "hop": 1,
                "x1": round(x1, 1),
                "y1": round(y1, 1),
                "x2": round(x2, 1),
                "y2": round(y2, 1),
                "mx": round((x1 + x2) / 2.0, 1),
                "my": round((y1 + y2) / 2.0 - 4.0, 1),
            }
        )

    return {
        "center_id": root_id,
        "hops": 1,
        "nodes": nodes,
        "edges": edges,
        "has_relations": bool(edges),
        "node_count": len(nodes),
        "edge_count": len(edges),
        "truncated": truncated,
        "svg": {"width": SVG_WIDTH, "height": SVG_HEIGHT, "view_box": f"0 0 {SVG_WIDTH} {SVG_HEIGHT}"},
    }


_build_1hop_relation_graph_from_pairs = build_1hop_relation_graph_from_pairs


def build_material_relation_graph(material, user, token=None, hops=1, *, preloaded_pairs=None) -> dict:
    try:
        eff_hops = 2 if int(hops) >= 2 else 1
    except (TypeError, ValueError):
        eff_hops = 1

    empty_payload = _empty_graph_payload(eff_hops)

    if material is None or not getattr(material, "pk", None):
        return empty_payload

    if preloaded_pairs is not None and eff_hops == 1:
        return build_1hop_relation_graph_from_pairs(material, preloaded_pairs)

    root_id = int(material.pk)
    base_qs = accessible_materials(user, token=token)
    if not base_qs.filter(pk=root_id).exists():
        return empty_payload

    raw_hop1_rels = list(
        MaterialRelation.objects.filter(Q(from_material_id=root_id) | Q(to_material_id=root_id))
        .order_by("-created_at", "-pk")
        .values_list("id", "from_material_id", "to_material_id", "relation_type")
    )
    hop1_candidate_ids = [to_id if from_id == root_id else from_id for _, from_id, to_id, _ in raw_hop1_rels]
    hop1_allowed_set = (
        set(base_qs.filter(pk__in=hop1_candidate_ids).values_list("pk", flat=True)) if hop1_candidate_ids else set()
    )
    hop1_ids_ordered = sorted(hop1_allowed_set)[:MAX_HOP1_NODES]
    truncated = len(hop1_allowed_set) > MAX_HOP1_NODES
    hop1_set = set(hop1_ids_ordered)

    all_raw_rels: dict[int, tuple[int, int, int, str]] = {}
    for rel_id, from_id, to_id, rel_type in raw_hop1_rels:
        if from_id in (hop1_set | {root_id}) and to_id in (hop1_set | {root_id}):
            all_raw_rels[rel_id] = (rel_id, from_id, to_id, rel_type)

    hop2_ids_ordered: list[int] = []
    hop2_parent_map: dict[int, int] = {}
    if eff_hops == 2 and hop1_set:
        raw_hop2_rels = list(
            MaterialRelation.objects.filter(Q(from_material_id__in=hop1_set) | Q(to_material_id__in=hop1_set))
            .order_by("-created_at", "-pk")
            .values_list("id", "from_material_id", "to_material_id", "relation_type")
        )
        known_so_far = hop1_set | {root_id}
        hop2_candidate_ids: set[int] = set()
        for _, from_id, to_id, _ in raw_hop2_rels:
            if from_id in hop1_set and to_id not in known_so_far:
                hop2_candidate_ids.add(to_id)
                hop2_parent_map.setdefault(to_id, from_id)
            if to_id in hop1_set and from_id not in known_so_far:
                hop2_candidate_ids.add(from_id)
                hop2_parent_map.setdefault(from_id, to_id)
        hop2_allowed_set = (
            set(base_qs.filter(pk__in=hop2_candidate_ids).values_list("pk", flat=True)) if hop2_candidate_ids else set()
        )
        if len(hop2_allowed_set) > MAX_HOP2_NODES:
            truncated = True
        hop2_ids_ordered = sorted(hop2_allowed_set)[:MAX_HOP2_NODES]
        hop2_set = set(hop2_ids_ordered)
        allowed_node_ids = known_so_far | hop2_set
        for rel_id, from_id, to_id, rel_type in raw_hop2_rels:
            if from_id in allowed_node_ids and to_id in allowed_node_ids:
                all_raw_rels[rel_id] = (rel_id, from_id, to_id, rel_type)
    else:
        hop2_set = set()
        allowed_node_ids = hop1_set | {root_id}

    materials_by_id = {
        mat.pk: mat
        for mat in Material.objects.filter(pk__in=allowed_node_ids)
        .select_related("current_version")
        .defer("current_version__extracted_text")
    }
    if root_id not in materials_by_id:
        return empty_payload

    positions: dict[int, tuple[float, float]] = {root_id: (SVG_CENTER_X, SVG_CENTER_Y)}
    has_hop2 = bool(hop2_ids_ordered)
    r1 = 132.0 if has_hop2 else 168.0
    r2 = 222.0

    hop1_angles: dict[int, float] = {}
    n1 = len(hop1_ids_ordered)
    for idx, nid in enumerate(hop1_ids_ordered):
        angle = (-math.pi / 2.0) + (2.0 * math.pi * idx / max(1, n1))
        hop1_angles[nid] = angle
        x = max(72.0, min(SVG_WIDTH - 72.0, SVG_CENTER_X + r1 * math.cos(angle)))
        y = max(56.0, min(SVG_HEIGHT - 64.0, SVG_CENTER_Y + r1 * math.sin(angle)))
        positions[nid] = (x, y)

    if has_hop2:
        by_parent: dict[int, list[int]] = {}
        for nid in hop2_ids_ordered:
            parent_id = hop2_parent_map.get(nid, hop1_ids_ordered[0])
            by_parent.setdefault(parent_id, []).append(nid)

        if len(hop2_ids_ordered) > 16:
            n2 = len(hop2_ids_ordered)
            for idx, nid in enumerate(hop2_ids_ordered):
                angle = (-math.pi / 2.0) + (2.0 * math.pi * idx / n2)
                x = max(68.0, min(SVG_WIDTH - 68.0, SVG_CENTER_X + r2 * math.cos(angle)))
                y = max(52.0, min(SVG_HEIGHT - 60.0, SVG_CENTER_Y + r2 * math.sin(angle)))
                positions[nid] = (x, y)
        else:
            sector_step = (2.0 * math.pi / max(1, n1)) * 0.72
            for parent_id, children in by_parent.items():
                base_angle = hop1_angles.get(parent_id, -math.pi / 2.0)
                k = len(children)
                for idx, nid in enumerate(children):
                    offset = 0.0 if k == 1 else (idx - (k - 1) / 2.0) * (sector_step / max(1, k - 1))
                    angle = base_angle + offset
                    x = max(68.0, min(SVG_WIDTH - 68.0, SVG_CENTER_X + r2 * math.cos(angle)))
                    y = max(52.0, min(SVG_HEIGHT - 60.0, SVG_CENTER_Y + r2 * math.sin(angle)))
                    positions[nid] = (x, y)

    ordered_node_ids = [root_id, *hop1_ids_ordered, *hop2_ids_ordered]
    nodes: list[dict] = []
    nodes_by_id: dict[int, dict] = {}
    for nid in ordered_node_ids:
        mat = materials_by_id.get(nid)
        if mat is None:
            continue
        hop = 0 if nid == root_id else (1 if nid in hop1_set else 2)
        radius = 26 if hop == 0 else (20 if hop == 1 else 16)
        x, y = positions[nid]
        node_dict = {
            "id": mat.pk,
            "title": mat.title,
            "short_title": _truncate_graph_label(mat.title, 16 if hop == 0 else 14),
            "record_type": mat.record_type,
            "record_type_label": mat.get_record_type_display(),
            "extension": (mat.extension or "").lstrip(".").upper(),
            "hop": hop,
            "is_center": hop == 0,
            "url": _safe_material_detail_url(mat.pk),
            "x": round(x, 1),
            "y": round(y, 1),
            "label_y": round(y + radius + 16.0, 1),
            "r": radius,
        }
        nodes.append(node_dict)
        nodes_by_id[mat.pk] = node_dict

    relation_labels = dict(MaterialRelation.RelationType.choices)
    edges: list[dict] = []
    for rel_id, from_id, to_id, rel_type in sorted(all_raw_rels.values(), key=lambda item: item[0]):
        src = nodes_by_id.get(from_id)
        dst = nodes_by_id.get(to_id)
        if src is None or dst is None:
            continue
        dx = dst["x"] - src["x"]
        dy = dst["y"] - src["y"]
        dist = math.hypot(dx, dy) or 1.0
        ux = dx / dist
        uy = dy / dist
        start_pad = src["r"] + 3.0
        end_pad = dst["r"] + 6.0
        if dist <= start_pad + end_pad:
            x1, y1, x2, y2 = src["x"], src["y"], dst["x"], dst["y"]
        else:
            x1 = src["x"] + ux * start_pad
            y1 = src["y"] + uy * start_pad
            x2 = dst["x"] - ux * end_pad
            y2 = dst["y"] - uy * end_pad
        edge_hop = max(src["hop"], dst["hop"])
        edges.append(
            {
                "id": rel_id,
                "source": from_id,
                "target": to_id,
                "from_id": from_id,
                "to_id": to_id,
                "source_title": src["title"],
                "target_title": dst["title"],
                "source_url": src["url"],
                "target_url": dst["url"],
                "relation_type": rel_type,
                "relation_label": relation_labels.get(rel_type, rel_type),
                "hop": edge_hop,
                "x1": round(x1, 1),
                "y1": round(y1, 1),
                "x2": round(x2, 1),
                "y2": round(y2, 1),
                "mx": round((x1 + x2) / 2.0, 1),
                "my": round((y1 + y2) / 2.0 - 4.0, 1),
            }
        )

    return {
        "center_id": root_id,
        "hops": eff_hops,
        "nodes": nodes,
        "edges": edges,
        "has_relations": bool(edges),
        "node_count": len(nodes),
        "edge_count": len(edges),
        "truncated": truncated,
        "svg": {
            "width": SVG_WIDTH,
            "height": SVG_HEIGHT,
            "view_box": f"0 0 {SVG_WIDTH} {SVG_HEIGHT}",
        },
    }


__all__ = [
    "MAX_HOP1_NODES",
    "MAX_HOP2_NODES",
    "SVG_CENTER_X",
    "SVG_CENTER_Y",
    "SVG_HEIGHT",
    "SVG_WIDTH",
    "_build_1hop_relation_graph_from_pairs",
    "_truncate_graph_label",
    "_truncate_label",
    "build_1hop_relation_graph_from_pairs",
    "build_material_relation_graph",
]
