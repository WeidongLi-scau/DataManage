"""Annual goals and drilldowns share the same evidence and date rules."""

from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.crypto import constant_time_compare, salted_hmac

from library.models import ArchiveGroup, Material, ProjectTarget
from library.permissions import accessible_materials, can_manage_group_membership
from library.services.plan_actions import PlanConflict, PlanInvalid
from library.services.validation import parse_ascii_int

Record = Material.RecordType
Lifecycle = Material.LifecycleStatus
CATEGORIES = [Record.PUBLICATION, Record.PATENT, Record.THESIS, Record.CODE_DATA]


def target_year(value):
    year = parse_ascii_int(value, min_value=1900, max_value=9998)
    if not year:
        raise Http404
    return year


def _targets(user, group, year):
    items = ProjectTarget.objects.filter(group=group, year=year, category__in=CATEGORIES).order_by("category")
    state = [(i.category, i.quantity, i.updated_at.isoformat()) for i in items]
    snapshot = salted_hmac("project-targets", str((user.pk, group.pk, year, state))).hexdigest()
    return {i.category: i for i in items}, snapshot


def annual_progress(request, group, year, can_manage):
    params = request.GET
    category = params.get("category")
    if category is not None and category not in CATEGORIES:
        raise Http404
    items, snapshot = _targets(request.user, group, year)
    # Membership was checked by the caller. The material scope additionally
    # excludes deleted folders and secret co-owners for restricted users.
    evidence = (
        accessible_materials(request.user, allowed_group_ids={group.pk})
        .select_related(None)
        .prefetch_related(None)
        .filter(lifecycle_status__in=[Lifecycle.APPROVED, Lifecycle.FINAL, Lifecycle.ARCHIVED])
        .filter(
            Q(record_type=Record.PUBLICATION, publication__publication_year=year)
            | Q(record_type__in=CATEGORIES[1:], document_date__year=year)
        )
    )
    counts = {r["record_type"]: r["n"] for r in evidence.order_by().values("record_type").annotate(n=Count("pk"))}
    rows = []
    for kind in CATEGORIES:
        actual = counts.get(kind, 0)
        goal = items[kind].quantity if kind in items else None
        rows.append(
            dict(
                kind=kind,
                actual=actual,
                goal=goal,
                gap=max(0, goal - actual) if goal else None,
                value=request.POST.get(kind, goal or ""),
                progress=min(goal, actual) if goal else 0,
            )
        )
    data = dict(targets=rows, year=year, target_snapshot=snapshot if can_manage else None)
    if category:
        results = (
            evidence.filter(record_type=category).only("title", "document_date", "record_type").order_by("title", "pk")
        )
        data.update(category=Record(category), page=Paginator(results, 20).get_page(params.get("page")))
    return data


@transaction.atomic
def save_targets(request, group, year):
    from library.views._helpers import _audit

    group = get_object_or_404(ArchiveGroup.objects.select_for_update(), pk=group.pk, is_active=True)
    if not can_manage_group_membership(request.user, group) or request.POST.get("action") != "save":
        raise Http404
    existing, snapshot = _targets(request.user, group, year)
    if not constant_time_compare(request.POST.get("snapshot", ""), snapshot):
        raise PlanConflict("年度目标已更新，请刷新后重试。")
    updates = {}
    for kind in CATEGORIES:
        if kind not in request.POST:
            continue
        raw = request.POST[kind].strip()
        quantity = parse_ascii_int(raw, min_value=1, max_value=999999)
        if raw and not quantity:
            raise PlanInvalid(message=f"{kind.label}的目标应为 1 到 999999 的整数，留空可清除目标。")
        if quantity != (existing[kind].quantity if kind in existing else None):
            updates[kind] = quantity
    for kind, quantity in updates.items():
        if quantity is None:
            existing[kind].delete()
        elif kind in existing:
            existing[kind].quantity = quantity
            existing[kind].save(update_fields=["quantity", "updated_at"])
        else:
            ProjectTarget.objects.create(group=group, year=year, category=kind, quantity=quantity)
    if updates:
        _audit(request, "project.targets.save", group, group_id=group.pk, year=year, targets=updates)
