"""Queue links are rebuilt from live permissions, never from submitted destinations."""

from urllib.parse import urlencode

from django.db.models import Exists, F, OuterRef
from django.http import Http404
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


def navigation(request, material):
    data = request.GET
    if data.get("focus") != "1" or data.get("queue") not in ("reviews", "unassigned_reviews"):
        return None
    qs, params = scope(request.user, data, review_queues(request.user, accessible_materials(request.user)))
    ids = list(qs.values_list("pk", flat=True))
    if material.pk not in ids:
        return None
    pos = ids.index(material.pk)

    def link(index):
        if 0 <= index < len(ids):
            return reverse("material_detail", args=[ids[index]]) + "?" + urlencode(params)

    return dict(
        previous=link(pos - 1),
        next=link(pos + 1),
        remaining=len(ids) - pos - 1,
        total=len(ids),
        position=pos + 1,
        params=urlencode(dict(params, successor=ids[pos + 1] if pos + 1 < len(ids) else "")),
        back=reverse("workbench") + "?" + urlencode(dict(params, page=pos // 20 + 1)) + f"#review-{material.pk}",
    )


def advance(request, material_id):
    from django.shortcuts import redirect

    qs, params = scope(request.user, request.GET, review_queues(request.user, accessible_materials(request.user)))
    # When a completed row has left the queue, its successor takes the same slot.
    slot = parse_ascii_int(request.POST.get("review_position"), min_value=1) or 1
    ids = list(qs.values_list("pk", flat=True))
    successor = parse_ascii_int(request.GET.get("successor"), min_value=1)
    if successor in ids and successor != material_id:
        index = ids.index(successor)
    elif material_id in ids:
        index = ids.index(material_id) + 1
    else:
        index = slot - 1
    if index < len(ids):
        return redirect(reverse("material_detail", args=[ids[index]]) + "?" + urlencode(params))
    return redirect(reverse("workbench") + "?" + urlencode(dict(params, page=max(1, (slot - 1) // 20 + 1))))
