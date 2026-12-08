import re

from django.conf import settings
from django.urls.converters import IntConverter

_DJANGO_PARAM_RE = re.compile(r"<(?:[^:>]+:)?([^>]+)>")

_ERROR_RESPONSE_REF = {"$ref": "#/components/responses/ErrorResponse"}

_COMMON_ERROR_RESPONSES = {
    "401": _ERROR_RESPONSE_REF,
    "403": _ERROR_RESPONSE_REF,
    "404": _ERROR_RESPONSE_REF,
    "429": _ERROR_RESPONSE_REF,
}


def _op(summary: str, tag: str, *, query_params=None, request_body=None, success_status="200", success_desc="Success"):
    spec = {
        "summary": summary,
        "tags": [tag],
        "responses": {
            success_status: {
                "description": success_desc,
                "content": {"application/json": {"schema": {"type": "object"}}},
            },
            **_COMMON_ERROR_RESPONSES,
        },
    }
    if query_params:
        spec["parameters"] = query_params
    if request_body is not None:
        spec["requestBody"] = request_body
    return spec


def _json_body(required=True, schema=None, description=""):
    body = {
        "required": required,
        "content": {
            "application/json": {
                "schema": schema or {"type": "object"},
            }
        },
    }
    if description:
        body["description"] = description
    return body


def _multipart_body(description=""):
    return {
        "required": True,
        "description": description,
        "content": {
            "multipart/form-data": {
                "schema": {"type": "object"},
            }
        },
    }


def _qparam(name: str, schema_type: str = "string", description: str = "", required: bool = False):
    return {
        "name": name,
        "in": "query",
        "required": required,
        "description": description,
        "schema": {"type": schema_type},
    }


OPERATION_SPECS: dict[tuple[str, str], dict] = {
    ("capabilities", "GET"): _op(
        "Get Agent API capabilities, author roles, extra_metadata schemas, and limits",
        "Discovery",
    ),
    ("me", "GET"): _op("Get current token, user, groups, collections, categories, and journals", "Discovery"),
    ("openapi_spec", "GET"): _op("Get OpenAPI 3.1 contract for /api/v1/", "Discovery"),
    ("materials_list", "GET"): _op(
        "Search and list accessible materials",
        "Materials Read",
        query_params=[
            _qparam("q", "string", "Search query"),
            _qparam("group", "integer", "Filter by ArchiveGroup ID"),
            _qparam("folder", "integer", "Filter by Folder ID"),
            _qparam("recursive", "boolean", "Include descendant folders when folder is set"),
            _qparam("category", "integer", "Filter by MaterialCategory ID"),
            _qparam("collection", "integer", "Filter by MaterialCollection ID"),
            _qparam("uploader", "integer", "Filter by uploader user ID"),
            _qparam("tag", "string", "Filter by tag"),
            _qparam("tags", "string", "Filter by comma-separated tags (alias of tag)"),
            _qparam(
                "record_type",
                "string",
                "Filter by record type (material, publication, patent, project, thesis, code_data, teaching)",
            ),
            _qparam("type", "string", "Filter by file extension"),
            _qparam("year", "integer", "Filter by effective year (publication, document, project, or graduation year)"),
            _qparam("after", "string", "Filter uploaded on or after YYYY-MM-DD"),
            _qparam("before", "string", "Filter uploaded on or before YYYY-MM-DD"),
            _qparam("document_after", "string", "Filter document/publication date on or after YYYY-MM-DD"),
            _qparam("document_before", "string", "Filter document/publication date on or before YYYY-MM-DD"),
            _qparam("author", "string", "Filter publications by author (format-agnostic)"),
            _qparam(
                "author_role",
                "string",
                "Filter publications by authorship role (first, corresponding, first_corresponding, co_first, first_or_corresponding)",
            ),
            _qparam("journal", "string", "Filter publications by journal name or abbreviation"),
            _qparam("volume", "string", "Filter publications by volume"),
            _qparam("issue", "string", "Filter publications by issue"),
            _qparam("doi", "string", "Filter publications by DOI"),
            _qparam("starred", "boolean", "Only starred materials"),
            _qparam("has_file", "boolean", "Filter by presence of an uploaded file (1/0/true/false)"),
            _qparam("status", "string", "Filter by current version status (pending, processing, ready, failed)"),
            _qparam(
                "lifecycle_status",
                "string",
                "Filter by material lifecycle status (draft, in_review, approved, final, archived)",
            ),
            _qparam("legal_status", "string", "Filter patent records by legal_status"),
            _qparam("project_stage", "string", "Filter project records by project_stage"),
            _qparam("degree_level", "string", "Filter thesis records by degree_level"),
            _qparam("semester", "string", "Filter teaching records by semester"),
            _qparam("include_facets", "boolean", "Include contextual facets in response when true"),
            _qparam(
                "sort",
                "string",
                "Sort order (updated_at, -updated_at, created_at, -created_at, document_date, -document_date, title, -title, original_name, -original_name, file_size, -file_size, relevance)",
            ),
            _qparam("page", "integer", "Page number"),
            _qparam("page_size", "integer", "Page size (max 100)"),
            _qparam("fields", "string", "Comma-separated field projection"),
        ],
    ),
    ("materials_deleted", "GET"): _op(
        "List soft-deleted materials in the recycle bin accessible to the caller",
        "Soft Delete & Restore",
        query_params=[
            _qparam("q", "string", "Filter by title, file name, or extra metadata"),
            _qparam("page", "integer", "Page number"),
            _qparam("page_size", "integer", "Page size (max 100)"),
            _qparam("fields", "string", "Comma-separated field projection"),
        ],
    ),
    ("materials_check_hash", "POST"): _op(
        "Check SHA-256 hashes against accessible material versions",
        "Materials Write",
        request_body=_json_body(
            schema={
                "type": "object",
                "properties": {
                    "sha256": {"type": "string"},
                    "hashes": {"type": "array", "items": {"type": "string"}, "maxItems": 200},
                },
            }
        ),
    ),
    ("materials_upload", "POST"): _op(
        "Upload one or more materials with optional dry_run and duplicate detection",
        "Materials Write",
        request_body={
            "required": True,
            "description": "Multipart file upload or JSON metadata-only dry_run pre-flight payload",
            "content": {
                "multipart/form-data": {
                    "schema": {"type": "object"},
                },
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["dry_run", "file_manifests"],
                        "properties": {
                            "dry_run": {"type": "boolean", "enum": [True]},
                            "file_manifests": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "required": ["filename", "size"],
                                    "properties": {
                                        "filename": {"type": "string"},
                                        "size": {"type": "integer", "minimum": 0},
                                        "sha256": {"type": "string"},
                                    },
                                },
                            },
                            "folder_id": {"type": ["integer", "null"]},
                            "group_ids": {"type": "array", "items": {"type": "integer"}},
                            "collection_ids": {"type": "array", "items": {"type": "integer"}},
                            "category_id": {"type": ["integer", "null"]},
                            "record_type": {"type": "string"},
                            "title": {"type": "string"},
                            "description": {"type": "string"},
                            "tags": {"type": ["string", "array"]},
                            "document_date": {"type": "string"},
                            "change_note": {"type": "string"},
                            "version_label": {"type": "string"},
                            "extra_metadata": {"type": "object"},
                            "relative_paths": {"type": "array", "items": {"type": "string"}},
                            "publication": {"type": "object"},
                            "allow_duplicate": {"type": "boolean"},
                            "confirm_public": {"type": "boolean"},
                        },
                    }
                },
            },
        },
        success_status="201",
        success_desc="Created (or 200 on dry_run)",
    ),
    ("materials_batch_organize", "POST"): _op(
        "Atomically organize multiple materials with per-item optimistic locking and dry_run",
        "Materials Write",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["items", "operations"],
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["material_id", "expected_updated_at"],
                            "properties": {
                                "material_id": {"type": "integer"},
                                "expected_updated_at": {"type": "string"},
                            },
                        },
                    },
                    "operations": {
                        "type": "object",
                        "properties": {
                            "record_type": {"type": "string"},
                            "document_date": {"type": ["string", "null"]},
                            "clear_document_date": {"type": "boolean"},
                            "tags_mode": {"type": "string"},
                            "tags": {"type": ["string", "array"]},
                            "add_tags": {"type": "array", "items": {"type": "string"}},
                            "remove_tags": {"type": "array", "items": {"type": "string"}},
                            "set_tags": {"type": "array", "items": {"type": "string"}},
                            "category_id": {"type": ["integer", "null"]},
                            "folder_id": {"type": ["integer", "null"]},
                            "move_folder_id": {"type": ["integer", "null"]},
                            "add_group_ids": {"type": "array", "items": {"type": "integer"}},
                            "remove_group_ids": {"type": "array", "items": {"type": "integer"}},
                            "set_group_ids": {"type": "array", "items": {"type": "integer"}},
                            "add_collection_ids": {"type": "array", "items": {"type": "integer"}},
                            "remove_collection_ids": {"type": "array", "items": {"type": "integer"}},
                        },
                    },
                    "dry_run": {"type": "boolean"},
                    "authorization_confirmed": {"type": "boolean"},
                    "confirm_public": {"type": "boolean"},
                },
            }
        ),
    ),
    ("material_detail", "GET"): _op(
        "Get full material detail, versions, citations, annotations, and relations",
        "Materials Read",
        query_params=[_qparam("ann_version", "integer", "Filter annotations by version number")],
    ),
    ("material_detail", "PATCH"): _op(
        "Partially update material metadata with mandatory optimistic lock",
        "Materials Write",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["expected_updated_at"],
                "properties": {
                    "expected_updated_at": {"type": "string"},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "category_id": {"type": ["integer", "null"]},
                    "tags": {"type": ["string", "array"]},
                    "record_type": {"type": "string"},
                    "document_date": {"type": ["string", "null"]},
                    "group_ids": {"type": "array", "items": {"type": "integer"}},
                    "collection_ids": {"type": "array", "items": {"type": "integer"}},
                    "extra_metadata": {"type": "object"},
                    "publication": {"type": "object"},
                    "confirm_public": {"type": "boolean"},
                },
            }
        ),
    ),
    ("material_detail", "DELETE"): _op(
        "Soft-delete a material into the recycle bin",
        "Soft Delete & Restore",
        request_body=_json_body(required=False),
    ),
    ("material_replace", "POST"): _op(
        "Upload a new file version for an existing material with mandatory optimistic lock",
        "Materials Write",
        request_body=_multipart_body(
            "Multipart payload with file, expected_updated_at, and optional change_note and version_label"
        ),
    ),
    ("material_restore", "POST"): _op(
        "Restore a soft-deleted material from the recycle bin",
        "Soft Delete & Restore",
    ),
    ("material_star", "POST"): _op(
        "Star or toggle star state on an accessible material",
        "Collaboration",
        request_body=_json_body(
            required=False,
            schema={"type": "object", "properties": {"starred": {"type": "boolean"}}},
        ),
    ),
    ("material_star", "DELETE"): _op("Unstar an accessible material", "Collaboration"),
    ("material_annotations", "GET"): _op(
        "List version-bound annotations on an accessible material",
        "Collaboration",
        query_params=[_qparam("version_number", "integer", "Filter by version number")],
    ),
    ("material_annotations", "POST"): _op(
        "Create a version-bound annotation on an accessible material",
        "Collaboration",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["body"],
                "properties": {
                    "body": {"type": "string"},
                    "version_id": {"type": "integer"},
                    "version_number": {"type": "integer"},
                },
            }
        ),
        success_status="201",
    ),
    ("annotation_detail", "PATCH"): _op(
        "Edit an annotation (author or staff) with mandatory optimistic lock",
        "Collaboration",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["expected_updated_at"],
                "properties": {
                    "expected_updated_at": {"type": "string"},
                    "body": {"type": "string"},
                    "location_hint": {"type": "string"},
                    "version_id": {"type": "integer"},
                    "version_number": {"type": "integer"},
                },
            }
        ),
    ),
    ("annotation_detail", "DELETE"): _op("Delete an annotation (author or staff)", "Collaboration"),
    ("annotation_resolve", "POST"): _op(
        "Resolve or reopen a material annotation thread",
        "Collaboration",
        request_body=_json_body(
            required=False,
            schema={
                "type": "object",
                "properties": {
                    "is_resolved": {"type": "boolean"},
                    "expected_updated_at": {"type": "string"},
                },
            },
        ),
    ),
    ("material_relations", "GET"): _op("List accessible bidirectional relations for a material", "Collaboration"),
    ("material_relations", "POST"): _op(
        "Create a bidirectional relation between two accessible materials",
        "Collaboration",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["target_material_id"],
                "properties": {
                    "target_material_id": {"type": "integer"},
                    "relation_type": {"type": "string"},
                },
            }
        ),
        success_status="201",
    ),
    ("material_relation_detail", "DELETE"): _op("Remove a bidirectional relation", "Collaboration"),
    ("material_text", "GET"): _op(
        "Read extracted full-text slice with offset and limit",
        "Materials Read",
        query_params=[
            _qparam("version_id", "integer", "Specific version ID"),
            _qparam("offset", "integer", "Character offset (>= 0)"),
            _qparam("limit", "integer", "Slice length"),
        ],
    ),
    ("material_download", "GET"): {
        "summary": "Download current version binary stream (supports Range and X-Accel-Redirect)",
        "tags": ["Materials Read"],
        "responses": {
            "200": {"description": "Binary file stream"},
            "206": {"description": "Partial content"},
            "304": {"description": "Not modified"},
            **_COMMON_ERROR_RESPONSES,
        },
    },
    ("material_version_download", "GET"): {
        "summary": "Download specific version binary stream (supports Range and X-Accel-Redirect)",
        "tags": ["Materials Read"],
        "responses": {
            "200": {"description": "Binary file stream"},
            "206": {"description": "Partial content"},
            "304": {"description": "Not modified"},
            **_COMMON_ERROR_RESPONSES,
        },
    },
    ("material_version_restore", "POST"): _op(
        "Restore an earlier version as the new active version with mandatory optimistic lock",
        "Materials Write",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["expected_updated_at"],
                "properties": {
                    "expected_updated_at": {"type": "string"},
                    "change_note": {"type": "string"},
                    "version_label": {"type": "string"},
                },
            }
        ),
    ),
    ("material_version_retry", "POST"): _op(
        "Retry failed or stale processing for a material version",
        "Materials Write",
        request_body=_json_body(required=False),
    ),
    ("batch_detail", "GET"): _op(
        "Get upload batch details and item processing states",
        "Materials Read",
    ),
    ("batch_status", "GET"): _op(
        "Poll upload batch processing status counts and per-item results",
        "Materials Read",
    ),
    ("project_tree", "GET"): _op(
        "Get folder hierarchy tree for an accessible project group",
        "Folders",
        query_params=[_qparam("folder_id", "integer", "Subtree root folder ID")],
    ),
    ("project_folders", "POST"): _op(
        "Create a folder in an accessible project group",
        "Folders",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["name"],
                "properties": {
                    "name": {"type": "string"},
                    "parent_id": {"type": ["integer", "null"]},
                    "description": {"type": "string"},
                },
            }
        ),
        success_status="201",
    ),
    ("folder_detail", "PATCH"): _op(
        "Rename or move a folder with mandatory optimistic lock",
        "Folders",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["expected_updated_at"],
                "properties": {
                    "expected_updated_at": {"type": "string"},
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "parent_id": {"type": ["integer", "null"]},
                    "authorization_confirmed": {"type": "boolean"},
                },
            }
        ),
    ),
    ("folder_detail", "DELETE"): _op("Soft-delete a folder subtree and contained materials", "Soft Delete & Restore"),
    ("folder_restore", "POST"): _op(
        "Restore a soft-deleted folder batch from the recycle bin",
        "Soft Delete & Restore",
        request_body=_json_body(
            required=False,
            schema={
                "type": "object",
                "properties": {
                    "parent_id": {"type": ["integer", "null"]},
                    "name": {"type": "string"},
                },
            },
        ),
    ),
    ("folder_download", "GET"): {
        "summary": "Download accessible materials in a folder and its descendants as a ZIP archive",
        "tags": ["Folders & Tree"],
        "parameters": [
            _qparam("include_manifest", "boolean", "Include MANIFEST.json metadata file inside ZIP"),
            _qparam("include_bib", "boolean", "Include references.bib for publication materials inside ZIP"),
        ],
        "responses": {
            "200": {"description": "ZIP archive stream"},
            **_COMMON_ERROR_RESPONSES,
        },
    },
    ("folder_lock", "POST"): _op(
        "Lock or unlock a folder (group managers or staff)",
        "Folders",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["is_locked"],
                "properties": {
                    "is_locked": {"type": "boolean"},
                    "expected_updated_at": {"type": "string"},
                },
            }
        ),
    ),
    ("material_lock", "POST"): _op(
        "Lock or unlock a material (group managers or staff)",
        "Materials Write",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["is_locked"],
                "properties": {
                    "is_locked": {"type": "boolean"},
                    "expected_updated_at": {"type": "string"},
                },
            }
        ),
    ),
    ("material_lifecycle", "POST"): _op(
        "Transition a material lifecycle_status with mandatory optimistic lock",
        "Materials Write",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["lifecycle_status", "expected_updated_at"],
                "properties": {
                    "lifecycle_status": {
                        "type": "string",
                        "enum": ["draft", "in_review", "approved", "final", "archived"],
                    },
                    "expected_updated_at": {"type": "string"},
                },
            }
        ),
    ),
    ("material_cross_group_move", "POST"): _op(
        "Move a material across project groups with mandatory optimistic lock",
        "Materials Write",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["target_group_id", "expected_updated_at"],
                "properties": {
                    "target_group_id": {"type": "integer"},
                    "target_folder_id": {"type": ["integer", "null"]},
                    "shared_group_mode": {"type": "string", "enum": ["replace", "preserve", "append_source"]},
                    "expected_updated_at": {"type": "string"},
                    "confirm_public": {"type": "boolean"},
                },
            }
        ),
    ),
    ("material_diff", "GET"): _op(
        "Compute unified and side-by-side text diff between two versions of a material",
        "Materials Read",
        query_params=[
            _qparam("v1", "integer", "Left version number"),
            _qparam("v2", "integer", "Right version number"),
            _qparam("context", "integer", "Unified diff context lines (0-20)"),
        ],
    ),
    ("material_zip_entries", "GET"): _op(
        "List entries inside a ZIP material archive without extracting",
        "Materials Read",
    ),
    ("material_zip_entry_download", "GET"): {
        "summary": "Download or preview a single member inside a ZIP material archive",
        "tags": ["Materials Read"],
        "parameters": [
            _qparam("path", "string", "Normalized relative member path inside ZIP", required=True),
            _qparam("download", "boolean", "Serve as attachment download (default true)"),
        ],
        "responses": {
            "200": {"description": "Archive member binary stream"},
            **_COMMON_ERROR_RESPONSES,
        },
    },
    ("material_extract_zip", "POST"): _op(
        "Atomically preflight and extract a ZIP material into a folder tree",
        "Materials Write",
        request_body=_json_body(
            required=False,
            schema={
                "type": "object",
                "properties": {
                    "group_id": {"type": "integer"},
                    "target_folder_id": {"type": ["integer", "null"]},
                    "tags": {"type": "string"},
                    "category_id": {"type": ["integer", "null"]},
                    "record_type": {"type": "string"},
                    "lifecycle_status": {"type": "string"},
                    "title_prefix": {"type": "string"},
                },
            },
        ),
        success_status="201",
    ),
    ("project_memberships", "GET"): _op(
        "List explicit role memberships for a project group (managers/staff)",
        "Projects & Governance",
    ),
    ("project_memberships", "POST"): _op(
        "Assign or update a user role in a project group (viewer, contributor, editor, manager)",
        "Projects & Governance",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["role"],
                "properties": {
                    "user_id": {"type": "integer"},
                    "username": {"type": "string"},
                    "role": {"type": "string", "enum": ["viewer", "contributor", "editor", "manager"]},
                },
            }
        ),
    ),
    ("project_memberships", "DELETE"): _op(
        "Remove a user from a project group",
        "Projects & Governance",
        query_params=[
            _qparam("user_id", "integer", "Target user ID"),
            _qparam("username", "string", "Target username"),
        ],
        request_body=_json_body(
            required=False,
            schema={
                "type": "object",
                "properties": {
                    "user_id": {"type": "integer"},
                    "username": {"type": "string"},
                },
            },
        ),
    ),
    ("project_membership_detail", "PATCH"): _op(
        "Update a specific user's role in a project group",
        "Projects & Governance",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["role"],
                "properties": {
                    "role": {"type": "string", "enum": ["viewer", "contributor", "editor", "manager"]},
                },
            }
        ),
    ),
    ("project_membership_detail", "DELETE"): _op(
        "Remove a specific user from a project group",
        "Projects & Governance",
    ),
    ("project_settings", "PATCH"): _op(
        "Update project group governance settings (allow_public_write, description)",
        "Projects & Governance",
        request_body=_json_body(
            schema={
                "type": "object",
                "properties": {
                    "allow_public_write": {"type": "boolean"},
                    "description": {"type": "string"},
                },
            }
        ),
    ),
    ("project_transfer_ownership", "POST"): _op(
        "Batch transfer material uploaded_by ownership inside a project group",
        "Projects & Governance",
        request_body=_json_body(
            schema={
                "type": "object",
                "properties": {
                    "from_user_id": {"type": "integer"},
                    "from_username": {"type": "string"},
                    "to_user_id": {"type": "integer"},
                    "to_username": {"type": "string"},
                    "material_ids": {"type": "array", "items": {"type": "integer"}},
                },
            }
        ),
    ),
    ("folder_templates", "GET"): _op(
        "List active folder structure templates (global and accessible group templates)",
        "Folders",
        query_params=[_qparam("group", "integer", "Optional ArchiveGroup ID filter")],
    ),
    ("folder_templates", "POST"): _op(
        "Create a folder structure template",
        "Folders",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["name", "structure_json"],
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "group_id": {"type": ["integer", "null"]},
                    "structure_json": {"type": "array"},
                },
            }
        ),
        success_status="201",
    ),
    ("project_apply_template", "POST"): _op(
        "Apply a folder template into a project group or target parent folder",
        "Folders",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["template_id"],
                "properties": {
                    "template_id": {"type": "integer"},
                    "parent_folder_id": {"type": ["integer", "null"]},
                },
            }
        ),
    ),
    ("collections_list", "GET"): _op(
        "List accessible personal and group reading lists / collections",
        "Collections",
    ),
    ("collections_list", "POST"): _op(
        "Create a personal or group-scoped reading list / collection",
        "Collections",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["name"],
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "group_ids": {"type": "array", "items": {"type": "integer"}},
                },
            }
        ),
        success_status="201",
    ),
    ("collection_detail", "GET"): _op(
        "Get collection details and ACL-filtered ordered reading list items",
        "Collections",
    ),
    ("collection_detail", "PATCH"): _op(
        "Update collection name or description",
        "Collections",
        request_body=_json_body(
            schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "expected_updated_at": {"type": "string"},
                },
            }
        ),
    ),
    ("collection_detail", "DELETE"): _op(
        "Deactivate / delete a collection",
        "Collections",
    ),
    ("collection_items", "POST"): _op(
        "Upsert a material item or reorder items in a reading list / collection",
        "Collections",
        request_body=_json_body(
            schema={
                "type": "object",
                "properties": {
                    "material_id": {"type": "integer"},
                    "position": {"type": "integer"},
                    "curator_note": {"type": "string"},
                    "ordered_material_ids": {"type": "array", "items": {"type": "integer"}},
                },
            }
        ),
    ),
    ("collection_item_detail", "DELETE"): _op(
        "Remove a material from a reading list / collection",
        "Collections",
    ),
    ("tags_list", "GET"): _op(
        "List normalized tags and accessible material counts",
        "Tags",
        query_params=[
            _qparam("q", "string", "Filter tags by substring"),
            _qparam("limit", "integer", "Max tags to return (1-200)"),
            _qparam("group", "integer", "Filter tag counts by ArchiveGroup ID"),
        ],
    ),
    ("tags_merge", "POST"): _op(
        "Rename or merge a tag across manageable materials (managers/staff)",
        "Tags",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["source", "target_name"],
                "properties": {
                    "source": {"type": ["string", "integer"]},
                    "target_name": {"type": "string"},
                },
            }
        ),
    ),
    ("workspace_starred", "GET"): _op(
        "List materials starred by the current user",
        "Workspace",
        query_params=[
            _qparam("q", "string", "Filter query"),
            _qparam("page", "integer", "Page number"),
            _qparam("page_size", "integer", "Page size"),
            _qparam("fields", "string", "Comma-separated field projection"),
        ],
    ),
    ("workspace_recent", "GET"): _op(
        "List recent personal and team material activity",
        "Workspace",
        query_params=[
            _qparam("tab", "string", "all, personal, or team"),
            _qparam("limit", "integer", "Max items per section for tab=all or team_updates (1-50)"),
            _qparam("page", "integer", "Page number"),
            _qparam("page_size", "integer", "Page size"),
            _qparam("fields", "string", "Comma-separated field projection"),
        ],
    ),
    ("saved_filters", "GET"): _op("List saved search filters owned by the current user", "Workspace"),
    ("saved_filters", "POST"): _op(
        "Create a saved search filter for the current user",
        "Workspace",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["name"],
                "properties": {
                    "name": {"type": "string"},
                    "query_string": {"type": "string"},
                    "query_params": {"type": "object"},
                },
            }
        ),
        success_status="201",
    ),
    ("saved_filter_detail", "PATCH"): _op(
        "Update a saved search filter owned by the current user with mandatory optimistic lock",
        "Workspace",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["expected_updated_at"],
                "properties": {
                    "expected_updated_at": {"type": "string"},
                    "name": {"type": "string"},
                    "query_string": {"type": "string"},
                    "query_params": {"type": "object"},
                },
            }
        ),
    ),
    ("saved_filter_detail", "DELETE"): _op("Delete a saved search filter owned by the current user", "Workspace"),
    ("publications_list", "GET"): _op(
        "List publications or export formatted citations (json, bibtex, gbt7714, apa)",
        "Publications",
        query_params=[
            _qparam("ids", "string", "Comma-separated publication material IDs"),
            _qparam("format", "string", "json, bibtex, gbt7714, or apa"),
            _qparam("year", "integer", "Filter by publication year"),
            _qparam("author", "string", "Filter by author (format-agnostic)"),
            _qparam(
                "author_role",
                "string",
                "Filter by authorship role (first, corresponding, first_corresponding, co_first, first_or_corresponding)",
            ),
            _qparam("journal", "string", "Filter by journal name or abbreviation"),
            _qparam("group", "integer", "Filter by ArchiveGroup ID"),
            _qparam("q", "string", "Search query"),
            _qparam("page", "integer", "Page number"),
            _qparam("page_size", "integer", "Page size"),
            _qparam("fields", "string", "Comma-separated field projection"),
        ],
    ),
    ("publications_import_bib", "POST"): _op(
        "Parse and import BibTeX publication entries with duplicate detection and dry_run",
        "Publications",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["bibtex"],
                "properties": {
                    "bibtex": {"type": "string"},
                    "group_ids": {"type": "array", "items": {"type": "integer"}},
                    "category_id": {"type": ["integer", "null"]},
                    "collection_ids": {"type": "array", "items": {"type": "integer"}},
                    "dry_run": {"type": "boolean"},
                    "skip_duplicates": {"type": "boolean"},
                    "selected_indices": {"type": "array", "items": {"type": "integer"}},
                    "confirm_public": {"type": "boolean"},
                    "author_role": {
                        "type": "string",
                        "description": "Default authorship role (first, corresponding, first_corresponding, co_first)",
                    },
                    "corresponding_authors": {
                        "type": "string",
                        "description": "Default corresponding authors string (max 500 chars)",
                    },
                    "journal_abbreviation": {
                        "type": "string",
                        "description": "Default/fallback journal abbreviation hint (max 120 chars)",
                    },
                    "entry_overrides": {
                        "type": ["array", "object"],
                        "description": "Per-entry overrides (0-indexed list or object keyed by '0', '1', ...) supporting author_role, corresponding_authors, and journal_abbreviation",
                    },
                },
            }
        ),
        success_status="201",
        success_desc="Created (or 200 on dry_run/all skipped)",
    ),
}


def _route_to_openapi_path(route: str) -> str:
    converted = _DJANGO_PARAM_RE.sub(r"{\1}", route)
    if not converted.startswith("/"):
        converted = "/" + converted
    return f"/api/v1{converted}"


def _path_parameters_for_pattern(pattern) -> list[dict]:
    converters = getattr(pattern.pattern, "converters", None) or {}
    params = []
    for name, converter in converters.items():
        schema_type = "integer" if isinstance(converter, IntConverter) else "string"
        params.append(
            {
                "name": name,
                "in": "path",
                "required": True,
                "schema": {"type": schema_type},
            }
        )
    return params


def build_openapi_schema() -> dict:
    from . import urls as api_urls

    paths: dict[str, dict] = {}
    seen_operations: set[tuple[str, str]] = set()

    for pattern in api_urls.urlpatterns:
        agent_methods = getattr(pattern.callback, "_agent_methods", None)
        if not agent_methods:
            continue
        raw_route = getattr(pattern.pattern, "_route", None)
        if raw_route is None:
            continue
        openapi_path = _route_to_openapi_path(raw_route)
        if "purge" in openapi_path.lower():
            raise RuntimeError(f"Forbidden purge path detected in Agent API URLs: {openapi_path}")

        path_params = _path_parameters_for_pattern(pattern)
        path_item = paths.setdefault(openapi_path, {})
        for method, required_scope in agent_methods.items():
            op_key = (pattern.name, method)
            if op_key not in OPERATION_SPECS:
                raise RuntimeError(f"Missing OpenAPI specification for route operation {op_key!r}")
            seen_operations.add(op_key)

            base_spec = dict(OPERATION_SPECS[op_key])
            merged_params = list(path_params)
            if "parameters" in base_spec:
                merged_params.extend(base_spec["parameters"])
            if merged_params:
                base_spec["parameters"] = merged_params
            base_spec["operationId"] = f"{pattern.name}_{method.lower()}"
            base_spec["x-required-scope"] = required_scope
            base_spec["security"] = [{"bearerAuth": [required_scope]}]
            path_item[method.lower()] = base_spec

    orphan_specs = sorted(set(OPERATION_SPECS.keys()) - seen_operations)
    if orphan_specs:
        raise RuntimeError(f"Orphan OpenAPI OPERATION_SPECS entries not in live URLs: {orphan_specs}")

    return {
        "openapi": "3.1.0",
        "info": {
            "title": "TeamInfo Agent REST API",
            "version": getattr(settings, "TEAMINFO_SERVER_VERSION", "1.0.0"),
            "description": "Stateless Bearer-PAT API for AI Agents operating on TeamInfo materials, folders, and publications.",
        },
        "servers": [{"url": "/"}],
        "security": [{"bearerAuth": []}],
        "paths": paths,
        "components": {
            "securitySchemes": {
                "bearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "bearerFormat": "Personal Access Token (ti_pat_<prefix>_<secret>)",
                }
            },
            "responses": {
                "ErrorResponse": {
                    "description": "Unified Agent API JSON error envelope",
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/ErrorEnvelope"},
                        }
                    },
                }
            },
            "schemas": {
                "ErrorEnvelope": {
                    "type": "object",
                    "required": ["error"],
                    "properties": {
                        "error": {
                            "type": "object",
                            "required": ["code", "message", "details"],
                            "properties": {
                                "code": {
                                    "type": "string",
                                    "enum": [
                                        "AUTH_INVALID",
                                        "SCOPE_INSUFFICIENT",
                                        "PERMISSION_DENIED",
                                        "NOT_FOUND",
                                        "VALIDATION_ERROR",
                                        "CONFLICT_OPTIMISTIC_LOCK",
                                        "HASH_DUPLICATE",
                                        "PAYLOAD_TOO_LARGE",
                                        "RATE_LIMITED",
                                        "METHOD_NOT_ALLOWED",
                                        "INTERNAL_ERROR",
                                    ],
                                },
                                "message": {"type": "string"},
                                "details": {"type": "object"},
                            },
                        }
                    },
                },
                "OptimisticLockConflict": {
                    "type": "object",
                    "properties": {
                        "reason": {"type": "string"},
                        "expected_updated_at": {"type": ["string", "null"]},
                        "current_updated_at": {"type": ["string", "null"]},
                        "current_version_token": {"type": "string"},
                        "latest": {"type": "object"},
                    },
                },
                "Folder": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string"},
                        "description": {"type": "string"},
                        "parent_id": {"type": ["integer", "null"]},
                        "group_id": {"type": "integer"},
                        "is_locked": {"type": "boolean"},
                        "display_path": {"type": "string"},
                        "updated_at": {"type": "string"},
                        "version_token": {"type": "string"},
                    },
                },
                "MaterialSummary": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "title": {"type": "string"},
                        "record_type": {"type": "string"},
                        "lifecycle_status": {"type": "string"},
                        "is_locked": {"type": "boolean"},
                        "extra_metadata": {"type": "object"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "has_file": {"type": "boolean"},
                        "status": {"type": ["string", "null"]},
                        "updated_at": {"type": "string"},
                        "version_token": {"type": "string"},
                    },
                },
                "MaterialDetail": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "title": {"type": "string"},
                        "record_type": {"type": "string"},
                        "lifecycle_status": {"type": "string"},
                        "is_locked": {"type": "boolean"},
                        "extra_metadata": {"type": "object"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "has_file": {"type": "boolean"},
                        "status": {"type": ["string", "null"]},
                        "updated_at": {"type": "string"},
                        "version_token": {"type": "string"},
                        "versions": {"type": "array", "items": {"type": "object"}},
                        "annotations": {"type": "array", "items": {"type": "object"}},
                        "relations": {"type": "array", "items": {"type": "object"}},
                    },
                },
                "Annotation": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "material_id": {"type": "integer"},
                        "version_id": {"type": ["integer", "null"]},
                        "version_number": {"type": "integer"},
                        "parent_id": {"type": ["integer", "null"]},
                        "location_hint": {"type": "string"},
                        "is_resolved": {"type": "boolean"},
                        "resolved_at": {"type": ["string", "null"]},
                        "body": {"type": "string"},
                        "updated_at": {"type": "string"},
                        "version_token": {"type": "string"},
                    },
                },
                "Relation": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "relation_type": {"type": "string"},
                        "direction": {"type": "string"},
                        "target": {"type": "object"},
                    },
                },
                "SavedFilter": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string"},
                        "query_string": {"type": "string"},
                        "query_params": {"type": "object"},
                        "updated_at": {"type": "string"},
                        "version_token": {"type": "string"},
                    },
                },
            },
        },
    }
