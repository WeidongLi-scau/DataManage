import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
import requests

from library.models import Material
from library.services.search import (
    MEILI_MAX_BATCH_BYTES,
    _headers,
    _wait_for_task,
    ensure_index,
    search_document,
    update_index_settings,
)


class Command(BaseCommand):
    help = "Rebuild the Meilisearch index from PostgreSQL metadata and extracted text."

    def handle(self, *args, **options):
        try:
            ensure_index()
            settings_task = update_index_settings()
            if settings_task is not None:
                _wait_for_task(settings_task)
            response = requests.delete(
                f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/documents",
                headers=_headers(),
                timeout=10,
            )
            response.raise_for_status()
            delete_task = response.json().get("taskUid")
            if delete_task is not None:
                _wait_for_task(delete_task)
            versions = (
                Material.objects.select_related(
                    "current_version",
                    "category",
                    "publication",
                    "publication__journal",
                )
                .prefetch_related("groups", "collections")
                .exclude(current_version__isnull=True)
                .order_by("id")
            )
            batch = []
            batch_bytes = 2
            count = 0
            for material in versions.iterator(chunk_size=50):
                doc = search_document(material.current_version)
                doc_bytes = len(json.dumps(doc))
                if batch and (len(batch) >= 50 or batch_bytes + doc_bytes + 2 > MEILI_MAX_BATCH_BYTES):
                    count += self._send_batch(batch)
                    batch = []
                    batch_bytes = 2
                batch.append(doc)
                batch_bytes += doc_bytes + 2
            if batch:
                count += self._send_batch(batch)
        except requests.RequestException as exc:
            raise CommandError(f"索引重建失败：{exc}") from exc
        self.stdout.write(self.style.SUCCESS(f"已将 {count} 条资料提交至搜索索引。"))

    def _send_batch(self, documents):
        response = requests.put(
            f"{settings.MEILI_URL}/indexes/{settings.MEILI_INDEX}/documents?primaryKey=id",
            json=documents,
            headers=_headers(),
            timeout=60,
        )
        response.raise_for_status()
        task_uid = response.json().get("taskUid")
        if task_uid is not None:
            _wait_for_task(task_uid)
        return len(documents)
