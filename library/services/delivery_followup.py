"""Connect an explicitly recorded missing delivery item to a project task."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Exists, F, OuterRef, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone

from library.models import (
    DeliveryCandidate,
    DeliveryCheck,
    DeliveryFollowUp,
    GroupMembership,
    MaterialRelation,
    MaterialVersion,
    Notification,
    ProjectTask,
)
from library.permissions import (
    ROLE_MANAGER,
    accessible_materials,
    can_modify_material_content,
    is_restricted_security_role,
    user_group_role,
)
from library.services.project_plan import ACTIVE, Status, plan_groups, plan_people
from library.services.research import fingerprint, is_lead, related_materials
from library.services.validation import parse_ascii_int, parse_safe_date, strip_nul

ATTACHMENT_KINDS = {"code", "data", "slides"}


def evidence_version(user, material, version_id):
    """Explain a replacement only for a still-visible, still-related attachment."""
    version = get_object_or_404(
        MaterialVersion.objects.filter(material__in=related_materials(user, material).values("pk"))
        .select_related("material")
        .defer("extracted_text"),
        pk=version_id,
    )
    if version.material.current_version_id != version.pk:
        raise ValidationError("证据已换版，请重新选择当前版本。")
    return version


def _visible_candidates(user, material):
    return (
        DeliveryCandidate.objects.filter(
            version__material__in=related_materials(user, material).values("pk"),
        )
        .select_related("version__material", "submitted_by")
        .defer("version__extracted_text")
        .order_by("-pk")
    )


def task_candidates(user, task, check, *, can_finish, params):
    """The caller has verified both project membership and access to the source."""
    if not check or check.kind not in ATTACHMENT_KINDS:
        return {}
    history = _visible_candidates(user, check.material).filter(follow_up__task=task)
    data = {"candidate_history": history}
    if not (check.current and task.status in ACTIVE and can_finish):
        return data
    related = related_materials(user, check.material).prefetch_related(None)
    data["candidate_options"] = related
    if "attachment_q" in params:
        query = strip_nul(params.get("attachment_q")).strip()[:120]
        items = (
            accessible_materials(user, allowed_group_ids={task.group_id})
            .prefetch_related(None)
            .exclude(pk=check.material_id)
            .exclude(pk__in=related.order_by().values("pk"))
            .filter(current_version__isnull=False)
            .order_by("-updated_at", "-pk")
        )
        if query:
            items = items.filter(
                Q(title__icontains=query)
                | Q(current_version__original_name__icontains=query)
                | Q(tags__icontains=query)
            )
        data.update(
            attachment_query=query,
            attachment_page=Paginator(items, 8).get_page(
                parse_ascii_int(params.get("attachment_page"), min_value=1) or 1
            ),
        )
    return data


def _locked_attachments(user, task, gap, version_id, *, project_only):
    """Lock the source and attachment in PK order. Existing links can span projects."""
    from library.services.plan_actions import PlanInvalid

    visible = accessible_materials(user, allowed_group_ids={task.group_id} if project_only else None)
    if project_only:
        visible = visible.prefetch_related(None)
    version = get_object_or_404(
        MaterialVersion.objects.only("material_id"), pk=version_id, material__in=visible.values("pk")
    )
    locked = {
        obj.pk: obj
        for obj in visible.select_for_update(of=("self",))
        .select_related("publication")
        .filter(pk__in=(gap.material_id, version.material_id))
        .order_by("pk")
    }
    if len(locked) != 2 or (
        not project_only and task.group_id not in {g.pk for g in locked[gap.material_id].groups.all()}
    ):
        raise Http404
    source, target = locked[gap.material_id], locked[version.material_id]
    if not _current(gap, source) or source.delivery_checks.filter(kind=gap.kind, pk__gt=gap.pk).exists():
        raise PlanInvalid("关联缺项已更新，请重新核对交付要求。")
    return source, target


def link_task_attachment(user, task, version_id):
    """The caller holds the project and task locks and has checked the task snapshot."""
    from library.services.plan_actions import PlanInvalid
    from library.views._helpers import audit

    gap = get_object_or_404(DeliveryCheck, follow_up__task=task, kind__in=ATTACHMENT_KINDS)
    source, target = _locked_attachments(user, task, gap, version_id, project_only=True)
    if target.current_version_id != version_id:
        raise PlanInvalid("附件已换版，请核对后重新选择。")

    relation, created = MaterialRelation.link(source, target, created_by=user)
    if created:
        audit(
            user,
            "material.relation.create",
            source,
            relation_id=relation.pk,
            target_id=target.pk,
            relation_type=relation.relation_type,
        )
    return created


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
    completed = [key for key, task in tasks.items() if task.status == Status.DONE]
    candidates = {
        suggestion.follow_up.gap_id: suggestion
        for suggestion in _visible_candidates(user, material)
        .filter(follow_up__gap_id__in=completed, completed_at=F("follow_up__task__completed_at"))
        .select_related("follow_up")
    }
    # A detached project no longer exposes its task, but the old gap cannot be assigned twice.
    booked = set(assigned.values_list("gap_id", flat=True)) if can_check else set()
    for row in gaps:
        task = tasks.get(row["check"].pk)
        row.update(
            task=task,
            candidate=candidates.get(row["check"].pk),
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


def _save_candidate(user, task, follow, value):
    """Lock both materials in PK order before rechecking the version and relation."""
    from library.services.plan_actions import PlanInvalid

    gap = follow.gap
    if gap.kind not in ATTACHMENT_KINDS:
        raise PlanInvalid("此项无需选择关联附件。")
    version_id = parse_ascii_int(value, min_value=1)
    source, _ = _locked_attachments(user, task, gap, version_id, project_only=False)
    try:
        version = evidence_version(user, source, version_id)
    except ValidationError as exc:
        raise PlanInvalid(exc.message) from exc
    return DeliveryCandidate.objects.create(
        follow_up=follow, version=version, submitted_by=user, completed_at=task.completed_at
    )


def task_transition(user, task, action, *, candidate=""):
    from library.services.plan_actions import PlanInvalid

    follow = DeliveryFollowUp.objects.filter(task=task).select_related("gap", "created_by").first()
    if not follow:
        if candidate:
            raise Http404
        return
    if candidate:
        _save_candidate(user, task, follow, candidate)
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
