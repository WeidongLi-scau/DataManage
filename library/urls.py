from django.urls import path

from . import views
from .views.uploads import upload_check_hash

urlpatterns = [
    path("folders/batch/", views.batch_folders, name="batch_folders"),
    path("projects/<int:group_id>/files/", views.browse, name="folder_root"),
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
    path("materials/move/", views.move_materials, name="move_materials"),
    path("account/", views.personal_settings, name="personal_settings"),
    path("account/agent-skill/", views.agent_skill, name="agent_skill"),
    path("account/agent-skill/bundle.tar.gz", views.agent_skill_bundle_tar, name="agent_skill_bundle_tar"),
    path("account/agent-skill/bundle.zip", views.agent_skill_bundle_zip, name="agent_skill_bundle_zip"),
    path("account/agent-skill/SHA256SUMS", views.agent_skill_sha256sums, name="agent_skill_sha256sums"),
    path("guide/", views.user_guide, name="user_guide"),
    path("guide/<slug:slug>/", views.user_guide, name="user_guide_chapter"),
    path("projects/", views.projects, name="projects"),
    path("projects/<int:group_id>/", views.projects, name="project_detail"),
    path("my/uploads/", views.my_upload_batches, name="my_upload_batches"),
    path("materials/bulk/", views.bulk_materials, name="bulk_materials"),
    path("publications/", views.publications, name="publications"),
    path("publications/import-bib/", views.publications_import_bib, name="publications_import_bib"),
    path("workspace/starred/", views.workspace_starred, name="workspace_starred"),
    path("workspace/recent/", views.workspace_recent, name="workspace_recent"),
    path("workspace/quick-search/", views.workspace_quick_search, name="workspace_quick_search"),
    path("filters/saved/", views.saved_filters, name="saved_filters"),
    path("filters/saved/<int:filter_id>/edit/", views.saved_filter_edit, name="saved_filter_edit"),
    path("filters/saved/<int:filter_id>/delete/", views.saved_filter_delete, name="saved_filter_delete"),
    path("manage/users/<int:user_id>/reset-password/", views.reset_member_password, name="reset_member_password"),
    path("manage/users/<int:user_id>/revoke-tokens/", views.revoke_member_tokens, name="revoke_member_tokens"),
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("password/change/", views.first_password_change, name="first_password_change"),
    path("", views.home, name="home"),
    path("upload/", views.upload, name="upload"),
    path("upload/check-hash/", upload_check_hash, name="upload_check_hash"),
    path("batches/<int:batch_id>/", views.upload_batch_detail, name="upload_batch_detail"),
    path("batches/<int:batch_id>/status/", views.upload_batch_status, name="upload_batch_status"),
    path("materials/<int:material_id>/", views.material_detail, name="material_detail"),
    path("materials/<int:material_id>/status/", views.material_processing_status, name="material_processing_status"),
    path("materials/<int:material_id>/edit/", views.edit_material, name="edit_material"),
    path("materials/<int:material_id>/replace/", views.replace_material, name="replace_material"),
    path(
        "materials/<int:material_id>/versions/<int:version_id>/retry/", views.retry_processing, name="retry_processing"
    ),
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
    path("materials/<int:material_id>/preview/text/", views.material_extracted_text, name="material_extracted_text"),
    path("materials/<int:material_id>/delete/", views.delete_material, name="delete_material"),
    path("materials/<int:material_id>/restore/", views.restore_material, name="restore_material"),
    path("materials/<int:material_id>/star/", views.material_star_toggle, name="material_star_toggle"),
    path(
        "materials/<int:material_id>/annotations/", views.material_annotation_create, name="material_annotation_create"
    ),
    path("annotations/<int:annotation_id>/edit/", views.material_annotation_edit, name="material_annotation_edit"),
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
    path("favicon.ico", views.favicon_ico, name="favicon_ico"),
    path("health/", views.health, name="health"),
]
