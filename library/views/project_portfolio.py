from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from library.services.project_portfolio import portfolio
from library.services.validation import strip_nul


@login_required
@never_cache
@require_GET
def project_portfolio(request):
    query = strip_nul(request.GET.get("q")).strip()[:120]
    today = timezone.localdate()
    data = portfolio(request.user, today, query)
    for key in ("projects", "team"):
        page = f"{key}_page"
        data[page] = Paginator(data[key], 20).get_page(request.GET.get(page))
    return render(request, "library/project_portfolio.html", dict(today=today, query=query, **data))
