from django.urls import path

from . import views_discovery

app_name = "agent_api"

urlpatterns = [
    path("me/", views_discovery.me, name="me"),
]
