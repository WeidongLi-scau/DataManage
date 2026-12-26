from django.urls import path

from . import views
from .views import files, notes, publications_match, reading_progress, research, stats, suggested_metadata
from .views.agenda import my_agenda
from .views.auth import (
    account_onboarding_dismiss,
    account_security,
    account_sessions,
    login_2fa,
    oidc_callback,
    oidc_login,
)
from .views.collections import export_collection
from .views.directories import backfill_group_folder_template
from .views.management import manage_audit_export, manage_bulk_metadata
from .views.materials import adopt_metadata, convert_to_zip, preview_diagram_frame
from .views.notifications import (
    manage_webhooks,
    notification_list,
    notification_mark_all_read,
    notification_mark_read,
)
from .views.project_dashboard import project_dashboard
from .views.project_plan import project_plan
from .views.project_portfolio import project_portfolio
from .views.project_report import project_report
from .views.projects import project_files
from .views.review_dispatch import review_dispatch
from .views.search import manage_synonyms
from .views.shares import material_shares_view, public_share_view
from .views.system import health_live, health_ready, metrics_view
from .views.uploads import (
    chunked_upload_abort,
    chunked_upload_complete,
    chunked_upload_init,
    chunked_upload_part,
    chunked_upload_status,
    upload_check_hash,
)
from .views.workflows import (
    collection_candidate_materials_search,
    compile_publications,
    export_search_results,
    publications_citations,
)
from .views.workspace import workbench

urlpatterns = [
    path("research/evidence/", research.evidence, name="research_evidence"),
    path("research/updates/<int:filter_id>/", research.updates, name="research_updates"),
    path("research/breakdown/", research.breakdown, name="research_breakdown"),
    path("research/", research.research_home, name="research_home"),
    path("research/materials/<int:material_id>/", research.research_record, name="research_record"),
    path("research/quality/", research.quality, name="research_quality"),
    path("research/meetings/", research.meetings, name="research_meetings"),
    path("research/handover/", research.handover, name="research_handover"),
    path("filters/saved/<int:filter_id>/subscribe/", research.subscribe, name="research_subscribe"),
    path("folders/batch/", views.batch_folders, name="batch_folders"),
    path("projects/<int:group_id>/files/", views.browse, name="folder_root"),
    path("projects/<int:group_id>/files/list/", project_files, name="project_files"),
    path("projects/<int:group_id>/files/<int:folder_id>/", views.browse, name="folder_browse"),
    path("projects/<int:group_id>/folders/new/", views.folder_action, name="root_folder_create"),
    path("projects/<int:group_id>/folders/<int:folder_id>/new/", views.folder_action, name="folder_create"),
    path(
        "projects/<int:group_id>/folders/<int:folder_id>/rename/",
        views.folder_action,
        {"action": "rename"},
        name="folder_rename",
    ),
    path(
        "projects/<int:group_id>/folders/<int:folder_id>/move/",
        views.folder_action,
        {"action": "move"},
        name="folder_move",
    ),
    path(
        "projects/<int:group_id>/folders/<int:folder_id>/delete/",
        views.folder_action,
        {"action": "delete"},
        name="folder_delete",
    ),
    path("folders/<int:folder_id>/download/", views.folder_download, name="folder_download"),
    path("folders/<int:folder_id>/restore/", views.folder_restore, name="folder_restore"),
    path("projects/<int:group_id>/folders/<int:folder_id>/lock/", views.folder_lock_toggle, name="folder_lock_toggle"),
    path(
        "projects/<int:group_id>/templates/apply/",
        views.apply_group_folder_template,
        name="apply_group_folder_template",
    ),
    path(
        "projects/<int:group_id>/folders/<int:folder_id>/templates/apply/",
        views.apply_group_folder_template,
        name="apply_folder_template",
    ),
    path(
        "projects/<int:group_id>/templates/backfill/",
        backfill_group_folder_template,
        name="backfill_group_folder_template",
    ),
    path(
        "projects/<int:group_id>/folders/<int:folder_id>/templates/backfill/",
        backfill_group_folder_template,
        name="backfill_folder_template",
    ),
    path("materials/move/", views.move_materials, name="move_materials"),
    path("account/", views.personal_settings, name="personal_settings"),
    path("account/security/", account_security, name="account_security"),
    path("account/sessions/", account_sessions, name="account_sessions"),
    path("account/onboarding/dismiss/", account_onboarding_dismiss, name="account_onboarding_dismiss"),
    path("account/agent-skill/", views.agent_skill, name="agent_skill"),
    path("account/agent-skill/bundle.tar.gz", views.agent_skill_bundle_tar, name="agent_skill_bundle_tar"),
    path("account/agent-skill/bundle.zip", views.agent_skill_bundle_zip, name="agent_skill_bundle_zip"),
    path("account/agent-skill/SHA256SUMS", views.agent_skill_sha256sums, name="agent_skill_sha256sums"),
    path("guide/", views.user_guide, name="user_guide"),
    path("guide/<slug:slug>/", views.user_guide, name="user_guide_chapter"),
    path("projects/", views.projects, name="projects"),
    path("projects/portfolio/", project_portfolio, name="project_portfolio"),
    path("projects/<int:group_id>/plan/", project_plan, name="project_plan"),
    path("projects/<int:group_id>/report/", project_report, name="project_report"),
    path("projects/dashboard/", project_dashboard, name="project_dashboard"),
    path("projects/<int:group_id>/", views.projects, name="project_detail"),
    path("projects/<int:group_id>/members/", views.group_membership_manage, name="group_membership_manage"),
    path("collections/", views.collections_index, name="collections_index"),
    path("collections/<int:collection_id>/", views.collection_detail, name="collection_detail"),
    path(
        "collections/<int:collection_id>/candidate-materials/",
        collection_candidate_materials_search,
        name="collection_candidate_materials_search",
    ),
    path("collections/<int:pk>/export/", export_collection, name="collection_export"),
    path("collections/<int:collection_id>/notes.md", notes.collection_export_notes, name="collection_export_notes"),
    path("my/uploads/", views.my_upload_batches, name="my_upload_batches"),
    path("materials/bulk/", views.bulk_materials, name="bulk_materials"),
    path("materials/suggested-metadata/", suggested_metadata.suggested_metadata_queue, name="suggested_metadata_queue"),
    path("publications/", views.publications, name="publications"),
    path("publications/citations/", publications_citations, name="publications_citations"),
    path("publications/compile/", compile_publications, name="publications_compile"),
    path("publications/import-bib/", views.publications_import_bib, name="publications_import_bib"),
    path("publications/match-pdfs/", publications_match.publications_match_pdfs, name="publications_match_pdfs"),
    path("publications/stats/", stats.research_stats, name="research_stats"),
    path("export/search/", export_search_results, name="export_search"),
    path("workspace/starred/", views.workspace_starred, name="workspace_starred"),
    path("workbench/dispatch/", review_dispatch, name="review_dispatch"),
    path("workbench/agenda/", my_agenda, name="my_agenda"),
    path("workbench/", workbench, name="workbench"),
    path("notifications/", notification_list, name="notifications"),
    path("notifications/<int:pk>/read/", notification_mark_read, name="notification_mark_read"),
    path("notifications/read-all/", notification_mark_all_read, name="notification_mark_all_read"),
    path("workspace/recent/", views.workspace_recent, name="workspace_recent"),
    path("workspace/quick-search/", views.workspace_quick_search, name="workspace_quick_search"),
    path("filters/saved/", views.saved_filters, name="saved_filters"),
    path("filters/saved/<int:filter_id>/edit/", views.saved_filter_edit, name="saved_filter_edit"),
    path("filters/saved/<int:filter_id>/delete/", views.saved_filter_delete, name="saved_filter_delete"),
    path("manage/users/<int:user_id>/reset-password/", views.reset_member_password, name="reset_member_password"),
    path("manage/users/<int:user_id>/revoke-tokens/", views.revoke_member_tokens, name="revoke_member_tokens"),
    path("login/", views.login_view, name="login"),
    path("login/2fa/", login_2fa, name="login_2fa"),
    path("login/oidc/", oidc_login, name="login_oidc"),
    path("login/oidc/callback/", oidc_callback, name="login_oidc_callback"),
    path("logout/", views.logout_view, name="logout"),
    path("password/change/", views.first_password_change, name="first_password_change"),
    path("", views.home, name="home"),
    path("tags/suggest/", views.tags_suggest, name="tags_suggest"),
    path("search/facets/", views.search_contextual_facets, name="search_contextual_facets"),
    path("upload/", views.upload, name="upload"),
    path("upload/check-hash/", upload_check_hash, name="upload_check_hash"),
    path("upload/chunked/init/", chunked_upload_init, name="chunked_upload_init"),
    path(
        "upload/chunked/<uuid:upload_id>/chunk/<int:chunk_index>/",
        chunked_upload_part,
        name="chunked_upload_part",
    ),
    path("upload/chunked/<uuid:upload_id>/status/", chunked_upload_status, name="chunked_upload_status"),
    path("upload/chunked/<uuid:upload_id>/complete/", chunked_upload_complete, name="chunked_upload_complete"),
    path("upload/chunked/<uuid:upload_id>/abort/", chunked_upload_abort, name="chunked_upload_abort"),
    path("s/<str:token>/", public_share_view, name="share_public"),
    path("batches/<int:batch_id>/", views.upload_batch_detail, name="upload_batch_detail"),
    path("batches/<int:batch_id>/status/", views.upload_batch_status, name="upload_batch_status"),
    path("materials/<int:material_id>/", views.material_detail, name="material_detail"),
    path("materials/<int:material_id>/notes.md", notes.material_export_notes, name="material_export_notes"),
    path(
        "materials/<int:material_id>/reading-progress/",
        reading_progress.material_reading_progress,
        name="material_reading_progress",
    ),
    path("materials/<int:material_id>/status/", views.material_processing_status, name="material_processing_status"),
    path("materials/<int:material_id>/edit/", views.edit_material, name="edit_material"),
    path("materials/<int:material_id>/shares/", material_shares_view, name="material_shares"),
    path("materials/<int:material_id>/replace/", views.replace_material, name="replace_material"),
    path("materials/<int:material_id>/lock/", views.material_lock_toggle, name="material_lock_toggle"),
    path(
        "materials/<int:material_id>/lifecycle/",
        views.material_lifecycle_transition,
        name="material_lifecycle_transition",
    ),
    path("materials/<int:material_id>/extract-zip/", views.extract_material_zip, name="extract_material_zip"),
    path("materials/<int:pk>/adopt-metadata/", adopt_metadata, name="material_adopt_metadata"),
    path("materials/<int:pk>/convert-to-zip/", convert_to_zip, name="material_convert_to_zip"),
    path(
        "materials/<int:material_id>/collections/", views.material_add_to_collection, name="material_add_to_collection"
    ),
    path(
        "materials/<int:material_id>/versions/<int:version_id>/retry/", views.retry_processing, name="retry_processing"
    ),
    path("materials/<int:material_id>/reextract/", views.reextract_material, name="reextract_material"),
    path(
        "materials/<int:material_id>/versions/<int:version_id>/download/",
        views.download_material,
        name="version_download",
    ),
    path(
        "materials/<int:material_id>/versions/<int:version_id>/preview/", views.preview_material, name="version_preview"
    ),
    path(
        "materials/<int:material_id>/versions/<int:version_id>/preview/content/",
        views.preview_content,
        name="version_preview_content",
    ),
    path(
        "materials/<int:material_id>/versions/<int:version_id>/restore/", views.restore_version, name="restore_version"
    ),
    path("materials/<int:material_id>/download/", views.download_material, name="download_material"),
    path("materials/<int:material_id>/thumbnail/", views.material_thumbnail, name="material_thumbnail"),
    path("materials/<int:material_id>/preview/", views.preview_material, name="preview_material"),
    path("materials/<int:material_id>/preview/content/", views.preview_content, name="preview_content"),
    path("materials/<int:pk>/preview/diagram-frame/", preview_diagram_frame, name="material_preview_diagram_frame"),
    path("materials/<int:material_id>/preview/text/", views.material_extracted_text, name="material_extracted_text"),
    path(
        "materials/<int:material_id>/preview/page-matches/",
        files.material_preview_page_matches,
        name="material_preview_page_matches",
    ),
    path("materials/<int:material_id>/zip-entry/", views.zip_entry_action, name="zip_entry_action"),
    path(
        "materials/<int:material_id>/versions/<int:version_id>/zip-entry/",
        views.zip_entry_action,
        name="version_zip_entry_action",
    ),
    path("materials/<int:material_id>/delete/", views.delete_material, name="delete_material"),
    path("materials/<int:material_id>/restore/", views.restore_material, name="restore_material"),
    path("materials/<int:material_id>/star/", views.material_star_toggle, name="material_star_toggle"),
    path(
        "materials/<int:material_id>/annotations/", views.material_annotation_create, name="material_annotation_create"
    ),
    path("annotations/<int:annotation_id>/edit/", views.material_annotation_edit, name="material_annotation_edit"),
    path(
        "annotations/<int:annotation_id>/resolve/",
        views.material_annotation_resolve,
        name="material_annotation_resolve",
    ),
    path(
        "annotations/<int:annotation_id>/delete/", views.material_annotation_delete, name="material_annotation_delete"
    ),
    path(
        "materials/<int:material_id>/relations/search/", views.material_relation_search, name="material_relation_search"
    ),
    path("materials/<int:material_id>/relations/", views.material_relation_add, name="material_relation_add"),
    path(
        "materials/<int:material_id>/relations/<int:relation_id>/delete/",
        views.material_relation_delete,
        name="material_relation_delete",
    ),
    path("recycle-bin/", views.recycle_bin, name="recycle_bin"),
    path("recycle-bin/batch/", views.recycle_bin_batch, name="recycle_bin_batch"),
    path("system/", views.system_status, name="system_status"),
    path("system/recover-stale/", views.recover_stale_tasks, name="recover_stale_tasks"),
    path("system/reindex/", views.system_reindex_search, name="system_reindex_search"),
    path("bibliography/parse/", views.parse_bibtex, name="parse_bibtex"),
    path("manage/", views.management_home, name="management_home"),
    path("manage/audit/", views.manage_audit, name="manage_audit"),
    path("manage/audit/export/", manage_audit_export, name="manage_audit_export"),
    path("manage/users/", views.manage_users, name="manage_users"),
    path("manage/users/<int:user_id>/", views.manage_users, name="edit_managed_user"),
    path("manage/groups/", views.manage_groups, name="manage_groups"),
    path("manage/groups/<int:group_id>/", views.manage_groups, name="edit_managed_group"),
    path("manage/collections/", views.manage_collections, name="manage_collections"),
    path("manage/collections/<int:collection_id>/", views.manage_collections, name="edit_collection"),
    path("manage/categories/", views.manage_categories, name="manage_categories"),
    path("manage/categories/<int:category_id>/", views.manage_categories, name="edit_category"),
    path("manage/journals/", views.manage_journals, name="manage_journals"),
    path("manage/journals/<int:journal_id>/", views.manage_journals, name="edit_journal"),
    path("manage/tags/", views.manage_tags, name="manage_tags"),
    path("manage/folder-templates/", views.manage_folder_templates, name="manage_folder_templates"),
    path("manage/folder-templates/<int:template_id>/", views.manage_folder_templates, name="edit_folder_template"),
    path("manage/bulk-metadata/", manage_bulk_metadata, name="manage_bulk_metadata"),
    path("manage/webhooks/", manage_webhooks, name="manage_webhooks"),
    path("manage/synonyms/", manage_synonyms, name="manage_synonyms"),
    path("favicon.ico", views.favicon_ico, name="favicon_ico"),
    path("health/", views.health, name="health"),
    path("health/live", health_live, name="health_live"),
    path("health/live/", health_live),
    path("health/ready", health_ready, name="health_ready"),
    path("health/ready/", health_ready),
    path("metrics", metrics_view, name="metrics"),
    path("metrics/", metrics_view),
]
