"""Opt-in PostgreSQL ranking accelerator, independent of core schema migrations."""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from library.models import MaterialTextChunk


class Command(BaseCommand):
    help = "Inspect or explicitly install/remove the optional PostgreSQL generated ranking column."

    def add_arguments(self, parser):
        parser.add_argument("operation", choices=["status", "install", "remove"], nargs="?", default="status")

    def handle(self, *args, **options):
        if connection.vendor != "postgresql":
            raise CommandError("Only PostgreSQL supports the optional rank vector.")
        table = connection.ops.quote_name(MaterialTextChunk._meta.db_table)
        operation = options["operation"]
        with transaction.atomic(), connection.cursor() as cursor:
            if operation != "status":
                cursor.execute("SET LOCAL lock_timeout = '5s'")
                cursor.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
            cursor.execute(
                """SELECT a.attgenerated,pg_get_expr(d.adbin,d.adrelid) FROM pg_attribute a
                LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
                WHERE a.attrelid=%s::regclass AND a.attname='rank_vector' AND NOT a.attisdropped""",
                [table],
            )
            column = cursor.fetchone()
            if column and (column[0] != "s" or column[1] != "to_tsvector('simple'::regconfig, search_tokens)"):
                raise CommandError("Unexpected rank_vector definition. No changes applied.")
            if operation == "install" and not column:
                cursor.execute(
                    f"ALTER TABLE {table} ADD COLUMN rank_vector tsvector GENERATED ALWAYS AS (to_tsvector('simple',search_tokens)) STORED"
                )
                column = True
            elif operation == "remove" and column:
                if settings.PASSAGE_RANK_VECTOR:
                    raise CommandError("Disable PASSAGE_RANK_VECTOR and restart all services before removal.")
                cursor.execute(f"ALTER TABLE {table} DROP COLUMN rank_vector")
                column = None
            self.stdout.write(f"installed={bool(column)} enabled={settings.PASSAGE_RANK_VECTOR}")
            if settings.PASSAGE_RANK_VECTOR and not column:
                raise CommandError("Missing rank_vector. Install before enabling the setting.")
