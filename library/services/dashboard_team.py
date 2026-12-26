"""Project workload, with one aggregate query per type of assignment."""

from datetime import timedelta

from django.db.models import Count, F, Q

from library.models import Material
from library.permissions import (
    RESTRICTED_SECURITY_ROLES,
    accessible_groups,
    accessible_materials,
    can_manage_group_membership,
)
from library.services.research import group_people, tasks_for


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


def team_summary(user, group, today):
    """Managers see the dispatch roster. Everyone else sees only their personal queues."""
    if not accessible_groups(user).filter(pk=group.pk).exists():
        return dict(can_manage=False, rows=[], outside_reviews=0, outside_tasks=0)

    manage = can_manage_group_membership(user, group)
    reviews = accessible_materials(user).filter(
        groups=group, lifecycle_status=Material.LifecycleStatus.IN_REVIEW, assigned_reviewer__isnull=False
    )
    tasks = tasks_for(user, mine=not manage).filter(meeting__group=group, closed_at=None, cancelled=False)
    if manage:
        people = (
            group_people(group)
            .exclude(account_state__security_role__in=RESTRICTED_SECURITY_ROLES)
            .only("pk", "username", "first_name", "last_name")
        )
    else:
        people = [user]
        reviews = reviews.filter(assigned_reviewer=user)

    rows = {person.pk: dict(person=person, reviews=0, tasks=0, overdue=0, upcoming=0, total=0) for person in people}
    outside = dict(reviews=0, tasks=0)
    for kind, counts in (
        ("reviews", _counts(reviews, "assigned_reviewer_id", "due_date", today)),
        ("tasks", _counts(tasks, "assignee_id", "deadline", today)),
    ):
        for count in counts:
            row = rows.get(count["person_id"])
            if row is None:
                outside[kind] += count["total"]
                continue
            row[kind] = count["total"]
            for key in ("overdue", "upcoming", "total"):
                row[key] += count[key]

    return dict(
        can_manage=manage,
        rows=sorted(rows.values(), key=lambda row: (-row["total"], row["person"].username, row["person"].pk)),
        outside_reviews=outside["reviews"],
        outside_tasks=outside["tasks"],
    )
