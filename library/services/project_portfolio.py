"""Portfolio totals and assignment counts, scoped to internal projects."""

from datetime import timedelta
from itertools import groupby
from operator import itemgetter

from django.contrib.auth import get_user_model
from django.db.models import Count, Q

from library.models import ArchiveGroup, GroupMembership, Material, ProjectMilestone, ProjectTask
from library.permissions import RESTRICTED_SECURITY_ROLES, accessible_materials, managed_group_id_set
from library.services.project_plan import ACTIVE, plan_groups
from library.services.research import tasks_for


def _load():
    return dict(reviews=0, meetings=0, tasks=0, overdue=0, upcoming=0, total=0)


def _roster(managed):
    if not managed:
        return {}, {}, set()
    memberships = GroupMembership.objects.filter(group_id__in=managed).order_by().values_list("group_id", "user_id")
    for table in (ArchiveGroup.members.through, ArchiveGroup.managers.through):
        memberships = memberships.union(
            table.objects.filter(archivegroup_id__in=managed).order_by().values_list("archivegroup_id", "user_id")
        )
    members = {gid: set() for gid in managed}
    for gid, uid in memberships:
        members[gid].add(uid)
    people = (
        get_user_model()
        .objects.filter(is_active=True, pk__in=set().union(*members.values()))
        .exclude(account_state__security_role__in=RESTRICTED_SECURITY_ROLES)
        .only("pk", "username", "first_name", "last_name")
    )
    viewers = set(
        GroupMembership.objects.filter(
            group_id__in=managed, role=GroupMembership.Role.VIEWER, user__is_staff=False, user__is_superuser=False
        ).values_list("group_id", "user_id")
    )
    return members, {person.pk: dict(person=person, assignments={}, **_load()) for person in people}, viewers


def _counts():
    return dict(materials=0, reviews=0, meetings=0, tasks=0, milestones=0, overdue=0)


def portfolio(user, today, query=""):
    groups = plan_groups(user).filter(name__icontains=query).only("pk", "name")
    projects = {group.pk: dict(group=group, **_counts()) for group in groups}
    totals, mine = _counts(), _load()
    if not projects:
        return dict(projects=[], totals=totals, mine=mine, team=[])

    ids = set(projects)
    allowed = managed_group_id_set(user)
    managed = ids if allowed is None else ids & allowed
    members, team, viewers = _roster(managed)
    end = today + timedelta(days=7)

    def record(kind, project_ids, uid, count, late, soon):
        totals[kind] += count
        totals["overdue"] += late
        for gid in project_ids:
            projects[gid][kind] += count
            projects[gid]["overdue"] += late

        if uid is None:
            return
        loads = [mine] if uid == user.pk else []
        # Membership in one managed project does not authorize viewing another team's assignments.
        eligible = {
            gid
            for gid in project_ids
            if uid in team and uid in members.get(gid, ()) and (kind != "tasks" or (gid, uid) not in viewers)
        }
        if eligible:
            for gid in eligible:
                group = projects[gid]["group"]
                team[uid]["assignments"].setdefault(group, set()).add(kind)
            loads.append(team[uid])
        elif kind == "tasks" and project_ids[0] in managed:
            # A project task has one group. Keep former assignees out of the team roster.
            project = projects[project_ids[0]]
            project["pending"] = project.get("pending", 0) + count
        for load in loads:
            load[kind] += count
            load["total"] += count
            load["overdue"] += late
            load["upcoming"] += soon

    materials = accessible_materials(user, allowed_group_ids=ids).prefetch_related(None).select_related(None)
    totals["materials"] = materials.count()
    links = materials.filter(groups__in=ids)
    for row in links.order_by().values("groups").annotate(count=Count("pk")):
        projects[row["groups"]]["materials"] = row["count"]

    # Stream shared reviews in material order. Each is a single assignment across all its projects.
    reviews = (
        links.filter(lifecycle_status=Material.LifecycleStatus.IN_REVIEW)
        .order_by("pk")
        .values_list("pk", "assigned_reviewer_id", "due_date", "groups")
    )
    for (_, reviewer, due), rows in groupby(reviews.iterator(), key=itemgetter(0, 1, 2)):
        record(
            "reviews",
            [row[3] for row in rows],
            reviewer,
            1,
            due is not None and due < today,
            due is not None and today <= due <= end,
        )

    tasks = ProjectTask.objects.filter(group_id__in=ids, status__in=ACTIVE)
    meetings = tasks_for(user).filter(meeting__group_id__in=ids, closed_at=None, cancelled=False)
    milestones = ProjectMilestone.objects.filter(group_id__in=ids, status__in=ACTIVE)
    for kind, items, fields in (
        ("tasks", tasks, ("group_id", "assignee_id")),
        ("meetings", meetings, ("meeting__group_id", "assignee_id")),
        ("milestones", milestones, ("group_id",)),
    ):
        rows = (
            items.order_by()
            .values(*fields)
            .annotate(
                count=Count("pk"),
                late=Count("pk", filter=Q(deadline__lt=today)),
                soon=Count("pk", filter=Q(deadline__range=(today, end))),
            )
        )
        for row in rows:
            record(kind, [row[fields[0]]], row.get("assignee_id"), row["count"], row["late"], row["soon"])

    for row in team.values():
        row["links"] = sorted(row.pop("assignments").items(), key=lambda pair: pair[0].name)
    return dict(
        projects=sorted(projects.values(), key=lambda row: (-row["overdue"], row["group"].name)),
        totals=totals,
        mine=mine,
        team=sorted(team.values(), key=lambda row: (-row["total"], -row["overdue"], row["person"].username)),
        managed_count=len(managed),
        team_scale=max((row["total"] for row in team.values()), default=0) or 1,
    )
