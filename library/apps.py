import logging
import sys

from django.apps import AppConfig

logger = logging.getLogger(__name__)

_USER_FACET_FIELDS = frozenset({"username", "first_name", "last_name", "is_active"})


def _configure_sqlite_connection(sender, connection, **kwargs):
    if connection.vendor != "sqlite":
        return
    db_name = str(connection.settings_dict.get("NAME") or "")
    is_memory = (
        not db_name or db_name == ":memory:" or db_name.startswith("file::memory:") or "mode=memory" in db_name.lower()
    )
    cursor = connection.cursor()
    try:
        cursor.execute("PRAGMA busy_timeout=15000;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA foreign_keys=ON;")
        if not is_memory:
            cursor.execute("PRAGMA journal_mode;")
            row = cursor.fetchone()
            current_mode = str(row[0]).lower() if row and row[0] is not None else ""
            if current_mode != "wal":
                cursor.execute("PRAGMA journal_mode=WAL;")
            if sys.maxsize > 2**32:
                # Read file-backed pages on demand, without copying large scans through the page cache.
                cursor.execute("PRAGMA mmap_size=1073741824;")
    finally:
        cursor.close()


def _connect_sqlite_connection_signals():
    from django.db.backends.signals import connection_created

    connection_created.connect(
        _configure_sqlite_connection,
        weak=False,
        dispatch_uid="teaminfo_sqlite_connection_pragmas",
    )


def _invalidate_must_change_password_cache(user_id: int | None) -> None:
    if not user_id:
        return
    from django.core.cache import cache

    key = f"must_change_pw:v1:{user_id}"
    try:
        cache.delete(key)
    except Exception:
        logger.warning("Failed to invalidate password-change cache for user_id=%s", user_id, exc_info=True)


def _connect_account_state_signals():
    from django.db import transaction
    from django.db.models.signals import post_delete, post_save

    from .models import UserAccountState

    def _on_user_account_state_change(sender, instance, **kwargs):
        user_id = getattr(instance, "user_id", None)
        if not user_id:
            return
        _invalidate_must_change_password_cache(user_id)
        try:
            transaction.on_commit(lambda uid=user_id: _invalidate_must_change_password_cache(uid))
        except Exception:
            logger.warning(
                "Failed to schedule on_commit password-change cache invalidation for user_id=%s",
                user_id,
                exc_info=True,
            )

    post_save.connect(
        _on_user_account_state_change,
        sender=UserAccountState,
        weak=False,
        dispatch_uid="teaminfo_account_state_cache_save",
    )
    post_delete.connect(
        _on_user_account_state_change,
        sender=UserAccountState,
        weak=False,
        dispatch_uid="teaminfo_account_state_cache_delete",
    )


def _connect_facet_cache_signals():
    from django.contrib.auth import get_user_model
    from django.db.models.signals import m2m_changed, post_delete, post_save

    from .models import (
        ArchiveGroup,
        Folder,
        FolderTemplate,
        GroupMembership,
        Journal,
        Material,
        MaterialCategory,
        MaterialVersion,
        PublicationMetadata,
        Tag,
    )
    from .views.search import bump_facet_catalog_version

    def _on_model_change(sender, **kwargs):
        bump_facet_catalog_version()

    def _on_user_change(sender, created=False, update_fields=None, **kwargs):
        if created or update_fields is None or (set(update_fields) & _USER_FACET_FIELDS):
            bump_facet_catalog_version()

    def _on_version_change(sender, created=False, update_fields=None, **kwargs):
        if created or update_fields is None or "extension" in update_fields:
            bump_facet_catalog_version()

    def _on_m2m_change(sender, action="", **kwargs):
        if action in ("post_add", "post_remove", "post_clear"):
            bump_facet_catalog_version()

    for model in (
        Material,
        Folder,
        FolderTemplate,
        ArchiveGroup,
        GroupMembership,
        Journal,
        MaterialCategory,
        PublicationMetadata,
        Tag,
    ):
        uid = f"teaminfo_facet_cache_{model.__name__.lower()}"
        post_save.connect(_on_model_change, sender=model, weak=False, dispatch_uid=f"{uid}_save")
        post_delete.connect(_on_model_change, sender=model, weak=False, dispatch_uid=f"{uid}_delete")

    user_model = get_user_model()
    post_save.connect(_on_user_change, sender=user_model, weak=False, dispatch_uid="teaminfo_facet_cache_user_save")
    post_delete.connect(
        _on_model_change, sender=user_model, weak=False, dispatch_uid="teaminfo_facet_cache_user_delete"
    )

    post_save.connect(
        _on_version_change, sender=MaterialVersion, weak=False, dispatch_uid="teaminfo_facet_cache_mv_save"
    )
    post_delete.connect(
        _on_model_change, sender=MaterialVersion, weak=False, dispatch_uid="teaminfo_facet_cache_mv_delete"
    )

    for through in (
        Material.groups.through,
        Material.tag_items.through,
        ArchiveGroup.members.through,
        ArchiveGroup.managers.through,
    ):
        m2m_changed.connect(
            _on_m2m_change,
            sender=through,
            weak=False,
            dispatch_uid=f"teaminfo_facet_cache_m2m_{through._meta.db_table}",
        )


def _connect_notification_cache_signals():
    from django.db import transaction
    from django.db.models.signals import post_delete, post_save

    from .context_processors import invalidate_unread_notification_cache
    from .models import Notification

    def _invalidate_recipient(sender, instance, **kwargs):
        recipient_id = getattr(instance, "recipient_id", None)
        if not recipient_id:
            return
        invalidate_unread_notification_cache(recipient_id)
        transaction.on_commit(lambda uid=recipient_id: invalidate_unread_notification_cache(uid))

    post_save.connect(
        _invalidate_recipient,
        sender=Notification,
        weak=False,
        dispatch_uid="teaminfo_notif_unread_cache_save",
    )
    post_delete.connect(
        _invalidate_recipient,
        sender=Notification,
        weak=False,
        dispatch_uid="teaminfo_notif_unread_cache_delete",
    )


class LibraryConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "library"

    def ready(self):
        _connect_sqlite_connection_signals()
        _connect_account_state_signals()
        _connect_facet_cache_signals()
        _connect_notification_cache_signals()
