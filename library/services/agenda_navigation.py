"""Signed, user-bound web origins. Calendar links never use these parameters."""

from dataclasses import dataclass, replace
from urllib.parse import urlencode

from django.core import signing
from django.urls import reverse
from django.utils import timezone

from library.permissions import accessible_groups
from library.services.agenda import PAGE_SIZE, agenda_position
from library.services.task_calendar import agenda_item_url

SALT = "library.agenda.navigation.v1"


@dataclass(frozen=True)
class AgendaOrigin:
    user_id: int
    source: str
    item_id: int
    parent_id: int | None
    filters: dict
    position: int
    review_due: str | None = None

    def params(self):
        return urlencode({"agenda": signing.dumps(vars(self), salt=SALT, compress=True)})

    def url(self):
        row = dict(source=self.source, item_id=self.item_id, project_id=self.parent_id, parent_id=self.parent_id)
        path, sep, anchor = agenda_item_url(row).partition("#")
        return path + ("&" if "?" in path else "?") + self.params() + sep + anchor

    def back(self):
        params = self.filters | {"page": (self.position - 1) // PAGE_SIZE + 1}
        return reverse("my_agenda") + "?" + urlencode(params) + f"#agenda-{self.source}-{self.item_id}"

    def resolve_back(self, user):
        row = agenda_position(user, self.filters, timezone.localdate(), self.source, self.item_id, self.position)
        if row:
            source, item_id, position = row
            return replace(self, position=position, source=source, item_id=item_id).back()
        return reverse("my_agenda") + "?" + urlencode(self.filters | {"page": 1})


def attach_origins(user, data, page, items):
    filters = {"q": data["query"], "due": data["due"], "source": data["source"]}
    if data["project"]:
        filters["project"] = data["project"].pk
    filters = {key: value for key, value in filters.items() if value}
    for position, row in enumerate(items, start=page.start_index()):
        parent = row["parent_id"] if row["source"] == "meeting" else row["project_id"]
        origin = AgendaOrigin(user.pk, row["source"], row["item_id"], parent, filters, position)
        row["url"] = origin.url()


def agenda_origin(request, source, item_id, parent_id=None):
    token = request.GET.get("agenda")
    if not token:
        return None
    try:
        origin = AgendaOrigin(**signing.loads(token, salt=SALT))
    except signing.BadSignature:
        return None
    if (origin.user_id, origin.source, origin.parent_id) != (request.user.pk, source, parent_id):
        return None
    if source != "meeting" and origin.item_id != item_id:
        return None
    if project := origin.filters.get("project"):
        if not accessible_groups(request.user).filter(pk=project).exists():
            return None
    return origin
