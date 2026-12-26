"""Transactional edits and state changes on a project's task graph."""

from collections import defaultdict

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone

from library.models import ArchiveGroup, Notification, ProjectTask
from library.permissions import ROLE_CONTRIBUTOR, ROLE_EDITOR, ROLE_MANAGER, user_group_role
from library.plan_forms import MilestoneForm, TaskForm
from library.services.delivery_followup import link_task_attachment, task_transition
from library.services.project_plan import CLOSED, Status, plan_people
from library.services.validation import parse_ascii_int

STARTED = {Status.DOING, Status.DONE}


class PlanConflict(ValidationError):
    """A plan or target changed since its edit form was opened."""


class PlanInvalid(ValidationError):
    def __init__(self, message, form=None):
        super().__init__(message)
        self.form = form


FORMS = {"task": TaskForm, "milestone": MilestoneForm}
TRANSITIONS = {
    "start": ({Status.TODO}, Status.DOING),
    "finish": ({Status.TODO, Status.DOING}, Status.DONE),
    "cancel": ({Status.TODO, Status.DOING}, Status.CANCELLED),
    "reopen": ({Status.DOING, Status.DONE, Status.CANCELLED}, Status.TODO),
}


def _check_cycle(task, dependencies):
    if not task.pk or not dependencies:
        return
    # Walk in memory so a long chain costs one query and never uses recursion.
    edges = defaultdict(list)
    for task_id, parent in (
        ProjectTask.objects.filter(group_id=task.group_id, dependencies__isnull=False)
        .order_by()
        .values_list("pk", "dependencies")
    ):
        edges[task_id].append(parent)
    pending = [item.pk for item in dependencies]
    seen = set()
    while pending:
        current = pending.pop()
        if current == task.pk:
            raise PlanInvalid("前置任务会形成循环依赖，请重新选择。")
        if current not in seen:
            seen.add(current)
            pending.extend(edges[current])


def _check_task(task, dependencies, milestone):
    if milestone and milestone.status in CLOSED and task.status not in CLOSED:
        raise PlanInvalid("请先重新打开所属里程碑，或选择其他进行中的里程碑。")
    if task.status != Status.CANCELLED and any(item.status == Status.CANCELLED for item in dependencies):
        raise PlanInvalid("前置任务已取消，请调整依赖后再继续。")
    if task.status in STARTED and any(item.status != Status.DONE for item in dependencies):
        raise PlanInvalid("请先完成全部前置任务。")
    if task.pk and task.status != Status.DONE:
        dependents = task.dependents.filter(group_id=task.group_id)
        if task.status == Status.CANCELLED and dependents.exclude(status=Status.CANCELLED).exists():
            raise PlanInvalid("仍有其他任务依赖此任务，请先移除依赖或取消后续任务。")
        if dependents.filter(status__in=STARTED).exists():
            raise PlanInvalid("已有后续任务开始或完成，请先将后续任务退回待开始。")


def _locked_item(request, group, kind, item_id, *, action):
    if kind not in FORMS:
        raise Http404
    # Every change in the project's dependency graph takes this lock first, including
    # inserting a new task while another request attempts to close its milestone.
    group = get_object_or_404(ArchiveGroup.objects.select_for_update(), pk=group.pk, is_active=True)
    role = user_group_role(request.user, group)
    item = None
    if item_id is not None:
        model = FORMS[kind].Meta.model
        item = get_object_or_404(
            model.objects.select_for_update(), group=group, pk=parse_ascii_int(item_id, min_value=1)
        )
    if role != ROLE_MANAGER and not (
        action in ("start", "finish", "link_attachment")
        and role in (ROLE_CONTRIBUTOR, ROLE_EDITOR)
        and isinstance(item, ProjectTask)
        and item.assignee_id == request.user.pk
    ):
        raise Http404
    if item and request.POST.get("snapshot") != item.updated_at.isoformat():
        raise PlanConflict("此项计划已更新，请刷新后核对。")
    return group, item


def _record(user, kind, item, action, *, previous_assignee=None, has_candidate=False):
    from library.views._helpers import audit

    details = {"group_id": item.group_id, "status": item.status}
    if kind == "task":
        details.update(assignee=item.assignee_id, milestone=item.milestone_id)
        if has_candidate:
            details["has_candidate"] = True
        if previous_assignee is not None and previous_assignee != item.assignee_id:
            details["previous_assignee"] = previous_assignee
        if item.assignee_id != user.pk and plan_people(item.group).filter(pk=item.assignee_id).exists():
            Notification.objects.create(
                recipient_id=item.assignee_id,
                actor=user,
                group_id=item.group_id,
                kind=Notification.Kind.RESEARCH,
                title="你有新的项目任务" if action in {"create", "reassign"} else "你的项目任务已更新",
                link_url=reverse("project_plan", args=[item.group_id]) + f"?task={item.pk}",
            )
    audit(user, f"project.{kind}.{action}", item, **details)


def _save(request, group, kind, item):
    form = FORMS[kind](request.POST, group=group, instance=item)
    if not form.is_valid():
        raise PlanInvalid("请检查计划中的填写内容。", form)
    if kind == "task":
        dependencies = list(form.cleaned_data["dependencies"])
        try:
            _check_cycle(form.instance, dependencies)
            _check_task(form.instance, dependencies, form.instance.milestone)
        except PlanInvalid as exc:
            form.add_error(None, exc)
            raise PlanInvalid("请检查任务之间的依赖关系。", form) from exc
    return form.save()


def _change_status(group, kind, item, action):
    allowed, target = TRANSITIONS[action]
    if item.status not in allowed:
        raise PlanInvalid("当前状态不支持此操作。")
    item.status = target
    if kind == "task":
        if action != "cancel" and not plan_people(group).filter(pk=item.assignee_id).exists():
            raise PlanInvalid("原负责人已不在可选成员中，请先改派。")
        _check_task(item, item.dependencies.only("status"), item.milestone)
    elif target in CLOSED and item.tasks.exclude(status__in=CLOSED).exists():
        raise PlanInvalid("请先完成或取消此里程碑下的任务。")
    item.completed_at = timezone.now() if target == Status.DONE else None
    item.save(update_fields=["status", "completed_at", "updated_at"])


def _reassign(group, item, data):
    if item.status in CLOSED:
        raise PlanInvalid("已关闭的任务不能改派。")
    recipient = parse_ascii_int(data.get("assignee"), min_value=1)
    if (
        not recipient
        or len(data.getlist("assignee")) != 1
        or recipient == item.assignee_id
        or not plan_people(group).filter(pk=recipient).exists()
    ):
        raise PlanInvalid("请选择另一位有写入权限的项目成员。")
    # Preserve all planning fields, including status, milestone and dependency edges.
    item.assignee_id = recipient
    item.save(update_fields=["assignee", "updated_at"])


@transaction.atomic
def link_attachment(request, group, task_id):
    data = request.POST
    if data.get("kind") != "task" or data.getlist("item") != [task_id] or len(data.getlist("link_version")) != 1:
        raise Http404
    group, task = _locked_item(request, group, "task", task_id, action="link_attachment")
    if task.status in CLOSED or not plan_people(group).filter(pk=task.assignee_id).exists():
        raise PlanInvalid("任务已关闭或需要改派，无法在此关联附件。")
    dependencies = list(task.dependencies.only("status"))
    _check_task(task, dependencies, task.milestone)
    if any(dep.status != Status.DONE for dep in dependencies):
        raise PlanInvalid("请先完成全部前置任务。")
    return link_task_attachment(request.user, task, parse_ascii_int(data["link_version"], min_value=1))


@transaction.atomic
def apply_action(request, group):
    data = request.POST
    kind, action, item_id = data.get("kind"), data.get("action"), data.get("item")
    if action == "reassign":
        if kind != "task" or item_id is None:
            raise Http404
    elif action != "save" and (action not in TRANSITIONS or item_id is None):
        raise Http404
    group, item = _locked_item(request, group, kind, item_id, action=action)
    previous_assignee = item.assignee_id if isinstance(item, ProjectTask) else None
    if action == "reassign":
        _reassign(group, item, data)
    elif action == "save":
        action = "edit" if item else "create"
        item = _save(request, group, kind, item)
    else:
        _change_status(group, kind, item, action)
    candidate = data.get("candidate", "") if kind == "task" and action == "finish" else ""
    if kind == "task" and action in {"finish", "reopen"}:
        if len(data.getlist("candidate")) > 1:
            raise Http404
        task_transition(request.user, item, action, candidate=candidate)
    _record(request.user, kind, item, action, previous_assignee=previous_assignee, has_candidate=bool(candidate))
    return item
