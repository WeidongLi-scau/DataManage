import json
from pathlib import Path

from django.conf import settings
from django.db import transaction

from ...models import ArchiveGroup, Folder, Material, MaterialCategory, PublicationMetadata
from ...permissions import (
    accessible_collections,
    accessible_groups,
    can_publish_to_group,
    can_write_folder,
    requires_public_upload_confirmation,
)
from ...services.audit import audit_agent_api
from ...services.bib_import import (
    check_bib_public_confirmation,
    create_imported_publications,
    extract_pdf_match_signals,
    format_bib_preview_entries,
    match_pdfs_to_bib_entries,
    prepare_bibtex_preview_entries,
    validate_bib_entry_overrides,
    validate_bib_import_rows,
)
from ...services.bibliography import decode_bib_bytes
from ...services.folders import visible_folders
from ...services.uploads import clean_upload_filename, rollback_blob_cleanup
from ...views._helpers import _call_enqueue_index_materials, _call_enqueue_processing
from ...views.uploads import _ORIG_SAVE_PUBLICATION, _save_publication
from ..auth import (
    api_error,
    api_json_response,
    parse_bool_value,
    parse_json_body,
    parse_multipart_request,
)
from ..serializers import serialize_material_summary
from ._common import (
    _MAX_BATCH_ITEMS,
    _MAX_BIB_BYTES,
    _parse_int_list,
    _parse_int_value,
    _parse_multipart_int_list,
    _pkg_attr,
    _user_access_sets,
)


def _publications_import_bib_view(request):
    user = request.agent_user
    token = request.agent_token
    content_type = (request.content_type or "").split(";")[0].strip().lower()
    pdf_files = []
    if content_type.startswith("multipart/"):
        post_data, files_data, err = parse_multipart_request(request)
        if err is not None:
            return err
        payload = {}
        bib_file = files_data.get("bib_file") or files_data.get("file")
        if bib_file is not None:
            if bib_file.size > _MAX_BIB_BYTES:
                return api_error(
                    "PAYLOAD_TOO_LARGE",
                    f"BibTeX file exceeds {_MAX_BIB_BYTES} bytes.",
                    status=413,
                    details={"max_bytes": _MAX_BIB_BYTES},
                )
            payload["bibtex"] = decode_bib_bytes(bib_file.read()).strip()
        else:
            payload["bibtex"] = post_data.get("bibtex", "")
        raw_pdfs = [
            *files_data.getlist("files"),
            *files_data.getlist("pdf_files"),
            *files_data.getlist("pdf_file"),
        ]
        max_batch = _pkg_attr("_MAX_BATCH_ITEMS", _MAX_BATCH_ITEMS)
        max_single_size = max(1, int(getattr(settings, "MAX_UPLOAD_SIZE", 100 * 1024 * 1024)))
        if len(raw_pdfs) > max_batch:
            return api_error(
                "VALIDATION_ERROR",
                f"Maximum {max_batch} PDF files per request.",
                details={"field": "files", "max_items": max_batch},
            )
        for pdf_obj in raw_pdfs:
            cleaned_name = clean_upload_filename(getattr(pdf_obj, "name", "") or "")
            if Path(cleaned_name).suffix.lower() != ".pdf":
                return api_error(
                    "VALIDATION_ERROR",
                    f"Only .pdf attachments are supported for bib import matching (got {cleaned_name!r}).",
                    details={"field": "files", "filename": cleaned_name},
                )
            if pdf_obj.size > max_single_size:
                return api_error(
                    "PAYLOAD_TOO_LARGE",
                    f"PDF file {cleaned_name!r} exceeds {max_single_size} bytes.",
                    status=413,
                    details={"field": "files", "max_bytes": max_single_size},
                )
            pdf_files.append(pdf_obj)
        for key in (
            "dry_run",
            "skip_duplicates",
            "category_id",
            "folder_id",
            "confirm_public",
            "author_role",
            "corresponding_authors",
            "journal_abbreviation",
        ):
            if key in post_data:
                payload[key] = post_data.get(key)
        if "group_ids" in post_data:
            group_ids_parsed, err = _parse_multipart_int_list(post_data, "group_ids")
            if err is not None:
                return err
            payload["group_ids"] = group_ids_parsed
        if "collection_ids" in post_data:
            col_ids_parsed, err = _parse_multipart_int_list(post_data, "collection_ids")
            if err is not None:
                return err
            payload["collection_ids"] = col_ids_parsed
        if "entry_overrides" in post_data and post_data.get("entry_overrides", "").strip():
            try:
                payload["entry_overrides"] = json.loads(post_data.get("entry_overrides"))
            except json.JSONDecodeError:
                return api_error(
                    "VALIDATION_ERROR",
                    "Invalid JSON in entry_overrides.",
                    details={"field": "entry_overrides"},
                )
    else:
        payload, err = parse_json_body(request, required=True, max_bytes=_MAX_BIB_BYTES)
        if err is not None:
            return err

    raw_bibtex = payload.get("bibtex")
    if not isinstance(raw_bibtex, str) or not raw_bibtex.strip():
        return api_error("VALIDATION_ERROR", "Non-empty 'bibtex' text is required.", details={"field": "bibtex"})
    if "\x00" in raw_bibtex:
        return api_error(
            "VALIDATION_ERROR",
            "BibTeX input must not contain null bytes.",
            details={"field": "bibtex", "reason": "null_byte"},
        )
    bibtex_text = raw_bibtex.strip()
    if len(bibtex_text.encode("utf-8")) > _MAX_BIB_BYTES:
        return api_error(
            "PAYLOAD_TOO_LARGE",
            f"BibTeX text exceeds {_MAX_BIB_BYTES} bytes.",
            status=413,
            details={"max_bytes": _MAX_BIB_BYTES},
        )

    dry_run, err = parse_bool_value(payload.get("dry_run"), field_name="dry_run", default=False)
    if err is not None:
        return err
    skip_duplicates, err = parse_bool_value(payload.get("skip_duplicates"), field_name="skip_duplicates", default=True)
    if err is not None:
        return err
    confirm_public, err = parse_bool_value(payload.get("confirm_public"), field_name="confirm_public", default=False)
    if err is not None:
        return err

    default_author_role = ""
    if "author_role" in payload and payload["author_role"] not in (None, ""):
        raw_role = payload["author_role"]
        if not isinstance(raw_role, str) or raw_role.strip() not in set(PublicationMetadata.AuthorRole.values):
            return api_error(
                "VALIDATION_ERROR",
                "Invalid author_role value.",
                details={"field": "author_role", "allowed_values": ["", *PublicationMetadata.AuthorRole.values]},
            )
        default_author_role = raw_role.strip()

    default_corresponding_authors = ""
    if "corresponding_authors" in payload and payload["corresponding_authors"] is not None:
        raw_corr = payload["corresponding_authors"]
        if not isinstance(raw_corr, str):
            return api_error(
                "VALIDATION_ERROR",
                "corresponding_authors must be a string.",
                details={"field": "corresponding_authors"},
            )
        default_corresponding_authors = raw_corr.strip()
        if len(default_corresponding_authors) > 500:
            return api_error(
                "VALIDATION_ERROR",
                "corresponding_authors exceeds 500 characters.",
                details={"field": "corresponding_authors", "max_length": 500},
            )

    default_journal_abbreviation = ""
    if "journal_abbreviation" in payload and payload["journal_abbreviation"] is not None:
        raw_abbr = payload["journal_abbreviation"]
        if not isinstance(raw_abbr, str):
            return api_error(
                "VALIDATION_ERROR",
                "journal_abbreviation must be a string.",
                details={"field": "journal_abbreviation"},
            )
        default_journal_abbreviation = raw_abbr.strip()
        if len(default_journal_abbreviation) > 120:
            return api_error(
                "VALIDATION_ERROR",
                "journal_abbreviation exceeds 120 characters.",
                details={"field": "journal_abbreviation", "max_length": 120},
            )

    if "group_ids" in payload and payload["group_ids"] is not None:
        parsed_group_ids, err = _parse_int_list(payload["group_ids"], field_name="group_ids")
        if err is not None:
            return err
    else:
        parsed_group_ids = []

    accessible_groups_fn = _pkg_attr("accessible_groups", accessible_groups)
    accessible_collections_fn = _pkg_attr("accessible_collections", accessible_collections)
    can_publish_to_group_fn = _pkg_attr("can_publish_to_group", can_publish_to_group)
    can_write_folder_fn = _pkg_attr("can_write_folder", can_write_folder)
    visible_folders_fn = _pkg_attr("visible_folders", visible_folders)

    selected_folder = None
    if payload.get("folder_id") not in (None, ""):
        folder_pk, err = _parse_int_value(payload["folder_id"], field_name="folder_id")
        if err is not None:
            return err
        selected_folder = (
            visible_folders_fn(user, token=token)
            .select_related("group")
            .filter(pk=folder_pk, deleted_at__isnull=True)
            .first()
        )
        if selected_folder is None:
            return api_error("NOT_FOUND", "Target folder not found.", status=404)
        if not can_write_folder_fn(user, selected_folder, token=token):
            return api_error("PERMISSION_DENIED", "Target folder is locked or read-only.", status=403)

    if parsed_group_ids:
        groups_by_id = {g.pk: g for g in accessible_groups_fn(user, token=token).filter(pk__in=parsed_group_ids)}
        if len(groups_by_id) != len(parsed_group_ids):
            return api_error("NOT_FOUND", "One or more target groups not found.", status=404)
        selected_groups = [groups_by_id[pk] for pk in parsed_group_ids]
        for grp in selected_groups:
            if not can_publish_to_group_fn(user, grp, token=token):
                return api_error(
                    "PERMISSION_DENIED",
                    f"You do not have permission to import into group {grp.pk}.",
                    status=403,
                )
    elif selected_folder is not None:
        if not can_publish_to_group_fn(user, selected_folder.group, token=token):
            return api_error(
                "PERMISSION_DENIED",
                f"You do not have permission to import into group {selected_folder.group_id}.",
                status=403,
            )
        selected_groups = [selected_folder.group]
    else:
        private_creatable = [
            g
            for g in accessible_groups_fn(user, token=token).filter(is_public=False).order_by("pk")
            if can_publish_to_group_fn(user, g, token=token)
        ]
        if len(private_creatable) == 1:
            selected_groups = [private_creatable[0]]
        else:
            return api_error(
                "VALIDATION_ERROR",
                "group_ids is required.",
                details={"field": "group_ids"},
            )

    selected_group_ids = sorted(g.pk for g in selected_groups)
    selected_group_id_set = set(selected_group_ids)
    if selected_folder is not None and selected_folder.group_id not in selected_group_id_set:
        return api_error(
            "VALIDATION_ERROR",
            "folder_id does not belong to any selected group.",
            details={"fields": ["folder_id", "group_ids"], "folder_group_id": selected_folder.group_id},
        )

    selected_category = None
    if payload.get("category_id") not in (None, ""):
        cat_pk, err = _parse_int_value(payload["category_id"], field_name="category_id")
        if err is not None:
            return err
        selected_category = MaterialCategory.objects.filter(pk=cat_pk, is_active=True).first()
        if selected_category is None:
            return api_error(
                "VALIDATION_ERROR",
                "Category does not exist or is inactive.",
                details={"field": "category_id"},
            )

    selected_collections = []
    if payload.get("collection_ids"):
        parsed_col_ids, err = _parse_int_list(payload["collection_ids"], field_name="collection_ids")
        if err is not None:
            return err
        cols_by_id = {
            c.pk: c
            for c in accessible_collections_fn(user, token=token)
            .filter(pk__in=parsed_col_ids)
            .prefetch_related("groups")
        }
        if len(cols_by_id) != len(parsed_col_ids):
            return api_error("NOT_FOUND", "One or more collections not found.", status=404)
        selected_collections = [cols_by_id[pk] for pk in parsed_col_ids]
        for col in selected_collections:
            if not any(g.pk in selected_group_id_set for g in col.groups.all()):
                return api_error(
                    "VALIDATION_ERROR",
                    f"Collection {col.pk} does not belong to any selected group.",
                    details={"field": "collection_ids", "collection_id": col.pk},
                )

    max_batch = _pkg_attr("_MAX_BATCH_ITEMS", _MAX_BATCH_ITEMS)
    parsed_overrides, override_err = validate_bib_entry_overrides(
        payload.get("entry_overrides"),
        max_entries=max_batch,
    )
    if override_err is not None:
        msg, details = override_err
        return api_error("VALIDATION_ERROR", msg, details=details)

    try:
        parsed_batch = prepare_bibtex_preview_entries(
            bibtex_text,
            user=user,
            token=token,
            max_entries=max_batch,
            default_author_role=default_author_role,
            default_corresponding_authors=default_corresponding_authors,
            default_journal_abbreviation=default_journal_abbreviation,
            entry_overrides=parsed_overrides,
        )
    except ValueError as exc:
        return api_error("VALIDATION_ERROR", str(exc), details={"field": "bibtex"})
    except Exception:
        return api_error("VALIDATION_ERROR", "Failed to parse BibTeX input.", details={"field": "bibtex"})

    entries = parsed_batch["entries"]
    if "entry_overrides" in payload and payload.get("entry_overrides") is not None:
        _, override_bounds_err = validate_bib_entry_overrides(
            payload.get("entry_overrides"),
            entry_count=len(entries),
            max_entries=max_batch,
        )
        if override_bounds_err is not None:
            msg, details = override_bounds_err
            return api_error("VALIDATION_ERROR", msg, details=details)
    selected_indices = None
    if "selected_indices" in payload and payload["selected_indices"] is not None:
        selected_indices_list, err = _parse_int_list(
            payload["selected_indices"],
            field_name="selected_indices",
            min_value=0,
            max_value=len(entries) - 1,
        )
        if err is not None:
            return err
        selected_indices = set(selected_indices_list)

    pdf_signals = []
    pdf_match_result = {"entry_matches": {}, "unmatched_pdfs": [], "matched_count": 0}
    if pdf_files:
        for i, pdf_obj in enumerate(pdf_files):
            cleaned_name = clean_upload_filename(getattr(pdf_obj, "name", "") or f"attachment_{i}.pdf")
            sig = extract_pdf_match_signals(pdf_obj, filename=cleaned_name)
            pdf_signals.append(sig)
        pdf_match_result = match_pdfs_to_bib_entries(entries, pdf_signals)

    formatted_entries = format_bib_preview_entries(entries)
    for entry_dict in formatted_entries:
        match_info = pdf_match_result["entry_matches"].get(entry_dict.get("index"))
        entry_dict["matched_pdf"] = (
            {
                "pdf_index": match_info["pdf_index"],
                "filename": pdf_signals[match_info["pdf_index"]].get("filename", ""),
                "match_type": match_info.get("match_type", ""),
                "score": match_info.get("score", 0.0),
            }
            if match_info
            else None
        )
    needs_public_confirm = check_bib_public_confirmation(user, selected_groups, token=token)
    if dry_run:
        return api_json_response(
            {
                "dry_run": True,
                "folder_id": selected_folder.pk if selected_folder else None,
                "total_count": len(formatted_entries),
                "duplicate_count": sum(1 for e in formatted_entries if e["has_duplicate"]),
                "failed_count": parsed_batch["failed_count"],
                "matched_pdf_count": pdf_match_result["matched_count"],
                "unmatched_pdfs": pdf_match_result["unmatched_pdfs"],
                "public_exposure_confirmation_required": needs_public_confirm,
                "entries": formatted_entries,
            }
        )

    rows_to_create, skipped, val_err = validate_bib_import_rows(
        entries,
        selected_indices=selected_indices,
        skip_duplicates=skip_duplicates,
    )
    if val_err is not None:
        _, msg, details = val_err
        return api_error("VALIDATION_ERROR", msg, details=details)

    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_index_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
    enqueue_proc_fn = _pkg_attr("_call_enqueue_processing", _call_enqueue_processing)
    save_pub_fn = _pkg_attr("_save_publication", _save_publication)
    orig_save_pub_fn = _pkg_attr("_ORIG_SAVE_PUBLICATION", _ORIG_SAVE_PUBLICATION)

    matched_pdf_files = {}
    if pdf_files and rows_to_create:
        used_pdf_indices = set()
        for row in rows_to_create:
            r_idx = row.get("index")
            minfo = pdf_match_result["entry_matches"].get(r_idx)
            if minfo and minfo["pdf_index"] not in used_pdf_indices:
                used_pdf_indices.add(minfo["pdf_index"])
                matched_pdf_files[r_idx] = pdf_files[minfo["pdf_index"]]

    created_materials = []
    locked_folder = None
    if rows_to_create:
        if needs_public_confirm and not confirm_public:
            return api_error(
                "VALIDATION_ERROR",
                "Importing into a public group exposes materials to all active users; set confirm_public=true.",
                details={
                    "field": "confirm_public",
                    "reason": "public_exposure_confirmation_required",
                    "public_group_ids": [g.pk for g in selected_groups if g.is_public],
                },
            )
        with rollback_blob_cleanup(), transaction.atomic():
            locked_groups = list(
                ArchiveGroup.objects.select_for_update()
                .filter(pk__in=selected_group_ids, is_active=True)
                .order_by("pk")
            )
            if len(locked_groups) != len(selected_group_ids):
                return api_error("NOT_FOUND", "One or more target groups are unavailable.", status=404)
            for grp in locked_groups:
                if not can_publish_to_group_fn(user, grp, token=token):
                    return api_error(
                        "PERMISSION_DENIED",
                        f"You do not have permission to import into group {grp.pk}.",
                        status=403,
                    )
            if selected_folder is not None:
                locked_folder = (
                    Folder.objects.select_for_update().filter(pk=selected_folder.pk, deleted_at__isnull=True).first()
                )
                if locked_folder is None:
                    return api_error("NOT_FOUND", "Target folder not found.", status=404)
                if not can_write_folder_fn(user, locked_folder, token=token):
                    return api_error("PERMISSION_DENIED", "Target folder is locked or read-only.", status=403)
            if (
                _pkg_attr("requires_public_upload_confirmation", requires_public_upload_confirmation)(
                    accessible_groups_fn(user, token=token), locked_groups
                )
                and not confirm_public
            ):
                return api_error(
                    "VALIDATION_ERROR",
                    "Importing into a public group exposes materials to all active users; set confirm_public=true.",
                    details={
                        "field": "confirm_public",
                        "reason": "public_exposure_confirmation_required",
                        "public_group_ids": [g.pk for g in locked_groups if g.is_public],
                    },
                )

            def _on_version_created(version, _row, material):
                transaction.on_commit(lambda vid=version.pk, fn=enqueue_proc_fn: fn(vid))
                audit_fn(
                    request,
                    "material.upload",
                    material,
                    details={
                        "file_name": version.original_name,
                        "size": version.file_size,
                        "source": "bib_import",
                    },
                )

            created_materials = create_imported_publications(
                rows_to_create,
                user=user,
                locked_groups=locked_groups,
                selected_category=selected_category,
                selected_collections=selected_collections,
                target_folder=locked_folder,
                matched_pdf_files=matched_pdf_files or None,
                save_publication_fn=save_pub_fn,
                orig_save_publication_fn=orig_save_pub_fn,
                on_version_created=_on_version_created if matched_pdf_files else None,
            )
            for row, material in zip(rows_to_create, created_materials, strict=True):
                audit_fn(
                    request,
                    "publication.import_bib",
                    material,
                    details={
                        "citation_key": row["citation_key"],
                        "doi": row["doi"],
                        "folder_id": locked_folder.pk if locked_folder else None,
                        "has_pdf": row.get("index") in matched_pdf_files,
                    },
                )
            created_ids = [m.pk for m in created_materials]
            if created_ids:
                transaction.on_commit(lambda ids=list(created_ids), fn=enqueue_index_fn: fn(ids))

    _, allowed_group_id_set, allowed_collection_id_set = _pkg_attr("_user_access_sets", _user_access_sets)(
        user, token=token
    )
    refreshed = {
        m.pk: m
        for m in Material.objects.filter(pk__in=[m.pk for m in created_materials])
        .select_related(
            "folder",
            "folder__group",
            "category",
            "uploaded_by",
            "current_version",
            "publication",
            "publication__journal",
        )
        .defer("current_version__extracted_text")
        .prefetch_related("groups", "collections")
    }
    return api_json_response(
        {
            "dry_run": False,
            "folder_id": locked_folder.pk if locked_folder else (selected_folder.pk if selected_folder else None),
            "imported_count": len(created_materials),
            "attached_pdf_count": len(matched_pdf_files),
            "skipped_count": len(skipped),
            "failed_count": parsed_batch["failed_count"],
            "created_material_ids": [m.pk for m in created_materials],
            "items": [
                serialize_material_summary(
                    refreshed[m.pk],
                    allowed_group_id_set=allowed_group_id_set,
                    allowed_collection_id_set=allowed_collection_id_set,
                )
                for m in created_materials
            ],
            "skipped": skipped,
        },
        status=201 if created_materials else 200,
    )
