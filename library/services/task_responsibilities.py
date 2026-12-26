"""Current project-task ownership, independent of material transfer tickets."""

from django.core.paginator import Paginator
from django.db.models import Count, F, Prefetch, Q
from django.http import Http404

from library.models import ProjectTask
from library.services.project_plan import ACTIVE, plan_people
from library.services.validation import parse_ascii_int, strip_nul


def active_tasks(group):
    return ProjectTask.objects.filter(group=group, status__in=ACTIVE)


def pending_reassignment(group):
    return active_tasks(group).exclude(assignee_id__in=plan_people(group).order_by().values("pk"))


def mark_pending_tasks(group, page):
    """Flag the current board page and count all pending tasks with one grouped query."""
    counts = dict(pending_reassignment(group).order_by().values_list("assignee_id").annotate(total=Count("pk")))
    for task in page:
        task.unavailable = task.status in ACTIVE and task.assignee_id in counts
    return sum(counts.values())


def responsibilities(group, params):
    """The caller resolves the manager role. Never infer a person's tasks through their uploads."""
    scope = params.get("scope", "pending")
    if scope not in ("pending", "all"):
        raise Http404
    people = list(plan_people(group))
    eligible = {p.pk for p in people}
    active = active_tasks(group)
    owners = list(
        active.values(
            "assignee_id",
            username=F("assignee__username"),
            first_name=F("assignee__first_name"),
            last_name=F("assignee__last_name"),
        )
        .annotate(total=Count("pk"))
        .order_by("username")
    )
    pending = 0
    for owner in owners:
        owner["unavailable"] = owner["assignee_id"] not in eligible
        if owner["unavailable"]:
            pending += owner["total"]

    owner_id = None
    items = active if scope == "all" else active.exclude(assignee_id__in=eligible)
    if params.get("owner"):
        owner_id = parse_ascii_int(params["owner"], min_value=1)
        if owner_id not in {p["assignee_id"] for p in owners}:
            raise Http404
        items = items.filter(assignee_id=owner_id)
    query = strip_nul(params.get("q")).strip()[:120]
    if query:
        items = items.filter(Q(title__icontains=query) | Q(description__icontains=query))

    # Both ends of every dependency are explicitly restricted to this project.
    related = active.only("title", "status", "deadline")
    items = (
        items.select_related("assignee")
        .only(
            "title",
            "status",
            "deadline",
            "updated_at",
            "assignee__username",
            "assignee__first_name",
            "assignee__last_name",
        )
        .prefetch_related(
            Prefetch("dependencies", queryset=related, to_attr="waiting_for"),
            Prefetch("dependents", queryset=related, to_attr="blocking"),
        )
        .order_by("deadline", "pk")
    )
    page = Paginator(items, 12).get_page(params.get("page"))
    for item in page:
        item.unavailable = item.assignee_id not in eligible
    return dict(
        page=page,
        scope=scope,
        owners=owners,
        owner_id=owner_id,
        query=query,
        people=people,
        pending=pending,
        active_count=sum(p["total"] for p in owners),
    )
