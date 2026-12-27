"""Read-only project indicators and their matching drill-down predicates."""

from datetime import timedelta

from django.db.models import Count, Exists, F, OuterRef, Q
from django.http import Http404

from library.models import Material, MaterialVersion
from library.permissions import accessible_materials
from library.services.dashboard_delivery import delivery_queue, delivery_summary
from library.services.dashboard_team import roster, team_summary
from library.services.project_plan import plan_summary
from library.services.research import experiments_for, tasks_for
from library.services.review_queue import review_queues
from library.services.validation import parse_ascii_int
from library.templatetags.library_extras import display_name

DELIVERY = {
    "complete": "必交项已核齐",
    "missing": "必交项未齐",
    "changed": "核对后版本有变",
    "unchecked": "从未核对",
    "gap": "已登记缺项",
    "recheck": "补交待复核",
}
OUTSIDE = {"outside_reviews": "名单外的审阅", "outside_tasks": "名单外的组会任务"}
PERSONAL = {"person_reviews": "待审阅", "person_tasks": "未完成的组会任务"}


def _material_filters(user, today):
    review = Q(lifecycle_status=Material.LifecycleStatus.IN_REVIEW)
    publications = Q(record_type=Material.RecordType.PUBLICATION)
    period = range(today.year - 4, today.year + 1)
    experiments = experiments_for(user).filter(version_id=OuterRef("current_version_id"), verified_at=None)
    return {
        "total": ("全部资料", Q()),
        "overdue": ("已逾期的审阅", review & Q(due_date__lt=today)),
        "unassigned": ("未指派的审阅", review & Q(assigned_reviewer=None)),
        "no_due": ("未设期限的审阅", review & Q(due_date=None)),
        "upcoming": ("近期到期的审阅", review & Q(due_date__range=(today, today + timedelta(days=7)))),
        "failed": ("附件解析失败", Q(current_version__status=MaterialVersion.Status.FAILED)),
        "no_file": ("未关联附件", Q(current_version=None)),
        "experiments": ("当前版本待复验", Q(Exists(experiments))),
        **{f"stage_{key}": (label, Q(lifecycle_status=key)) for key, label in Material.LifecycleStatus.choices},
        **{f"type_{key}": (label, Q(record_type=key)) for key, label in Material.RecordType.choices},
        **{f"year_{y}": (str(y), publications & Q(publication__publication_year=y)) for y in period},
        "undated": ("未标年份", publications & Q(publication__publication_year=None)),
        "other_years": (
            "其他年份",
            publications
            & Q(publication__publication_year__isnull=False)
            & ~Q(publication__publication_year__in=period),
        ),
    }


def _task_filters(today):
    return {
        "tasks": ("有效组会任务", Q()),
        "tasks_done": ("已完成的组会任务", Q(closed_at__isnull=False)),
        "tasks_open": ("未完成的组会任务", Q(closed_at=None)),
        "tasks_overdue": ("已逾期的组会任务", Q(closed_at=None, deadline__lt=today)),
        "tasks_upcoming": ("近期到期的组会任务", Q(closed_at=None, deadline__range=(today, today + timedelta(days=7)))),
    }


def _aggregate(qs, filters):
    return qs.order_by().aggregate(**{key: Count("pk", filter=condition) for key, (_, condition) in filters.items()})


def _tasks(user, group, *, mine=False):
    return tasks_for(user, mine=mine).filter(meeting__group=group, cancelled=False)


def _materials(user, group):
    return accessible_materials(user).filter(groups=group).prefetch_related(None).select_related(None)


def overview(user, group, today):
    """The view resolves the project through accessible_groups before calling this."""
    material_filters = _material_filters(user, today)
    task_filters = _task_filters(today)
    materials = _materials(user, group)
    counts = _aggregate(materials, material_filters) | _aggregate(_tasks(user, group), task_filters)
    labels = {key: label for key, (label, _) in (material_filters | task_filters).items()}
    delivery = delivery_summary(user, group)
    team = team_summary(user, group, today)
    labels.update(DELIVERY)
    counts.update({key: delivery[key] for key in DELIVERY})
    dispatch_count = 0
    if team["can_manage"]:
        labels.update(OUTSIDE)
        counts.update({key: team[key] for key in OUTSIDE})
        if counts["unassigned"]:
            dispatch_count = review_queues(user, materials)[1].count()

    def rows(prefix):
        return [
            dict(key=key, label=label, count=counts[key]) for key, label in labels.items() if key.startswith(prefix)
        ]

    years = rows("year_")
    return dict(
        counts=counts,
        labels=labels,
        stages=rows("stage_"),
        categories=rows("type_"),
        years=years,
        year_scale=max(1, max(row["count"] for row in years)),
        team=team,
        plan=plan_summary(group, today) if team["internal"] else None,
        team_scale=max([1] + [row["total"] for row in team["rows"]]),
        folders=delivery["folders"],
        dispatch_count=dispatch_count,
    )


def _assignments(user, group, queue, member):
    # Use the current list even when a user reopens a bookmarked member URL.
    manage, _, members = roster(user, group)
    people = {person.pk: person for person in members}
    tasks = queue.endswith("_tasks")
    if tasks:
        qs = _tasks(user, group, mine=not manage).filter(closed_at=None)
        owner = "assignee"
    else:
        qs = _materials(user, group).filter(
            lifecycle_status=Material.LifecycleStatus.IN_REVIEW, assigned_reviewer__isnull=False
        )
        owner = "assigned_reviewer"
    if queue in OUTSIDE:
        if not manage:
            raise Http404
        outside = qs.exclude(**{owner + "__in": list(people)})
        # Only people with visible, open work in this queue. Leave this lazy:
        # resolving a signed return needs the filtered rows, never the menu.
        choices = (
            outside.values(
                person_id=F(owner + "_id"),
                first_name=F(owner + "__first_name"),
                last_name=F(owner + "__last_name"),
                username=F(owner + "__username"),
            )
            .annotate(total=Count("pk"))
            .order_by("username")
        )
        if member:
            person_id = parse_ascii_int(member, min_value=1)
            if not person_id:
                raise Http404
            outside = outside.filter(**{owner: person_id})
        return OUTSIDE[queue], outside.annotate(person_id=F(owner + "_id")), choices
    person = people.get(parse_ascii_int(member, min_value=1))
    if not person:
        raise Http404
    return f"{display_name(person)} · {PERSONAL[queue]}", qs.filter(**{owner: person.pk}), None


def drilldown(user, group, today, queue, member, query):
    """Resolve just one queue. Never compute unrelated panels for a paginated request."""
    filters = _material_filters(user, today)
    tasks = _task_filters(today)
    choices = None
    if queue in filters:
        label, condition = filters[queue]
        qs = _materials(user, group).filter(condition)
        if queue.startswith("year_"):
            label += " 年发表的成果"
    elif queue in tasks:
        label, condition = tasks[queue]
        qs = _tasks(user, group).filter(condition)
    elif queue in DELIVERY:
        label, qs = DELIVERY[queue], delivery_queue(user, group, queue, query=query)
    elif queue in PERSONAL or queue in OUTSIDE:
        label, qs, choices = _assignments(user, group, queue, member)
    else:
        raise Http404
    if qs.model is Material:
        if query and queue not in DELIVERY:
            qs = qs.filter(title__icontains=query)
        qs = (
            qs.prefetch_related(None)
            .select_related(None)
            .only("title", "lifecycle_status", "record_type", "due_date", "updated_at")
        )
        order = ["-updated_at", "-pk"]
        if queue in {"overdue", "upcoming", "unassigned", "stage_in_review", "person_reviews", "outside_reviews"}:
            order.insert(0, F("due_date").asc(nulls_last=True))
        return dict(
            heading=label,
            outside_people=choices,
            results=qs.order_by(*order),
            record_anchor="delivery" if queue in DELIVERY else "experiments" if queue == "experiments" else "",
        )
    if query:
        qs = qs.filter(Q(description__icontains=query) | Q(meeting__title__icontains=query))
    qs = (
        qs.select_related(None).select_related("meeting").only("description", "deadline", "closed_at", "meeting__title")
    )
    return dict(heading=label, results=qs.order_by("deadline", "pk"), is_tasks=True, outside_people=choices)
