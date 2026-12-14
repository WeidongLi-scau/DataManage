from django.core.management.base import BaseCommand

from library.services.journal_rankings import sync_journals_from_builtin


class Command(BaseCommand):
    help = "Sync journal/conference CAS partitions and CCF ranks from the offline builtin ranking catalog."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview changes and conference merges without modifying the database.",
        )
        parser.add_argument(
            "--overwrite",
            action="store_true",
            help="Overwrite existing non-empty journal ranking fields with builtin catalog values.",
        )
        parser.add_argument(
            "--merge-conferences",
            action="store_true",
            help="Detect and merge duplicate conference/journal records belonging to the same series.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options.get("dry_run"))
        overwrite = bool(options.get("overwrite"))
        merge_conferences = bool(options.get("merge_conferences"))

        result = sync_journals_from_builtin(
            dry_run=dry_run,
            overwrite=overwrite,
            merge_conferences=merge_conferences,
            source_channel="cli",
        )
        prefix = "[DRY-RUN] " if dry_run else ""
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Sync complete ({result['source']}): "
                f"created={result['created_count']}, "
                f"updated={result['updated_count']}, "
                f"unchanged={result['unchanged_count']}, "
                f"merged={result['merged_count']}"
            )
        )
