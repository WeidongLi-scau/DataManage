from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import logging
from pathlib import Path

from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction

from library.models import MaterialVersion, StoredFile

logger = logging.getLogger(__name__)

_active_created_blobs: ContextVar[list[str] | None] = ContextVar("active_created_blobs", default=None)


def clean_upload_filename(raw_name):
    return Path((raw_name or "").replace("\\", "/")).name[:255] or "file"


def checksum(uploaded_file):
    digest = hashlib.sha256()
    for chunk in uploaded_file.chunks():
        digest.update(chunk)
    uploaded_file.seek(0)
    return digest.hexdigest()


def cleanup_unreferenced_blob(blob_name):
    if not blob_name:
        return
    try:
        if not StoredFile.objects.filter(file=blob_name).exists():
            default_storage.delete(blob_name)
    except Exception:
        logger.warning("Failed to clean up unreferenced blob %s", blob_name, exc_info=True)


@contextmanager
def rollback_blob_cleanup():
    created_blobs = []
    token = _active_created_blobs.set(created_blobs)
    committed = False
    try:
        yield created_blobs
        committed = True
    finally:
        _active_created_blobs.reset(token)
        if not committed:
            for blob_name in dict.fromkeys(created_blobs):
                cleanup_unreferenced_blob(blob_name)


def create_version(*, material, uploaded_file, user, version_number):
    created_blobs = _active_created_blobs.get()
    sha256 = checksum(uploaded_file)
    stored_file_qs = StoredFile.objects.filter(sha256=sha256)
    if transaction.get_connection().in_atomic_block:
        stored_file_qs = stored_file_qs.select_for_update()
    stored_file = stored_file_qs.first()
    newly_saved_blob = None
    if stored_file is None:
        uploaded_file.seek(0)
        candidate = StoredFile(
            sha256=sha256,
            file_size=uploaded_file.size,
            content_type=uploaded_file.content_type or "application/octet-stream",
        )
        candidate.file.save(sha256, uploaded_file, save=False)
        newly_saved_blob = candidate.file.name
        if created_blobs is not None and newly_saved_blob:
            created_blobs.append(newly_saved_blob)
        try:
            with transaction.atomic():
                candidate.save()
            stored_file = candidate
        except IntegrityError:
            stored_file = StoredFile.objects.get(sha256=sha256)
            if newly_saved_blob and newly_saved_blob != stored_file.file.name:
                if created_blobs is not None and newly_saved_blob in created_blobs:
                    created_blobs.remove(newly_saved_blob)
                cleanup_unreferenced_blob(newly_saved_blob)
            newly_saved_blob = None
        except Exception:
            if created_blobs is None and newly_saved_blob:
                cleanup_unreferenced_blob(newly_saved_blob)
            raise

    original_name = clean_upload_filename(uploaded_file.name)
    extension = Path(original_name).suffix.lower()[:20]
    try:
        return MaterialVersion.objects.create(
            material=material,
            version_number=version_number,
            original_file=stored_file.file.name,
            stored_file=stored_file,
            original_name=original_name,
            extension=extension,
            content_type=uploaded_file.content_type or "application/octet-stream",
            file_size=uploaded_file.size,
            sha256=sha256,
            created_by=user,
        )
    except Exception:
        if created_blobs is None and newly_saved_blob:
            cleanup_unreferenced_blob(newly_saved_blob)
        raise
