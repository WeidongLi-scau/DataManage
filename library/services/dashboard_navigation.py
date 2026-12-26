"""Round-trip a single filtered dashboard page without accepting a destination URL."""

from urllib.parse import urlencode

from django.core import signing
from django.urls import reverse

SALT = "library.dashboard.navigation.v1"


def attach_returns(page, user, group, queue, member, query):
    params = {"project": group.pk, "queue": queue, "page": page.number}
    if query:
        params["q"] = query
    if member:
        params["member"] = member
    for item in page:
        item.dashboard_token = signing.dumps(
            [user.pk, item.pk, getattr(item, "meeting_id", None), params], salt=SALT, compress=True
        )


def dashboard_back(request, *, material_id=None, meeting_id=None):
    """The destination checks current project and member access on every visit."""
    token = request.GET.get("dashboard")
    if not token:
        return None
    try:
        user_id, item_id, meeting, params = signing.loads(token, salt=SALT)
    except signing.BadSignature:
        return None
    if user_id != request.user.pk or (item_id if meeting is None else None, meeting) != (material_id, meeting_id):
        return None
    return reverse("project_dashboard") + "?" + urlencode(params) + f"#pd-item-{item_id}"
