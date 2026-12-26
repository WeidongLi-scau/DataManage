"""Internal project planning requires membership even for a public archive."""

from calendar import monthrange
from datetime import timedelta

from django.core.paginator import Paginator
from django.db.models import Case, Count, Exists, OuterRef, Q, Value, When
from django.http import Http404
from django.shortcuts import get_object_or_404

from library.models import GroupMembership, ProjectMilestone, ProjectTask
from library.permissions import (
    RESTRICTED_SECURITY_ROLES,
    accessible_groups,
    is_restricted_security_role,
    is_unrestricted_staff,
)
from library.services.research import group_people
from library.services.validation import parse_ascii_int, parse_safe_date, strip_nul

Status = ProjectTask.Status
ACTIVE = [Status.TODO, Status.DOING]
CLOSED = [Status.DONE, Status.CANCELLED]


def plan_groups(user):
    return accessible_groups(user, include_public=False)


def plan_people(group):
    viewers = GroupMembership.objects.filter(group=group, role=GroupMembership.Role.VIEWER).values("user_id")
    return (
        group_people(group)
        .exclude(account_state__security_role__in=RESTRICTED_SECURITY_ROLES)
        .exclude(pk__in=viewers, is_staff=False, is_superuser=False)
        .only("pk", "username", "first_name", "last_name")
    )


def assignable_projects(user):
    """Inverse of plan_people for a user's own tasks, including staff with project membership."""
    groups = plan_groups(user)
    if is_restricted_security_role(user):
        return groups.none()
    if is_unrestricted_staff(user):
        return groups.filter(Q(members=user) | Q(managers=user) | Q(memberships__user=user))
    viewers = GroupMembership.objects.filter(user=user, role=GroupMembership.Role.VIEWER)
    return groups.exclude(pk__in=viewers.values("group_id"))


def milestones_for(group):
    return (
        ProjectMilestone.objects.filter(group=group)
        .annotate(
            total=Count("tasks", filter=Q(tasks__group=group) & ~Q(tasks__status=Status.CANCELLED)),
            finished=Count("tasks", filter=Q(tasks__group=group, tasks__status=Status.DONE)),
        )
        .order_by("deadline", "pk")
    )


def tasks_for_plan(group):
    pending = ProjectTask.objects.filter(group=group, dependents=OuterRef("pk")).exclude(status=Status.DONE)
    return (
        ProjectTask.objects.filter(group=group)
        .select_related("assignee", "milestone")
        .annotate(blocked=Exists(pending))
    )


def plan_summary(group, today):
    return ProjectTask.objects.filter(group=group).aggregate(
        active=Count("pk", filter=Q(status__in=ACTIVE)),
        done=Count("pk", filter=Q(status=Status.DONE)),
        overdue=Count("pk", filter=Q(status__in=ACTIVE, deadline__lt=today)),
    )


def task_detail(group, pk):
    task = get_object_or_404(tasks_for_plan(group), pk=parse_ascii_int(pk, min_value=1))
    return dict(
        task=task,
        relations=[
            ("前置任务", task.dependencies.filter(group=group)),
            ("后续任务", task.dependents.filter(group=group)),
        ],
    )


def board(request, group, today, archive, can_manage):
    params = request.GET
    tasks = tasks_for_plan(group)
    choices = plan_people(group) if can_manage and not params.get("mine") else []
    milestones = list(milestones_for(group))
    query = strip_nul(params.get("q", "")).strip()[:120]
    if query:
        tasks = tasks.filter(Q(title__icontains=query) | Q(description__icontains=query))
    if params.get("mine"):
        if params["mine"] != "1" or params.get("member"):
            raise Http404
        tasks = tasks.filter(assignee=request.user)
    member = None
    if params.get("member"):
        member = parse_ascii_int(params["member"], min_value=1)
        if member not in {p.pk for p in choices}:
            raise Http404
        tasks = tasks.filter(assignee_id=member)
    milestone = None
    if params.get("milestone"):
        pk = parse_ascii_int(params["milestone"], min_value=1)
        milestone = next((m for m in milestones if m.pk == pk), None)
        if not milestone:
            raise Http404
        tasks = tasks.filter(milestone=milestone)
    priority = None
    if params.get("priority"):
        priority = parse_ascii_int(params["priority"], min_value=1, max_value=3)
        if not priority:
            raise Http404
        tasks = tasks.filter(priority=priority)
    due = params.get("due")
    if due:
        if due == "late":
            tasks = tasks.filter(status__in=ACTIVE, deadline__lt=today)
        elif due == "soon":
            tasks = tasks.filter(status__in=ACTIVE, deadline__range=(today, today + timedelta(days=7)))
        elif due == "open":
            tasks = tasks.filter(status__in=ACTIVE)
        elif due == "blocked":
            tasks = tasks.filter(status__in=ACTIVE, blocked=True)
        else:
            raise Http404
    if archive:
        tasks = tasks.filter(status__in=CLOSED).order_by("-updated_at", "-pk")
    else:
        tasks = tasks.exclude(status=Status.CANCELLED).order_by(
            Case(When(status=Status.DONE, then=Value(1)), default=Value(0)), "priority", "deadline", "pk"
        )
    page = Paginator(tasks, 24).get_page(params.get("page"))
    columns = (
        []
        if archive
        else [dict(status=status, tasks=[t for t in page if t.status == status]) for status in [*ACTIVE, Status.DONE]]
    )
    return dict(
        page=page,
        columns=columns,
        query=query,
        people=choices,
        member=member,
        milestones=milestones,
        milestone=milestone,
        priorities=ProjectTask.Priority.choices,
        priority=priority,
        due=due,
        mine=params.get("mine"),
    )


def timeline(params, group, today):
    month = params.get("month", today.strftime("%Y-%m"))
    start = parse_safe_date(f"{month}-01")
    if not start or start.strftime("%Y-%m") != month or not 1900 <= start.year <= 9998:
        raise Http404
    days = monthrange(start.year, start.month)[1]
    end = start.replace(day=days)
    previous = start - timedelta(days=1)
    following = end + timedelta(days=1)
    overlap = Q(start_date__lte=end, deadline__gte=start) & ~Q(status=Status.CANCELLED)
    milestones = milestones_for(group).filter(overlap).order_by("start_date", "pk")
    tasks = tasks_for_plan(group).filter(overlap).order_by("start_date", "pk")
    # Limit the visible schedule, including milestones, to a single page.
    counts = [milestones.count(), tasks.count()]
    page = Paginator(range(sum(counts)), 30).get_page(params.get("page"))
    lo, hi = page.start_index() - 1, page.end_index()
    rows = []
    for index, items in enumerate((milestones, tasks)):
        if hi > 0 and lo < counts[index]:
            for item in items[max(0, lo) : hi]:
                left = max(item.start_date, start)
                right = min(item.deadline, end)
                rows.append(dict(item=item, is_task=bool(index), x=left.day - 1, width=right.day - left.day + 1))
        lo -= counts[index]
        hi -= counts[index]
    return dict(
        month=month,
        start=start,
        timeline_days=days,
        ticks=range(1, days + 1),
        timeline=rows,
        page=page,
        previous=previous if previous.year >= 1900 else None,
        following=following if following.year <= 9998 else None,
        today_x=today.day - 1 if start <= today <= end else None,
    )
