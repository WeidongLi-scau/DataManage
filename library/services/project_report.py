"""Calendar reports rebuilt from visible project records and their event timestamps."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from django.db.models import Case, Count, F, Q, Value, When
from django.http import Http404
from django.urls import reverse
from django.utils import timezone

from library.models import Material, ProjectMilestone, ProjectTask
from library.permissions import accessible_materials
from library.services.project_plan import ACTIVE, Status
from library.services.research import experiments_for, tasks_for
from library.services.validation import parse_safe_date

LABELS = {
    "materials": "新增资料",
    "tasks": "完成项目任务",
    "milestones": "达成里程碑",
    "meetings": "完成组会任务",
    "experiments": "复验实验",
}
MIN_DATE, MAX_DATE = date(1900, 1, 1), date(9998, 12, 31)


@dataclass(frozen=True)
class ReportPeriod:
    kind: str
    anchor: date
    start: date
    end: date
    previous: date | None
    following: date | None

    @property
    def title(self):
        return "项目周报" if self.kind == "week" else "项目月报"


def report_period(params, today):
    kind = params.get("period", "week")
    anchor = parse_safe_date(params["date"]) if "date" in params else today
    if not anchor or not MIN_DATE <= anchor <= MAX_DATE or ("date" in params and anchor.isoformat() != params["date"]):
        raise Http404
    if kind == "month":
        start = anchor.replace(day=1)
        end = anchor.replace(day=monthrange(anchor.year, anchor.month)[1])
        previous = (start - timedelta(days=1)).replace(day=1)
    elif kind == "week":
        start = anchor - timedelta(days=anchor.weekday())
        end = start + timedelta(days=6)
        previous = start - timedelta(days=7)
    else:
        raise Http404
    following = end + timedelta(days=1)
    return ReportPeriod(
        kind,
        anchor,
        start,
        end,
        previous if previous >= MIN_DATE else None,
        following if following <= MAX_DATE else None,
    )


def project_activity(user, group, period, today, section=""):
    """The caller must resolve group via plan_groups. Periods end at the next local midnight."""
    start = timezone.make_aware(datetime.combine(period.start, time.min))
    stop = timezone.make_aware(datetime.combine(period.end + timedelta(days=1), time.min))
    sections, queries = [], []

    def add(key, records, field, *, title="title", ref="pk", condition=None, risk=None, overdue=None, result=None):
        matches = (condition or Q()) & Q(**{f"{field}__gte": start, f"{field}__lt": stop})
        counts = {"count": Count("pk", filter=matches)}
        if overdue is not None:
            counts["overdue"] = Count("pk", filter=overdue)
        records = records.order_by().prefetch_related(None).select_related(None)
        relevant = records.filter(matches | overdue) if overdue is not None else records.filter(matches)
        sections.append(dict(key=key, label=LABELS[key], risk=risk, **relevant.aggregate(**counts)))
        if section and section != key:
            return
        # Project the same columns before UNION, so pagination never loads full records or versions.
        queries.append(
            records.filter(matches).values(
                event_id=F("pk"),
                event_at=F(field),
                event_title=F(title),
                source=Value(key),
                ref_id=F(ref),
                outcome=result if result is not None else Value(""),
            )
        )

    add(
        "materials",
        accessible_materials(user, allowed_group_ids={group.pk}),
        "created_at",
        risk="资料审阅",
        overdue=Q(lifecycle_status=Material.LifecycleStatus.IN_REVIEW, due_date__lt=today),
    )
    for key, model, risk in [("tasks", ProjectTask, "项目任务"), ("milestones", ProjectMilestone, "里程碑")]:
        add(
            key,
            model.objects.filter(group=group),
            "completed_at",
            condition=Q(status=Status.DONE),
            risk=risk,
            overdue=Q(status__in=ACTIVE, deadline__lt=today),
        )
    add(
        "meetings",
        tasks_for(user).filter(meeting__group=group, cancelled=False),
        "closed_at",
        title="description",
        ref="meeting_id",
        risk="组会任务",
        overdue=Q(closed_at=None, deadline__lt=today),
    )
    add(
        "experiments",
        experiments_for(user).filter(version__material__groups=group),
        "verified_at",
        title="version__material__title",
        ref="version__material_id",
        result=Case(
            When(reproduced=True, then=Value("复现通过")),
            When(reproduced=False, then=Value("未复现")),
            default=Value("已复验"),
        ),
    )
    events = queries[0].union(*queries[1:], all=True) if len(queries) > 1 else queries[0]
    return sections, events.order_by("-event_at", "source", "-event_id")


def event_link(event, group):
    key, pk = event["source"], event["event_id"]
    if key == "materials":
        return reverse("material_detail", args=[pk])
    if key == "meetings":
        return reverse("research_meetings") + f"?meeting={event['ref_id']}#task-{pk}"
    if key == "experiments":
        return reverse("research_record", args=[event["ref_id"]]) + "#experiments"
    plan = reverse("project_plan", args=[group.pk])
    return plan + (f"?task={pk}" if key == "tasks" else f"?milestone={pk}")
