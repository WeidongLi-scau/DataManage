"""Project-scoped review counts and deterministic, read-only assignment suggestions."""

from collections import Counter
from dataclasses import dataclass
from datetime import timedelta

from django.db.models import Count, Q

from library.models import Material
from library.permissions import accessible_groups, accessible_materials


@dataclass(frozen=True, slots=True)
class Workload:
    total: int = 0
    overdue: int = 0
    upcoming: int = 0
    undated: int = 0


def workload(user, group, reviewers, today) -> dict[int, Workload]:
    """Include idle reviewers. Check the project separately for shared materials."""
    loads = {reviewer.pk: Workload() for reviewer in reviewers}
    if not loads:
        return loads
    rows = (
        accessible_materials(user)
        .filter(
            groups__in=accessible_groups(user).filter(pk=group.pk),
            assigned_reviewer_id__in=loads,
            lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
        )
        .order_by()
        .values("assigned_reviewer_id")
        .annotate(
            total=Count("pk"),
            overdue=Count("pk", filter=Q(due_date__lt=today)),
            upcoming=Count("pk", filter=Q(due_date__range=(today, today + timedelta(days=7)))),
            undated=Count("pk", filter=Q(due_date__isnull=True)),
        )
    )
    for row in rows:
        reviewer_id = row.pop("assigned_reviewer_id")
        loads[reviewer_id] = Workload(**row)
    return loads


def suggest(materials, reviewers_by_material, loads) -> dict[int, int | None]:
    """Allocate the most constrained items first, preserving queue order for ties.

    Callers provide eligible candidates per item and recheck permissions on save.
    Suggestions only affect projected totals, never the current deadline counts.
    """
    candidates = {
        item.pk: {
            person.pk
            for person in reviewers_by_material.get(item.pk, ())
            if person.is_active and person.pk in loads and person.pk != item.uploaded_by_id
        }
        for item in materials
    }
    projected = Counter()

    def priority(pk):
        load = loads[pk]
        return load.total + projected[pk], load.overdue, load.upcoming, pk

    result = dict.fromkeys(candidates)
    for material_id, options in sorted(candidates.items(), key=lambda pair: len(pair[1])):
        if options:
            choice = min(options, key=priority)
            result[material_id] = choice
            projected[choice] += 1
    return result
