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


def _error_response(description: str) -> dict:
    return {
        "description": description,
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/ErrorEnvelope"},
            }
        },
    }


def _op(
    summary: str,
    tag: str,
    *,
    query_params=None,
    request_body=None,
    success_status="200",
    success_desc="Success",
    response_schema: dict | None = None,
    success_content: dict | None = None,
    extra_responses: dict | None = None,
):
    responses = {
        success_status: {
            "description": success_desc,
            "content": success_content
            if success_content is not None
            else {"application/json": {"schema": response_schema or {"type": "object"}}},
        },
        **_COMMON_ERROR_RESPONSES,
    }
    if extra_responses:
        responses.update(extra_responses)
    spec = {
        "summary": summary,
        "tags": [tag],
        "responses": responses,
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


def _qparam(
    name: str,
    schema_type: str = "string",
    description: str = "",
    required: bool = False,
    enum: list | None = None,
):
    schema: dict = {"type": schema_type}
    if enum is not None:
        schema["enum"] = enum
    return {
        "name": name,
        "in": "query",
        "required": required,
        "description": description,
        "schema": schema,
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
            _qparam("year_from", "integer", "Filter by minimum effective/publication year (1900-2100)"),
            _qparam("year_to", "integer", "Filter by maximum effective/publication year (1900-2100)"),
            _qparam(
                "cas_partition",
                "string",
                "Filter publications by CAS partition (e.g. 1区..4区, Q1..Q4, or unclassified)",
            ),
            _qparam("ccf_rank", "string", "Filter publications by CCF rank (A, B, C, or unclassified)"),
            _qparam("after", "string", "Filter uploaded on or after YYYY-MM-DD"),
            _qparam("before", "string", "Filter uploaded on or before YYYY-MM-DD"),
            _qparam("document_after", "string", "Filter document/publication date on or after YYYY-MM-DD"),
            _qparam("document_before", "string", "Filter document/publication date on or before YYYY-MM-DD"),
            _qparam("author", "string", "Filter publications by author (format-agnostic)"),
            _qparam(
                "author_role",
                "string",
                "Filter publications by authorship role (first, corresponding, first_corresponding, co_first, first_or_corresponding, unspecified)",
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
        extra_responses={"400": _ERROR_RESPONSE_REF},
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
        extra_responses={"400": _ERROR_RESPONSE_REF},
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
    ("materials_export", "GET"): {
        "summary": "Export filtered global search results as CSV or XLSX",
        "tags": ["Materials Read"],
        "parameters": [
            _qparam("format", "string", "Export format: csv (default) or xlsx"),
            _qparam("q", "string", "Search query"),
            _qparam("group", "integer", "Filter by ArchiveGroup ID"),
            _qparam("folder", "integer", "Filter by Folder ID"),
            _qparam("recursive", "boolean", "Include descendant folders when folder is set"),
            _qparam("category", "integer", "Filter by MaterialCategory ID"),
            _qparam("collection", "integer", "Filter by MaterialCollection ID"),
            _qparam("uploader", "integer", "Filter by uploader user ID"),
            _qparam("tag", "string", "Filter by tag"),
            _qparam("tags", "string", "Filter by comma-separated tags (alias of tag)"),
            _qparam("record_type", "string", "Filter by record type"),
            _qparam("type", "string", "Filter by file extension"),
            _qparam("year", "integer", "Filter by effective year"),
            _qparam("year_from", "integer", "Filter by minimum effective/publication year (1900-2100)"),
            _qparam("year_to", "integer", "Filter by maximum effective/publication year (1900-2100)"),
            _qparam(
                "cas_partition",
                "string",
                "Filter publications by CAS partition (e.g. 1区..4区, Q1..Q4, or unclassified)",
            ),
            _qparam("ccf_rank", "string", "Filter publications by CCF rank (A, B, C, or unclassified)"),
            _qparam("after", "string", "Filter uploaded on or after YYYY-MM-DD"),
            _qparam("before", "string", "Filter uploaded on or before YYYY-MM-DD"),
            _qparam("author", "string", "Filter publications by author"),
            _qparam("author_role", "string", "Filter publications by authorship role"),
            _qparam("journal", "string", "Filter publications by journal"),
            _qparam("doi", "string", "Filter publications by DOI"),
            _qparam("starred", "boolean", "Filter starred materials"),
            _qparam("has_file", "boolean", "Filter materials with attached file"),
            _qparam("status", "string", "Filter by version processing status"),
            _qparam("lifecycle_status", "string", "Filter by lifecycle status"),
            _qparam("sort", "string", "Sort order"),
        ],
        "responses": {
            "200": {"description": "CSV or XLSX attachment stream"},
            **_COMMON_ERROR_RESPONSES,
        },
    },
    ("materials_bulk_metadata", "POST"): _op(
        "Preview (dry_run) or atomically apply bulk metadata updates from CSV/XLSX upload or JSON rows",
        "Materials Write",
        request_body={
            "required": True,
            "description": "Multipart CSV/XLSX metadata_file upload or JSON rows payload",
            "content": {
                "multipart/form-data": {
                    "schema": {"type": "object"},
                },
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["rows"],
                        "properties": {
                            "dry_run": {"type": "boolean", "default": True},
                            "atomic": {
                                "type": "boolean",
                                "default": False,
                                "description": "Roll back entire batch if any row fails validation, ACL, or optimistic lock checks",
                            },
                            "atomic_batch": {"type": "boolean", "default": False},
                            "rows": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "required": ["material_id"],
                                    "properties": {
                                        "material_id": {"type": "integer"},
                                        "expected_updated_at": {"type": "string"},
                                        "title": {"type": "string"},
                                        "description": {"type": "string"},
                                        "category": {"type": "string"},
                                        "tags": {"type": "string"},
                                        "record_type": {"type": "string"},
                                        "document_date": {"type": "string"},
                                        "lifecycle_status": {"type": "string"},
                                        "assigned_reviewer": {"type": "string"},
                                        "due_date": {"type": "string"},
                                        "due_note": {"type": "string"},
                                        "authors": {"type": "string"},
                                        "author_role": {"type": "string"},
                                        "corresponding_authors": {"type": "string"},
                                        "publication_year": {"type": ["integer", "string"]},
                                        "publication_month": {"type": ["integer", "string"]},
                                        "publication_date": {"type": "string"},
                                        "journal_name": {"type": "string"},
                                        "volume": {"type": "string"},
                                        "issue": {"type": "string"},
                                        "pages": {"type": "string"},
                                        "doi": {"type": "string"},
                                        "url": {"type": "string"},
                                    },
                                },
                            },
                        },
                    }
                },
            },
        },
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
                            "lifecycle_status": {
                                "type": "string",
                                "enum": ["draft", "in_review", "approved", "final", "archived"],
                            },
                            "assigned_reviewer": {"type": ["integer", "string", "null"]},
                            "clear_assigned_reviewer": {"type": "boolean"},
                            "due_date": {"type": ["string", "null"], "format": "date"},
                            "clear_due_date": {"type": "boolean"},
                            "due_note": {"type": ["string", "null"], "maxLength": 200},
                            "clear_due_note": {"type": "boolean"},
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
                    "relation_type": {
                        "type": "string",
                        "enum": [
                            "paper_dataset",
                            "paper_code",
                            "paper_slides",
                            "thesis_code",
                            "thesis_slides",
                            "project_doc",
                            "patent_paper",
                            "patent_transfer",
                            "course_material",
                            "cites",
                            "extends",
                            "rebuttal",
                            "supersedes",
                            "related",
                        ],
                    },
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
        "List entries inside an archive material (.zip, .tar, .tar.gz/.tgz, .tar.bz2/.tbz2, .tar.xz/.txz, .7z, .rar) without extracting",
        "Materials Read",
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("material_zip_entry_download", "GET"): {
        "summary": "Download or preview a single member inside an archive material (.zip, .tar*, .7z, .rar)",
        "tags": ["Materials Read"],
        "parameters": [
            _qparam("path", "string", "Normalized relative member path inside archive", required=True),
            _qparam("download", "boolean", "Serve as attachment download (default true)"),
        ],
        "responses": {
            "200": {"description": "Archive member binary stream"},
            "400": _ERROR_RESPONSE_REF,
            **_COMMON_ERROR_RESPONSES,
        },
    },
    ("material_extract_zip", "POST"): _op(
        "Atomically preflight and extract a ZIP/TAR.GZ/TGZ/7Z archive material into a folder tree",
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
    ("material_adopt_metadata", "POST"): _op(
        "Adopt extracted suggested metadata fields on a material with mandatory optimistic lock",
        "Materials Write",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["expected_updated_at"],
                "properties": {
                    "expected_updated_at": {"type": "string"},
                    "fields": {"type": "array", "items": {"type": "string"}},
                    "overwrite": {"type": "boolean"},
                    "mode": {"type": "string", "enum": ["blank_only", "selected"]},
                    "confirm_duplicate": {"type": "boolean"},
                    "force_overwrite": {"type": "boolean"},
                },
            }
        ),
        extra_responses={
            "400": _error_response("Validation error or missing suggested metadata (VALIDATION_ERROR)"),
            "409": _error_response(
                "Duplicate publication conflict (CONFLICT with duplicate_conflict & duplicates) or optimistic lock conflict (CONFLICT_OPTIMISTIC_LOCK)"
            ),
        },
    ),
    ("material_convert_to_zip", "POST"): _op(
        "Losslessly convert a .rar/.7z/.tar* archive material into a standard .zip new version with optimistic lock",
        "Materials Write",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["expected_updated_at"],
                "properties": {
                    "expected_updated_at": {"type": "string"},
                },
            }
        ),
    ),
    ("material_reextract", "POST"): _op(
        "Trigger single-file PDF text re-extraction and forced OCR across all pages (queues ocr task and returns extraction_meta)",
        "Materials Write",
        request_body=_json_body(
            required=False,
            schema={
                "type": "object",
                "properties": {
                    "expected_updated_at": {"type": "string"},
                },
            },
        ),
        success_status="202",
        success_desc="Re-extraction / OCR job accepted",
        response_schema={"$ref": "#/components/schemas/MaterialReextractResponse"},
        extra_responses={
            "400": _error_response("Non-PDF material or invalid expected_updated_at (VALIDATION_ERROR)"),
            "409": _error_response("Optimistic lock conflict (CONFLICT_OPTIMISTIC_LOCK)"),
            "503": _error_response("RQ processing queue backpressure (SERVICE_UNAVAILABLE)"),
        },
    ),
    ("materials_suggested_metadata", "GET"): _op(
        "List pending suggested_metadata candidates (fill-blanks-only) across materials editable by caller",
        "Materials Read",
        query_params=[
            _qparam("group", "integer", "Filter by ArchiveGroup ID"),
            _qparam("q", "string", "Filter by title or author substring"),
            _qparam("page", "integer", "Page number"),
            _qparam("page_size", "integer", "Page size (max 100)"),
        ],
        response_schema={
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "items": {"type": "array", "items": {"$ref": "#/components/schemas/SuggestedMetadataQueueEntry"}},
                "pagination": {"type": "object"},
            },
        },
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("materials_suggested_metadata_review", "POST"): _op(
        "Accept (fill-blanks-only) or dismiss pending suggested_metadata for one or more editable materials",
        "Materials Write",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["accept", "dismiss"]},
                    "material_id": {"type": "integer"},
                    "material_ids": {"type": "array", "items": {"type": "integer"}},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["material_id"],
                            "properties": {
                                "material_id": {"type": "integer"},
                                "expected_updated_at": {"type": ["string", "null"]},
                            },
                        },
                    },
                    "fields": {"type": "array", "items": {"type": "string"}},
                    "selected_fields": {"type": "array", "items": {"type": "string"}},
                    "expected_updated_at": {"type": ["string", "null"]},
                    "expected_updated_ats": {"type": "object"},
                },
            }
        ),
        extra_responses={
            "400": _ERROR_RESPONSE_REF,
            "409": _error_response("Optimistic lock conflict (CONFLICT_OPTIMISTIC_LOCK)"),
        },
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
        "Apply (or preview via dry_run) a folder template into a project group or target parent folder",
        "Folders",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["template_id"],
                "properties": {
                    "template_id": {"type": "integer"},
                    "parent_folder_id": {"type": ["integer", "null"]},
                    "dry_run": {"type": "boolean", "default": False},
                },
            }
        ),
    ),
    ("project_backfill_template", "POST"): _op(
        "Backfill missing required template folders on an existing project group",
        "Folders",
        request_body=_json_body(
            required=False,
            schema={
                "type": "object",
                "properties": {
                    "template_id": {"type": ["integer", "null"]},
                    "parent_folder_id": {"type": ["integer", "null"]},
                    "dry_run": {"type": "boolean", "default": False},
                },
            },
        ),
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("group_apply_template", "POST"): _op(
        "Apply (or preview via dry_run) a folder template into an existing project group (alias of projects/{group_id}/apply-template/)",
        "Folders",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["template_id"],
                "properties": {
                    "template_id": {"type": "integer"},
                    "parent_folder_id": {"type": ["integer", "null"]},
                    "dry_run": {"type": "boolean", "default": False},
                },
            }
        ),
    ),
    ("group_backfill_template", "POST"): _op(
        "Backfill missing required template folders on an existing project group (alias of projects/{group_id}/backfill-template/)",
        "Folders",
        request_body=_json_body(
            required=False,
            schema={
                "type": "object",
                "properties": {
                    "template_id": {"type": ["integer", "null"]},
                    "parent_folder_id": {"type": ["integer", "null"]},
                    "dry_run": {"type": "boolean", "default": False},
                },
            },
        ),
        extra_responses={"400": _ERROR_RESPONSE_REF},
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
    ("collection_export", "GET"): {
        "summary": "Export an accessible collection / reading list into an ACL-filtered ZIP bundle with MANIFEST.json and references.bib",
        "tags": ["Collections"],
        "parameters": [
            _qparam(
                "include_notes",
                "boolean",
                "Include NOTES.md reading notes inside ZIP (adds has_notes to MANIFEST.json)",
            ),
        ],
        "responses": {
            "200": {"description": "ZIP archive stream"},
            "400": _ERROR_RESPONSE_REF,
            **_COMMON_ERROR_RESPONSES,
        },
    },
    ("collection_notes", "GET"): _op(
        "Export ACL-filtered collection / reading list notes as JSON or Markdown",
        "Collections",
        query_params=[
            _qparam(
                "format",
                "string",
                "Response format: json (default), md, or markdown (also honors Accept: text/markdown)",
                enum=["json", "md", "markdown"],
            )
        ],
        success_content={
            "application/json": {"schema": {"$ref": "#/components/schemas/CollectionNotesResponse"}},
            "text/markdown": {"schema": {"type": "string"}},
        },
        extra_responses={"400": _ERROR_RESPONSE_REF},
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
    ("saved_filters", "GET"): _op(
        "List saved search filters owned by the current user",
        "Workspace",
        query_params=[
            _qparam(
                "scope",
                "string",
                "Filter by page scope (home or publications)",
                enum=["home", "publications"],
            )
        ],
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("saved_filters", "POST"): _op(
        "Create a saved search filter for the current user",
        "Workspace",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["name"],
                "properties": {
                    "name": {"type": "string", "maxLength": 80},
                    "scope": {"type": "string", "enum": ["home", "publications"], "default": "home"},
                    "query_string": {"type": "string"},
                    "query_params": {"type": "object"},
                },
            }
        ),
        success_status="201",
        response_schema={"$ref": "#/components/schemas/SavedFilter"},
        extra_responses={"400": _ERROR_RESPONSE_REF},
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
                    "name": {"type": "string", "maxLength": 80},
                    "scope": {"type": "string", "enum": ["home", "publications"]},
                    "query_string": {"type": "string"},
                    "query_params": {"type": "object"},
                },
            }
        ),
        response_schema={"$ref": "#/components/schemas/SavedFilter"},
        extra_responses={
            "400": _ERROR_RESPONSE_REF,
            "409": _error_response("Optimistic lock conflict (CONFLICT_OPTIMISTIC_LOCK)"),
        },
    ),
    ("saved_filter_detail", "DELETE"): _op("Delete a saved search filter owned by the current user", "Workspace"),
    ("publications_list", "GET"): _op(
        "List publications or export formatted citations/tables (json, bibtex, gbt7714, apa, ris, csljson, ieee, csv, xlsx)",
        "Publications",
        query_params=[
            _qparam("ids", "string", "Comma-separated publication material IDs"),
            _qparam(
                "format",
                "string",
                "json, bibtex, gbt7714, apa, ris, csljson, ieee, csv, or xlsx",
                enum=["json", "bibtex", "gbt7714", "apa", "ris", "csljson", "ieee", "csv", "xlsx"],
            ),
            _qparam("year", "integer", "Filter by publication year"),
            _qparam("year_from", "integer", "Filter by minimum publication year (1900-2100)"),
            _qparam("year_to", "integer", "Filter by maximum publication year (1900-2100)"),
            _qparam("cas_partition", "string", "Filter by CAS partition (1区..4区, Q1..Q4, or unclassified)"),
            _qparam("ccf_rank", "string", "Filter by CCF rank (A, B, C, or unclassified)"),
            _qparam("author", "string", "Filter by author (format-agnostic)"),
            _qparam(
                "author_role",
                "string",
                "Filter by authorship role (first, corresponding, first_corresponding, co_first, first_or_corresponding, unspecified)",
                enum=[
                    "first",
                    "corresponding",
                    "first_corresponding",
                    "co_first",
                    "first_or_corresponding",
                    "unspecified",
                ],
            ),
            _qparam("journal", "string", "Filter by journal name or abbreviation"),
            _qparam("group", "integer", "Filter by ArchiveGroup ID"),
            _qparam("q", "string", "Search query"),
            _qparam("page", "integer", "Page number"),
            _qparam("page_size", "integer", "Page size"),
            _qparam("fields", "string", "Comma-separated field projection"),
        ],
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("publications_compile", "GET"): {
        "summary": "Compile filtered accessible publications into an annual/grant ZIP bundle (summary.xlsx, REPORT.md, references.bib, attachments)",
        "tags": ["Publications"],
        "parameters": [
            _qparam("ids", "string", "Comma-separated publication material IDs"),
            _qparam("bundle_title", "string", "Custom compilation title inside REPORT.md and NOTES.md"),
            _qparam("title", "string", "Legacy alias of bundle_title"),
            _qparam("include_pdfs", "boolean", "Include PDF/attachment files inside ZIP (default true)"),
            _qparam("include_notes", "boolean", "Include compiled NOTES.md reading notes inside ZIP (default false)"),
            _qparam("include_stats_sheet", "boolean", "Include summary statistics sheet/section (default true)"),
            _qparam(
                "format",
                "string",
                "Optional extra citation export format inside ZIP (bibtex, gbt7714, apa, ieee, ris, csljson, md, markdown)",
                enum=["bibtex", "gbt7714", "apa", "ieee", "ris", "csljson", "md", "markdown"],
            ),
            _qparam("year", "integer", "Filter by publication year"),
            _qparam("year_from", "integer", "Filter by minimum publication year (1900-2100)"),
            _qparam("year_to", "integer", "Filter by maximum publication year (1900-2100)"),
            _qparam("cas_partition", "string", "Filter by CAS partition (1区..4区, Q1..Q4, or unclassified)"),
            _qparam("ccf_rank", "string", "Filter by CCF rank (A, B, C, or unclassified)"),
            _qparam("author", "string", "Filter by author"),
            _qparam(
                "author_role",
                "string",
                "Filter by authorship role",
                enum=[
                    "first",
                    "corresponding",
                    "first_corresponding",
                    "co_first",
                    "first_or_corresponding",
                    "unspecified",
                ],
            ),
            _qparam("journal", "string", "Filter by journal name or abbreviation"),
            _qparam("group", "integer", "Filter by ArchiveGroup ID"),
            _qparam("q", "string", "Search query"),
            _qparam("tag", "string", "Filter by tag"),
            _qparam("tags", "string", "Filter by comma-separated tags"),
            _qparam("starred", "boolean", "Filter starred publications"),
            _qparam("has_file", "boolean", "Filter publications with attached evidence file"),
            _qparam(
                "status",
                "string",
                "Filter by version processing status",
                enum=["pending", "processing", "ready", "failed", "none"],
            ),
        ],
        "responses": {
            "200": {"description": "ZIP compilation bundle stream"},
            "400": _ERROR_RESPONSE_REF,
            **_COMMON_ERROR_RESPONSES,
        },
    },
    ("publications_import_bib", "POST"): _op(
        "Parse and import BibTeX entries with duplicate detection, optional folder_id, PDF DOI/title auto-match, and dry_run",
        "Publications",
        request_body={
            "required": True,
            "description": "JSON payload or multipart/form-data with bib_file/bibtex and optional PDF files for auto-matching",
            "content": {
                "multipart/form-data": {
                    "schema": {"type": "object"},
                },
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["bibtex"],
                        "properties": {
                            "bibtex": {"type": "string"},
                            "group_ids": {"type": "array", "items": {"type": "integer"}},
                            "folder_id": {"type": ["integer", "null"]},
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
                },
            },
        },
        success_status="201",
        success_desc="Created (or 200 on dry_run/all skipped)",
    ),
    ("materials_bulk_lifecycle", "POST"): _op(
        "Bulk transition lifecycle_status across accessible materials with per-item ACL, locks, and optional optimistic lock",
        "Materials Write",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["lifecycle_status"],
                "properties": {
                    "lifecycle_status": {
                        "type": "string",
                        "enum": ["draft", "in_review", "approved", "final", "archived"],
                    },
                    "material_ids": {"type": "array", "items": {"type": "integer"}},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["material_id"],
                            "properties": {
                                "material_id": {"type": "integer"},
                                "expected_updated_at": {"type": ["string", "null"]},
                            },
                        },
                    },
                },
            }
        ),
    ),
    ("material_review", "POST"): _op(
        "Update review metadata (due_date, due_note, assigned_reviewer) with optimistic lock",
        "Collaboration",
        request_body=_json_body(
            schema={
                "type": "object",
                "properties": {
                    "due_date": {"type": ["string", "null"], "format": "date"},
                    "due_note": {"type": ["string", "null"], "maxLength": 200},
                    "assigned_reviewer": {"type": ["integer", "string", "null"]},
                    "expected_updated_at": {"type": ["string", "null"]},
                },
            }
        ),
    ),
    ("material_similar", "GET"): _op(
        "Recommend ACL-filtered similar materials for a given material",
        "Materials Read",
        query_params=[
            _qparam("limit", "integer", "Max similar items to return (1-20, default 5)"),
        ],
    ),
    ("material_graph", "GET"): _op(
        "Build ACL-filtered 1-hop or 2-hop typed relation graph around a material",
        "Collaboration",
        query_params=[
            _qparam("hops", "integer", "Traversal depth: 1 or 2 (default 1)"),
        ],
    ),
    ("collection_candidate_materials", "GET"): _op(
        "Search ACL-filtered candidate materials eligible to add to a collection",
        "Collections",
        query_params=[
            _qparam("q", "string", "Filter candidate materials by title, filename, or tags"),
            _qparam("limit", "integer", "Max candidates to return (1-50, default 20)"),
        ],
    ),
    ("search_passages", "GET"): _op(
        "Search ACL-filtered document passages/chunks with page numbers and character offsets",
        "Materials Read",
        query_params=[
            _qparam("q", "string", "Search query (supports bilingual synonym expansion)"),
            _qparam("group", "integer", "Filter by ArchiveGroup ID"),
            _qparam("record_type", "string", "Filter by Material record_type"),
            _qparam("material_id", "integer", "Restrict passage search to a single material ID"),
            _qparam("page", "integer", "Page number (>= 1)"),
            _qparam("page_size", "integer", "Page size (1-100)"),
        ],
    ),
    ("notifications_list", "GET"): _op(
        "List ACL-sanitized notifications and unread count for the current user",
        "Collaboration",
        query_params=[
            _qparam("unread_only", "boolean", "Only return unread notifications"),
            _qparam("page", "integer", "Page number"),
            _qparam("page_size", "integer", "Page size (1-100)"),
        ],
    ),
    ("notification_mark_read", "POST"): _op(
        "Mark a single accessible notification as read",
        "Collaboration",
    ),
    ("notification_mark_all_read", "POST"): _op(
        "Mark all accessible unread notifications for the current user as read",
        "Collaboration",
    ),
    ("chunked_upload_init", "POST"): _op(
        "Initialize a resumable chunked upload session (supports create or material version replace)",
        "Uploads",
        request_body=_json_body(schema={"$ref": "#/components/schemas/ChunkedUploadInitRequest"}),
        success_status="201",
        success_desc="Chunked upload session initialized",
        extra_responses={
            "400": _ERROR_RESPONSE_REF,
            "413": _ERROR_RESPONSE_REF,
            "429": _error_response("Rate limited or chunked upload quota exceeded (QUOTA_EXCEEDED)"),
            "507": _error_response("Insufficient server storage for staged upload (INSUFFICIENT_STORAGE)"),
        },
    ),
    ("chunked_upload_part", "PUT"): _op(
        "Upload a single chunk part by index (raw application/octet-stream or multipart, optional X-Chunk-Sha256)",
        "Uploads",
        query_params=[
            _qparam("chunk_sha256", "string", "Optional SHA-256 hex digest of the uploaded chunk"),
        ],
        request_body={
            "required": True,
            "content": {
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "chunk": {"type": "string", "format": "binary"},
                            "chunk_sha256": {"type": "string"},
                        },
                    }
                },
            },
        },
        extra_responses={
            "400": _ERROR_RESPONSE_REF,
            "409": _error_response("Upload session is not active (completing, completed, aborted, or expired)"),
            "507": _error_response("Insufficient server storage for chunk upload (INSUFFICIENT_STORAGE)"),
        },
    ),
    ("chunked_upload_part", "POST"): _op(
        "Upload a single chunk part by index (raw application/octet-stream or multipart, optional X-Chunk-Sha256)",
        "Uploads",
        query_params=[
            _qparam("chunk_sha256", "string", "Optional SHA-256 hex digest of the uploaded chunk"),
        ],
        request_body={
            "required": True,
            "content": {
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "chunk": {"type": "string", "format": "binary"},
                            "chunk_sha256": {"type": "string"},
                        },
                    }
                },
            },
        },
        extra_responses={
            "400": _ERROR_RESPONSE_REF,
            "409": _error_response("Upload session is not active (completing, completed, aborted, or expired)"),
            "507": _error_response("Insufficient server storage for chunk upload (INSUFFICIENT_STORAGE)"),
        },
    ),
    ("chunked_upload_status", "GET"): _op(
        "Inspect received_chunks, missing_chunks, and integrity state of a chunked upload session",
        "Uploads",
    ),
    ("chunked_upload_complete", "POST"): _op(
        "Assemble uploaded chunks, run SHA-256/content-security checks, and finalize material/version creation",
        "Uploads",
        request_body=_json_body(
            required=False,
            schema={"$ref": "#/components/schemas/ChunkedUploadCompleteRequest"},
        ),
        extra_responses={
            "400": _ERROR_RESPONSE_REF,
            "409": _error_response(
                "Session conflict (COMPLETING, COMPLETED, ABORTED, EXPIRED, HASH_DUPLICATE, or CONFLICT_OPTIMISTIC_LOCK)"
            ),
        },
    ),
    ("chunked_upload_abort", "POST"): _op(
        "Abort an in-progress chunked upload session and clean up staged part files",
        "Uploads",
        extra_responses={
            "409": _error_response("Completed or currently completing upload session cannot be aborted"),
        },
    ),
    ("chunked_upload_abort", "DELETE"): _op(
        "Abort an in-progress chunked upload session and clean up staged part files",
        "Uploads",
        extra_responses={
            "409": _error_response("Completed or currently completing upload session cannot be aborted"),
        },
    ),
    ("material_reading_progress", "GET"): _op(
        "Get saved reading progress for an accessible material",
        "Materials Read",
        response_schema={"$ref": "#/components/schemas/ReadingProgress"},
    ),
    ("material_reading_progress", "POST"): _op(
        "Sync reading progress (page, scale, version_id) for an accessible material",
        "Materials Write",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["page"],
                "properties": {
                    "page": {"type": "integer", "minimum": 1, "maximum": 50000},
                    "scale": {
                        "type": ["string", "number", "null"],
                        "description": "Zoom scale: 'auto', 'page-width', or numeric 0.25..4.0",
                    },
                    "version_id": {"type": ["integer", "string", "null"]},
                },
            }
        ),
        response_schema={"$ref": "#/components/schemas/ReadingProgress"},
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("material_notes", "GET"): _op(
        "Export ACL-filtered reading notes for an accessible material as JSON or Markdown",
        "Materials Read",
        query_params=[
            _qparam(
                "format",
                "string",
                "Response format: json (default), md, or markdown (also honors Accept: text/markdown)",
                enum=["json", "md", "markdown"],
            )
        ],
        success_content={
            "application/json": {"schema": {"$ref": "#/components/schemas/MaterialNotesResponse"}},
            "text/markdown": {"schema": {"type": "string"}},
        },
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("publications_match_pdfs", "POST"): _op(
        "Batch smart-match and attach PDF files to has_file=0 publication records (supports dry_run staging + confirm)",
        "Publications",
        request_body={
            "required": True,
            "description": "Multipart PDF upload (files/pdf_files/pdf_file) or JSON/multipart confirmation with staging_token and optional matches",
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "dry_run": {"type": "boolean"},
                            "staging_token": {"type": "string"},
                            "files": {"type": "array", "items": {"type": "string", "format": "binary"}},
                            "pdf_files": {"type": "array", "items": {"type": "string", "format": "binary"}},
                            "pdf_file": {"type": "string", "format": "binary"},
                            "matches": {
                                "type": "string",
                                "description": "Optional JSON array [{pdf_index, material_id}] or object {pdf_index: material_id}",
                            },
                        },
                    }
                },
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["staging_token"],
                        "properties": {
                            "dry_run": {"type": "boolean"},
                            "staging_token": {"type": "string"},
                            "matches": {
                                "type": ["array", "object"],
                                "description": "Optional override list [{pdf_index, material_id}] or object {pdf_index: material_id}",
                            },
                        },
                    }
                },
            },
        },
        response_schema={"$ref": "#/components/schemas/PublicationsMatchPdfsResponse"},
        extra_responses={
            "400": _error_response(
                "Validation error, invalid/expired staging_token, duplicate assignment, or blocked content (VALIDATION_ERROR / CONTENT_SECURITY_BLOCKED)"
            ),
            "409": _error_response("Target publication already has an attached file version (CONFLICT)"),
            "413": _ERROR_RESPONSE_REF,
            "507": _error_response("Insufficient server storage for staged PDFs (INSUFFICIENT_STORAGE)"),
        },
    ),
    ("research_stats", "GET"): _op(
        "Get ACL-isolated research group statistics (annual publications, partitions, author roles, template completeness, review SLA)",
        "Publications",
        query_params=[
            _qparam("group", "integer", "Filter by accessible ArchiveGroup ID"),
            _qparam("year_from", "integer", "Filter publication metrics from year (1900-2100)"),
            _qparam("year_to", "integer", "Filter publication metrics to year (1900-2100)"),
        ],
        response_schema={"$ref": "#/components/schemas/ResearchStatsResponse"},
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("material_preview_page_matches", "GET"): _op(
        "Find matched PDF/document page numbers and snippets for a search query within an accessible material",
        "Materials Read",
        query_params=[
            _qparam("q", "string", "Search query string (max 200 chars)"),
            _qparam("version_id", "integer", "Specific version ID (defaults to current_version_id)"),
        ],
        response_schema={"$ref": "#/components/schemas/PreviewPageMatchesResponse"},
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("material_shares", "GET"): _op(
        "List external share links and share eligibility status for a manageable material",
        "Collaboration",
        response_schema={"$ref": "#/components/schemas/MaterialShareListResponse"},
    ),
    ("material_shares", "POST"): _op(
        "Create an external share link for a manageable material",
        "Collaboration",
        request_body=_json_body(
            required=False,
            schema={"$ref": "#/components/schemas/ExternalShareCreateRequest"},
        ),
        success_status="201",
        success_desc="External share link created (raw_token returned once)",
        response_schema={"$ref": "#/components/schemas/ExternalShareCreateResponse"},
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("material_share_detail", "DELETE"): _op(
        "Revoke an external share link for a manageable material",
        "Collaboration",
        response_schema={"$ref": "#/components/schemas/ExternalShareRevokeResponse"},
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("material_share_revoke", "POST"): _op(
        "Revoke an external share link for a manageable material",
        "Collaboration",
        request_body=_json_body(required=False),
        response_schema={"$ref": "#/components/schemas/ExternalShareRevokeResponse"},
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("journals_list_create", "GET"): _op(
        "List and filter journals with CAS partition, Top status, CCF rank, aliases, and publication counts",
        "Journals",
        query_params=[
            _qparam("q", "string", "Search journal name, abbreviation, alias, or ISSN"),
            _qparam("filter", "string", "Special filter mode (unclassified)", enum=["unclassified"]),
            _qparam("cas_partition", "string", "Filter by CAS partition (1区..4区, Q1..Q4, or unclassified)"),
            _qparam("ccf_rank", "string", "Filter by CCF rank (A, B, C, or unclassified)"),
            _qparam("is_top", "boolean", "Filter by CAS Top journal flag"),
            _qparam("include_inactive", "boolean", "Include inactive journals (staff only)"),
            _qparam("page", "integer", "Page number"),
            _qparam("page_size", "integer", "Page size (max 100)"),
        ],
        response_schema={
            "type": "object",
            "properties": {
                "items": {"type": "array", "items": {"$ref": "#/components/schemas/JournalDetail"}},
                "pagination": {"type": "object"},
            },
        },
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("journals_list_create", "POST"): _op(
        "Create a new journal ranking entry (unrestricted staff only)",
        "Journals",
        request_body=_json_body(schema={"$ref": "#/components/schemas/JournalWriteRequest"}),
        success_status="201",
        response_schema={"$ref": "#/components/schemas/JournalMutationResponse"},
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("journal_detail", "GET"): _op(
        "Retrieve full journal metadata, aliases, and ranking details",
        "Journals",
        response_schema={
            "type": "object",
            "properties": {"journal": {"$ref": "#/components/schemas/JournalDetail"}},
        },
    ),
    ("journal_detail", "PATCH"): _op(
        "Partially update journal metadata, aliases, CAS partition, Top status, CCF rank, or IF (unrestricted staff only)",
        "Journals",
        request_body=_json_body(schema={"$ref": "#/components/schemas/JournalWriteRequest"}),
        response_schema={"$ref": "#/components/schemas/JournalMutationResponse"},
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("journal_detail", "DELETE"): _op(
        "Deactivate a journal entry (sets is_active=false; unrestricted staff only)",
        "Journals",
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("journal_sync", "POST"): _op(
        "Preview (dry_run) or sync journal rankings from the built-in offline CCF/CAS dictionary (unrestricted staff only)",
        "Journals",
        request_body=_json_body(
            required=False,
            schema={
                "type": "object",
                "properties": {
                    "dry_run": {"type": "boolean", "default": True},
                    "overwrite": {"type": "boolean", "default": False},
                    "merge_conferences": {"type": "boolean", "default": False},
                    "create_missing": {"type": "boolean", "default": True},
                },
            },
        ),
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("journal_merge", "POST"): _op(
        "Merge duplicate journal/conference records into a canonical target journal and re-point publications (unrestricted staff only)",
        "Journals",
        request_body=_json_body(
            schema={
                "type": "object",
                "required": ["target_id", "source_ids"],
                "properties": {
                    "target_id": {"type": "integer"},
                    "source_ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1},
                },
            }
        ),
        extra_responses={"400": _ERROR_RESPONSE_REF},
    ),
    ("journal_io", "GET"): {
        "summary": "Export journal ranking catalog or blank template as CSV or XLSX",
        "tags": ["Journals"],
        "parameters": [
            _qparam("format", "string", "Export format: csv, xlsx, or template", enum=["csv", "xlsx", "template"]),
            _qparam("q", "string", "Filter exported journals by keyword"),
            _qparam("filter", "string", "Special filter mode (unclassified)", enum=["unclassified"]),
            _qparam("cas_partition", "string", "Filter by CAS partition"),
            _qparam("ccf_rank", "string", "Filter by CCF rank"),
            _qparam("is_top", "boolean", "Filter by Top status"),
        ],
        "responses": {
            "200": {"description": "CSV or XLSX attachment stream"},
            **_COMMON_ERROR_RESPONSES,
        },
    },
    ("journal_io", "POST"): _op(
        "Preview (dry_run) or apply CSV/XLSX journal ranking import (unrestricted staff only)",
        "Journals",
        request_body=_multipart_body("Multipart CSV/XLSX upload with 'file', optional 'dry_run' and 'overwrite'"),
        extra_responses={"400": _ERROR_RESPONSE_REF},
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
                                        "CONFLICT",
                                        "CONFLICT_OPTIMISTIC_LOCK",
                                        "HASH_DUPLICATE",
                                        "CONTENT_SECURITY_BLOCKED",
                                        "PAYLOAD_TOO_LARGE",
                                        "QUOTA_EXCEEDED",
                                        "RATE_LIMITED",
                                        "INSUFFICIENT_STORAGE",
                                        "SERVICE_UNAVAILABLE",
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
                "JournalSummary": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string"},
                        "abbreviation": {"type": "string"},
                        "cas_partition": {"type": "string"},
                        "ccf_rank": {"type": "string"},
                        "impact_factor": {"type": ["number", "null"]},
                        "issn": {"type": "string"},
                    },
                },
                "JournalDetail": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string"},
                        "normalized_name": {"type": "string"},
                        "abbreviation": {"type": "string"},
                        "aliases": {"type": "array", "items": {"type": "string"}},
                        "cas_partition": {"type": "string"},
                        "is_top": {"type": "boolean"},
                        "ccf_rank": {"type": "string"},
                        "impact_factor": {"type": ["number", "null"]},
                        "issn": {"type": "string"},
                        "ranking_source": {"type": "string"},
                        "ranking_updated_at": {"type": ["string", "null"]},
                        "is_active": {"type": "boolean"},
                        "publication_count": {"type": "integer"},
                    },
                },
                "JournalWriteRequest": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "maxLength": 255},
                        "abbreviation": {"type": "string", "maxLength": 80},
                        "aliases": {
                            "oneOf": [
                                {"type": "array", "items": {"type": "string"}},
                                {"type": "string"},
                            ]
                        },
                        "cas_partition": {"type": "string"},
                        "is_top": {"type": "boolean"},
                        "ccf_rank": {"type": "string"},
                        "impact_factor": {"type": ["number", "string", "null"]},
                        "issn": {"type": "string", "maxLength": 32},
                        "ranking_source": {"type": "string", "maxLength": 120},
                        "is_active": {"type": "boolean"},
                    },
                },
                "JournalMutationResponse": {
                    "type": "object",
                    "properties": {
                        "ok": {"type": "boolean"},
                        "journal": {"$ref": "#/components/schemas/JournalDetail"},
                    },
                },
                "PublicationMetadata": {
                    "type": "object",
                    "properties": {
                        "authors": {"type": "string"},
                        "authors_list": {"type": "array", "items": {"type": "string"}},
                        "author_role": {"type": "string"},
                        "author_role_label": {"type": "string"},
                        "corresponding_authors": {"type": "string"},
                        "publication_date": {"type": ["string", "null"]},
                        "publication_year": {"type": ["integer", "null"]},
                        "publication_month": {"type": ["integer", "null"]},
                        "journal_id": {"type": ["integer", "null"]},
                        "journal_name": {"type": "string"},
                        "journal_abbreviation": {"type": "string"},
                        "cas_partition": {"type": "string"},
                        "ccf_rank": {"type": "string"},
                        "impact_factor": {"type": ["number", "null"]},
                        "issn": {"type": "string"},
                        "journal": {"anyOf": [{"$ref": "#/components/schemas/JournalSummary"}, {"type": "null"}]},
                        "entry_type": {"type": "string"},
                        "citation_key": {"type": "string"},
                        "booktitle": {"type": "string"},
                        "publisher": {"type": "string"},
                        "volume": {"type": "string"},
                        "issue": {"type": "string"},
                        "pages": {"type": "string"},
                        "doi": {"type": "string"},
                        "url": {"type": "string"},
                        "bibtex_raw": {"type": "string"},
                    },
                },
                "CitationsSummary": {
                    "type": "object",
                    "properties": {
                        "bibtex": {"type": "string"},
                        "gbt7714": {"type": "string"},
                        "apa": {"type": "string"},
                        "ieee": {"type": "string"},
                        "ris": {"type": "string"},
                        "csljson": {"type": "object"},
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
                        "publication": {"$ref": "#/components/schemas/PublicationMetadata"},
                        "citations": {"$ref": "#/components/schemas/CitationsSummary"},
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
                        "publication": {"$ref": "#/components/schemas/PublicationMetadata"},
                        "citations": {"$ref": "#/components/schemas/CitationsSummary"},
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
                        "scope": {"type": "string", "enum": ["home", "publications"]},
                        "name": {"type": "string"},
                        "query_string": {"type": "string"},
                        "query_params": {"type": "object"},
                        "created_at": {"type": "string"},
                        "updated_at": {"type": "string"},
                        "version_token": {"type": "string"},
                    },
                },
                "Notification": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "kind": {
                            "type": "string",
                            "enum": [
                                "mention",
                                "annotation_reply",
                                "review_assigned",
                                "lifecycle_changed",
                                "ownership_transferred",
                                "processing_failed",
                                "review_due_soon",
                                "review_overdue",
                            ],
                        },
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                        "url": {"type": "string"},
                        "is_read": {"type": "boolean"},
                        "read_at": {"type": ["string", "null"]},
                        "created_at": {"type": "string"},
                        "material_id": {"type": ["integer", "null"]},
                        "annotation_id": {"type": ["integer", "null"]},
                        "actor": {"type": ["object", "null"]},
                    },
                },
                "PassageHit": {
                    "type": "object",
                    "properties": {
                        "material_id": {"type": "integer"},
                        "title": {"type": "string"},
                        "group_id": {"type": ["integer", "null"]},
                        "group_name": {"type": "string"},
                        "version_id": {"type": "integer"},
                        "chunk_index": {"type": "integer"},
                        "page_number": {"type": ["integer", "null"]},
                        "char_start": {"type": ["integer", "null"]},
                        "char_end": {"type": ["integer", "null"]},
                        "snippet": {"type": "string"},
                        "score": {"type": "number"},
                    },
                },
                "RelationGraph": {
                    "type": "object",
                    "properties": {
                        "center_id": {"type": ["integer", "null"]},
                        "hops": {"type": "integer"},
                        "node_count": {"type": "integer"},
                        "edge_count": {"type": "integer"},
                        "truncated": {"type": "boolean"},
                        "nodes": {"type": "array", "items": {"type": "object"}},
                        "edges": {"type": "array", "items": {"type": "object"}},
                    },
                },
                "SecurityFlags": {
                    "type": "object",
                    "description": "Content security inspection results recorded on a MaterialVersion.",
                    "properties": {
                        "risk_level": {"type": "string", "enum": ["clean", "warning", "blocked"]},
                        "checks": {"type": "array", "items": {"type": "string"}},
                        "findings": {"type": "array", "items": {"type": "object"}},
                        "clamav_status": {"type": "string"},
                        "scanned_at": {"type": "string"},
                    },
                },
                "MaterialVersionSummary": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "version_number": {"type": "integer"},
                        "original_name": {"type": "string"},
                        "extension": {"type": "string"},
                        "content_type": {"type": "string"},
                        "file_size": {"type": "integer"},
                        "sha256": {"type": "string"},
                        "status": {"type": "string"},
                        "security_flags": {"$ref": "#/components/schemas/SecurityFlags"},
                        "created_at": {"type": "string"},
                        "updated_at": {"type": "string"},
                    },
                },
                "ArchiveGroupSummary": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string"},
                        "is_public": {"type": "boolean"},
                        "sensitivity": {
                            "type": "string",
                            "enum": ["normal", "internal", "confidential", "secret"],
                        },
                        "description": {"type": "string"},
                    },
                },
                "PersonalAccessTokenSummary": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string"},
                        "prefix": {"type": "string"},
                        "scopes": {"type": "array", "items": {"type": "string"}},
                        "is_group_scoped": {"type": "boolean"},
                        "allowed_group_ids": {"type": "array", "items": {"type": "integer"}},
                        "allowed_cidrs": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional IPv4/IPv6 CIDR allowlist enforced for Bearer authentication.",
                        },
                        "expires_at": {"type": ["string", "null"]},
                        "last_used_at": {"type": ["string", "null"]},
                    },
                },
                "ChunkedUploadInitRequest": {
                    "type": "object",
                    "required": ["filename", "total_size"],
                    "properties": {
                        "filename": {"type": "string"},
                        "total_size": {"type": "integer", "minimum": 0},
                        "chunk_size": {"type": "integer", "minimum": 1},
                        "expected_sha256": {"type": "string"},
                        "material_id": {"type": "integer"},
                        "folder_id": {"type": "integer"},
                        "group_id": {"type": "integer"},
                        "group_ids": {"type": "array", "items": {"type": "integer"}},
                        "metadata": {"type": "object"},
                        "confirm_public": {"type": "boolean"},
                    },
                },
                "ChunkedUploadSession": {
                    "type": "object",
                    "properties": {
                        "upload_id": {"type": "string"},
                        "status": {
                            "type": "string",
                            "enum": ["active", "completing", "completed", "aborted", "expired"],
                        },
                        "filename": {"type": "string"},
                        "total_size": {"type": "integer"},
                        "chunk_size": {"type": "integer"},
                        "total_chunks": {"type": "integer"},
                        "received_chunks": {"type": "array", "items": {"type": "integer"}},
                        "missing_chunks": {"type": "array", "items": {"type": "integer"}},
                        "received_bytes": {"type": "integer"},
                        "expected_sha256": {"type": "string"},
                        "group_id": {"type": ["integer", "null"]},
                        "folder_id": {"type": ["integer", "null"]},
                        "material_id": {"type": ["integer", "null"]},
                        "expires_at": {"type": "string"},
                        "urls": {"type": "object"},
                    },
                },
                "ChunkedUploadCompleteRequest": {
                    "type": "object",
                    "properties": {
                        "expected_sha256": {"type": "string"},
                        "allow_duplicate": {"type": "boolean"},
                        "confirm_public": {"type": "boolean"},
                        "duplicate_resolution": {"type": "string", "enum": ["separate", "new_version"]},
                        "duplicate_target_material_id": {"type": "integer"},
                    },
                },
                "ChunkedUploadCompleteResponse": {
                    "type": "object",
                    "properties": {
                        "upload_id": {"type": "string"},
                        "status": {"type": "string"},
                        "material_id": {"type": "integer"},
                        "version_id": {"type": "integer"},
                        "version_number": {"type": "integer"},
                        "sha256": {"type": "string"},
                        "file_size": {"type": "integer"},
                        "security_flags": {"$ref": "#/components/schemas/SecurityFlags"},
                        "duplicate_warnings": {"type": "array", "items": {"type": "object"}},
                    },
                },
                "ReadingProgress": {
                    "type": "object",
                    "properties": {
                        "material_id": {"type": "integer"},
                        "last_page": {"type": ["integer", "null"]},
                        "last_scale": {"type": "string"},
                        "last_version_id": {"type": ["integer", "null"]},
                        "progress_updated_at": {"type": "string"},
                        "progress_ts": {"type": "integer"},
                        "current_version_id": {"type": ["integer", "null"]},
                        "version_matches": {"type": "boolean"},
                    },
                },
                "MaterialNotesResponse": {
                    "type": "object",
                    "properties": {
                        "material_id": {"type": "integer"},
                        "title": {"type": "string"},
                        "markdown": {"type": "string"},
                    },
                },
                "CollectionNotesResponse": {
                    "type": "object",
                    "properties": {
                        "collection_id": {"type": "integer"},
                        "name": {"type": "string"},
                        "markdown": {"type": "string"},
                    },
                },
                "PublicationsMatchPdfsResponse": {
                    "type": "object",
                    "properties": {
                        "ok": {"type": "boolean"},
                        "dry_run": {"type": "boolean"},
                        "staging_token": {"type": "string"},
                        "candidates_count": {"type": "integer"},
                        "matched_count": {"type": "integer"},
                        "unmatched_count": {"type": "integer"},
                        "matches": {"type": "array", "items": {"type": "object"}},
                        "attached": {"type": "array", "items": {"type": "object"}},
                        "conflicts": {"type": "array", "items": {"type": "object"}},
                        "errors": {"type": "array", "items": {"type": "object"}},
                        "attached_count": {"type": "integer"},
                        "conflict_count": {"type": "integer"},
                        "error_count": {"type": "integer"},
                    },
                },
                "ResearchStatsResponse": {
                    "type": "object",
                    "properties": {
                        "ok": {"type": "boolean"},
                        "filters": {
                            "type": "object",
                            "properties": {
                                "group_id": {"type": ["integer", "null"]},
                                "year_from": {"type": ["integer", "null"]},
                                "year_to": {"type": ["integer", "null"]},
                            },
                        },
                        "groups": {"type": "array", "items": {"type": "object"}},
                        "overview": {"type": "object"},
                        "year_series": {"type": "array", "items": {"type": "object"}},
                        "cas_distribution": {"type": "array", "items": {"type": "object"}},
                        "ccf_distribution": {"type": "array", "items": {"type": "object"}},
                        "author_role_summary": {"type": "array", "items": {"type": "object"}},
                        "template_completeness": {"type": "object"},
                        "review_sla": {"type": "object"},
                    },
                },
                "PreviewPageMatch": {
                    "type": "object",
                    "properties": {
                        "page_number": {"type": "integer"},
                        "chunk_index": {"type": "integer"},
                        "char_start": {"type": ["integer", "null"]},
                        "char_end": {"type": ["integer", "null"]},
                        "snippet": {"type": "string"},
                    },
                },
                "PreviewPageMatchesResponse": {
                    "type": "object",
                    "properties": {
                        "material_id": {"type": "integer"},
                        "version_id": {"type": ["integer", "null"]},
                        "query": {"type": "string"},
                        "total_matched_pages": {"type": "integer"},
                        "matches": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/PreviewPageMatch"},
                        },
                    },
                },
                "ExternalShareLinkSummary": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "token_prefix": {"type": "string"},
                        "label": {"type": "string"},
                        "has_passcode": {"type": "boolean"},
                        "expires_at": {"type": "string"},
                        "max_views": {"type": ["integer", "null"]},
                        "view_count": {"type": "integer"},
                        "allow_download": {"type": "boolean"},
                        "is_revoked": {"type": "boolean"},
                        "revoked_at": {"type": ["string", "null"]},
                        "created_at": {"type": "string"},
                        "last_accessed_at": {"type": ["string", "null"]},
                    },
                },
                "MaterialShareListResponse": {
                    "type": "object",
                    "properties": {
                        "material_id": {"type": "integer"},
                        "blocked": {"type": "boolean"},
                        "blocked_reason": {"type": "string"},
                        "links": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/ExternalShareLinkSummary"},
                        },
                    },
                },
                "ExternalShareCreateRequest": {
                    "type": "object",
                    "properties": {
                        "ttl_hours": {"type": ["integer", "null"], "minimum": 1, "maximum": 8760},
                        "ttl_days": {"type": ["integer", "null"], "minimum": 1, "maximum": 365},
                        "expires_at": {"type": ["string", "null"]},
                        "max_views": {"type": ["integer", "null"], "minimum": 1, "maximum": 1000000},
                        "passcode": {"type": ["string", "null"], "maxLength": 64},
                        "allow_download": {"type": "boolean", "default": True},
                        "label": {"type": ["string", "null"], "maxLength": 120},
                    },
                },
                "ExternalShareCreateResponse": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "material_id": {"type": "integer"},
                        "token_prefix": {"type": "string"},
                        "raw_token": {"type": "string"},
                        "share_path": {"type": "string"},
                        "expires_at": {"type": "string"},
                        "max_views": {"type": ["integer", "null"]},
                        "allow_download": {"type": "boolean"},
                        "has_passcode": {"type": "boolean"},
                        "label": {"type": "string"},
                    },
                },
                "ExternalShareRevokeResponse": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "material_id": {"type": "integer"},
                        "token_prefix": {"type": "string"},
                        "is_revoked": {"type": "boolean"},
                        "revoked_at": {"type": ["string", "null"]},
                    },
                },
                "SuggestedMetadataQueueEntry": {
                    "type": "object",
                    "properties": {
                        "material_id": {"type": "integer"},
                        "title": {"type": "string"},
                        "record_type": {"type": "string"},
                        "version_id": {"type": "integer"},
                        "version_number": {"type": "integer"},
                        "group_ids": {"type": "array", "items": {"type": "integer"}},
                        "source_label": {"type": "string"},
                        "is_locked": {"type": "boolean"},
                        "updated_at": {"type": ["string", "null"]},
                        "expected_updated_at": {"type": "string"},
                        "version_token": {"type": "string"},
                        "blank_fields": {"type": "array", "items": {"type": "object"}},
                        "existing_fields": {"type": "array", "items": {"type": "object"}},
                    },
                },
                "MaterialReextractResponse": {
                    "type": "object",
                    "properties": {
                        "ok": {"type": "boolean"},
                        "material_id": {"type": "integer"},
                        "version_id": {"type": "integer"},
                        "version_number": {"type": "integer"},
                        "status": {"type": "string"},
                        "queued": {"type": "boolean"},
                        "force": {"type": "boolean"},
                        "force_ocr": {"type": "boolean"},
                        "extraction_meta": {"type": "object"},
                    },
                },
                "HealthReadyResponse": {
                    "type": "object",
                    "description": "Response schema for GET /health/ready (non-Bearer probe; checks.redis_cache is optional and non-blocking).",
                    "required": ["status", "checks"],
                    "properties": {
                        "status": {"type": "string", "enum": ["ok", "error"]},
                        "checks": {
                            "type": "object",
                            "required": ["database", "redis", "rq_worker", "redis_cache", "meilisearch", "media_root"],
                            "properties": {
                                "database": {
                                    "type": "object",
                                    "required": ["ok", "status"],
                                    "properties": {
                                        "ok": {"type": "boolean"},
                                        "status": {"type": "string", "enum": ["ok", "unavailable"]},
                                    },
                                },
                                "redis": {
                                    "type": "object",
                                    "required": ["ok", "status"],
                                    "properties": {
                                        "ok": {"type": "boolean"},
                                        "status": {
                                            "type": "string",
                                            "enum": ["ok", "skipped_sync_mode", "unavailable"],
                                        },
                                    },
                                },
                                "rq_worker": {
                                    "type": "object",
                                    "required": ["ok", "status", "workers"],
                                    "properties": {
                                        "ok": {"type": "boolean"},
                                        "status": {
                                            "type": "string",
                                            "enum": [
                                                "ok",
                                                "idle",
                                                "insufficient",
                                                "skipped_sync_mode",
                                                "redis_unavailable",
                                            ],
                                        },
                                        "workers": {"type": "integer"},
                                    },
                                },
                                "redis_cache": {
                                    "type": "object",
                                    "description": "Non-blocking shared Django cache Redis health and memory usage object (cache degradation never fails readiness).",
                                    "required": ["ok", "status", "backend"],
                                    "properties": {
                                        "ok": {"type": "boolean"},
                                        "status": {
                                            "type": "string",
                                            "enum": ["ok", "skipped_non_redis", "degraded"],
                                        },
                                        "backend": {"type": "string"},
                                        "used_bytes": {"type": ["integer", "null"]},
                                        "max_bytes": {"type": ["integer", "null"]},
                                        "usage_ratio": {"type": ["number", "null"]},
                                    },
                                },
                                "meilisearch": {
                                    "type": "object",
                                    "required": ["ok", "status", "circuit"],
                                    "properties": {
                                        "ok": {"type": "boolean"},
                                        "status": {
                                            "type": "string",
                                            "enum": ["ok", "degraded", "disabled", "circuit_open"],
                                        },
                                        "circuit": {"type": "string"},
                                        "retry_after_seconds": {"type": "integer"},
                                    },
                                },
                                "media_root": {
                                    "type": "object",
                                    "required": ["ok", "status", "writable", "free_bytes", "min_free_bytes"],
                                    "properties": {
                                        "ok": {"type": "boolean"},
                                        "status": {
                                            "type": "string",
                                            "enum": ["ok", "low_disk", "not_writable"],
                                        },
                                        "writable": {"type": "boolean"},
                                        "free_bytes": {"type": "integer"},
                                        "min_free_bytes": {"type": "integer"},
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
    }
