from django.conf import settings

from ...models import (
    Material,
    MaterialRelation,
    MaterialVersion,
    RecentMaterialAccess,
    SavedFilter,
    StarredMaterial,
    UploadBatch,
)
from ...permissions import (
    accessible_collections,
    accessible_groups,
    accessible_materials,
    accessible_recycle_bin_materials,
    can_manage_material,
    can_restore_deleted_material,
    is_restricted_security_role,
    managed_group_id_set,
)
from ...services.archives import (
    build_archive_member_response,
    detect_archive_format,
    inspect_archive,
)
from ...services.audit import audit_agent_api
from ...services.diff import diff_material_versions
from ...services.exports import (
    MAX_COMPILATION_ITEMS,
    bibliography,
    build_collection_zip,
    build_compilation_bundle,
    build_folder_archive_zip,
    export_response,
    format_citation_apa,
    format_citation_gbt7714,
    search_export_response,
)
from ...services.folders import (
    build_folder_path_map,
    can_create,
    folder_choices,
    folder_material_counts,
    visible_folders,
)
from ...services.graph import build_material_relation_graph
from ...services.material_query import (
    MATERIAL_SORT_KEYS,
    VALID_LIFECYCLE_STATUS_FILTERS,
    VALID_MATERIAL_STATUS_FILTERS,
    PublicationFilterValidationError,
    apply_material_list_filters,
    apply_material_list_sort,
    apply_material_queryset_filters,
    apply_material_queryset_sort,
    build_meili_material_filters,
    compute_contextual_facets,
    effective_document_date,
    map_sort_to_meili,
    normalize_cas_partition,
    normalize_ccf_rank,
    parse_year_bound,
    resolve_material_snippets,
    resolve_starred_ids,
    validate_year_range,
    year_date_bounds,
)
from ...services.notifications import (
    accessible_notifications,
    sanitize_notifications_for_user,
    unread_notification_count,
)
from ...services.preview import (
    TEXT_PREVIEW_EXTENSIONS,
    build_zip_member_response,
    list_zip_entries,
    read_bounded_text,
)
from ...services.search import (
    find_similar_materials,
    search_collection_candidate_materials,
    search_materials,
    search_materials_page,
    search_passages_page,
)
from ...services.search.passages import get_version_matched_pages
from ...services.validation import MAX_DB_INT32, parse_ascii_int, parse_safe_date, strip_nul
from ...services.watermark import is_watermark_required_for_material
from ...views._helpers import _is_search_materials_patched
from ...views.files import _build_file_response, _build_watermarked_pdf_response, _should_record_file_access
from ..auth import agent_method_dispatch
from ._common import (
    _DELETED_MATERIAL_FIELDS,
    _MATERIAL_ALLOWED_SORTS,
    _MATERIAL_LIST_FIELDS,
    _PUBLICATION_EXPORT_FORMATS,
    _RECENT_TABS,
    _SAFE_EXTENSION_RE,
    _apply_list_sort,
    _enrich_publication_payload,
    _enrich_version_payload,
    _item_document_date,
    _material_status_value,
    _paginate_sequence,
    _parse_fields_or_error,
    _parse_optional_bool,
    _parse_optional_date,
    _parse_optional_int,
    _parse_pagination,
    _parse_tag_filters,
    _query_and_filter_materials,
    _user_access_context,
)
from .archives_diff import (
    _material_diff_view,
    _material_zip_entries_view,
    _material_zip_entry_download_view,
)
from .journals import (
    _journal_detail_view,
    _journal_io_export_view,
    _journals_list_view,
)
from .materials import (
    _collection_candidate_materials_view,
    _material_detail_view,
    _material_download_view,
    _material_graph_view,
    _material_preview_page_matches_view,
    _material_similar_view,
    _material_text_view,
    _materials_deleted_view,
    _materials_export_view,
    _materials_list_view,
    _materials_suggested_metadata_view,
)
from .publications import (
    _collection_export_view,
    _format_citations_response,
    _parse_publication_ids,
    _publications_compile_view,
    _publications_list_view,
)
from .workspace import (
    _batch_status_view,
    _folder_download_view,
    _notifications_list_view,
    _project_tree_view,
    _saved_filters_list_view,
    _search_passages_view,
    _workspace_recent_view,
    _workspace_starred_view,
)

materials_list = agent_method_dispatch({"GET": ("read", _materials_list_view)})
materials_deleted = agent_method_dispatch({"GET": ("read", _materials_deleted_view)})
material_detail = agent_method_dispatch({"GET": ("read", _material_detail_view)})
material_text = agent_method_dispatch({"GET": ("read", _material_text_view)})
material_download = agent_method_dispatch({"GET": ("read", _material_download_view)})
material_zip_entries = agent_method_dispatch({"GET": ("read", _material_zip_entries_view)})
material_zip_entry_download = agent_method_dispatch({"GET": ("read", _material_zip_entry_download_view)})
material_preview_page_matches = agent_method_dispatch({"GET": ("read", _material_preview_page_matches_view)})
material_diff = agent_method_dispatch({"GET": ("read", _material_diff_view)})
material_similar = agent_method_dispatch({"GET": ("read", _material_similar_view)})
material_graph = agent_method_dispatch({"GET": ("read", _material_graph_view)})
batch_detail = agent_method_dispatch({"GET": ("read", _batch_status_view)})
batch_status = agent_method_dispatch({"GET": ("read", _batch_status_view)})
project_tree = agent_method_dispatch({"GET": ("read", _project_tree_view)})
folder_download = agent_method_dispatch({"GET": ("read", _folder_download_view)})
collection_candidate_materials = agent_method_dispatch({"GET": ("read", _collection_candidate_materials_view)})
notifications_list = agent_method_dispatch({"GET": ("read", _notifications_list_view)})
search_passages = agent_method_dispatch({"GET": ("read", _search_passages_view)})
workspace_starred = agent_method_dispatch({"GET": ("read", _workspace_starred_view)})
workspace_recent = agent_method_dispatch({"GET": ("read", _workspace_recent_view)})
saved_filters_list = agent_method_dispatch({"GET": ("read", _saved_filters_list_view)})
publications_list = agent_method_dispatch({"GET": ("read", _publications_list_view)})
publications_compile = agent_method_dispatch({"GET": ("read", _publications_compile_view)})
collection_export = agent_method_dispatch({"GET": ("read", _collection_export_view)})
materials_export = agent_method_dispatch({"GET": ("read", _materials_export_view)})
materials_suggested_metadata = agent_method_dispatch({"GET": ("read", _materials_suggested_metadata_view)})

__all__ = [
    "MATERIAL_SORT_KEYS",
    "MAX_COMPILATION_ITEMS",
    "MAX_DB_INT32",
    "TEXT_PREVIEW_EXTENSIONS",
    "VALID_LIFECYCLE_STATUS_FILTERS",
    "VALID_MATERIAL_STATUS_FILTERS",
    "Material",
    "MaterialRelation",
    "MaterialVersion",
    "PublicationFilterValidationError",
    "RecentMaterialAccess",
    "SavedFilter",
    "StarredMaterial",
    "UploadBatch",
    "_DELETED_MATERIAL_FIELDS",
    "_MATERIAL_ALLOWED_SORTS",
    "_MATERIAL_LIST_FIELDS",
    "_PUBLICATION_EXPORT_FORMATS",
    "_RECENT_TABS",
    "_SAFE_EXTENSION_RE",
    "_apply_list_sort",
    "_batch_status_view",
    "_build_file_response",
    "_build_watermarked_pdf_response",
    "_collection_candidate_materials_view",
    "_collection_export_view",
    "_enrich_publication_payload",
    "_enrich_version_payload",
    "_folder_download_view",
    "_format_citations_response",
    "_is_search_materials_patched",
    "_item_document_date",
    "_journal_detail_view",
    "_journal_io_export_view",
    "_journals_list_view",
    "_material_detail_view",
    "_material_diff_view",
    "_material_download_view",
    "_material_graph_view",
    "_material_preview_page_matches_view",
    "_material_similar_view",
    "_material_status_value",
    "_material_text_view",
    "_material_zip_entries_view",
    "_material_zip_entry_download_view",
    "_materials_deleted_view",
    "_materials_export_view",
    "_materials_list_view",
    "_materials_suggested_metadata_view",
    "_notifications_list_view",
    "_paginate_sequence",
    "_parse_fields_or_error",
    "_parse_optional_bool",
    "_parse_optional_date",
    "_parse_optional_int",
    "_parse_pagination",
    "_parse_publication_ids",
    "_parse_tag_filters",
    "_project_tree_view",
    "_publications_compile_view",
    "_publications_list_view",
    "_query_and_filter_materials",
    "_saved_filters_list_view",
    "_search_passages_view",
    "_should_record_file_access",
    "_user_access_context",
    "_workspace_recent_view",
    "_workspace_starred_view",
    "accessible_collections",
    "accessible_groups",
    "accessible_materials",
    "accessible_notifications",
    "accessible_recycle_bin_materials",
    "agent_method_dispatch",
    "apply_material_list_filters",
    "apply_material_list_sort",
    "apply_material_queryset_filters",
    "apply_material_queryset_sort",
    "audit_agent_api",
    "batch_detail",
    "batch_status",
    "bibliography",
    "build_archive_member_response",
    "build_collection_zip",
    "build_compilation_bundle",
    "build_folder_archive_zip",
    "build_folder_path_map",
    "build_material_relation_graph",
    "build_meili_material_filters",
    "build_zip_member_response",
    "can_create",
    "can_manage_material",
    "can_restore_deleted_material",
    "collection_candidate_materials",
    "collection_export",
    "compute_contextual_facets",
    "detect_archive_format",
    "diff_material_versions",
    "effective_document_date",
    "export_response",
    "find_similar_materials",
    "folder_choices",
    "folder_download",
    "folder_material_counts",
    "format_citation_apa",
    "format_citation_gbt7714",
    "get_version_matched_pages",
    "inspect_archive",
    "is_restricted_security_role",
    "is_watermark_required_for_material",
    "list_zip_entries",
    "managed_group_id_set",
    "map_sort_to_meili",
    "material_detail",
    "material_diff",
    "material_download",
    "material_graph",
    "material_preview_page_matches",
    "material_similar",
    "material_text",
    "material_zip_entries",
    "material_zip_entry_download",
    "materials_deleted",
    "materials_export",
    "materials_list",
    "materials_suggested_metadata",
    "normalize_cas_partition",
    "normalize_ccf_rank",
    "notifications_list",
    "parse_ascii_int",
    "parse_safe_date",
    "parse_year_bound",
    "project_tree",
    "publications_compile",
    "publications_list",
    "read_bounded_text",
    "resolve_material_snippets",
    "resolve_starred_ids",
    "sanitize_notifications_for_user",
    "saved_filters_list",
    "search_collection_candidate_materials",
    "search_export_response",
    "search_materials",
    "search_materials_page",
    "search_passages",
    "search_passages_page",
    "settings",
    "strip_nul",
    "unread_notification_count",
    "validate_year_range",
    "visible_folders",
    "workspace_recent",
    "workspace_starred",
    "year_date_bounds",
]
