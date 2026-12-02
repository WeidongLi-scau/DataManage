from django.apps import AppConfig


def _connect_facet_cache_signals():
    from django.contrib.auth import get_user_model
    from django.db.models.signals import m2m_changed, post_delete, post_save

    from .models import ArchiveGroup, Folder, Material, MaterialVersion
    from .views.search import bump_facet_catalog_version

    def _on_model_change(sender, **kwargs):
        bump_facet_catalog_version()

    def _on_version_change(sender, created=False, update_fields=None, **kwargs):
        if created or update_fields is None or "extension" in update_fields:
            bump_facet_catalog_version()

    def _on_m2m_change(sender, action="", **kwargs):
        if action in ("post_add", "post_remove", "post_clear"):
            bump_facet_catalog_version()

    for model in (Material, Folder, ArchiveGroup, get_user_model()):
        uid = f"teaminfo_facet_cache_{model.__name__.lower()}"
        post_save.connect(_on_model_change, sender=model, weak=False, dispatch_uid=f"{uid}_save")
        post_delete.connect(_on_model_change, sender=model, weak=False, dispatch_uid=f"{uid}_delete")

    post_save.connect(
        _on_version_change, sender=MaterialVersion, weak=False, dispatch_uid="teaminfo_facet_cache_mv_save"
    )
    post_delete.connect(
        _on_model_change, sender=MaterialVersion, weak=False, dispatch_uid="teaminfo_facet_cache_mv_delete"
    )

    for through in (Material.groups.through, ArchiveGroup.members.through, ArchiveGroup.managers.through):
        m2m_changed.connect(
            _on_m2m_change,
            sender=through,
            weak=False,
            dispatch_uid=f"teaminfo_facet_cache_m2m_{through._meta.db_table}",
        )


class LibraryConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "library"

    def ready(self):
        _connect_facet_cache_signals()
