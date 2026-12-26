"""Connect an explicitly recorded missing delivery item to a project task."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Exists, OuterRef
from django.urls import reverse
from django.utils import timezone

from library.models import DeliveryCheck, DeliveryFollowUp, GroupMembership, Notification, ProjectTask
from library.permissions import (
    ROLE_MANAGER,
    accessible_materials,
    can_modify_material_content,
    is_restricted_security_role,
    user_group_role,
)
from library.services.project_plan import ACTIVE, Status, plan_groups, plan_people
from library.services.research import fingerprint, is_lead
from library.services.validation import parse_ascii_int, parse_safe_date


def _current(gap, material):
    return (
        gap
        and gap.gap
        and gap.kind in {"final", "source", *material.delivery_required}
        and gap.version_id == material.current_version_id
        and gap.fingerprint == fingerprint(material)
    )


def check_snapshot(material, data, kind, *, register):
    """The caller holds the material lock, also used by assignment and reopening."""
    latest = material.delivery_checks.filter(kind=kind).select_related("follow_up__task").first()
    if register or "previous" in data or (latest and latest.gap):
        if parse_ascii_int(data.get("previous")) != (latest.pk if latest else 0):
            raise ValidationError("此项已有新的记录，请刷新后核对。")
    if (register or "previous" in data or data.get("signature")) and data.get("signature") != fingerprint(material):
        raise ValidationError("交付要求或书目信息已变化，请重新核对。")
    if not _current(latest, material):
        return
    follow = getattr(latest, "follow_up", None)
    if follow and follow.task.group_id in {g.pk for g in material.groups.all() if g.is_active}:
        if follow.task.status in ACTIVE:
            raise ValidationError("此项已有补交任务，请先完成或取消任务。")
    elif not follow and register:
        raise ValidationError("此项已登记，可以直接创建补交任务。")


def assign(user, material, data, group):
    # Project is locked before material, in the same order as project task changes.
    from library.services.plan_actions import _record

    if (
        group.pk not in {g.pk for g in material.groups.all() if g.is_active}
        or user_group_role(user, group) != ROLE_MANAGER
    ):
        raise PermissionDenied
    gap = material.delivery_checks.filter(kind=data.get("kind")).first()
    if not _current(gap, material) or gap.pk != parse_ascii_int(data.get("gap"), min_value=1):
        raise ValidationError("缺项记录已更新，请刷新后核对。")
    if DeliveryFollowUp.objects.filter(gap=gap).exists():
        raise ValidationError("此项已创建补交任务，请勿重复提交。")
    assignee = plan_people(group).filter(pk=parse_ascii_int(data.get("assignee"), min_value=1)).first()
    if not assignee or not accessible_materials(assignee).filter(pk=material.pk).exists():
        raise ValidationError("请选择可查看此资料且有项目写入权限的成员。")
    today, deadline = timezone.localdate(), parse_safe_date(data.get("deadline"))
    if not deadline or deadline < today or deadline.year > 9998:
        raise ValidationError("请选择今天或之后的有效截止日期。")
    # Keep material names, notes and paths out of the independently visible project plan.
    task = ProjectTask.objects.create(
        group=group,
        assignee=assignee,
        title=f"补交 · {gap.get_kind_display()} · 核对 #{gap.pk}",
        start_date=today,
        deadline=deadline,
    )
    follow = DeliveryFollowUp.objects.create(task=task, gap=gap, created_by=user)
    _record(user, "task", task, "create")
    return follow


def attach_tasks(user, material, rows, groups, people, *, can_check):
    """Populate links only for internal members of a still-associated project."""
    gaps = [row for row in rows if row["gap"]]
    if not gaps:
        return
    visible = plan_groups(user).filter(materials=material)
    assigned = DeliveryFollowUp.objects.filter(gap_id__in=[row["check"].pk for row in gaps])
    tasks = {
        entry.gap_id: entry.task
        for entry in assigned.filter(task__group__in=visible).select_related("task__assignee", "task__group")
    }
    # A detached project no longer exposes its task, but the old gap cannot be assigned twice.
    booked = set(assigned.values_list("gap_id", flat=True)) if can_check else set()
    for row in gaps:
        task = tasks.get(row["check"].pk)
        row.update(
            task=task,
            in_progress=bool(task and task.status in ACTIVE),
            recheck=bool(task and task.status == Status.DONE),
            can_assign=can_check and row["check"].pk not in booked,
        )
    if can_check and any(row["can_assign"] for row in gaps):
        # Match plan_people without repeating its membership queries per group.
        viewers = set(
            GroupMembership.objects.filter(group__in=groups, role=GroupMembership.Role.VIEWER).values_list(
                "group_id", "user_id"
            )
        )
        for group in groups:
            group.assignees = [
                person
                for person in people[group.pk]
                if not is_restricted_security_role(person)
                and (person.is_staff or person.is_superuser or (group.pk, person.pk) not in viewers)
            ]


def task_source(user, task):
    """A link from a plan never grants access to a material."""
    visible = accessible_materials(user).filter(groups=task.group_id).order_by().values("pk")
    newer = DeliveryCheck.objects.filter(
        material_id=OuterRef("material_id"), kind=OuterRef("kind"), pk__gt=OuterRef("pk")
    )
    check = (
        DeliveryCheck.objects.filter(follow_up__task=task, material_id__in=visible)
        .annotate(superseded=Exists(newer))
        .select_related("material__current_version", "material__publication")
        .defer("material__current_version__extracted_text")
        .first()
    )
    if check:
        check.current = not check.superseded and _current(check, check.material)
    return check


def task_transition(user, task, action):
    from library.services.plan_actions import PlanInvalid

    follow = DeliveryFollowUp.objects.filter(task=task).select_related("gap", "created_by").first()
    if not follow:
        return
    gap = follow.gap
    recipient = follow.created_by
    if action == "finish" and (user == recipient or not recipient.is_active):
        return
    material = (
        accessible_materials(user if action == "reopen" else recipient)
        .select_for_update(of=("self",))
        .select_related("publication", "folder")
        .filter(groups=task.group_id, pk=gap.material_id)
        .first()
    )
    current = (
        material
        and _current(gap, material)
        and not material.delivery_checks.filter(kind=gap.kind, pk__gt=gap.pk).exists()
    )
    if action == "reopen":
        if not current:
            raise PlanInvalid("关联缺项已更新或不可用，无法重开此任务。")
        return
    if current and is_lead(recipient, material) and can_modify_material_content(recipient, material):
        Notification.objects.create(
            recipient=recipient,
            actor=user,
            material=material,
            kind=Notification.Kind.RESEARCH,
            title="补交任务已完成，请复核交付证据",
            link_url=reverse("research_record", args=[material.pk]) + f"#delivery-{gap.kind}",
        )
