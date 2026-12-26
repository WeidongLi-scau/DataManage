"""Project file inventory. Only call with a verified, accessible project."""

from dataclasses import dataclass, replace
from urllib.parse import urlencode

from django.core import signing
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import Http404
from django.urls import reverse

from ..models import Material
from ..permissions import (
    accessible_groups,
    accessible_materials,
    can_publish_to_group,
    manageable_material_ids,
    managed_group_id_set,
    visible_group_id_set,
)
from .folders import DEFAULT_INBOX_NAME, annotate_folder_material_counts, build_folder_path_map, folder_choices
from .list_navigation import resolve_position
from .material_ops import MAX_BULK_ORGANIZE_ITEMS, version_token_for_datetime
from .material_query import apply_material_queryset_sort, is_material_previewable, resolve_folder_filter_ids
from .validation import parse_ascii_int, strip_nul

LOCATIONS = {"all": "全部资料", "filed": "已入目录", "inbox": "待整理", "shared": "跨项目共享"}
SORTS = {
    "-updated_at": "最近更新",
    "title": "资料标题",
    "original_name": "原文件名",
    "-file_size": "文件从大到小",
    "file_size": "文件从小到大",
}
SALT = "library.project-files.v1"
ORIGIN_SALT = "library.project-files.origin.v1"
PAGE_SIZE = 25


def location_filter(location, group_id):
    """Partition project materials by their canonical storage location."""
    inbox = Q(folder__isnull=True) | Q(
        folder__group_id=group_id, folder__parent_id__isnull=True, folder__normalized_name=DEFAULT_INBOX_NAME
    )
    if location == "inbox":
        return inbox
    if location == "shared":
        return Q(folder__isnull=False) & ~Q(folder__group_id=group_id)
    if location == "filed":
        return Q(folder__group_id=group_id) & ~inbox
    return Q()


def attach_shared_paths(items, allowed_group_ids):
    """A shared material does not by itself grant access to its source folders."""
    permitted = set(allowed_group_ids) if allowed_group_ids is not None else None
    paths = build_folder_path_map(
        item.folder_id
        for item in items
        if item.folder.group.is_active and (permitted is None or item.folder.group_id in permitted)
    )
    for item in items:
        item.visible_path = paths.get(item.folder_id)


def _filter_files(qs, group, folders, params):
    by_id = {folder.pk: folder for folder in folders}
    selected = None
    filters = {}
    if folder_id := params.get("folder"):
        selected = by_id.get(parse_ascii_int(folder_id))
        if selected is None:
            raise Http404
        direct = params.get("scope") == "direct"
        filters["folder"] = selected.pk
        if direct:
            filters["scope"] = "direct"
        qs = qs.filter(folder_id__in=resolve_folder_filter_ids(selected.pk, folders, recursive=not direct))
    if query := strip_nul(params.get("q")).strip()[:160]:
        filters["q"] = query
        matches = [f.pk for f in folders if query.casefold() in f.display_path.casefold()]
        qs = qs.filter(
            Q(title__icontains=query)
            | Q(current_version__original_name__icontains=query)
            | Q(tags__icontains=query)
            | Q(folder_id__in=matches)
        )
    if (record_type := params.get("record_type")) in Material.RecordType.values:
        filters["record_type"] = record_type
        qs = qs.filter(record_type=record_type)
    if (lock := params.get("lock")) in {"locked", "unlocked"}:
        filters["lock"] = lock
        # A source project's directory locks are outside this project's scope.
        local = qs.exclude(location_filter("shared", group.pk))
        locked = Q(is_locked=True) | Q(folder_id__in=[f.pk for f in folders if f.tree_is_locked])
        qs = local.filter(locked) if lock == "locked" else local.exclude(locked)
    return qs, selected, filters


def inventory_targets(user, group, folders, managed_ids):
    """Use folder_choices' inherited locks. Every target is rechecked at write time."""
    if managed_ids is None or group.pk in managed_ids:
        return folders
    if not can_publish_to_group(user, group):
        return []
    return [folder for folder in folders if not folder.tree_is_locked]


def _prepare_page(user, group, folders, page, params):
    local = {folder.pk: folder for folder in folders}
    shared, candidates = [], []
    for item in page:
        item.is_shared = bool(item.folder_id and item.folder.group_id != group.pk)
        if item.is_shared:
            shared.append(item)
        else:
            candidates.append(item)
            folder = local.get(item.folder_id)
            item.visible_path = folder.display_path if folder else ""
            if item.is_locked:
                item.lock_reason = "资料锁定"
            elif folder and folder.tree_is_locked:
                item.lock_reason = "目录锁定" if folder.is_locked else "上级目录锁定"
    if shared:
        attach_shared_paths(shared, visible_group_id_set(user))
    movable = set()
    no_destination = False
    if candidates:
        managed = managed_group_id_set(user)
        movable = manageable_material_ids(user, candidates, managed_group_ids=managed)
        if movable and not inventory_targets(user, group, folders, managed):
            no_destination = True
            movable.clear()
    for position, item in enumerate(page, start=page.start_index()):
        item.can_move = item.pk in movable
        if item.can_move:
            item.expected_updated_token = version_token_for_datetime(item.updated_at)
        item.is_previewable = is_material_previewable(item)
        # Older detail views unpack four fields and ignore extra query parameters.
        origin = params | {"_position": position}
        item.files_token = signing.dumps([user.pk, item.pk, group.pk, origin], salt=SALT, compress=True)
    return len(movable), no_destination


def _restore_selection(user, group, page, selection):
    """Carry explicit snapshots, never a live query for all matching records."""
    others = selection.copy()
    for item in page:
        if item.pk in others:
            if not item.can_move:
                raise Http404
            item.selected_for_move = True
            item.expected_updated_token = others.pop(item.pk)
    if others:
        visible = accessible_materials(user, allowed_group_ids={group.pk})
        rows = list(
            visible.filter(pk__in=others)
            .exclude(location_filter("shared", group.pk))
            .select_related(None)
            .defer(None)
            .select_related("folder__group")
            .only(
                "id",
                "uploaded_by_id",
                "is_locked",
                "folder__parent_id",
                "folder__is_locked",
                "folder__group__is_active",
            )
        )
        if manageable_material_ids(user, rows) != set(others):
            raise Http404
    return others


def file_inventory(user, group, params, *, selection=None):
    folders = folder_choices(user, group, group_verified=True)
    annotate_folder_material_counts(user, folders, allowed_group_ids={group.pk})
    # allowed_group_ids limits the EXISTS membership check to this exact project, even for staff.
    visible = accessible_materials(user, allowed_group_ids={group.pk})
    matches, selected, filters = _filter_files(visible, group, folders, params)
    counts = matches.aggregate(
        **{key: Count("pk", filter=location_filter(key, group.pk)) for key in LOCATIONS if key != "all"}
    )
    counts["all"] = sum(counts.values())
    location = params.get("location", "all")
    if location not in LOCATIONS:
        location = "all"
    if (sort := params.get("sort")) in SORTS and sort != "-updated_at":
        filters["sort"] = sort
    tabs = []
    for key, label in LOCATIONS.items():
        values = {**filters, "location": key} if key != "all" else filters
        tabs.append({"label": label, "count": counts[key], "current": key == location, "query": urlencode(values)})
    if location != "all":
        filters["location"] = location
    results = matches.filter(location_filter(location, group.pk)).select_related("folder__group")
    ordered = apply_material_queryset_sort(results, filters.get("sort", "-updated_at"))
    paginator = Paginator(ordered, PAGE_SIZE)
    # Reuse the counts from the tab query instead of counting the same rows again.
    paginator.count = counts[location]
    page = paginator.get_page(parse_ascii_int(params.get("page"), min_value=1) or 1)
    page.object_list = list(page.object_list)
    movable_count, no_destination = _prepare_page(user, group, folders, page, {**filters, "page": page.number})
    others = _restore_selection(user, group, page, selection) if selection else {}
    return {
        "other_selections": others,
        "selection_limit": MAX_BULK_ORGANIZE_ITEMS,
        "group": group,
        "folders": folders,
        "selected": selected,
        "filters": filters,
        "location": location,
        "counts": counts,
        "tabs": tabs,
        "record_types": Material.RecordType.choices,
        "sorts": SORTS,
        "page_obj": page,
        "movable_count": movable_count,
        "no_destination": no_destination,
        "files_origin": InventoryOrigin(
            user.pk, group.pk, filters, max(1, page.start_index()), [item.pk for item in page]
        ).token()
        if movable_count or others
        else None,
        "filter_query": urlencode(filters),
        "is_filtered": bool(filters.keys() - {"sort"}),
    }


@dataclass(frozen=True)
class InventoryOrigin:
    """A location in a sorted inventory. Never use the row IDs to authorize a move."""

    user_id: int
    group_id: int
    filters: dict
    position: int
    rows: list[int]
    destination: int | None = None

    def token(self):
        return signing.dumps(vars(self), salt=ORIGIN_SALT, compress=True)

    @classmethod
    def read(cls, token, user, group):
        if not token:
            return None
        try:
            origin = cls(**signing.loads(token, salt=ORIGIN_SALT))
        except signing.BadSignature:
            return None
        if (origin.user_id, origin.group_id) == (user.pk, group.pk):
            return origin
        return None

    def for_selection(self, items):
        selected = {item.pk for item in items}
        for offset, pk in enumerate(self.rows):
            if pk in selected:
                return replace(self, rows=[pk], position=self.position + offset)
        # A batch may consist entirely of files from other pages.
        return replace(self, rows=self.rows[:1])

    def destination_url(self, folder):
        path = reverse("folder_browse", args=[folder.group_id, folder.pk])
        return path + "?" + urlencode({"from_files": replace(self, destination=folder.pk).token()})

    def resume_url(self):
        # Resolve on click, as another tab can change the result during confirmation.
        return reverse("project_files", args=[self.group_id]) + "?" + urlencode({"resume": self.token()})

    def resolve(self, user, group):
        """Called only after checking the current user's access to group."""
        folders = folder_choices(user, group, group_verified=True)
        params = self.filters.copy()
        if "folder" in params and not any(f.pk == params["folder"] for f in folders):
            params.pop("folder")
            params.pop("scope", None)
        visible = accessible_materials(user, allowed_group_ids={group.pk})
        matches, _, filters = _filter_files(visible, group, folders, params)
        if location := params.get("location"):
            filters["location"] = location
            matches = matches.filter(location_filter(location, group.pk))
        if sort := params.get("sort"):
            filters["sort"] = sort
        ordered = apply_material_queryset_sort(matches, sort or "-updated_at")
        item_id, filters["page"] = resolve_position(
            ordered, self.rows[0] if self.rows else None, self.position, PAGE_SIZE
        )
        anchor = f"#file-{item_id}" if item_id else ""
        return reverse("project_files", args=[group.pk]) + "?" + urlencode(filters) + anchor


def files_back(request, material_id):
    """Accept detail links from before precise row positions were added."""
    token = request.GET.get("files")
    if not token:
        return None
    try:
        user_id, item_id, group_id, filters = signing.loads(token, salt=SALT)
    except signing.BadSignature:
        return None
    if user_id != request.user.pk or item_id != material_id:
        return None
    group = accessible_groups(request.user).filter(pk=group_id).first()
    if not group:
        return None
    start = (filters.pop("page") - 1) * PAGE_SIZE + 1
    origin = InventoryOrigin(user_id, group_id, filters, filters.pop("_position", start), [item_id])
    return origin.resolve(request.user, group)
