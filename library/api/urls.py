from django.urls import path, re_path

from . import auth, views_discovery, views_read, views_write
from .views_write import materials as views_write_materials

app_name = "agent_api"

urlpatterns = [
    path("capabilities/", views_discovery.capabilities, name="capabilities"),
    path("me/", views_discovery.me, name="me"),
    path("openapi.json", views_discovery.openapi_spec, name="openapi_spec"),
    path("materials/", views_read.materials_list, name="materials_list"),
    path("materials/deleted/", views_read.materials_deleted, name="materials_deleted"),
    path("materials/check-hash/", views_write.materials_check_hash, name="materials_check_hash"),
    path("materials/upload/", views_write.materials_upload, name="materials_upload"),
    path("materials/batch-organize/", views_write.materials_batch_organize, name="materials_batch_organize"),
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
    path("materials/<int:material_id>/star/", views_write.material_star, name="material_star"),
    path("materials/<int:material_id>/annotations/", views_write.material_annotations, name="material_annotations"),
    path("annotations/<int:annotation_id>/", views_write.annotation_detail, name="annotation_detail"),
    path("materials/<int:material_id>/relations/", views_write.material_relations, name="material_relations"),
    path(
        "materials/<int:material_id>/relations/<int:relation_id>/",
        views_write.material_relation_detail,
        name="material_relation_detail",
    ),
    path("materials/<int:material_id>/text/", views_read.material_text, name="material_text"),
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
    path("folders/<int:folder_id>/", views_write.folder_detail, name="folder_detail"),
    path("folders/<int:folder_id>/restore/", views_write.folder_restore, name="folder_restore"),
    path("folders/<int:folder_id>/download/", views_read.folder_download, name="folder_download"),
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
    path("publications/import-bib/", views_write.publications_import_bib, name="publications_import_bib"),
    re_path(r"^.*$", auth.api_not_found, name="not_found"),
]
