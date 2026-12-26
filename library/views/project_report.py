import html
import re

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import Http404, StreamingHttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from library.permissions import can_manage_group_membership
from library.services.project_plan import plan_groups
from library.services.project_report import LABELS, MAX_DATE, MIN_DATE, event_link, project_activity, report_period
from library.services.validation import parse_ascii_int

from ._helpers import _audit


def _plain(value):
    text = html.escape(" ".join(value.split()), quote=False)
    return re.sub(r"([\\`*_{}\[\]()#+.!|~-])", r"\\\1", text)


def _markdown(request, group, period, today, sections, events):
    yield f"# {_plain(group.name)} · {period.title}\n\n{period.start} 至 {period.end}\n\n"
    for section in sections:
        yield f"- {section['label']} {section['count']}\n"
    yield f"\n## 当前逾期（截至 {today}，与报告周期无关）\n\n"
    for section in sections:
        if section["risk"]:
            yield f"- {section['risk']} {section['overdue']}\n"
    yield "\n## 本期明细\n\n仅汇总当前可见的记录。资料按创建时间统计，任务和里程碑重新打开后不再计入完成量。\n\n"
    if not any(s["count"] for s in sections):
        yield "暂无记录\n"
    for event in events.iterator(chunk_size=500):
        stamp = timezone.localtime(event["event_at"])
        url = request.build_absolute_uri(event_link(event, group))
        outcome = f" · {event['outcome']}" if event["outcome"] else ""
        yield f"- {stamp:%Y-%m-%d %H:%M} · {LABELS[event['source']]} · [{_plain(event['event_title'])}]({url}){outcome}\n"


@login_required
@never_cache
@require_GET
def project_report(request, group_id):
    params, user = request.GET, request.user
    group = get_object_or_404(plan_groups(user), pk=parse_ascii_int(group_id, min_value=1))
    can_manage = can_manage_group_membership(user, group)
    section = params.get("section", "")
    if section and section not in LABELS:
        raise Http404
    export = "export" in params
    if export and (params["export"] != "md" or not can_manage):
        raise Http404
    today = timezone.localdate()
    period = report_period(params, today)
    sections, events = project_activity(user, group, period, today, "" if export else section)
    total = sum(s["count"] for s in sections)
    if export:
        response = StreamingHttpResponse(
            _markdown(request, group, period, today, sections, events), content_type="text/markdown; charset=utf-8"
        )
        response["Content-Disposition"] = f'attachment; filename="project-{group.pk}-{period.kind}-{period.start}.md"'
        _audit(
            request,
            "project.report.export",
            group,
            group_id=group.pk,
            period=period.kind,
            start=period.start.isoformat(),
            end=period.end.isoformat(),
            count=total,
        )
        return response
    plan = reverse("project_plan", args=[group.pk])
    dashboard = reverse("project_dashboard") + f"?project={group.pk}"
    risk_links = {
        "materials": dashboard + "&queue=overdue",
        "meetings": dashboard + "&queue=tasks_overdue",
        "tasks": plan + "?due=late",
        "milestones": plan + "?view=milestones&due=late",
    }
    for source in sections:
        source["risk_link"] = risk_links.get(source["key"])
    paginator = Paginator(events, 20)
    # Count each visible source only once, avoiding an extra COUNT over the full UNION.
    paginator.count = sum(s["count"] for s in sections if not section or s["key"] == section)
    page = paginator.get_page(params.get("page"))
    for event in page:
        event["url"] = event_link(event, group)
        event["label"] = LABELS[event["source"]]
    return render(
        request,
        "library/project_report.html",
        dict(
            group=group,
            period=period,
            today=today,
            sections=sections,
            total=total,
            section=section,
            heading=LABELS.get(section, "全部进展"),
            page=page,
            can_manage=can_manage,
            min_date=MIN_DATE,
            max_date=MAX_DATE,
        ),
    )
