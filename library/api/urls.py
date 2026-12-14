from django.urls import path, re_path

from . import auth, views_discovery, views_notes, views_read, views_reading, views_shares, views_stats, views_write
from .views_write import materials as views_write_materials
from .views_write import publications_match as views_write_publications_match

app_name = "agent_api"

urlpatterns = [
    path("capabilities/", views_discovery.capabilities, name="capabilities"),
    path("me/", views_discovery.me, name="me"),
    path("openapi.json", views_discovery.openapi_spec, name="openapi_spec"),
    path("materials/", views_read.materials_list, name="materials_list"),
    path("materials/deleted/", views_read.materials_deleted, name="materials_deleted"),
    path("materials/check-hash/", views_write.materials_check_hash, name="materials_check_hash"),
    path("materials/upload/", views_write.materials_upload, name="materials_upload"),
    path("materials/export/", views_read.materials_export, name="materials_export"),
    path("materials/bulk-metadata/", views_write_materials.materials_bulk_metadata, name="materials_bulk_metadata"),
    path("materials/bulk/lifecycle/", views_write_materials.materials_bulk_lifecycle, name="materials_bulk_lifecycle"),
    path("materials/batch-organize/", views_write.materials_batch_organize, name="materials_batch_organize"),
    path(
        "materials/suggested-metadata/",
        views_read.materials_suggested_metadata,
        name="materials_suggested_metadata",
    ),
    path(
        "materials/suggested-metadata/review/",
        views_write_materials.materials_suggested_metadata_review,
        name="materials_suggested_metadata_review",
    ),
    path(
        "materials/<int:material_id>/",
        auth.agent_method_dispatch(
            {
                "GET": ("read", views_read._material_detail_view),
                "PATCH": ("write", views_write._material_update_view),
                "DELETE": ("delete", views_write._material_delete_view),
            }
        ),
        name="material_detail",
    ),
    path("materials/<int:material_id>/replace/", views_write.material_replace, name="material_replace"),
    path("materials/<int:material_id>/restore/", views_write.material_restore, name="material_restore"),
    path("materials/<int:material_id>/lock/", views_write.material_lock, name="material_lock"),
    path("materials/<int:material_id>/lifecycle/", views_write.material_lifecycle, name="material_lifecycle"),
    path("materials/<int:material_id>/review/", views_write_materials.material_review, name="material_review"),
    path("materials/<int:material_id>/similar/", views_read.material_similar, name="material_similar"),
    path("materials/<int:material_id>/graph/", views_read.material_graph, name="material_graph"),
    path(
        "materials/<int:material_id>/cross-group-move/",
        views_write.material_cross_group_move,
        name="material_cross_group_move",
    ),
    path("materials/<int:material_id>/diff/", views_read.material_diff, name="material_diff"),
    path("materials/<int:material_id>/zip-entries/", views_read.material_zip_entries, name="material_zip_entries"),
    path(
        "materials/<int:material_id>/zip-entries/download/",
        views_read.material_zip_entry_download,
        name="material_zip_entry_download",
    ),
    path("materials/<int:material_id>/extract-zip/", views_write.material_extract_zip, name="material_extract_zip"),
    path(
        "materials/<int:material_id>/adopt-metadata/",
        views_write_materials.material_adopt_metadata,
        name="material_adopt_metadata",
    ),
    path(
        "materials/<int:material_id>/convert-to-zip/",
        views_write_materials.material_convert_to_zip,
        name="material_convert_to_zip",
    ),
    path(
        "materials/<int:material_id>/reextract/",
        views_write_materials.material_reextract,
        name="material_reextract",
    ),
    path("materials/<int:material_id>/star/", views_write.material_star, name="material_star"),
    path("materials/<int:material_id>/annotations/", views_write.material_annotations, name="material_annotations"),
    path("annotations/<int:annotation_id>/", views_write.annotation_detail, name="annotation_detail"),
    path("annotations/<int:annotation_id>/resolve/", views_write.annotation_resolve, name="annotation_resolve"),
    path("materials/<int:material_id>/relations/", views_write.material_relations, name="material_relations"),
    path(
        "materials/<int:material_id>/relations/<int:relation_id>/",
        views_write.material_relation_detail,
        name="material_relation_detail",
    ),
    path("materials/<int:material_id>/text/", views_read.material_text, name="material_text"),
    path(
        "materials/<int:material_id>/preview/page-matches/",
        views_read.material_preview_page_matches,
        name="material_preview_page_matches",
    ),
    path(
        "materials/<int:material_id>/reading-progress/",
        views_reading.material_reading_progress,
        name="material_reading_progress",
    ),
    path("materials/<int:material_id>/notes/", views_notes.material_notes, name="material_notes"),
    path("materials/<int:material_id>/shares/", views_shares.material_shares, name="material_shares"),
    path(
        "materials/<int:material_id>/shares/<int:share_id>/",
        views_shares.material_share_detail,
        name="material_share_detail",
    ),
    path(
        "materials/<int:material_id>/shares/<int:share_id>/revoke/",
        views_shares.material_share_revoke,
        name="material_share_revoke",
    ),
    path("materials/<int:material_id>/download/", views_read.material_download, name="material_download"),
    path(
        "materials/<int:material_id>/versions/<int:version_id>/download/",
        views_read.material_download,
        name="material_version_download",
    ),
    path(
        "materials/<int:material_id>/versions/<int:version_id>/restore/",
        views_write_materials.material_version_restore,
        name="material_version_restore",
    ),
    path(
        "materials/<int:material_id>/versions/<int:version_id>/retry/",
        views_write_materials.material_version_retry,
        name="material_version_retry",
    ),
    path("batches/<int:batch_id>/", views_read.batch_detail, name="batch_detail"),
    path("batches/<int:batch_id>/status/", views_read.batch_status, name="batch_status"),
    path("projects/<int:group_id>/tree/", views_read.project_tree, name="project_tree"),
    path("projects/<int:group_id>/folders/", views_write.project_folders, name="project_folders"),
    path("projects/<int:group_id>/memberships/", views_write.project_memberships, name="project_memberships"),
    path(
        "projects/<int:group_id>/memberships/<int:user_id>/",
        views_write.project_membership_detail,
        name="project_membership_detail",
    ),
    path("projects/<int:group_id>/settings/", views_write.project_settings, name="project_settings"),
    path(
        "projects/<int:group_id>/transfer-ownership/",
        views_write.project_transfer_ownership,
        name="project_transfer_ownership",
    ),
    path("projects/<int:group_id>/apply-template/", views_write.project_apply_template, name="project_apply_template"),
    path(
        "projects/<int:group_id>/backfill-template/",
        views_write.project_backfill_template,
        name="project_backfill_template",
    ),
    path("groups/<int:group_id>/apply-template/", views_write.project_apply_template, name="group_apply_template"),
    path(
        "groups/<int:group_id>/backfill-template/",
        views_write.project_backfill_template,
        name="group_backfill_template",
    ),
    path("folder-templates/", views_write.folder_templates, name="folder_templates"),
    path("folders/<int:folder_id>/", views_write.folder_detail, name="folder_detail"),
    path("folders/<int:folder_id>/lock/", views_write.folder_lock, name="folder_lock"),
    path("folders/<int:folder_id>/restore/", views_write.folder_restore, name="folder_restore"),
    path("folders/<int:folder_id>/download/", views_read.folder_download, name="folder_download"),
    path("collections/", views_write.collections_list, name="collections_list"),
    path("collections/<int:collection_id>/", views_write.collection_detail, name="collection_detail"),
    path(
        "collections/<int:collection_id>/candidate-materials/",
        views_read.collection_candidate_materials,
        name="collection_candidate_materials",
    ),
    path("collections/<int:collection_id>/export/", views_read.collection_export, name="collection_export"),
    path("collections/<int:collection_id>/notes/", views_notes.collection_notes, name="collection_notes"),
    path("collections/<int:collection_id>/items/", views_write.collection_items, name="collection_items"),
    path(
        "collections/<int:collection_id>/items/<int:material_id>/",
        views_write.collection_item_detail,
        name="collection_item_detail",
    ),
    path("tags/", views_write.tags_list, name="tags_list"),
    path("tags/merge/", views_write.tags_merge, name="tags_merge"),
    path("workspace/starred/", views_read.workspace_starred, name="workspace_starred"),
    path("workspace/recent/", views_read.workspace_recent, name="workspace_recent"),
    path(
        "filters/saved/",
        auth.agent_method_dispatch(
            {
                "GET": ("read", views_read._saved_filters_list_view),
                "POST": ("write", views_write._saved_filter_create_view),
            }
        ),
        name="saved_filters",
    ),
    path("filters/saved/<int:filter_id>/", views_write.saved_filter_detail, name="saved_filter_detail"),
    path("publications/", views_read.publications_list, name="publications_list"),
    path("publications/compile/", views_read.publications_compile, name="publications_compile"),
    path("publications/import-bib/", views_write.publications_import_bib, name="publications_import_bib"),
    path(
        "publications/match-pdfs/",
        views_write_publications_match.publications_match_pdfs,
        name="publications_match_pdfs",
    ),
    path(
        "journals/",
        auth.agent_method_dispatch(
            {
                "GET": ("read", views_read._journals_list_view),
                "POST": ("write", views_write._journal_create_view),
            }
        ),
        name="journals_list_create",
    ),
    path("journals/sync/", views_write.journal_sync, name="journal_sync"),
    path("journals/merge/", views_write.journal_merge, name="journal_merge"),
    path(
        "journals/io/",
        auth.agent_method_dispatch(
            {
                "GET": ("read", views_read._journal_io_export_view),
                "POST": ("write", views_write._journal_io_import_view),
            }
        ),
        name="journal_io",
    ),
    path(
        "journals/<int:journal_id>/",
        auth.agent_method_dispatch(
            {
                "GET": ("read", views_read._journal_detail_view),
                "PATCH": ("write", views_write._journal_update_view),
                "DELETE": ("write", views_write._journal_delete_view),
            }
        ),
        name="journal_detail",
    ),
    path("stats/research/", views_stats.research_stats, name="research_stats"),
    path("search/passages/", views_read.search_passages, name="search_passages"),
    path("notifications/", views_read.notifications_list, name="notifications_list"),
    path(
        "notifications/<int:notification_id>/read/",
        views_write_materials.notification_mark_read,
        name="notification_mark_read",
    ),
    path(
        "notifications/read-all/",
        views_write_materials.notification_mark_all_read,
        name="notification_mark_all_read",
    ),
    path("uploads/chunked/init/", views_write_materials.chunked_upload_init, name="chunked_upload_init"),
    path(
        "uploads/chunked/<uuid:upload_id>/chunk/<int:chunk_index>/",
        views_write_materials.chunked_upload_part,
        name="chunked_upload_part",
    ),
    path(
        "uploads/chunked/<uuid:upload_id>/status/",
        views_write_materials.chunked_upload_status,
        name="chunked_upload_status",
    ),
    path(
        "uploads/chunked/<uuid:upload_id>/complete/",
        views_write_materials.chunked_upload_complete,
        name="chunked_upload_complete",
    ),
    path(
        "uploads/chunked/<uuid:upload_id>/abort/",
        views_write_materials.chunked_upload_abort,
        name="chunked_upload_abort",
    ),
    re_path(r"^.*$", auth.api_not_found, name="not_found"),
]
