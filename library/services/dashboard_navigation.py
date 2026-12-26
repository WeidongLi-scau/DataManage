"""Round-trip a single filtered dashboard page without accepting a destination URL."""

from urllib.parse import urlencode

from django.core import signing
from django.http import Http404
from django.urls import reverse
from django.utils import timezone

from library.permissions import accessible_groups
from library.services.list_navigation import resolve_position

SALT = "library.dashboard.navigation.v1"
PAGE_SIZE = 20


def attach_returns(page, user, group, queue, member, query):
    from library.services.project_dashboard import OUTSIDE, PERSONAL

    params = {"project": group.pk, "queue": queue, "page": page.number}
    if query:
        params["q"] = query
    if member:
        params["member"] = member
    assignments = queue in PERSONAL or queue in OUTSIDE
    for index, item in enumerate(page, start=page.start_index()):
        # Keep the four-element payload readable by older application instances.
        origin = params | {"_position": index} if assignments else params
        item.dashboard_token = signing.dumps(
            [user.pk, item.pk, getattr(item, "meeting_id", None), origin], salt=SALT, compress=True
        )


def dashboard_back(request, *, material_id=None, meeting_id=None):
    """Resolve reassigned work against the current authorized dashboard queue."""
    token = request.GET.get("dashboard")
    if not token:
        return None
    try:
        user_id, item_id, meeting, params = signing.loads(token, salt=SALT)
    except signing.BadSignature:
        return None
    if user_id != request.user.pk or (item_id if meeting is None else None, meeting) != (material_id, meeting_id):
        return None
    from library.services.project_dashboard import OUTSIDE, PERSONAL, drilldown

    queue = params["queue"]
    if queue in PERSONAL or queue in OUTSIDE:
        group = accessible_groups(request.user).only("pk").filter(pk=params["project"]).first()
        if not group:
            return None
        try:
            items = drilldown(
                request.user, group, timezone.localdate(), queue, params.get("member"), params.get("q", "")
            )["results"]
        except Http404:
            # The person may have left the project, or the manager lost permission.
            return None
        # Older signed links stored just the page. Prefer the item, then the
        # same slot (or the first slot on the old page) and finally the last row.
        slot = params.pop("_position", (params["page"] - 1) * PAGE_SIZE + 1)
        item_id, params["page"] = resolve_position(items, item_id, slot, PAGE_SIZE)
    anchor = f"#pd-item-{item_id}" if item_id else ""
    return reverse("project_dashboard") + "?" + urlencode(params) + anchor
