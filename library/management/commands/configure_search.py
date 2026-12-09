from django.core.management.base import BaseCommand, CommandError

from library.services.search import _wait_for_task, ensure_index, seed_default_synonyms, update_index_settings


class Command(BaseCommand):
    help = "Create and configure the Meilisearch index, bilingual synonyms, and optional embedders."

    def add_arguments(self, parser):
        parser.add_argument(
            "--no-seed-synonyms",
            action="store_true",
            help="Skip seeding default Chinese-English academic synonyms into the database.",
        )

    def handle(self, *args, **options):
        seeded = 0
        if not options.get("no_seed_synonyms"):
            try:
                seeded = seed_default_synonyms()
            except Exception:
                seeded = 0
        try:
            ensure_index()
            task_uid = update_index_settings()
            if task_uid is not None:
                _wait_for_task(task_uid)
        except Exception as exc:
            raise CommandError(f"无法配置搜索索引：{exc}") from exc
        if seeded:
            self.stdout.write(self.style.SUCCESS(f"搜索索引已配置（已补充 {seeded} 条默认双语同义词）。"))
        else:
            self.stdout.write(self.style.SUCCESS("搜索索引已配置。"))
