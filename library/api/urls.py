from django.urls import path, re_path

from . import auth, views_discovery, views_read

app_name = "agent_api"

urlpatterns = [
    path("capabilities/", views_discovery.capabilities, name="capabilities"),
    path("me/", views_discovery.me, name="me"),
    path("materials/", views_read.materials_list, name="materials_list"),
    path("materials/<int:material_id>/", views_read.material_detail, name="material_detail"),
    path("materials/<int:material_id>/text/", views_read.material_text, name="material_text"),
    path("materials/<int:material_id>/download/", views_read.material_download, name="material_download"),
    path(
        "materials/<int:material_id>/versions/<int:version_id>/download/",
        views_read.material_download,
        name="material_version_download",
    ),
    path("projects/<int:group_id>/tree/", views_read.project_tree, name="project_tree"),
    path("workspace/starred/", views_read.workspace_starred, name="workspace_starred"),
    path("workspace/recent/", views_read.workspace_recent, name="workspace_recent"),
    path("filters/saved/", views_read.saved_filters_list, name="saved_filters"),
    path("publications/", views_read.publications_list, name="publications_list"),
    re_path(r"^.*$", auth.api_not_found, name="not_found"),
]
