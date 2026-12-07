from ...permissions import (
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_manage_material,
    can_publish_to_group,
    managed_group_id_set,
    requires_public_exposure_confirmation,
    requires_public_upload_confirmation,
)
from ...services import uploads as uploads_service
from ...services.audit import audit_agent_api, build_audit_diff
from ...services.folders import (
    ancestors,
    can_create,
    can_manage_folder,
    clean_name,
    create_folder,
    descendants,
    folder_path,
    get_or_create_folder,
    resolve_upload_folder,
    upload_parts,
    visible_folders,
)
from ...views._helpers import _call_audit, _call_enqueue_index_materials, _call_enqueue_processing, _version_token
from ...views.uploads import _ORIG_SAVE_PUBLICATION, _save_publication
from ..auth import agent_method_dispatch
from ._common import (
    _MAX_ANNOTATION_LEN,
    _MAX_BATCH_ITEMS,
    _MAX_BIB_BYTES,
    _MAX_FOLDER_DEPTH,
    _MAX_FOLDER_PATH_LEN,
    _SHA256_RE,
    _UNSET,
    _folder_depth_and_path,
    _merge_tags,
    _normalize_tags_input,
    _parse_int_list,
    _parse_int_value,
    _parse_multipart_int_list,
    _parse_publication_dict,
    _subtree_max_depth_and_path,
    _user_access_sets,
)
from .annotations import (
    _annotation_delete_view,
    _annotation_update_view,
    _material_annotation_create_view,
    _material_annotations_list_view,
    _resolve_annotation_version,
)
from .batch import _materials_batch_organize_view
from .filters import (
    _extract_filter_query,
    _saved_filter_create_view,
    _saved_filter_delete_view,
    _saved_filter_update_view,
)
from .folders import (
    _folder_delete_view,
    _folder_restore_view,
    _folder_update_view,
    _project_folders_create_view,
)
from .materials import (
    _material_delete_view,
    _material_replace_view,
    _material_restore_view,
    _material_star_view,
    _material_unstar_view,
    _material_update_view,
    _materials_check_hash_view,
    _materials_upload_view,
)
from .publications import _publications_import_bib_view
from .relations import (
    _material_relation_create_view,
    _material_relation_delete_view,
    _material_relations_list_view,
)

materials_check_hash = agent_method_dispatch({"POST": ("write", _materials_check_hash_view)})
materials_upload = agent_method_dispatch({"POST": ("write", _materials_upload_view)})
material_replace = agent_method_dispatch({"POST": ("write", _material_replace_view)})
material_restore = agent_method_dispatch({"POST": ("delete", _material_restore_view)})
materials_batch_organize = agent_method_dispatch({"POST": ("write", _materials_batch_organize_view)})
project_folders = agent_method_dispatch({"POST": ("write", _project_folders_create_view)})
folder_detail = agent_method_dispatch(
    {
        "PATCH": ("write", _folder_update_view),
        "DELETE": ("delete", _folder_delete_view),
    }
)
folder_restore = agent_method_dispatch({"POST": ("delete", _folder_restore_view)})
material_star = agent_method_dispatch(
    {
        "POST": ("write", _material_star_view),
        "DELETE": ("write", _material_unstar_view),
    }
)
saved_filter_detail = agent_method_dispatch(
    {
        "PATCH": ("write", _saved_filter_update_view),
        "DELETE": ("write", _saved_filter_delete_view),
    }
)
material_annotations = agent_method_dispatch(
    {
        "GET": ("read", _material_annotations_list_view),
        "POST": ("write", _material_annotation_create_view),
    }
)
annotation_detail = agent_method_dispatch(
    {
        "PATCH": ("write", _annotation_update_view),
        "DELETE": ("write", _annotation_delete_view),
    }
)
material_relations = agent_method_dispatch(
    {
        "GET": ("read", _material_relations_list_view),
        "POST": ("write", _material_relation_create_view),
    }
)
material_relation_detail = agent_method_dispatch({"DELETE": ("write", _material_relation_delete_view)})
publications_import_bib = agent_method_dispatch({"POST": ("write", _publications_import_bib_view)})

__all__ = [
    "_MAX_ANNOTATION_LEN",
    "_MAX_BATCH_ITEMS",
    "_MAX_BIB_BYTES",
    "_MAX_FOLDER_DEPTH",
    "_MAX_FOLDER_PATH_LEN",
    "_ORIG_SAVE_PUBLICATION",
    "_SHA256_RE",
    "_UNSET",
    "_annotation_delete_view",
    "_annotation_update_view",
    "_call_audit",
    "_call_enqueue_index_materials",
    "_call_enqueue_processing",
    "_extract_filter_query",
    "_folder_delete_view",
    "_folder_depth_and_path",
    "_folder_restore_view",
    "_folder_update_view",
    "_material_annotation_create_view",
    "_material_annotations_list_view",
    "_material_delete_view",
    "_material_relation_create_view",
    "_material_relation_delete_view",
    "_material_relations_list_view",
    "_material_replace_view",
    "_material_restore_view",
    "_material_star_view",
    "_material_unstar_view",
    "_material_update_view",
    "_materials_batch_organize_view",
    "_materials_check_hash_view",
    "_materials_upload_view",
    "_merge_tags",
    "_normalize_tags_input",
    "_parse_int_list",
    "_parse_int_value",
    "_parse_multipart_int_list",
    "_parse_publication_dict",
    "_project_folders_create_view",
    "_publications_import_bib_view",
    "_resolve_annotation_version",
    "_save_publication",
    "_saved_filter_create_view",
    "_saved_filter_delete_view",
    "_saved_filter_update_view",
    "_subtree_max_depth_and_path",
    "_user_access_sets",
    "_version_token",
    "accessible_collections",
    "accessible_groups",
    "accessible_materials",
    "ancestors",
    "annotation_detail",
    "audit_agent_api",
    "build_audit_diff",
    "can_create",
    "can_manage_folder",
    "can_manage_material",
    "can_publish_to_group",
    "clean_name",
    "create_folder",
    "descendants",
    "folder_detail",
    "folder_path",
    "folder_restore",
    "get_or_create_folder",
    "managed_group_id_set",
    "material_annotations",
    "material_relation_detail",
    "material_relations",
    "material_replace",
    "material_restore",
    "material_star",
    "materials_batch_organize",
    "materials_check_hash",
    "materials_upload",
    "project_folders",
    "publications_import_bib",
    "requires_public_exposure_confirmation",
    "requires_public_upload_confirmation",
    "resolve_upload_folder",
    "saved_filter_detail",
    "upload_parts",
    "uploads_service",
    "visible_folders",
]
