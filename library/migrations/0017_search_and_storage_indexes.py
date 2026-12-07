from django.db import migrations, models


def apply_phase1_pg_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return

    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS "pg_pub_authors_search_trgm_idx" '
            'ON "library_publicationmetadata" USING gin ("authors_search" gin_trgm_ops);'
        )
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS "pg_pub_corresp_trgm_idx" '
            'ON "library_publicationmetadata" USING gin ("corresponding_authors" gin_trgm_ops);'
        )
        cursor.execute('DROP INDEX IF EXISTS "pg_mat_search_tsv_idx";')
        cursor.execute('DROP INDEX IF EXISTS "pg_mv_search_tsv_idx";')


def reverse_phase1_pg_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return

    with schema_editor.connection.cursor() as cursor:
        cursor.execute('DROP INDEX IF EXISTS "pg_pub_authors_search_trgm_idx";')
        cursor.execute('DROP INDEX IF EXISTS "pg_pub_corresp_trgm_idx";')
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS "pg_mat_search_tsv_idx" ON "library_material" '
            "USING gin (to_tsvector('simple', COALESCE(\"title\", '') || ' ' || "
            "COALESCE(\"tags\", '') || ' ' || COALESCE(\"description\", '')));"
        )
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS "pg_mv_search_tsv_idx" ON "library_materialversion" '
            "USING gin (to_tsvector('simple', COALESCE(\"original_name\", '') || ' ' || "
            "COALESCE(\"extracted_text\", '')));"
        )


class Migration(migrations.Migration):
    dependencies = [
        ("library", "0016_publication_search_and_author_role"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="materialversion",
            index=models.Index(fields=["sha256"], name="mv_sha256_idx"),
        ),
        migrations.RunPython(apply_phase1_pg_indexes, reverse_phase1_pg_indexes),
    ]
