from django.core.management.base import BaseCommand, CommandError
import requests

from library.services.search import rebuild_search_index_all


class Command(BaseCommand):
    help = "Rebuild the Meilisearch index from PostgreSQL metadata and extracted text."

    def add_arguments(self, parser):
        parser.add_argument(
            "--batch-size",
            type=int,
            default=50,
            help="Number of documents per batch sent to Meilisearch (default: 50).",
        )

    def handle(self, *args, **options):
        batch_size = max(1, int(options.get("batch_size") or 50))
        try:
            count = rebuild_search_index_all(chunk_size=batch_size, ignore_disabled=True)
        except requests.RequestException as exc:
            raise CommandError(f"索引重建失败：{exc}") from exc
        self.stdout.write(self.style.SUCCESS(f"已将 {count} 条资料提交至搜索索引。"))
