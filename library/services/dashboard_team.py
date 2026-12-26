"""Project workload, with one aggregate query per type of assignment."""

from datetime import timedelta

from django.db.models import Count, Exists, F, OuterRef, Q

from library.models import ArchiveGroup, GroupMembership, Material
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
    return True, internal, _team_members(group)


def _team_members(group):
    return (
        group_people(group)
        .exclude(account_state__security_role__in=RESTRICTED_SECURITY_ROLES)
        .only("pk", "username", "first_name", "last_name")
    )


def with_owner_roster(tickets):
    """Check dashboard membership per (project, owner) without loading entire rosters."""
    owner = OuterRef("owner_id")
    group = OuterRef("group_id")
    in_group = (
        Exists(ArchiveGroup.members.through.objects.filter(archivegroup_id=group, user_id=owner))
        | Exists(ArchiveGroup.managers.through.objects.filter(archivegroup_id=group, user_id=owner))
        | Exists(GroupMembership.objects.filter(group_id=group, user_id=owner))
    )
    return tickets.annotate(
        owner_on_roster=Q(owner__is_active=True)
        & ~Q(owner__account_state__security_role__in=RESTRICTED_SECURITY_ROLES)
        & in_group
    )


def _open_assignments(user, group, *, mine):
    reviews = accessible_materials(user).filter(
        groups=group, lifecycle_status=Material.LifecycleStatus.IN_REVIEW, assigned_reviewer__isnull=False
    )
    if mine:
        reviews = reviews.filter(assigned_reviewer=user)
    tasks = tasks_for(user, mine=mine).filter(meeting__group=group, closed_at=None, cancelled=False)
    return reviews, tasks


def annotate_member_assignments(user, group, memberships):
    """For a verified manager, enrich explicit rows and return group-wide counts outside the roster."""
    roster_ids = set(_team_members(group).order_by().values_list("pk", flat=True))
    reviews, tasks = _open_assignments(user, group, mine=False)
    by_reviewer = dict(reviews.order_by().values_list("assigned_reviewer_id").annotate(total=Count("pk")))
    by_assignee = dict(tasks.order_by().values_list("assignee_id").annotate(total=Count("pk")))
    for membership in memberships:
        membership.on_roster = membership.user_id in roster_ids
        membership.reviews = by_reviewer.get(membership.user_id, 0)
        membership.meeting_tasks = by_assignee.get(membership.user_id, 0)
    # The dashboard also accepts legacy group members without explicit membership rows.
    return dict(
        outside_reviews=sum(count for pk, count in by_reviewer.items() if pk not in roster_ids),
        outside_tasks=sum(count for pk, count in by_assignee.items() if pk not in roster_ids),
    )


def team_summary(user, group, today):
    """Managers see the dispatch roster. Everyone else sees only their personal queues."""
    manage, internal, people = roster(user, group)
    if not internal and not people:
        return dict(can_manage=False, internal=False, rows=[], outside_reviews=0, outside_tasks=0, pending=0)
    reviews, tasks = _open_assignments(user, group, mine=not manage)
    if manage:
        # A viewer may still have reviews, but a project task assigned to them needs reassignment.
        people = people.annotate(can_take_tasks=Q(pk__in=plan_people(group)))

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
