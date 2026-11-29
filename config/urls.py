from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/v1/", include("library.api.urls")),
    path("", include("library.urls")),
]

handler500 = "library.views.system.server_error"
