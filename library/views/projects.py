"""Project index, overview, and cross-directory file list."""

from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count, F
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from ..permissions import (
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_manage_group_membership,
)
from ..services.directory_sections import directory_template_context
from ..services.folders import compute_deliverable_checklist
from ..services.material_ops import MAX_BULK_ORGANIZE_ITEMS
from ..services.project_files import PAGE_SIZE, InventoryOrigin, file_inventory, location_filter
from ..services.project_plan import plan_groups
from ..services.validation import parse_ascii_int, strip_nul


@login_required
def projects(request, group_id=None):
    groups = accessible_groups(request.user).prefetch_related("managers")
    if group_id is None:
        counts = {
            row["groups"]: (row["total"], row["inbox"])
            for row in accessible_materials(request.user)
            .values("groups")
            .annotate(
                total=Count("pk", distinct=True),
                inbox=Count("pk", distinct=True, filter=location_filter("inbox", F("groups"))),
            )
        }
        for group in groups:
            group.visible_material_count, group.inbox_count = counts.get(group.pk, (0, 0))
        return render(request, "library/projects.html", {"groups": groups})
    group = get_object_or_404(groups, pk=group_id)
    materials = (
        accessible_materials(request.user)
        .filter(groups=group)
        .select_related("category", "publication")
        .order_by("-updated_at", "-pk")
    )
    collections = accessible_collections(request.user).filter(groups=group)
    page_obj = Paginator(materials, 20).get_page(request.GET.get("page"))
    deliverable_progress = compute_deliverable_checklist(request.user, group)
    can_manage_grp = can_manage_group_membership(request.user, group)
    return render(
        request,
        "library/project_detail.html",
        {
            "group": group,
            "collections": collections,
            "page_obj": page_obj,
            "material_count": page_obj.paginator.count,
            "can_plan": can_manage_grp or plan_groups(request.user).filter(pk=group.pk).exists(),
            "can_manage_group": can_manage_grp,
            **directory_template_context(request.user, group, request.GET, deliverable_progress),
        },
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def project_files(request, group_id):
    group = get_object_or_404(accessible_groups(request.user), pk=group_id)
    if request.method == "POST":
        origin = InventoryOrigin.read(request.POST.get("files_origin"), request.user, group)
        page = parse_ascii_int(request.POST.get("turn_page"), min_value=1)
        if not origin or not page or request.POST.get("project_files_group") != str(group.pk):
            raise Http404
        return inventory_selection_page(request, group, origin, page)
    if "resume" in request.GET:
        origin = InventoryOrigin.read(request.GET.get("resume"), request.user, group)
        if origin:
            return redirect(origin.resolve(request.user, group))
        return redirect("project_files", group_id=group.pk)
    return render(request, "library/project_files.html", file_inventory(request.user, group, request.GET))


def inventory_selection_page(request, group, origin, page=None):
    """POST keeps the selected IDs and original timestamps out of URLs and shared session state."""
    raw = request.POST.getlist("materials")
    if len(raw) > MAX_BULK_ORGANIZE_ITEMS + PAGE_SIZE:
        raise Http404
    selection = {}
    for value in raw:
        pk = parse_ascii_int(value, min_value=1)
        if pk is None or pk in selection:
            raise Http404
        selection[pk] = strip_nul(request.POST.get(f"expected_updated_at_{pk}")).strip()[:32]
    too_many = len(selection) > MAX_BULK_ORGANIZE_ITEMS
    if too_many:
        page = (origin.position - 1) // PAGE_SIZE + 1
    if not page:
        raise Http404
    params = origin.filters | {"page": page}
    if not selection:
        return redirect(reverse("project_files", args=[group.pk]) + "?" + urlencode(params))
    context = file_inventory(request.user, group, params, selection=selection)
    context["too_many"] = too_many
    return render(request, "library/project_files.html", context, status=400 if too_many else 200)
