from django import template

from library.permissions import accessible_groups, is_unrestricted_staff
from library.services.folders import folder_path

register = template.Library()


@register.simple_tag(takes_context=True)
def archive_location(context, material):
    folder = material.folder
    if not folder or folder.deleted_at is not None:
        return None
    request = context.get("request")
    user = getattr(request, "user", None)
    if user is not None and is_unrestricted_staff(user):
        if not folder.group.is_active:
            return None
    else:
        allowed_group_ids = context.get("allowed_group_ids")
        if allowed_group_ids is None:
            allowed_group_ids = context.render_context.get("_allowed_group_ids")
            if allowed_group_ids is None:
                if not request:
                    return None
                allowed_group_ids = set(accessible_groups(user).values_list("pk", flat=True))
                context.render_context["_allowed_group_ids"] = allowed_group_ids
        if folder.group_id not in allowed_group_ids:
            return None
    folder_path_map = context.get("folder_path_map")
    if folder_path_map is not None and folder.pk in folder_path_map:
        return {"folder": folder, "path": folder_path_map[folder.pk]}
    path_cache = context.render_context.setdefault("_folder_path_cache", {})
    if folder.pk not in path_cache:
        path_cache[folder.pk] = folder_path(folder)
    return {"folder": folder, "path": path_cache[folder.pk]}
