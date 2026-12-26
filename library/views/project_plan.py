"""Server-rendered planning. Every route resolves the internal project scope first."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from library.permissions import ROLE_MANAGER, ROLE_VIEWER, user_group_role
from library.services.agenda_navigation import agenda_origin
from library.services.delivery_followup import task_source
from library.services.plan_actions import FORMS, PlanConflict, PlanInvalid, apply_action
from library.services.project_plan import ACTIVE, board, milestones_for, plan_groups, task_detail, timeline
from library.services.project_targets import annual_progress, save_targets, target_year
from library.services.task_responsibilities import (
    active_tasks,
    mark_pending_tasks,
    pending_reassignment,
    responsibilities,
)
from library.services.validation import parse_ascii_int

VIEWS = {"board": "任务看板", "milestones": "里程碑", "timeline": "甘特图", "targets": "年度成果", "archive": "已关闭"}


def _form(group, params):
    kind = params.get("edit", params.get("new"))
    if kind not in FORMS or ("edit" in params and "new" in params):
        raise Http404
    instance = None
    initial = {}
    if "edit" in params:
        instance = get_object_or_404(
            FORMS[kind].Meta.model, group=group, pk=parse_ascii_int(params.get("item"), min_value=1)
        )
    elif kind == "task" and "milestone" in params:
        initial["milestone"] = get_object_or_404(
            milestones_for(group).filter(status__in=ACTIVE), pk=parse_ascii_int(params["milestone"], min_value=1)
        )
    return dict(kind=kind, form=FORMS[kind](group=group, instance=instance, initial=initial))


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def project_plan(request, group_id):
    user, params = request.user, request.GET
    group = get_object_or_404(plan_groups(user), pk=parse_ascii_int(group_id, min_value=1))
    role = user_group_role(user, group)
    can_manage = role == ROLE_MANAGER
    today = timezone.localdate()
    view = params.get("view", "board")
    views = VIEWS | {"responsibilities": "责任核查"} if can_manage else VIEWS
    if not role or view not in views:
        raise Http404
    data = dict(group=group, can_manage=can_manage, can_advance=role != ROLE_VIEWER, today=today, views=views)
    task_id = params.get("item") if params.get("edit") == "task" else params.get("task")
    origin = agenda_origin(request, "task", parse_ascii_int(task_id, min_value=1), group.pk)
    if origin:
        data.update(agenda_back=origin.back(), agenda_params=origin.params())
    status = 200
    if request.method == "POST":
        kind = request.POST.get("kind")
        reassign = request.POST.get("action") == "reassign"
        if reassign != (view == "responsibilities") or (reassign and kind != "task"):
            raise Http404
        try:
            if kind == "targets":
                year = target_year(request.POST.get("year"))
                save_targets(request, group, year)
                messages.success(request, "年度目标已保存。")
                return redirect(f"{request.path}?view=targets&year={year}")
            item = apply_action(request, group)
            if reassign:
                messages.success(request, f"已改派项目任务 #{item.pk}，任务进度和依赖保持不变。")
                filters = params.copy()
                owner = parse_ascii_int(params.get("owner"), min_value=1)
                if owner and not active_tasks(group).filter(assignee_id=owner).exists():
                    filters.pop("owner")
                    filters.pop("page", None)
                return redirect(f"{request.path}?{filters.urlencode()}")
            messages.success(request, "项目计划已更新。")
            if request.POST.get("action") == "save":
                if origin and kind == "task" and item.pk == origin.item_id:
                    return redirect(origin.url())
                return redirect(f"{request.path}?{kind}={item.pk}")
            # Status controls post to the current URL. Preserve filters and pagination.
            return redirect(request.get_full_path())
        except PlanConflict:
            status = 409
            data.update(error="此项计划已更新或缺少版本信息，请刷新后核对再提交。")
        except PlanInvalid as exc:
            status = 400
            data.update(error=exc.message, form=exc.form, kind=kind)
            if kind == "targets":
                view = "targets"
                data.update(annual_progress(request, group, year, can_manage))
    elif view == "responsibilities":
        data.update(responsibilities(group, params))
    elif "new" in params or "edit" in params:
        if not can_manage:
            raise Http404
        data.update(_form(group, params))
    elif "task" in params:
        data.update(task_detail(group, params["task"]))
        task = data["task"]
        data["delivery"] = task_source(user, task)
        if origin and (task.status not in ACTIVE or task.assignee_id != user.pk):
            data["agenda_back"] = origin.adjacent(user)
        if can_manage:
            task.unavailable = task.status in ACTIVE and pending_reassignment(group).filter(pk=task.pk).exists()
        elif task.assignee_id == user.pk and task.status in ACTIVE:
            task.unavailable = role == ROLE_VIEWER
    elif view == "targets":
        data.update(annual_progress(request, group, target_year(params.get("year", today.year)), can_manage))
    elif view == "timeline":
        data.update(timeline(params, group, today))
    elif view == "milestones":
        items = milestones_for(group)
        due = params.get("due")
        if due:
            if due not in ("open", "late"):
                raise Http404
            items = items.filter(status__in=ACTIVE)
            if due == "late":
                items = items.filter(deadline__lt=today)
        data.update(due=due, page=Paginator(items, 15).get_page(params.get("page")))
    else:
        data.update(board(request, group, today, view == "archive", can_manage))
        if can_manage and view == "board":
            data["pending"] = mark_pending_tasks(group, data["page"])
    data.update(view=view, heading=views[view])
    return render(request, "library/project_plan.html", data, status=status)
