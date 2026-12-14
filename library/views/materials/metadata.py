from pathlib import Path

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST

from ...models import Folder, Material, PublicationMetadata
from ...permissions import _material_is_locked, accessible_materials, can_edit_material
from ...services.archives import convert_archive_to_zip_bytes, detect_archive_format, is_supported_archive
from ...services.audit import build_audit_diff
from ...services.bibliography import find_publication_duplicates
from ...services.material_ops import matches_version_token, normalize_tags_value, replace_material_version
from ...services.metadata_schemas import normalize_extra_metadata
from ...services.uploads import rollback_blob_cleanup
from ...services.validation import parse_ascii_int as _parse_ascii_int
from ...services.validation import strip_nul
from .._helpers import (
    _audit,
    _call_audit,
    _call_enqueue_index_materials,
    _call_enqueue_processing,
    _version_token,
)
from ._helpers import (
    _AdoptDuplicateConflict,
    _append_unique_note,
    _build_suggested_metadata_card,
    _ConcurrencyConflict,
    _extract_suggested_field_values,
    _is_json_request,
    _material_audit_snapshot,
    _pkg_attr,
)
from .detail import _build_material_detail_context


@login_required
@require_POST
def adopt_metadata(request, material_id=None, pk=None):
    target_id = material_id if material_id is not None else pk
    if target_id is None:
        raise Http404
    is_json = _is_json_request(request)
    material = get_object_or_404(
        accessible_materials(request.user)
        .select_related(
            "folder",
            "folder__group",
            "folder__parent",
            "category",
            "uploaded_by",
            "current_version",
            "publication",
            "publication__journal",
        )
        .defer("current_version__extracted_text")
        .prefetch_related("collections", "groups"),
        pk=target_id,
    )
    if not can_edit_material(request.user, material):
        msg = (
            "该资料或所在目录已锁定，仅项目负责人或管理员可采纳建议元数据。"
            if _material_is_locked(material)
            else "只有上传者、分组编辑者或管理员可以采纳建议元数据。"
        )
        if is_json:
            return JsonResponse({"ok": False, "error": msg}, status=403)
        messages.error(request, msg)
        return redirect("material_detail", material_id=material.pk)

    version = material.current_version
    suggested_raw = getattr(version, "suggested_metadata", None) if version else None
    suggested_vals = _extract_suggested_field_values(suggested_raw or {})
    if not suggested_vals:
        if is_json:
            return JsonResponse({"ok": False, "error": "当前版本暂无可采纳的建议元数据。"}, status=400)
        messages.info(request, "当前版本暂无可采纳的建议元数据。")
        return redirect("material_detail", material_id=material.pk)

    requested_fields = [strip_nul(f).strip() for f in request.POST.getlist("fields") if strip_nul(f).strip()]
    mode = (request.POST.get("mode") or "").strip().lower()
    overwrite = request.POST.get("overwrite") == "1"
    submitted_token = (request.POST.get("expected_updated_at") or "").strip()
    force_overwrite = request.POST.get("force_overwrite") == "1"
    confirm_duplicate = request.POST.get("confirm_duplicate") == "1"

    find_dups_fn = _pkg_attr("find_publication_duplicates", find_publication_duplicates)
    call_audit_fn = _pkg_attr("_call_audit", _call_audit)
    audit_fn = _pkg_attr("_audit", _audit)
    enqueue_idx_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)

    try:
        with transaction.atomic():
            if material.folder_id:
                Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
            locked = (
                Material.objects.select_for_update(of=("self",))
                .select_related("folder", "category", "publication", "current_version")
                .defer("current_version__extracted_text")
                .prefetch_related("groups", "collections")
                .filter(pk=material.pk, deleted_at__isnull=True)
                .first()
            )
            if (
                not locked
                or (locked.folder_id and locked.folder.deleted_at is not None)
                or not accessible_materials(request.user).filter(pk=locked.pk).exists()
                or not can_edit_material(request.user, locked)
            ):
                raise Http404
            if (
                submitted_token
                and not force_overwrite
                and not matches_version_token(submitted_token, locked.updated_at)[0]
            ):
                raise _ConcurrencyConflict(locked)

            locked_version = locked.current_version
            sugg = _extract_suggested_field_values(getattr(locked_version, "suggested_metadata", None) or {})
            if not sugg:
                if is_json:
                    return JsonResponse({"ok": False, "error": "当前版本暂无可采纳的建议元数据。"}, status=400)
                messages.info(request, "当前版本暂无可采纳的建议元数据。")
                return redirect("material_detail", material_id=locked.pk)

            card = _build_suggested_metadata_card(locked, locked_version)
            card_fields_by_key = {f["key"]: f for f in (card["fields"] if card else [])}
            if mode == "blank_only" or not requested_fields:
                selected_keys = [key for key, f in card_fields_by_key.items() if (f["is_blank"] or overwrite)]
            else:
                selected_keys = [key for key in requested_fields if key in sugg]

            before_map = _material_audit_snapshot(locked)
            adopted_fields: list[str] = []
            mat_update_fields: set[str] = set()
            extra = dict(locked.extra_metadata or {})
            extra_changed = False
            pub = getattr(locked, "publication", None)
            pub_changed = False
            pub_created = False

            def _ensure_pub():
                nonlocal pub, pub_changed, pub_created
                if pub is None:
                    pub = PublicationMetadata(material=locked)
                    pub_created = True
                return pub

            for key in selected_keys:
                val = sugg.get(key, "")
                if not val:
                    continue
                if key == "title":
                    orig_name = (getattr(locked_version, "original_name", "") or "").strip()
                    orig_stem = Path(orig_name).stem if orig_name else ""
                    title_is_auto = bool(
                        orig_name and locked.title.strip().casefold() in {orig_name.casefold(), orig_stem.casefold()}
                    )
                    if requested_fields or overwrite or title_is_auto or not locked.title.strip():
                        if locked.title != val[:255]:
                            locked.title = val[:255]
                            mat_update_fields.add("title")
                            adopted_fields.append("title")
                elif key == "description":
                    if requested_fields or overwrite or not (locked.description or "").strip():
                        if locked.description != val:
                            locked.description = val
                            mat_update_fields.add("description")
                            adopted_fields.append("description")
                elif key == "keywords":
                    merged = normalize_tags_value(f"{locked.tags}, {val}" if locked.tags else val)
                    if merged and merged != locked.tags:
                        locked.tags = merged[:500]
                        mat_update_fields.add("tags")
                        adopted_fields.append("keywords")
                elif key == "document_date":
                    if locked.record_type != Material.RecordType.PUBLICATION:
                        parsed = parse_date(val)
                        if parsed is not None and (requested_fields or overwrite or locked.document_date is None):
                            if locked.document_date != parsed:
                                locked.document_date = parsed
                                mat_update_fields.add("document_date")
                                adopted_fields.append("document_date")
                elif key == "author":
                    if locked.record_type == Material.RecordType.PUBLICATION:
                        p = _ensure_pub()
                        if requested_fields or overwrite or not (p.authors or "").strip():
                            p.authors = val
                            pub_changed = True
                            adopted_fields.append("author")
                    elif locked.record_type == Material.RecordType.THESIS:
                        if requested_fields or overwrite or not str(extra.get("student_name") or "").strip():
                            extra["student_name"] = val[:120]
                            extra_changed = True
                            adopted_fields.append("author")
                    else:
                        new_note = _append_unique_note(str(extra.get("source_note") or ""), f"作者: {val}")
                        if new_note != str(extra.get("source_note") or ""):
                            extra["source_note"] = new_note
                            extra_changed = True
                            adopted_fields.append("author")
                elif key == "doi":
                    if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                        p = _ensure_pub()
                        if requested_fields or overwrite or not (p.doi or "").strip():
                            p.doi = val[:255]
                            if not (p.url or "").strip():
                                p.url = f"https://doi.org/{val}"[:500]
                            pub_changed = True
                            adopted_fields.append("doi")
                    else:
                        new_note = _append_unique_note(str(extra.get("source_note") or ""), f"DOI: {val}")
                        if new_note != str(extra.get("source_note") or ""):
                            extra["source_note"] = new_note
                            extra_changed = True
                            adopted_fields.append("doi")
                elif key == "arxiv_id":
                    if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                        p = _ensure_pub()
                        if not (p.url or "").strip():
                            p.url = f"https://arxiv.org/abs/{val}"[:500]
                            pub_changed = True
                    new_note = _append_unique_note(str(extra.get("source_note") or ""), f"arXiv: {val}")
                    if new_note != str(extra.get("source_note") or ""):
                        extra["source_note"] = new_note
                        extra_changed = True
                        adopted_fields.append("arxiv_id")
                    elif pub_changed and "arxiv_id" not in adopted_fields:
                        adopted_fields.append("arxiv_id")
                elif key == "year":
                    y_int = _parse_ascii_int(val, min_value=1500, max_value=2200)
                    if y_int is not None:
                        if locked.record_type == Material.RecordType.PUBLICATION:
                            p = _ensure_pub()
                            if requested_fields or overwrite or not p.publication_year:
                                p.publication_year = y_int
                                pub_changed = True
                                adopted_fields.append("year")
                        elif locked.record_type == Material.RecordType.PROJECT:
                            if requested_fields or overwrite or not str(extra.get("project_year") or "").strip():
                                extra["project_year"] = str(y_int)
                                extra_changed = True
                                adopted_fields.append("year")
                        elif locked.record_type == Material.RecordType.THESIS:
                            if requested_fields or overwrite or not str(extra.get("graduation_year") or "").strip():
                                extra["graduation_year"] = str(y_int)
                                extra_changed = True
                                adopted_fields.append("year")
                        else:
                            new_note = _append_unique_note(str(extra.get("source_note") or ""), f"年份: {y_int}")
                            if new_note != str(extra.get("source_note") or ""):
                                extra["source_note"] = new_note
                                extra_changed = True
                                adopted_fields.append("year")
                elif key == "publication_month":
                    if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                        m_int = _parse_ascii_int(val, min_value=1, max_value=12)
                        if m_int is not None:
                            p = _ensure_pub()
                            if requested_fields or overwrite or not p.publication_month:
                                p.publication_month = m_int
                                pub_changed = True
                                adopted_fields.append("publication_month")
                elif key == "publication_date":
                    if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                        parsed_pd = parse_date(val[:10])
                        if parsed_pd is not None:
                            p = _ensure_pub()
                            if requested_fields or overwrite or p.publication_date is None:
                                p.publication_date = parsed_pd
                                if not p.publication_year:
                                    p.publication_year = parsed_pd.year
                                if not p.publication_month:
                                    p.publication_month = parsed_pd.month
                                pub_changed = True
                                adopted_fields.append("publication_date")
                elif key == "journal_name":
                    if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                        p = _ensure_pub()
                        if requested_fields or overwrite or not (p.journal_name or "").strip():
                            p.journal_name = val[:255]
                            pub_changed = True
                            adopted_fields.append("journal_name")
                elif key == "issn":
                    if requested_fields or overwrite or not str(extra.get("issn") or "").strip():
                        extra["issn"] = val[:32]
                        extra_changed = True
                        adopted_fields.append("issn")
                elif key == "volume":
                    if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                        p = _ensure_pub()
                        if requested_fields or overwrite or not (p.volume or "").strip():
                            p.volume = val[:80]
                            pub_changed = True
                            adopted_fields.append("volume")
                elif key == "issue":
                    if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                        p = _ensure_pub()
                        if requested_fields or overwrite or not (p.issue or "").strip():
                            p.issue = val[:80]
                            pub_changed = True
                            adopted_fields.append("issue")
                elif key == "pages":
                    if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                        p = _ensure_pub()
                        if requested_fields or overwrite or not (p.pages or "").strip():
                            p.pages = val[:120]
                            pub_changed = True
                            adopted_fields.append("pages")
                elif key == "url":
                    if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                        p = _ensure_pub()
                        if requested_fields or overwrite or not (p.url or "").strip():
                            p.url = val[:500]
                            pub_changed = True
                            adopted_fields.append("url")

            if (locked.record_type == Material.RecordType.PUBLICATION or pub is not None) and any(
                k in adopted_fields for k in ("journal_name", "issn")
            ):
                p = _ensure_pub()
                if p.journal_id is None:
                    from ...services.metadata_extract import _match_journal_by_issn_or_name

                    matched_j, clean_issn = _match_journal_by_issn_or_name(
                        issn=sugg.get("issn", "") or str(extra.get("issn") or ""),
                        journal_name=p.journal_name or sugg.get("journal_name", ""),
                    )
                    if matched_j is not None:
                        p.journal = matched_j
                        pub_changed = True
                        if not (p.journal_name or "").strip():
                            p.journal_name = matched_j.name[:255]
                        if clean_issn and not (matched_j.issn or "").strip():
                            matched_j.issn = clean_issn[:32]
                            matched_j.save(update_fields=["issn"])

            if (
                (locked.record_type == Material.RecordType.PUBLICATION or pub is not None)
                and any(k in adopted_fields for k in ("title", "doi", "arxiv_id"))
                and not (confirm_duplicate or force_overwrite)
            ):
                dup_hits = find_dups_fn(
                    request.user,
                    title=locked.title if "title" in adopted_fields else "",
                    doi=(pub.doi if pub is not None else "") if "doi" in adopted_fields else "",
                    arxiv_id=sugg.get("arxiv_id", "") if "arxiv_id" in adopted_fields else "",
                    exclude_material_id=locked.pk,
                )
                if dup_hits:
                    raise _AdoptDuplicateConflict(dup_hits)

            if extra_changed:
                cleaned_extra, _ = normalize_extra_metadata(extra, strict=False)
                locked.extra_metadata = cleaned_extra
                mat_update_fields.add("extra_metadata")

            if pub is not None and pub_changed:
                pub.save()
                if pub_created:
                    locked.publication = pub

            if mat_update_fields or pub_changed:
                mat_update_fields.add("updated_at")
                locked.save(update_fields=sorted(mat_update_fields))
                after_map = _material_audit_snapshot(locked)
                call_audit_fn(
                    audit_fn,
                    request,
                    "material.metadata.adopt",
                    locked,
                    adopted_fields=adopted_fields,
                    **build_audit_diff(before_map, after_map),
                )
                vids = [locked.current_version_id] if locked.current_version_id else []
                transaction.on_commit(
                    lambda mid=locked.pk, version_ids=vids, fn=enqueue_idx_fn: fn([mid], version_ids=version_ids)
                )

        if adopted_fields:
            from .. import search as search_views

            search_views.bump_facet_catalog_version()
            if is_json:
                return JsonResponse(
                    {
                        "ok": True,
                        "adopted_fields": adopted_fields,
                        "expected_updated_at": _version_token(locked.updated_at),
                    }
                )
            messages.success(request, f"已采纳 {len(adopted_fields)} 项建议元数据。")
        else:
            if is_json:
                return JsonResponse(
                    {
                        "ok": True,
                        "adopted_fields": [],
                        "expected_updated_at": _version_token(locked.updated_at),
                    }
                )
            messages.info(request, "未选择需要更新的建议字段（已有用户填写内容保持不变）。")
        return redirect("material_detail", material_id=locked.pk)
    except _AdoptDuplicateConflict as exc:
        msg = "检测到待采纳的标题、DOI 或 arXiv ID 与库内已有成果重复，请确认是否继续采纳。"
        if is_json:
            return JsonResponse(
                {
                    "ok": False,
                    "duplicate_conflict": True,
                    "duplicates": exc.duplicates,
                    "error": msg,
                },
                status=409,
            )
        return render(
            request,
            "library/detail.html",
            _build_material_detail_context(
                request,
                material,
                adopt_duplicate_matches=exc.duplicates,
            ),
            status=409,
        )
    except _ConcurrencyConflict as exc:
        latest = exc.latest
        latest_token = _version_token(latest.updated_at)
        msg = "该资料在你采纳建议期间已被他人更新，请确认后再覆盖。"
        if is_json:
            return JsonResponse(
                {
                    "ok": False,
                    "conflict": True,
                    "error": msg,
                    "expected_updated_at": latest_token,
                },
                status=409,
            )
        return render(
            request,
            "library/detail.html",
            _build_material_detail_context(
                request,
                latest,
                adopt_metadata_conflict=True,
                expected_updated_at=latest_token,
            ),
            status=409,
        )


@login_required
@require_POST
def convert_to_zip(request, material_id=None, pk=None):
    target_id = material_id if material_id is not None else pk
    if target_id is None:
        raise Http404
    is_json = _is_json_request(request)
    material = get_object_or_404(
        accessible_materials(request.user)
        .select_related(
            "folder",
            "folder__group",
            "folder__parent",
            "category",
            "uploaded_by",
            "current_version",
            "publication",
            "publication__journal",
        )
        .defer("current_version__extracted_text")
        .prefetch_related("collections", "groups"),
        pk=target_id,
    )
    if not can_edit_material(request.user, material):
        msg = (
            "该资料或所在目录已锁定，仅项目负责人或管理员可转换归档格式。"
            if _material_is_locked(material)
            else "只有上传者、分组编辑者或管理员可以转换归档格式。"
        )
        if is_json:
            return JsonResponse({"ok": False, "error": msg}, status=403)
        messages.error(request, msg)
        return redirect("material_detail", material_id=material.pk)

    version = material.current_version
    if not version or not version.original_file or not is_supported_archive(version):
        if is_json:
            return JsonResponse({"ok": False, "error": "当前版本不是支持的归档文件。"}, status=400)
        messages.error(request, "当前版本不是支持的归档文件。")
        return redirect("material_detail", material_id=material.pk)

    fmt = detect_archive_format(version.original_name or "", version.extension or "")
    if fmt == "zip":
        if is_json:
            return JsonResponse({"ok": False, "error": "当前版本已是标准 ZIP 压缩包。"}, status=400)
        messages.info(request, "当前版本已是标准 ZIP 压缩包。")
        return redirect("material_detail", material_id=material.pk)

    submitted_token = (request.POST.get("expected_updated_at") or "").strip()
    force_overwrite = request.POST.get("force_overwrite") == "1"

    rollback_fn = _pkg_attr("rollback_blob_cleanup", rollback_blob_cleanup)
    convert_fn = _pkg_attr("convert_archive_to_zip_bytes", convert_archive_to_zip_bytes)
    replace_ver_fn = _pkg_attr("replace_material_version", replace_material_version)
    call_audit_fn = _pkg_attr("_call_audit", _call_audit)
    audit_fn = _pkg_attr("_audit", _audit)
    enqueue_proc_fn = _pkg_attr("_call_enqueue_processing", _call_enqueue_processing)

    try:
        with rollback_fn(), transaction.atomic():
            if material.folder_id:
                Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
            locked = (
                Material.objects.select_for_update(of=("self",))
                .select_related("folder", "current_version")
                .defer("current_version__extracted_text")
                .filter(pk=material.pk, deleted_at__isnull=True)
                .first()
            )
            if (
                not locked
                or (locked.folder_id and locked.folder.deleted_at is not None)
                or not accessible_materials(request.user).filter(pk=locked.pk).exists()
                or not can_edit_material(request.user, locked)
            ):
                raise Http404
            if (
                submitted_token
                and not force_overwrite
                and not matches_version_token(submitted_token, locked.updated_at)[0]
            ):
                raise _ConcurrencyConflict(locked)

            locked_version = locked.current_version
            if not locked_version or not locked_version.original_file:
                raise ValidationError("当前版本文件不可用。")
            zip_filename, zip_bytes = convert_fn(
                locked_version.original_file,
                filename=locked_version.original_name or "",
                extension=locked_version.extension or "",
            )
            uploaded = SimpleUploadedFile(zip_filename, zip_bytes, content_type="application/zip")
            new_version = replace_ver_fn(
                locked,
                uploaded_file=uploaded,
                user=request.user,
                change_note=f"由 {locked_version.original_name} 转换为标准 ZIP",
                version_label="zip-converted",
            )
            call_audit_fn(
                audit_fn,
                request,
                "material.archive.convert_zip",
                locked,
                version=new_version.version_number,
                source_version=locked_version.version_number,
                source_name=locked_version.original_name,
                new_name=new_version.original_name,
            )
            transaction.on_commit(lambda vid=new_version.pk, fn=enqueue_proc_fn: fn(vid))

        if is_json:
            return JsonResponse(
                {
                    "ok": True,
                    "version_number": new_version.version_number,
                    "filename": new_version.original_name,
                    "expected_updated_at": _version_token(locked.updated_at),
                }
            )
        messages.success(request, f"已无损转换为标准 ZIP 新版本 v{new_version.version_number}。")
        return redirect("material_detail", material_id=locked.pk)
    except _AdoptDuplicateConflict as exc:
        msg = "检测到待采纳的标题、DOI 或 arXiv ID 与库内已有成果重复，请确认是否继续采纳。"
        if is_json:
            return JsonResponse(
                {
                    "ok": False,
                    "duplicate_conflict": True,
                    "duplicates": exc.duplicates,
                    "error": msg,
                },
                status=409,
            )
        return render(
            request,
            "library/detail.html",
            _build_material_detail_context(
                request,
                material,
                adopt_duplicate_matches=exc.duplicates,
            ),
            status=409,
        )
    except _ConcurrencyConflict as exc:
        latest = exc.latest
        latest_token = _version_token(latest.updated_at)
        msg = "该资料在你转换格式期间已被他人更新，请确认后再覆盖。"
        if is_json:
            return JsonResponse(
                {
                    "ok": False,
                    "conflict": True,
                    "error": msg,
                    "expected_updated_at": latest_token,
                },
                status=409,
            )
        return render(
            request,
            "library/detail.html",
            _build_material_detail_context(
                request,
                latest,
                convert_zip_conflict=True,
                expected_updated_at=latest_token,
            ),
            status=409,
        )
    except (ValidationError, PermissionDenied, ValueError, OSError) as exc:
        err_msg = "；".join(exc.messages) if isinstance(exc, ValidationError) else (str(exc) or "归档格式转换失败。")
        if is_json:
            return JsonResponse({"ok": False, "error": err_msg}, status=400)
        messages.error(request, err_msg)
        return redirect("material_detail", material_id=material.pk)


__all__ = [
    "adopt_metadata",
    "convert_to_zip",
]
