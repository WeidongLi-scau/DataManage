"""A user's own deadlines. Rebuild the authorized scope for both HTML and calendar downloads."""

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from library.services.agenda import PAGE_SIZE, agenda, enrich_rows
from library.services.agenda_navigation import attach_origins
from library.services.review_dispatch import pending
from library.services.task_calendar import agenda_calendar_response

from ._helpers import _audit

SOURCES = {"task": "项目任务", "meeting": "组会任务", "review": "资料审阅"}
DEADLINES = {
    "all": "全部待办",
    "late": "已逾期",
    "today": "今天",
    "soon": "未来 7 天",
    "later": "更晚",
    "none": "无期限",
}


@login_required
@never_cache
@require_GET
def my_agenda(request):
    params = request.GET
    if "export" in params and params["export"] != "ics":
        raise Http404
    today = timezone.localdate()
    data = agenda(request.user, params, today)
    rows = data.pop("rows")
    if "export" in params:
        response, count = agenda_calendar_response(request, rows.iterator(chunk_size=250))
        _audit(request, "agenda.calendar", count=count)
        return response

    totals, counts = data["totals"], data["counts"]
    due, source = data["due"], data["source"]
    total = totals[due or "all"]
    paginator = Paginator(rows, PAGE_SIZE)
    # The source queries already counted all matching rows, including undated reviews.
    paginator.count = total
    page = paginator.get_page(params.get("page"))
    items = list(page.object_list)
    enrich_rows(request.user, items)
    attach_origins(request.user, data, page, items)
    for row in items:
        row["label"] = SOURCES[row["source"]]
        if deadline := row["agenda_date"]:
            row["days"] = (deadline - today).days
            row["late_days"] = -row["days"]
    page.object_list = items
    deadlines = [
        dict(key=key, label=label, count=totals[key], selected=key == (due or "all"))
        for key, label in DEADLINES.items()
    ]
    filters = [dict(key=key, label=label, count=counts[key]) for key, label in SOURCES.items()]
    dated = total - (totals["none"] if due in ("", "none") else 0)
    filtered = bool(source or due or data["project"] or data["query"])
    show_dispatch = not total and not filtered and pending(request.user).filter(groups__is_active=True).exists()
    return render(
        request,
        "library/agenda.html",
        dict(
            **data,
            page=page,
            today=today,
            deadlines=deadlines,
            sources=filters,
            all_sources=sum(counts.values()),
            filtered=filtered,
            show_dispatch=show_dispatch,
            dated=dated,
            undated=total - dated,
        ),
    )
