import csv
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Max
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from library.permissions import accessible_groups, accessible_materials, can_manage_group_membership
from library.services.dashboard_navigation import PAGE_SIZE, attach_returns
from library.services.exports import sanitize_csv_cell
from library.services.project_dashboard import OUTSIDE, PERSONAL, drilldown, overview
from library.services.validation import parse_ascii_int, strip_nul
from library.templatetags.library_extras import display_name

from ._helpers import _audit


def _select_project(user, projects, params):
    if "project" in params:
        pk = parse_ascii_int(params["project"], min_value=1)
        for project in projects:
            if pk == project.pk:
                return project
        raise Http404
    if not projects:
        return None
    if len(projects) > 1:
        last = (
            accessible_materials(user)
            .filter(groups__in=projects)
            .values("groups")
            .annotate(updated=Max("updated_at"))
            .order_by("-updated", "groups__pk")
            .first()
        )
        if last:
            return next(p for p in projects if p.pk == last["groups"])
    return projects[0]


def _snapshot(request, group, now, data):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="project-{group.pk}-{now:%Y%m%d}.csv"'
    response.write("\ufeff")
    writer = csv.writer(response)
    writer.writerow(
        [
            "项目",
            "截至时间",
            "类别",
            "项目指标或成员",
            "数量",
            "待审阅",
            "未完成组会任务",
            "已逾期",
            "近期到期",
            "未完成项目任务",
        ]
    )
    prefix = [sanitize_csv_cell(group.name), now.isoformat(timespec="seconds")]

    def metric(kind, label, count):
        writer.writerow([*prefix, kind, label, count, "", "", "", "", ""])

    for key, label in data["labels"].items():
        if key.startswith("year_") or key in {"undated", "other_years"}:
            kind = "发文年份"
        elif key.startswith("tasks") or key == "outside_tasks":
            kind = "组会任务"
        elif key.startswith("stage_"):
            kind = "资料阶段"
        elif key.startswith("type_"):
            kind = "资料类型"
        else:
            kind = "资料"
        metric(kind, label, data["counts"][key])
    metric("资料", "进入调度队列的审阅", data["dispatch_count"])
    if plan := data["plan"]:
        for key, label in [("active", "未完成"), ("done", "已完成"), ("overdue", "已逾期")]:
            metric("项目任务", label, plan[key])
        metric("项目任务", "待改派", data["team"]["pending"])
    if folders := data["folders"]:
        for label, key in [("已齐套", "completed_required"), ("必交目录", "total_required")]:
            metric("目录", label, folders[key])
    for row in data["team"]["rows"]:
        person = row["person"]
        name = f"{display_name(person)} (@{person.username})"
        writer.writerow(
            [
                *prefix,
                "成员负载",
                sanitize_csv_cell(name),
                row["total"],
                row["reviews"],
                row["tasks"],
                row["overdue"],
                row["upcoming"],
                row["project_tasks"],
            ]
        )
    _audit(request, "research.dashboard.export", group, group_id=group.pk, count=data["counts"]["total"])
    return response


@login_required
@never_cache
@require_GET
def project_dashboard(request):
    params, user = request.GET, request.user
    projects = list(
        accessible_groups(user).only("name", "is_active", "sensitivity", "is_public").order_by("name", "pk")
    )
    group = _select_project(user, projects, params)
    now = timezone.localtime()
    today = now.date()
    queue = params.get("queue", "")
    template = "library/project_dashboard.html"
    context = dict(projects=projects, group=group, now=now, today=today, through=today + timedelta(days=7), queue=queue)
    if "export" in params and (params["export"] != "csv" or queue or "project" not in params):
        raise Http404
    assignments = queue in PERSONAL or queue in OUTSIDE
    if ("member" in params and not assignments) or (queue and "project" not in params):
        raise Http404
    if group:
        if queue:
            member = params.get("member")
            if queue in OUTSIDE:
                if len(params.getlist("member")) > 1:
                    raise Http404
                if member:
                    member = parse_ascii_int(member, min_value=1)
                    if not member:
                        raise Http404
            query = strip_nul(params.get("q", "")).strip()[:120]
            details = drilldown(user, group, today, queue, member, query)
            results = details.pop("results")
            if queue in OUTSIDE:
                # A concurrent reassignment may remove the selected account.
                # Never render a missing option as an implicit switch to all.
                people = {row["person_id"]: row for row in details["outside_people"]}
                missing = bool(member and member not in people)
                if missing:
                    results = results.none()
                context.update(outside=True, outside_empty=missing)
            page = Paginator(results, PAGE_SIZE).get_page(params.get("page"))
            attach_returns(page, user, group, queue, member, query)
            if queue in OUTSIDE:
                for item in page:
                    item.responsible = people.get(item.person_id)
            context.update(
                **details,
                page=page,
                member=member,
                query=query,
                can_manage=can_manage_group_membership(user, group),
                assignments=assignments,
            )
        else:
            data = overview(user, group, today)
            if "export" in params:
                if not data["team"]["can_manage"]:
                    raise Http404
                return _snapshot(request, group, now, data)
            context.update(**data, can_manage=data["team"]["can_manage"])
    return render(request, template, context)
