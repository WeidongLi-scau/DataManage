import math
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import render
from django.urls import NoReverseMatch, reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from ..permissions import is_unrestricted_staff
from ..services.material_query import (
    AUTHOR_ROLE_UNSPECIFIED_SENTINEL,
    CAS_UNCLASSIFIED_SENTINEL,
    CCF_UNCLASSIFIED_SENTINEL,
)
from ..services.stats import (
    MAX_STATS_YEAR,
    MIN_STATS_YEAR,
    StatsGroupNotFoundError,
    StatsValidationError,
    build_research_stats,
    parse_stats_filter_params,
)
from ..services.validation import MAX_DB_INT32, parse_ascii_int, strip_nul


def _nice_axis_max(max_value: int) -> int:
    if max_value <= 4:
        return max(1, max_value)
    magnitude = 10 ** int(math.floor(math.log10(max_value)))
    for step in (1, 2, 2.5, 5, 10):
        candidate = int(math.ceil(max_value / (step * magnitude)) * (step * magnitude))
        if candidate >= max_value:
            return max(1, candidate)
    return max_value


def _build_year_bar_chart(year_series: list[dict]) -> dict | None:
    if not year_series:
        return None
    n = len(year_series)
    is_compact = n <= 3
    width = min(480, 120 + n * 120) if is_compact else max(560, min(920, 88 + n * 56))
    height = 176 if is_compact else 224
    left = 40
    right = width - 20
    top = 24
    bottom = height - 32
    plot_w = right - left
    plot_h = bottom - top

    max_count = max((int(row.get("count") or 0) for row in year_series), default=0)
    y_max = _nice_axis_max(max_count)

    raw_ticks = sorted({0, max(1, y_max // 4), max(1, y_max // 2), max(1, (y_max * 3) // 4), y_max})
    if y_max <= 4:
        raw_ticks = list(range(0, y_max + 1))

    gridlines: list[dict] = []
    for tick in raw_ticks:
        y_pos = round(bottom - (tick / y_max) * plot_h, 1)
        gridlines.append(
            {
                "value": tick,
                "x1": left,
                "x2": right,
                "y": y_pos,
                "label_x": left - 8,
                "label_y": round(y_pos + 4, 1),
            }
        )

    slot_w = plot_w / max(1, n)
    bar_w = round(min(44.0, max(12.0, slot_w * 0.45)), 1)
    show_every = 1 if n <= 12 else (2 if n <= 24 else 3)

    bars: list[dict] = []
    for idx, row in enumerate(year_series):
        cnt = int(row.get("count") or 0)
        bar_h = round((cnt / y_max) * plot_h, 1) if cnt > 0 else 0.0
        if cnt > 0 and bar_h < 3.0:
            bar_h = 3.0
        bar_x = round(left + idx * slot_w + (slot_w - bar_w) / 2.0, 1)
        bar_y = round(bottom - bar_h, 1)
        center_x = round(left + idx * slot_w + slot_w / 2.0, 1)
        show_label = (idx % show_every == 0) or (idx == n - 1)
        bars.append(
            {
                "label": str(row.get("label") or row.get("year") or ""),
                "year": row.get("year"),
                "count": cnt,
                "with_file": int(row.get("with_file") or 0),
                "x": bar_x,
                "y": bar_y,
                "width": bar_w,
                "height": bar_h,
                "center_x": center_x,
                "value_y": max(14.0, round(bar_y - 6.0, 1)),
                "label_y": bottom + 20,
                "show_x_label": show_label,
                "url": row.get("url", ""),
            }
        )

    return {
        "width": width,
        "height": height,
        "is_compact": is_compact,
        "baseline_y": bottom,
        "axis_left": left,
        "axis_right": right,
        "axis_top": top,
        "gridlines": gridlines,
        "bars": bars,
        "total": sum(int(row.get("count") or 0) for row in year_series),
    }


def _build_horizontal_bar_chart(rows: list[dict], *, bar_class: str = "is-accent") -> dict | None:
    if not rows:
        return None
    total = sum(int(r.get("count") or 0) for r in rows)
    if total <= 0:
        return None

    n = len(rows)
    is_compact = n <= 3
    width = 460
    row_step = 30.0
    top = 12
    bottom_pad = 12
    height = int(round(top + n * row_step + bottom_pad))
    label_x = 96
    bar_x = 106
    max_bar_w = 244
    value_x = 358
    bar_h = 16.0
    max_cnt = max((int(r.get("count") or 0) for r in rows), default=1) or 1

    items: list[dict] = []
    for idx, row in enumerate(rows):
        cnt = int(row.get("count") or 0)
        pct = float(row.get("percent") or 0.0)
        row_center_y = top + idx * row_step + row_step / 2.0
        rect_y = round(row_center_y - bar_h / 2.0, 1)
        text_y = round(row_center_y + 4.0, 1)
        bar_w = round((cnt / max_cnt) * max_bar_w, 1) if cnt > 0 else 0.0
        if cnt > 0 and bar_w < 4.0:
            bar_w = 4.0
        items.append(
            {
                "key": row.get("key", ""),
                "label": row.get("label", ""),
                "count": cnt,
                "percent": pct,
                "value_text": f"{cnt} 篇 ({pct:.1f}%)",
                "label_x": label_x,
                "text_y": text_y,
                "bar_x": bar_x,
                "rect_y": rect_y,
                "track_w": max_bar_w,
                "bar_w": bar_w,
                "bar_h": bar_h,
                "value_x": value_x,
                "bar_class": bar_class,
                "url": row.get("url", ""),
            }
        )

    return {
        "width": width,
        "height": height,
        "is_compact": is_compact,
        "items": items,
        "total": total,
    }


def _build_sla_bar_chart(review_sla: dict) -> dict | None:
    with_due = int(review_sla.get("with_due_date_count") or 0)
    if with_due <= 0:
        return None
    on_track = int(review_sla.get("on_track_count") or 0)
    due_soon = int(review_sla.get("due_soon_count") or 0)
    overdue = int(review_sla.get("overdue_count") or 0)

    width = 460
    height = 76
    bar_x = 12
    bar_y = 20
    bar_w = 436
    bar_h = 26

    segments: list[dict] = []
    curr_x = float(bar_x)
    raw_parts = [
        ("on_track", "按期推进", on_track, "stats-bar-ok"),
        ("due_soon", "即将到期", due_soon, "stats-bar-warn"),
        ("overdue", "已逾期", overdue, "stats-bar-bad"),
    ]
    non_zero = [(k, lbl, cnt, cls) for k, lbl, cnt, cls in raw_parts if cnt > 0]
    for idx, (key, label, cnt, css_cls) in enumerate(non_zero):
        if idx == len(non_zero) - 1:
            seg_w = round((bar_x + bar_w) - curr_x, 1)
        else:
            seg_w = round((cnt / with_due) * bar_w, 1)
        segments.append(
            {
                "key": key,
                "label": label,
                "count": cnt,
                "percent": round(cnt * 100.0 / with_due, 1),
                "x": round(curr_x, 1),
                "y": bar_y,
                "width": max(2.0, seg_w),
                "height": bar_h,
                "css_class": css_cls,
                "url": review_sla.get(f"{key}_url", ""),
            }
        )
        curr_x += seg_w

    return {
        "width": width,
        "height": height,
        "bar_x": bar_x,
        "bar_y": bar_y,
        "bar_w": bar_w,
        "bar_h": bar_h,
        "segments": segments,
        "total": with_due,
    }


@login_required
@never_cache
@require_GET
def research_stats(request):
    filter_error = ""
    raw_group = strip_nul(request.GET.get("group", "")).strip()
    raw_year_from = strip_nul(request.GET.get("year_from", "")).strip()
    raw_year_to = strip_nul(request.GET.get("year_to", "")).strip()

    group_id: int | None = None
    if raw_group:
        group_id = parse_ascii_int(raw_group, min_value=1, max_value=MAX_DB_INT32)
        if group_id is None:
            raise Http404

    year_from: int | None = None
    year_to: int | None = None
    try:
        _, year_from, year_to = parse_stats_filter_params(request.GET)
    except StatsValidationError as exc:
        filter_error = exc.message
        year_from = None
        year_to = None

    try:
        stats = build_research_stats(
            request.user,
            group_id=group_id,
            year_from=year_from,
            year_to=year_to,
        )
    except StatsGroupNotFoundError as exc:
        raise Http404 from exc

    selected_group_obj = None
    if group_id is not None:
        selected_group_obj = next((g for g in stats["groups"] if g["id"] == group_id), None)

    pub_query_params: dict[str, str] = {}
    if group_id is not None:
        pub_query_params["group"] = str(group_id)
    if year_from is not None:
        pub_query_params["year_from"] = str(year_from)
    if year_to is not None:
        pub_query_params["year_to"] = str(year_to)
    publications_url = reverse("publications")
    home_url = reverse("home")

    def _build_pub_url(**extra: str) -> str:
        merged = dict(pub_query_params)
        for k, v in extra.items():
            if v:
                merged[k] = v
        return f"{publications_url}?{urlencode(merged)}" if merged else publications_url

    def _build_home_url(**extra: str) -> str:
        merged: dict[str, str] = {}
        if group_id is not None:
            merged["group"] = str(group_id)
        for k, v in extra.items():
            if v:
                merged[k] = v
        return f"{home_url}?{urlencode(merged)}" if merged else home_url

    publications_filtered_url = _build_pub_url()
    try:
        compile_base_url = reverse("publications_compile")
    except NoReverseMatch:
        compile_base_url = "/publications/compile/"
    compile_filtered_url = f"{compile_base_url}?{urlencode(pub_query_params)}" if pub_query_params else compile_base_url

    for row in stats["year_series"]:
        yr = row.get("year")
        row["url"] = _build_pub_url(year=str(yr)) if yr is not None else publications_filtered_url
    for row in stats["cas_distribution"]:
        row["url"] = _build_pub_url(cas_partition=str(row.get("key") or ""))
    for row in stats["ccf_distribution"]:
        row["url"] = _build_pub_url(ccf_rank=str(row.get("key") or ""))
    for row in stats["author_role_summary"]:
        row["url"] = _build_pub_url(author_role=str(row.get("key") or ""))

    def detail_link(kind):
        params = {"kind": kind, **pub_query_params}
        return reverse("research_breakdown") + "?" + urlencode(params)

    sla_review_url = _build_home_url(lifecycle_status="in_review")
    sla_urls = {
        "on_track_url": detail_link("on_track"),
        "due_soon_url": detail_link("due_soon"),
        "overdue_url": detail_link("overdue"),
        "all_materials_url": _build_home_url(),
        "draft_url": _build_home_url(lifecycle_status="draft"),
        "in_review_url": sla_review_url,
        "approved_url": detail_link("approved"),
    }
    stats["review_sla"].update(sla_urls)

    year_chart = _build_year_bar_chart(stats["year_series"])
    cas_chart = _build_horizontal_bar_chart(stats["cas_distribution"], bar_class="is-accent")
    ccf_chart = _build_horizontal_bar_chart(stats["ccf_distribution"], bar_class="is-indigo")
    role_chart = _build_horizontal_bar_chart(stats["author_role_summary"], bar_class="is-teal")
    sla_chart = _build_sla_bar_chart(stats["review_sla"])

    has_active_filters = bool(group_id is not None or year_from is not None or year_to is not None)
    can_manage_journals = is_unrestricted_staff(request.user)
    manage_journals_unclassified_url = (
        f"{reverse('manage_journals')}?{urlencode({'filter': 'unclassified'})}" if can_manage_journals else ""
    )

    return render(
        request,
        "library/stats.html",
        {
            "stats": stats,
            "groups": stats["groups"],
            "selected_group": selected_group_obj,
            "filter_values": {
                "group": str(group_id) if group_id is not None else "",
                "year_from": str(year_from) if year_from is not None else raw_year_from,
                "year_to": str(year_to) if year_to is not None else raw_year_to,
            },
            "min_stats_year": MIN_STATS_YEAR,
            "max_stats_year": MAX_STATS_YEAR,
            "has_active_filters": has_active_filters,
            "filter_error": filter_error,
            "missing_file_url": detail_link("missing_file"),
            "missing_year_url": detail_link("missing_year"),
            "publications_filtered_url": publications_filtered_url,
            "compile_filtered_url": compile_filtered_url,
            "can_manage_journals": can_manage_journals,
            "manage_journals_unclassified_url": manage_journals_unclassified_url,
            "publications_unclassified_cas_url": _build_pub_url(cas_partition=CAS_UNCLASSIFIED_SENTINEL),
            "publications_unclassified_ccf_url": _build_pub_url(ccf_rank=CCF_UNCLASSIFIED_SENTINEL),
            "publications_unspecified_role_url": _build_pub_url(author_role=AUTHOR_ROLE_UNSPECIFIED_SENTINEL),
            "sla_urls": sla_urls,
            "year_chart": year_chart,
            "cas_chart": cas_chart,
            "ccf_chart": ccf_chart,
            "role_chart": role_chart,
            "sla_chart": sla_chart,
        },
    )
