"""Directory page sections shared with the project overview and inventory."""

from urllib.parse import urlencode

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q

from ..models import Folder, FolderTemplate
from ..permissions import accessible_materials, can_apply_folder_template
from .folders import DEFAULT_INBOX_NAME, preview_folder_template_application
from .material_ops import version_token_for_datetime
from .material_query import annotate_material_display_flags, apply_material_queryset_sort
from .project_files import attach_shared_paths, location_filter
from .validation import parse_ascii_int


def directory_page_queries(params, *, query, scope, sort_key):
    """Keep the other lists in place when changing one page."""
    filters = {"q": query, "scope": scope, "sort": sort_key}
    page_keys = ("page", "folder_page", "unfiled_page", "cross_page")
    filters.update({key: parse_ascii_int(params.get(key), min_value=1) for key in page_keys})
    return {
        "filter_query" if key == "page" else f"{key}_base_query": urlencode(
            {k: v for k, v in filters.items() if k != key and v}
        )
        for key in page_keys
    }


def _section_page(queryset, sort_key, number):
    page = Paginator(apply_material_queryset_sort(queryset, sort_key), 20).get_page(
        parse_ascii_int(number, min_value=1) or 1
    )
    page.object_list = list(page.object_list)
    return page


def directory_root_sections(
    user, group, params, *, sort_key, allowed_group_ids, managed_ids, folder_path_map, writable_folders
):
    visible = accessible_materials(user, allowed_group_ids=allowed_group_ids).filter(groups=group)
    inbox = _section_page(
        visible.filter(location_filter("inbox", group.pk)).select_related(
            "folder__group", "category", "publication__journal"
        ),
        sort_key,
        params.get("unfiled_page"),
    )
    # Moving into the default inbox would leave the item on the same list.
    targets = [
        folder
        for folder in writable_folders
        if folder.parent_id is not None or folder.normalized_name != DEFAULT_INBOX_NAME
    ]
    annotate_material_display_flags(
        inbox.object_list,
        user,
        allowed_group_id_set={group.pk},
        managed_ids=managed_ids,
        folder_path_map=folder_path_map,
    )
    for item in inbox:
        if not item.folder_id:
            item.visible_path = "未指定文件夹"
        item.can_move = item.can_manage and bool(targets)
        if item.can_move:
            item.expected_updated_token = version_token_for_datetime(item.updated_at)

    shared = _section_page(
        visible.filter(location_filter("shared", group.pk))
        .select_related(None)
        .prefetch_related(None)
        .defer(None)
        .select_related("folder__group")
        .only("title", "folder__group__is_active"),
        sort_key,
        params.get("cross_page"),
    )
    attach_shared_paths(shared.object_list, allowed_group_ids)

    return {
        "unfiled_page_obj": inbox,
        "unfiled_count": inbox.paginator.count,
        "unfiled_targets": targets,
        "unfiled_movable_count": sum(item.can_move for item in inbox),
        "cross_page_obj": shared,
        "cross_materials": shared.object_list,
    }


def directory_template_context(user, group, params, progress, *, folder=None, all_folders=None):
    """Reuse the directory tree when browsing, and fetch only binding existence on the overview."""
    can_apply = can_apply_folder_template(user, group, target_folder=folder)
    templates = []
    preview_id = parse_ascii_int(params.get("preview_template_id"), min_value=1) or 0
    preview = None
    if can_apply:
        templates = list(
            FolderTemplate.objects.filter(is_active=True)
            .filter(Q(group__isnull=True) | Q(group=group))
            .order_by("group_id", "name", "pk")
        )
        selected = next((item for item in templates if item.pk == preview_id), None)
        if selected:
            try:
                preview = preview_folder_template_application(user, group, selected, parent_folder=folder)
            except (ValidationError, PermissionDenied):
                preview = None
    if all_folders is not None:
        bound = any(item.template_id for item in all_folders)
    else:
        bound = (
            can_apply and Folder.objects.filter(group=group, deleted_at__isnull=True, template__isnull=False).exists()
        )
    return {
        "can_apply_templates": can_apply,
        "folder_templates": templates,
        "preview_template_id": preview_id,
        "template_preview": preview,
        "has_bound_templates": bound,
        "deliverable_missing_count": sum(1 for item in progress["items"] if item.get("missing")) if progress else 0,
        "deliverable_progress": progress,
    }
