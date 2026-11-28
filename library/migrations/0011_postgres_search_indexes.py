from django.conf import settings
from django.db import migrations

TRGM_INDEX_SPECS = (
    ("pg_mat_title_trgm_idx", ("library", "Material"), "title"),
    ("pg_mat_tags_trgm_idx", ("library", "Material"), "tags"),
    ("pg_mat_desc_trgm_idx", ("library", "Material"), "description"),
    ("pg_mv_origname_trgm_idx", ("library", "MaterialVersion"), "original_name"),
    ("pg_mv_exttext_trgm_idx", ("library", "MaterialVersion"), "extracted_text"),
    ("pg_pub_authors_trgm_idx", ("library", "PublicationMetadata"), "authors"),
    ("pg_pub_jname_trgm_idx", ("library", "PublicationMetadata"), "journal_name"),
    ("pg_pub_doi_trgm_idx", ("library", "PublicationMetadata"), "doi"),
    ("pg_journal_name_trgm_idx", ("library", "Journal"), "name"),
    ("pg_journal_abbr_trgm_idx", ("library", "Journal"), "abbreviation"),
    ("pg_audit_action_trgm_idx", ("library", "AuditLog"), "action"),
    ("pg_audit_objtype_trgm_idx", ("library", "AuditLog"), "object_type"),
    ("pg_audit_objid_trgm_idx", ("library", "AuditLog"), "object_id"),
    ("pg_group_name_trgm_idx", ("library", "ArchiveGroup"), "name"),
    ("pg_coll_name_trgm_idx", ("library", "MaterialCollection"), "name"),
    ("pg_cat_name_trgm_idx", ("library", "MaterialCategory"), "name"),
)

USER_TRGM_INDEX_SPECS = (
    ("pg_user_username_trgm_idx", "username"),
    ("pg_user_first_name_trgm_idx", "first_name"),
    ("pg_user_last_name_trgm_idx", "last_name"),
)

ALL_INDEX_NAMES = (
    *(name for name, _, _ in TRGM_INDEX_SPECS),
    "pg_mat_search_tsv_idx",
    "pg_mv_search_tsv_idx",
    "pg_audit_details_gin_idx",
    *(name for name, _ in USER_TRGM_INDEX_SPECS),
)


def apply_postgres_search_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return

    qn = schema_editor.quote_name
    schema_editor.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")

    for index_name, (app_label, model_name), column_name in TRGM_INDEX_SPECS:
        table_name = apps.get_model(app_label, model_name)._meta.db_table
        schema_editor.execute(
            f"CREATE INDEX IF NOT EXISTS {qn(index_name)} ON {qn(table_name)} USING gin ({qn(column_name)} gin_trgm_ops);"
        )

    material_table = apps.get_model("library", "Material")._meta.db_table
    schema_editor.execute(
        f"CREATE INDEX IF NOT EXISTS {qn('pg_mat_search_tsv_idx')} ON {qn(material_table)} "
        f"USING gin (to_tsvector('simple', COALESCE({qn('title')}, '') || ' ' || COALESCE({qn('tags')}, '') || ' ' || COALESCE({qn('description')}, '')));"
    )

    version_table = apps.get_model("library", "MaterialVersion")._meta.db_table
    schema_editor.execute(
        f"CREATE INDEX IF NOT EXISTS {qn('pg_mv_search_tsv_idx')} ON {qn(version_table)} "
        f"USING gin (to_tsvector('simple', COALESCE({qn('original_name')}, '') || ' ' || COALESCE({qn('extracted_text')}, '')));"
    )

    audit_table = apps.get_model("library", "AuditLog")._meta.db_table
    schema_editor.execute(
        f"CREATE INDEX IF NOT EXISTS {qn('pg_audit_details_gin_idx')} ON {qn(audit_table)} "
        f"USING gin ({qn('details')} jsonb_path_ops);"
    )

    user_app_label, user_model_name = settings.AUTH_USER_MODEL.split(".", 1)
    user_table = apps.get_model(user_app_label, user_model_name)._meta.db_table
    for index_name, column_name in USER_TRGM_INDEX_SPECS:
        schema_editor.execute(
            f"CREATE INDEX IF NOT EXISTS {qn(index_name)} ON {qn(user_table)} USING gin ({qn(column_name)} gin_trgm_ops);"
        )


def reverse_postgres_search_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return

    qn = schema_editor.quote_name
    for index_name in reversed(ALL_INDEX_NAMES):
        schema_editor.execute(f"DROP INDEX IF EXISTS {qn(index_name)};")


class Migration(migrations.Migration):
    dependencies = [
        ("library", "0010_phase3_workspace_collaboration_and_audit_indexes"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunPython(apply_postgres_search_indexes, reverse_postgres_search_indexes),
    ]
