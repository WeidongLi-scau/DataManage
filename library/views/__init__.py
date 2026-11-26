from django.contrib.auth import authenticate
from django.db import connections

from ..services.search import enqueue_index_versions, search_materials
from ._helpers import (
    _audit,
    _enqueue_processing,
    _group_queryset,
    audit,
    collection_manager_view,
    selected_materials,
    staff_view,
)
from .auth import (
    _get_client_ip,
    first_password_change,
    login_view,
    logout_view,
    personal_settings,
    reset_member_password,
)
from .directories import (
    batch_folders,
    browse,
    folder_action,
    folder_download,
    folder_restore,
    move_materials,
    subtree_records,
)
from .files import _preview_asset, download_material, preview_content, preview_material
from .management import (
    manage_categories,
    manage_collections,
    manage_groups,
    manage_journals,
    manage_users,
    management_home,
)
from .materials import (
    _can_retry_version,
    delete_material,
    edit_material,
    material_detail,
    recycle_bin,
    replace_material,
    restore_material,
    retry_processing,
)
from .search import home
from .system import health, system_status
from .uploads import _save_publication, my_upload_batches, parse_bibtex, upload, upload_batch_detail
from .workflows import bulk_materials, projects, publications, restore_version

__all__ = [
    "authenticate",
    "connections",
    "search_materials",
    "enqueue_index_versions",
    "_enqueue_processing",
    "_get_client_ip",
    "_audit",
    "audit",
    "_group_queryset",
    "_save_publication",
    "_can_retry_version",
    "_preview_asset",
    "staff_view",
    "collection_manager_view",
    "selected_materials",
    "subtree_records",
    "login_view",
    "first_password_change",
    "logout_view",
    "personal_settings",
    "reset_member_password",
    "home",
    "upload",
    "upload_batch_detail",
    "my_upload_batches",
    "parse_bibtex",
    "retry_processing",
    "material_detail",
    "edit_material",
    "replace_material",
    "delete_material",
    "recycle_bin",
    "restore_material",
    "download_material",
    "preview_material",
    "preview_content",
    "browse",
    "folder_action",
    "move_materials",
    "folder_download",
    "folder_restore",
    "batch_folders",
    "projects",
    "restore_version",
    "bulk_materials",
    "publications",
    "management_home",
    "manage_users",
    "manage_groups",
    "manage_collections",
    "manage_categories",
    "manage_journals",
    "health",
    "system_status",
]
