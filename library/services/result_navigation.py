"""Restore a material list without accepting a return URL or storing search history."""

from dataclasses import dataclass

from django.contrib import messages
from django.core import signing
from django.http import QueryDict
from django.shortcuts import redirect
from django.urls import reverse

from library.permissions import accessible_collections, accessible_groups
from library.services.list_navigation import resolve_position
from library.services.validation import MAX_DB_INT32, parse_ascii_int, strip_nul

SALT = "library.results.origin.v1"
MAX_AGE = 86400
LABELS = {
    "home": "返回资料列表",
    "publications": "返回已发表成果",
    "workspace_starred": "返回我的星标",
    "workspace_recent": "返回最近动态",
    "collection_detail": "返回阅读清单",
}
SAVED_FILTER_KEYS = (
    "q",
    "type",
    "group",
    "folder",
    "recursive",
    "category",
    "collection",
    "uploader",
    "tag",
    "tags",
    "record_type",
    "year",
    "year_from",
    "year_to",
    "after",
    "before",
    "document_after",
    "document_before",
    "ext",
    "status",
    "has_file",
    "starred",
    "author",
    "author_role",
    "journal",
    "volume",
    "issue",
    "doi",
    "lifecycle_status",
    "legal_status",
    "project_stage",
    "degree_level",
    "semester",
    "cas_partition",
    "ccf_rank",
    "view",
    "sort",
)


def clean_filters(source, keys=SAVED_FILTER_KEYS, *, max_length=None):
    """Keep false values and repeated tags. Other controls use Django's last value."""
    params = QueryDict(mutable=True)
    for key in keys:
        values = source.getlist(key) if key in {"tags", "tag"} else [source.get(key)]
        for value in values:
            if cleaned := strip_nul(value).strip():
                params.appendlist(key, cleaned[:max_length])
    return params


@dataclass(frozen=True)
class Position:
    key: int
    slot: int
    section: str


def _load(token, salt):
    if token:
        try:
            return signing.loads(token, salt=salt, max_age=MAX_AGE)
        except signing.BadSignature:
            pass
    return None


def result_back(request, material):
    origin = _load(request.GET.get("origin"), SALT)
    if not origin:
        return None
    user_id, material_id, version_id, route, collection, query, page, section, key, slot = origin
    if (user_id, material_id) != (request.user.pk, material.pk) or route not in LABELS:
        return None
    params = QueryDict(query, mutable=True)
    if collection and not accessible_collections(request.user).filter(pk=collection).exists():
        return None
    if route == "publications" and params.get("group"):
        if (
            not accessible_groups(request.user)
            .filter(pk=parse_ascii_int(params["group"], min_value=1, max_value=MAX_DB_INT32))
            .exists()
        ):
            return None
    # Instant list/card switches do not change the query or ordering.
    layout = request.GET.get("layout")
    if route == "home" and layout in {"card", "list"} and params.get("view", "list") in {"card", "list", "cards"}:
        params["view"] = layout
    if page:
        params["page"] = page
    params["locate"] = signing.dumps([user_id, route, collection, key, slot, section], salt=SALT + ".locate")
    path = reverse(route, args=[collection] if collection else [])
    return {
        "url": f"{path}?{params.urlencode()}#result-target",
        "label": LABELS[route],
        "version_changed": version_id != material.current_version_id,
    }


class ResultList:
    """Only a returning request ranks the current authorized queryset, once per list."""

    def __init__(self, request, *, collection=None, route=None, query=None):
        self.request = request
        self.route = route or request.resolver_match.url_name
        self.collection = collection
        keys = {"workspace_recent": ("tab",), "workspace_starred": ("q",), "collection_detail": ()}
        self.filters = clean_filters(request.GET, keys.get(self.route, SAVED_FILTER_KEYS)) if query is None else query
        self.query = self.filters.urlencode()
        self.position = None
        token = _load(request.GET.get("locate"), SALT + ".locate")
        if token and token[:3] == [request.user.pk, self.route, collection]:
            self.position = Position(*token[3:])

    def relocate(self, ordered, *, section="", per_page=20):
        """Redirect only if the result moved across a page boundary."""
        position = self.position
        if not position or section != position.section:
            return None
        if isinstance(ordered, list):
            index = next((i for i, row in enumerate(ordered) if row.pk == position.key), position.slot - 1)
            number = max(0, min(index, len(ordered) - 1)) // per_page + 1
        else:
            _, number = resolve_position(ordered, position.key, position.slot, per_page)
        if str(number) != self.request.GET.get("page"):
            params = self.filters.copy()
            params.update({"page": number, "locate": self.request.GET["locate"]})
            return redirect(f"{reverse(self.route)}?{params.urlencode()}#result-target")
        return None

    def attach(self, rows, *, page=None, section="", accesses=False):
        """Use the access entry's key to distinguish simultaneous visits to one file."""
        start = page.start_index() if page else 1
        position = self.position
        if position and position.section == section and rows:
            target = next((row for row in rows if row.pk == position.key), None)
            if target is None:
                target = rows[min(len(rows) - 1, max(0, position.slot - start))]
                messages.info(self.request, "结果已变化，已定位到当前页的邻近资料。")
            elif rows.index(target) + start != position.slot:
                messages.info(self.request, "结果顺序已变化，已定位到这份资料。")
            (target.material if accesses else target).is_result_target = True
        for slot, row in enumerate(rows, start=start):
            material = row.material if accesses else row
            origin = [
                self.request.user.pk,
                material.pk,
                material.current_version_id,
                self.route,
                self.collection,
                self.query,
                page.number if page else None,
                section,
                row.pk,
                slot,
            ]
            token = signing.dumps(origin, salt=SALT, compress=True)
            material.detail_url = reverse("material_detail", args=[material.pk]) + "?origin=" + token
