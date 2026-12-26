from datetime import timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from ..permissions import manageable_groups
from ..services import review_dispatch as dispatch
from ..services.material_ops import BulkOrganizeError
from ..services.validation import parse_ascii_int, strip_nul
from ._helpers import _call_enqueue_index_materials


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def review_dispatch(request):
    user = request.user
    today = timezone.localdate()
    projects = list(manageable_groups(user).order_by("name", "pk"))
    if not projects:
        raise Http404
    queue = dispatch.pending(user)
    counts = dict(queue.order_by().values_list("groups__pk").annotate(total=Count("pk")))
    for project in projects:
        project.pending = counts.get(project.pk, 0)
    projects.sort(key=lambda g: -g.pending)
    group = projects[0]
    if request.GET.get("project"):
        project_id = parse_ascii_int(request.GET["project"], min_value=1)
        group = next((g for g in projects if g.pk == project_id), None)
        if not group:
            raise Http404
    queue = queue.filter(groups=group)
    due = request.GET.get("due", "")
    query = strip_nul(request.GET.get("q", "")).strip()[:120]
    if query:
        queue = queue.filter(title__icontains=query)
    conditions = {"none": {"due_date": None}, "late": {"due_date__lt": today}, "today": {"due_date": today}}
    if due in conditions:
        queue = queue.filter(**conditions[due])
    else:
        due = ""
    filters = {"project": group.pk}
    if query:
        filters["q"] = query
    if due:
        filters["due"] = due
    url = reverse("review_dispatch") + "?" + urlencode(filters)
    page = Paginator(queue, dispatch.PAGE_SIZE).get_page(request.GET.get("page"))
    context = dict(group=group, projects=projects, today=today, due=due, query=query, page=page, url=url)
    template = "library/review_dispatch.html"
    plan = None
    preview = False
    error = ""
    try:
        if request.method == "POST":
            action = request.POST.get("action")
            if action not in ("preview", "confirm", "edit"):
                raise Http404
            expected, plan = dispatch.read_ticket(user, group, request.POST.get("ticket", ""), action)
            if action == "confirm":
                count = dispatch.apply_plan(user, group, expected, plan, today, _call_enqueue_index_materials)
                messages.success(request, f"已指派 {count} 份资料。")
                return redirect(url)
            items = dispatch.restore_items(user, group, expected)
        else:
            items = list(page)
        people, loads, rows = dispatch.roster(user, group, items, today)
        if request.method == "POST":
            if action == "preview":
                plan = dispatch.parse_selection(request.POST, rows)
            error = dispatch.project_rows(rows, plan, today)
            preview = action == "preview" and not error
    except (dispatch.PlanChanged, BulkOrganizeError):
        return render(request, template, dict(context, conflict=True), status=409)
    stats = dispatch.projections(people, loads, rows)
    context.update(
        filtered=bool(query or due),
        rows=rows,
        stats=stats,
        scale=max([s["after"] for s in stats] + [1]),
        preview=preview,
        error=error,
        plan=plan,
        has_options=any(row.options for row in rows),
        batch=dispatch.batch_summary(rows, today),
        quick_dates=[(days, today + timedelta(days=days)) for days in (3, 7)],
        next_project=next((p for p in projects if p.pk != group.pk and p.pending), None),
        ticket=dispatch.ticket(user, group, items, plan if preview else None),
    )
    return render(request, template, context, status=400 if error else 200)
