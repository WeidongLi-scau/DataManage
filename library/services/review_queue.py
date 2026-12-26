"""Queue links are rebuilt from live permissions, never from submitted destinations."""

from dataclasses import replace
from urllib.parse import urlencode

from django.db import connections
from django.db.models import Count, Exists, F, OuterRef, Q, Window
from django.db.models.functions import Lag, Lead, RowNumber
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone

from library.models import Material
from library.permissions import (
    accessible_groups,
    accessible_materials,
    is_restricted_security_role,
    is_unrestricted_staff,
    managed_group_id_set,
)
from library.services.agenda import agenda_reviews
from library.services.agenda_navigation import agenda_origin
from library.services.dashboard_navigation import dashboard_back
from library.services.validation import parse_ascii_int


def review_queues(user, base):
    reviews = base.filter(lifecycle_status=Material.LifecycleStatus.IN_REVIEW).order_by(
        F("due_date").asc(nulls_last=True), "-updated_at", "-pk"
    )
    mine = reviews.filter(assigned_reviewer=user)
    pending = reviews.filter(assigned_reviewer__isnull=True)
    if not is_restricted_security_role(user):
        if is_unrestricted_staff(user):
            return mine, pending, True
        if managed := managed_group_id_set(user):
            groups = Material.groups.through.objects.filter(material_id=OuterRef("pk"))
            return (
                mine,
                pending.filter(Exists(groups.filter(archivegroup_id__in=managed))).exclude(
                    Exists(groups.filter(archivegroup__is_active=True).exclude(archivegroup_id__in=managed))
                ),
                True,
            )
    return mine, reviews.none(), False


def scope(user, data, queues):
    mine, pending, manage = queues
    key = data.get("queue")
    if key == "reviews":
        qs = mine
    elif key == "unassigned_reviews" and manage:
        qs = pending
    else:
        raise Http404
    today = timezone.localdate()
    due = data.get("due")
    filters = {"late": {"due_date__lt": today}, "today": {"due_date": today}, "none": {"due_date": None}}
    if due in filters:
        qs = qs.filter(**filters[due])
    else:
        due = ""
    params = dict(focus=1, queue=key, due=due)
    if data.get("project"):
        gid = parse_ascii_int(data.get("project"), min_value=1)
        if not gid or not accessible_groups(user).filter(pk=gid).exists():
            raise Http404
        qs = qs.filter(groups=gid)
        params["project"] = gid
    return qs, params


def _neighbors(qs, pk):
    # Filtering by pk before windowing would erase the neighbors. Wrap the
    # permission-scoped ORM query in one outer lookup instead.
    order = qs.query.order_by
    ranked = (
        qs.order_by()
        .annotate(
            item_id=F("pk"),
            prev_id=Window(Lag("pk"), order_by=order),
            next_id=Window(Lead("pk"), order_by=order),
            position=Window(RowNumber(), order_by=order),
            total=Window(Count("pk")),
        )
        .values("item_id", "prev_id", "next_id", "position", "total")
    )
    from django.core.exceptions import EmptyResultSet

    try:
        sql, params = ranked.query.get_compiler(using=qs.db).as_sql()
    except EmptyResultSet:
        return None
    with connections[qs.db].cursor() as cursor:
        cursor.execute(
            f"SELECT prev_id,next_id,position,total FROM ({sql}) ranked WHERE item_id=%s LIMIT 1", [*params, pk]
        )
        return cursor.fetchone()


def _agenda_navigation(user, material, origin):
    qs = agenda_reviews(user, origin.filters, timezone.localdate())
    row = _neighbors(qs, material.pk)
    if not row:
        return None
    previous, following, position, total = row
    origin = replace(origin, position=position, review_due=None)
    original_due = material.due_date.isoformat() if material.due_date else ""
    return dict(
        previous=replace(origin, item_id=previous, position=position - 1).url() if previous else None,
        next=replace(origin, item_id=following, position=position + 1).url() if following else None,
        remaining=total - position,
        total=total,
        position=position,
        params="focus=1&" + replace(origin, review_due=original_due).params(),
        back=origin.back(),
        agenda=True,
    )


def navigation(request, material, *, origin=None):
    data = request.GET
    if "agenda" in data:
        if origin and origin.filters.get("source") == "review":
            return _agenda_navigation(request.user, material, origin)
        return None
    if data.get("focus") != "1" or data.get("queue") not in ("reviews", "unassigned_reviews"):
        return None
    qs, params = scope(request.user, data, review_queues(request.user, accessible_materials(request.user)))
    row = _neighbors(qs, material.pk)
    if not row:
        return None
    prev, next_id, position, total = row

    def link(pk):
        if pk:
            return reverse("material_detail", args=[pk]) + "?" + urlencode(params)

    return dict(
        previous=link(prev),
        next=link(next_id),
        remaining=total - position,
        total=total,
        position=position,
        params=urlencode(params),
        back=reverse("workbench")
        + "?"
        + urlencode(dict(params, page=(position - 1) // 20 + 1))
        + f"#review-{material.pk}",
    )


def _advance_agenda(request, material_id):
    origin = agenda_origin(request, "review", material_id)
    if origin is None:
        return redirect("material_detail", material_id=material_id)
    if origin.filters.get("source") != "review" or origin.review_due is None:
        return redirect(origin.url())
    # Resume after the original sort key, even when the current row has moved or
    # another reviewer has completed or reassigned the following row meanwhile.
    qs = agenda_reviews(request.user, origin.filters, timezone.localdate())
    if due := origin.review_due:
        later = Q(due_date__gt=due) | Q(due_date__isnull=True) | Q(due_date=due, pk__gt=material_id)
    else:
        later = Q(due_date__isnull=True, pk__gt=material_id)
    following = qs.filter(later).exclude(pk=material_id).values_list("pk", flat=True).first()
    if following:
        return redirect(replace(origin, item_id=following, review_due=None).url())
    # A completed last item may also have been the only item on its page.
    last = qs.values_list("pk", flat=True).last()
    if last:
        return redirect(replace(origin, item_id=last, position=qs.count()).back())
    return redirect(reverse("my_agenda") + "?" + urlencode(origin.filters))


def _submitted_queue(request):
    # A project filter can expire while the material remains accessible through
    # another project. Do not show a 404 after the decision has already saved.
    try:
        return scope(request.user, request.GET, review_queues(request.user, accessible_materials(request.user)))
    except Http404:
        return None, None


def review_detail(request, material_id):
    """Stay on this submission with its validated origin, without advancing."""
    if origin := agenda_origin(request, "review", material_id):
        return redirect(origin.url())
    url = reverse("material_detail", args=[material_id])
    if request.GET.get("focus") == "1" and "agenda" not in request.GET:
        _, params = _submitted_queue(request)
        if params:
            url += "?" + urlencode(params)
    elif dashboard_back(request, material_id=material_id):
        url += "?" + urlencode({"dashboard": request.GET["dashboard"]})
    return redirect(url)


def advance(request, material):
    if "agenda" in request.GET:
        return _advance_agenda(request, material.pk)

    qs, params = _submitted_queue(request)
    if qs is None:
        return redirect("material_detail", material_id=material.pk)
    # Use the pre-save sort key. Both neighbors and the current row can leave
    # the filtered queue between rendering and submission.
    later = Q(updated_at__lt=material.updated_at) | Q(updated_at=material.updated_at, pk__lt=material.pk)
    if material.due_date:
        later = Q(due_date__gt=material.due_date) | Q(due_date=None) | (Q(due_date=material.due_date) & later)
    else:
        later &= Q(due_date=None)
    successor = qs.filter(later).exclude(pk=material.pk).values_list("pk", flat=True).first()
    if successor:
        return redirect(reverse("material_detail", args=[successor]) + "?" + urlencode(params))
    last = qs.annotate(size=Window(Count("pk"))).values_list("pk", "size").last()
    params["page"] = (last[1] - 1) // 20 + 1 if last else 1
    anchor = f"#review-{last[0]}" if last else ""
    return redirect(reverse("workbench") + "?" + urlencode(params) + anchor)
