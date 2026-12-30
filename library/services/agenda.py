"""Personal deadlines projected from the same permissions as the three source queues."""

from collections import defaultdict
from datetime import date, timedelta

from django.core.exceptions import EmptyResultSet
from django.db import connections
from django.db.models import BigIntegerField, Count, Exists, F, OuterRef, Q, Value, Window
from django.http import Http404
from django.shortcuts import get_object_or_404

from library.models import Material, ProjectTask
from library.permissions import accessible_groups, accessible_materials
from library.services.project_plan import ACTIVE, Status, assignable_projects, plan_groups
from library.services.research import tasks_for
from library.services.validation import parse_ascii_int, strip_nul

SOURCES = ("task", "meeting", "review")
PAGE_SIZE = 20
COLUMNS = ("source", "item_id", "title", "agenda_date", "project_id", "parent_id", "blocked", "doing")


def _reviews(user, project, query):
    reviews = accessible_materials(user).filter(
        lifecycle_status=Material.LifecycleStatus.IN_REVIEW, assigned_reviewer=user
    )
    if project:
        reviews = reviews.filter(groups=project)
    if query:
        reviews = reviews.filter(title__icontains=query)
    return reviews.annotate(agenda_date=F("due_date")).select_related(None).prefetch_related(None)


def _personal_tasks(user):
    tasks = ProjectTask.objects.filter(group__in=plan_groups(user), assignee=user, status__in=ACTIVE)
    meetings = tasks_for(user, mine=True).filter(closed_at=None, cancelled=False)
    return tasks, meetings


def _queues(user, project, query):
    tasks, meetings = _personal_tasks(user)
    if project:
        tasks = tasks.filter(group=project)
        meetings = meetings.filter(meeting__group=project)
    if query:
        tasks = tasks.filter(title__icontains=query)
        meetings = meetings.filter(Q(description__icontains=query) | Q(meeting__title__icontains=query))

    return {
        "task": tasks.annotate(agenda_date=F("deadline")),
        "meeting": meetings.annotate(agenda_date=F("deadline")),
        "review": _reviews(user, project, query),
    }


def _blocked():
    return Exists(
        ProjectTask.objects.filter(group_id=OuterRef("group_id"), dependents=OuterRef("pk")).exclude(status=Status.DONE)
    )


def _rows(source, records):
    fields = dict(
        source=Value(source),
        item_id=F("pk"),
        project_id=Value(None, output_field=BigIntegerField()),
        parent_id=Value(None, output_field=BigIntegerField()),
        blocked=Value(False),
        doing=Value(False),
    )
    if source == "task":
        fields.update(project_id=F("group_id"), blocked=_blocked(), doing=Q(status=Status.DOING))
    elif source == "meeting":
        fields.update(title=F("description"), project_id=F("meeting__group_id"), parent_id=F("meeting_id"))
    return records.annotate(**fields).values(*COLUMNS)


def workbench_tasks(user, first_reviews):
    """Merge only the heads of the personal queues. Ties preserve each queue's own ordering."""
    tasks, meetings = _personal_tasks(user)
    tasks = list(
        tasks.select_related("group")
        .annotate(total=Window(Count("pk")), blocked=_blocked())
        .order_by("deadline", "priority", "pk")[:5]
    )
    meetings = list(meetings.annotate(total=Window(Count("pk")))[:5])
    rows = (
        [
            dict(
                source="meeting",
                item_id=m.pk,
                title=m.description,
                agenda_date=m.deadline,
                project_id=m.meeting.group_id,
                parent_id=m.meeting_id,
            )
            for m in meetings
        ]
        + [
            dict(source="review", item_id=r.pk, title=r.title, agenda_date=r.due_date, project_id=None)
            for r in first_reviews
        ]
        + [
            dict(
                source="task",
                item_id=t.pk,
                title=t.title,
                agenda_date=t.deadline,
                project_id=t.group_id,
                blocked=t.blocked,
            )
            for t in tasks
        ]
    )
    priorities = sorted(rows, key=lambda row: (row["agenda_date"] is None, row["agenda_date"] or date.max))[:4]
    if priorities:
        enrich_rows(user, priorities)
    return tasks, meetings, priorities


def _dates(today):
    end = today + timedelta(days=7)
    return {
        "late": Q(agenda_date__lt=today),
        "today": Q(agenda_date=today),
        "soon": Q(agenda_date__gt=today, agenda_date__lte=end),
        "later": Q(agenda_date__gt=end),
        "none": Q(agenda_date__isnull=True),
    }


def agenda_reviews(user, filters, today):
    """Same dates and tie-break as the single-source agenda, without loading its facets."""
    records = _reviews(user, filters.get("project"), filters.get("q"))
    if due := filters.get("due"):
        records = records.filter(_dates(today)[due])
    return records.order_by(F("due_date").asc(nulls_last=True), "pk")


def agenda_position(user, filters, today, source, item_id, position):
    """Locate a signed origin or its former slot in the live, permission-scoped agenda."""
    queues = _queues(user, filters.get("project"), filters.get("q"))
    due = _dates(today).get(filters.get("due"), Q())
    keys = [
        records.filter(due).order_by().values("agenda_date", source=Value(kind), item_id=F("pk"))
        for kind, records in queues.items()
        if not filters.get("source") or kind == filters["source"]
    ]
    rows = keys[0].union(*keys[1:], all=True) if len(keys) > 1 else keys[0]
    # Django cannot annotate a UNION. Rank the same narrow keys as the listing
    # in one snapshot, then prefer the item, its old slot or the last row.
    try:
        sql, params = rows.query.get_compiler(using=rows.db).as_sql()
    except EmptyResultSet:
        return None
    with connections[rows.db].cursor() as cursor:
        cursor.execute(
            f"""
            SELECT source, item_id, row_num
            FROM (
                SELECT source, item_id,
                    ROW_NUMBER() OVER (ORDER BY agenda_date ASC NULLS LAST, source, item_id) AS row_num
                FROM ({sql}) agenda_keys
            ) ranked
            ORDER BY CASE WHEN source = %s AND item_id = %s THEN 0 ELSE 1 END, ABS(row_num - %s)
            LIMIT 1
            """,
            [*params, source, item_id, position],
        )
        return cursor.fetchone()


def agenda(user, params, today):
    """Facet counts keep all other filters, so selecting another facet is predictable."""
    source, due = params.get("source", ""), params.get("due", "")
    dates = _dates(today)
    if (source and source not in SOURCES) or (due and due not in dates):
        raise Http404
    projects = accessible_groups(user).only("pk", "name")
    project = None
    if params.get("project", "") != "":
        project = get_object_or_404(projects, pk=parse_ascii_int(params["project"], min_value=1))
    query = strip_nul(params.get("q")).strip()[:120]
    totals = dict.fromkeys(["all", *dates], 0)
    counts = {}
    sources = []
    for kind, records in _queues(user, project, query).items():
        records = records.order_by().select_related(None).prefetch_related(None)
        if source and kind != source:
            counts[kind] = records.filter(dates.get(due, Q())).count()
            continue
        values = records.aggregate(all=Count("pk"), **{key: Count("pk", filter=q) for key, q in dates.items()})
        counts[kind] = values[due or "all"]
        for key, value in values.items():
            totals[key] += value
        sources.append(_rows(kind, records.filter(dates.get(due, Q()))))

    rows = sources[0].union(*sources[1:], all=True) if len(sources) > 1 else sources[0]
    return dict(
        rows=rows.order_by(F("agenda_date").asc(nulls_last=True), "source", "item_id"),
        projects=projects,
        project=project,
        source=source,
        query=query,
        due=due,
        totals=totals,
        counts=counts,
    )


def enrich_rows(user, rows):
    """Resolve authorized names in bulk after pagination, without joining reviews into duplicate rows."""
    project_ids = {row["project_id"] for row in rows if row["project_id"] is not None}
    review_ids = {row["item_id"] for row in rows if row["source"] == "review"}
    groups = accessible_groups(user)
    names = {}
    assignable = set()
    projects = groups.filter(pk__in=project_ids).annotate(eligible=Q(pk__in=assignable_projects(user)))
    for pk, name, eligible in projects.values_list("pk", "name", "eligible"):
        names[pk] = name
        if eligible:
            assignable.add(pk)
    shared = defaultdict(list)
    for item_id, name in (
        Material.groups.through.objects.filter(material_id__in=review_ids, archivegroup__in=groups)
        .order_by("archivegroup__name")
        .values_list("material_id", "archivegroup__name")
    ):
        shared[item_id].append(name)
    for row in rows:
        if row["source"] == "review":
            row["project_names"] = shared[row["item_id"]]
        else:
            row["needs_reassignment"] = row["source"] == "task" and row["project_id"] not in assignable
            name = names.get(row["project_id"])
            row["project_names"] = [name] if name else []
