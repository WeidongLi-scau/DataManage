"""Project workload, with one aggregate query per type of assignment."""

from datetime import timedelta

from django.db.models import Count, Exists, F, Q

from library.models import Material
from library.permissions import RESTRICTED_SECURITY_ROLES, accessible_groups, accessible_materials, manageable_groups
from library.services.project_plan import plan_groups, plan_people
from library.services.research import group_people, tasks_for
from library.services.task_responsibilities import active_tasks


def _counts(items, owner, deadline, today):
    return (
        items.order_by()
        .alias(due=F(deadline))
        .values(person_id=F(owner))
        .annotate(
            total=Count("pk"),
            overdue=Count("pk", filter=Q(due__lt=today)),
            upcoming=Count("pk", filter=Q(due__range=(today, today + timedelta(days=7)))),
        )
    )


def roster(user, group):
    """Public access to the archive does not grant access to its internal plan."""
    scope = (
        accessible_groups(user)
        .filter(pk=group.pk)
        .annotate(
            manage=Exists(manageable_groups(user).filter(pk=group.pk)),
            internal=Exists(plan_groups(user).filter(pk=group.pk)),
        )
        .values_list("manage", "internal")
        .first()
    )
    if scope is None:
        return False, False, []
    manage, internal = scope
    if not manage:
        return False, internal, [user]
    people = (
        group_people(group)
        .exclude(account_state__security_role__in=RESTRICTED_SECURITY_ROLES)
        .only("pk", "username", "first_name", "last_name")
    )
    return True, internal, people


def team_summary(user, group, today):
    """Managers see the dispatch roster. Everyone else sees only their personal queues."""
    manage, internal, people = roster(user, group)
    if not internal and not people:
        return dict(can_manage=False, internal=False, rows=[], outside_reviews=0, outside_tasks=0, pending=0)

    reviews = accessible_materials(user).filter(
        groups=group, lifecycle_status=Material.LifecycleStatus.IN_REVIEW, assigned_reviewer__isnull=False
    )
    tasks = tasks_for(user, mine=not manage).filter(meeting__group=group, closed_at=None, cancelled=False)
    if manage:
        # A viewer may still have reviews, but a project task assigned to them needs reassignment.
        people = people.annotate(can_take_tasks=Q(pk__in=plan_people(group)))
    else:
        reviews = reviews.filter(assigned_reviewer=user)

    rows = {
        person.pk: dict(person=person, reviews=0, tasks=0, project_tasks=0, overdue=0, upcoming=0, total=0)
        for person in people
    }
    outside = dict(reviews=0, tasks=0, project_tasks=0)
    assignments = {
        "reviews": _counts(reviews, "assigned_reviewer_id", "due_date", today),
        "tasks": _counts(tasks, "assignee_id", "deadline", today),
    }
    if internal:
        planned = active_tasks(group)
        if not manage:
            planned = planned.filter(assignee=user)
        assignments["project_tasks"] = _counts(planned, "assignee_id", "deadline", today)
    for kind, counts in assignments.items():
        for count in counts:
            row = rows.get(count["person_id"])
            if row is None or (kind == "project_tasks" and manage and not row["person"].can_take_tasks):
                outside[kind] += count["total"]
                continue
            row[kind] = count["total"]
            for key in ("overdue", "upcoming", "total"):
                row[key] += count[key]

    return dict(
        can_manage=manage,
        internal=internal,
        rows=sorted(rows.values(), key=lambda row: (-row["total"], -row["overdue"], row["person"].username)),
        outside_reviews=outside["reviews"],
        outside_tasks=outside["tasks"],
        pending=outside["project_tasks"],
    )
